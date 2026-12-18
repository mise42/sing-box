import argparse
import asyncio
import json
import math
import random
import signal
from abc import ABC, abstractmethod
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zoneinfo import ZoneInfo

from history import History, now_us


class OnlineScorer(ABC):
    def snapshot(self, events, at):
        # Filter before building features: even bucket membership can leak future feedback.
        visible = [e for e in events if e['available_us'] <= at]
        sites = Counter(e['site'] for e in visible)
        buckets = {site: str(i) for i, (site, n) in enumerate(sites.most_common(256)) if n >= 2}
        return dict(feature_weights=self.weights(visible, buckets, at),
                    context_buckets=buckets, epsilon=0.1)

    @abstractmethod
    def weights(self, events, buckets, at):
        """Return per-tag weights using only visible observations."""


class WindowBandit(OnlineScorer):
    @staticmethod
    def reward(event):
        if event['status'] != 'ok':
            return -3.0
        rate = (event['up'] + event['down']) * 1e6 / max(1, event['duration_us'])
        latency = event['ttfb_us']
        return (0.5 * min(1, math.log1p(rate) / math.log1p(10_000_000))
                + (0.5 / (1 + latency / 200_000) if latency else 0))

    def weights(self, events, buckets, at):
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
        return weights


class DiscountedThompson(WindowBandit):
    def __init__(self, half_life, *, sample=True, tags=(), period='off', timezone='UTC',
                 minimum=4, seed=42):
        if not math.isfinite(half_life) or half_life <= 0 or minimum < 1:
            raise ValueError('half-life and minimum must be positive')
        self.half_life_us = half_life * 1_000_000
        self.sample = sample
        self.tags = tags
        self.period = period
        self.zone = ZoneInfo(timezone)
        self.minimum = minimum
        self.seed = seed

    def slot(self, timestamp):
        local = datetime.fromtimestamp(timestamp // 1_000_000, self.zone)
        return (local.hour if self.period in ('hour', 'both') else None,
                local.weekday() >= 5 if self.period in ('day', 'both') else None)

    def weights(self, events, buckets, at):
        current = self.slot(at)
        arms = defaultdict(list)
        for event in events:
            weight = 2 ** (-(at - event['decision_us']) / self.half_life_us)
            arms[event['tag']].append((event, weight))

        weights = {}
        for tag in sorted(set(self.tags) | arms.keys()):
            rows = arms[tag]
            if self.period != 'off':
                matched = [(e, w) for e, w in rows if self.slot(e['decision_us']) == current]
                if sum(w for _, w in matched) >= self.minimum:
                    rows = matched
            totals = defaultdict(float)
            counts = Counter()
            for event, weight in rows:
                reward = self.reward(event)
                features = ['bias', 'network:' + event['network']]
                if event['site'] in buckets:
                    features.append('bucket:' + buckets[event['site']])
                for key in features:
                    totals[key] += weight * reward
                    counts[key] += weight

            # Unit observation variance, N(0, 1/4) prior. Sample only the arm
            # intercept, keeping V1's network/site residuals at their means.
            precision = 4 + counts['bias']
            mean = totals.pop('bias', 0) / precision
            bias = mean
            if self.sample:
                rng = random.Random(f'{self.seed}:{at}:{tag}')
                bias = rng.gauss(mean, 1 / math.sqrt(precision))
            weights[tag] = {'bias': bias}
            for key, total in totals.items():
                weights[tag][key] = (total - counts[key] * mean) / (4 + counts[key])
        return weights


def valid(event):
    return (isinstance(event, dict)
            and all(isinstance(event.get(k), str) and 0 < len(event[k]) <= 255
                    for k in ('site', 'tag', 'target'))
            and event.get('network') in ('tcp', 'udp')
            and event.get('status') in ('ok', 'io_error', 'close_error', 'dial_error')
            and all(type(event.get(k)) is int and 0 <= event[k] < 2**63
                    for k in ('up', 'down', 'duration_us', 'handshake_us', 'ttfb_us'))
            and event['duration_us'] < 10**16
            and ('event_id' not in event or (isinstance(event['event_id'], str)
                                             and 0 < len(event['event_id']) <= 128
                                             and event['event_id'].isascii()))
            and ('decision_us' not in event or (type(event['decision_us']) is int
                                                and 0 < event['decision_us'] < 10**16)))


class Controller:
    def __init__(self, scorer, history, limit=4096):
        self.scorer = scorer
        self.history = history
        self.limit = limit
        self.clients = {}

    def encode(self):
        at = now_us()
        policy = self.scorer.snapshot(self.history.window(at, self.limit), at)
        return json.dumps(policy, separators=(',', ':')).encode() + b'\n'

    async def client(self, reader, writer):
        self.clients[writer] = asyncio.current_task()
        try:
            writer.write(self.policy)
            async for line in reader:
                try:
                    event = json.loads(line)
                except (ValueError, RecursionError):
                    continue
                if valid(event):
                    await self.history.record(event, line)
        except (ConnectionError, ValueError):
            pass  # Disconnect or oversized line.
        finally:
            del self.clients[writer]
            writer.close()

    async def publish(self):
        while True:
            await asyncio.sleep(5)
            self.policy = await asyncio.to_thread(self.encode)
            for writer in self.clients.copy():
                if writer.transport.get_write_buffer_size():
                    writer.transport.abort()
                else:
                    writer.write(self.policy)

    async def listen(self, address):
        self.policy = await asyncio.to_thread(self.encode)
        url = urlsplit(address)
        if url.scheme == 'unix' and not url.netloc and url.path.startswith('/'):
            return await asyncio.start_unix_server(self.client, unquote(url.path))
        if url.scheme == 'tcp' and url.hostname and url.port is not None and not url.path:
            return await asyncio.start_server(self.client, url.hostname, url.port)
        raise ValueError('expected unix:///path or tcp://host:port')


async def serve(controller, address):
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    history = controller.history
    await asyncio.to_thread(history.initialize)
    async with asyncio.TaskGroup() as tasks:
        writer = tasks.create_task(history.write())
        publisher = tasks.create_task(controller.publish())
        async with await controller.listen(address):
            await stop.wait()
            publisher.cancel()
            for client in controller.clients.copy():
                client.close()
            await asyncio.gather(*controller.clients.values())
        await history.pending.join()
        writer.cancel()


def instant(value):
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError('include UTC offset')
    return round(parsed.timestamp() * 1_000_000)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--listen', default='tcp://127.0.0.1:9909')
    parser.add_argument('--db', type=Path, default=Path.home() / '.local/state/smart/events.db')
    parser.add_argument('--algorithm', choices=['v1', 'decay', 'ts'], default='v1')
    parser.add_argument('--half-life', type=float, default=86400, help='seconds')
    parser.add_argument('--tags', nargs='+', default=[], help='include cold-start arms')
    parser.add_argument('--period', choices=['off', 'hour', 'day', 'both'], default='off')
    parser.add_argument('--timezone', default='Asia/Shanghai')
    parser.add_argument('--minimum', type=int, default=4, help='minimum discounted slot mass')
    parser.add_argument('--window', type=int, default=4096)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--replay-at', type=instant, action='append', help='ISO 8601 with offset; repeatable')
    args = parser.parse_args()
    if args.window < 1 or (args.algorithm == 'v1' and args.period != 'off'):
        parser.error('window must be positive; period requires decay or ts')
    history = History(args.db)
    scorer = (WindowBandit() if args.algorithm == 'v1' else
              DiscountedThompson(args.half_life, sample=args.algorithm == 'ts', tags=args.tags,
                                 period=args.period, timezone=args.timezone, minimum=args.minimum,
                                 seed=args.seed))
    if args.replay_at:
        for at in sorted(args.replay_at):
            events = history.window(at, args.window)
            print(json.dumps(dict(at_us=at, n=len(events), policy=scorer.snapshot(events, at))))
    else:
        asyncio.run(serve(Controller(scorer, history, args.window), args.listen))
