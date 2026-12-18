import argparse
import asyncio
import json
import math
from abc import ABC, abstractmethod
from collections import Counter, defaultdict, deque
from urllib.parse import unquote, urlsplit


class OnlineScorer(ABC):
    @abstractmethod
    def snapshot(self, events):
        """Return a full policy for the current sliding window."""


class WindowBandit(OnlineScorer):
    @staticmethod
    def reward(event):
        if event['status'] != 'ok':
            return -3.0
        rate = (event['up'] + event['down']) * 1e6 / max(1, event['duration_us'])
        latency = event['ttfb_us']
        return (0.5 * min(1, math.log1p(rate) / math.log1p(10_000_000))
                + (0.5 / (1 + latency / 200_000) if latency else 0))

    def snapshot(self, events):
        sites = Counter(e['site'] for e in events)
        buckets = {site: str(i) for i, (site, n) in enumerate(sites.most_common(256)) if n >= 2}
        arms = defaultdict(lambda: defaultdict(list))
        for event in events:
            arm = arms[event['tag']]
            reward = self.reward(event)
            arm['bias'].append(reward)
            arm['network:' + event['network']].append(reward)
            if event['site'] in buckets:
                arm['bucket:' + buckets[event['site']]].append(reward)

        weights = {}
        for tag, features in arms.items():
            # Gaussian mean with four neutral prior observations. Context
            # features contribute residuals so bias is counted only once.
            values = features.pop('bias')
            bias = sum(values) / (4 + len(values))
            weights[tag] = {'bias': bias}
            for key, values in features.items():
                weights[tag][key] = (sum(values) - len(values) * bias) / (4 + len(values))
        return dict(feature_weights=weights, context_buckets=buckets, epsilon=0.1)


def valid(event):
    return (isinstance(event, dict)
            and all(isinstance(event.get(k), str) and 0 < len(event[k]) <= 255
                    for k in ('site', 'tag', 'target'))
            and event.get('network') in ('tcp', 'udp')
            and event.get('status') in ('ok', 'io_error', 'close_error', 'dial_error')
            and all(type(event.get(k)) is int and 0 <= event[k] < 2**63
                    for k in ('up', 'down', 'duration_us', 'handshake_us', 'ttfb_us')))


class Controller:
    def __init__(self, scorer, archive=None):
        self.scorer = scorer
        self.archive = archive  # Optional async callback accepting a raw NDJSON line.
        self.events = deque(maxlen=4096)
        self.clients = set()
        self.policy = self.encode()

    def encode(self):
        return json.dumps(self.scorer.snapshot(self.events), separators=(',', ':')).encode() + b'\n'

    async def client(self, reader, writer):
        self.clients.add(writer)
        try:
            writer.write(self.policy)
            async for line in reader:
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if valid(event):
                    self.events.append(event)
                    if self.archive:
                        await self.archive(line)
        except (ConnectionError, ValueError):
            pass  # Disconnect or oversized line.
        finally:
            self.clients.discard(writer)
            writer.close()

    async def publish(self):
        while True:
            await asyncio.sleep(5)
            self.policy = self.encode()
            for writer in self.clients.copy():
                if writer.transport.get_write_buffer_size():
                    writer.transport.abort()
                else:
                    writer.write(self.policy)

    async def listen(self, address):
        url = urlsplit(address)
        if url.scheme == 'unix' and not url.netloc and url.path.startswith('/'):
            return await asyncio.start_unix_server(self.client, unquote(url.path))
        if url.scheme == 'tcp' and url.hostname and url.port is not None and not url.path:
            return await asyncio.start_server(self.client, url.hostname, url.port)
        raise ValueError('expected unix:///path or tcp://host:port')


async def main(address):
    controller = Controller(WindowBandit())
    async with await controller.listen(address):
        await controller.publish()


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--listen', default='tcp://127.0.0.1:9909')
    try:
        asyncio.run(main(parser.parse_args().listen))
    except KeyboardInterrupt:
        pass
