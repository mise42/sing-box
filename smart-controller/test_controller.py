import asyncio
import json
import tempfile
import unittest

from controller import Controller, WindowBandit


EVENT = dict(site='example.org', target='www.example.org', tag='a', network='tcp',
             up=30, down=10000, handshake_us=50, duration_us=100000, ttfb_us=500, status='ok')


class ControllerTest(unittest.IsolatedAsyncioTestCase):
    def test_reward(self):
        scorer = WindowBandit()
        for change in (dict(ttfb_us=90000), dict(down=100), dict(status='io_error')):
            self.assertGreater(scorer.reward(EVENT), scorer.reward(EVENT | change))
        snapshot = scorer.snapshot([EVENT, EVENT | dict(tag='b', status='dial_error')])
        self.assertLess(snapshot['feature_weights']['b']['bias'], 0)
        bucket = snapshot['context_buckets']['example.org']
        self.assertGreater(snapshot['feature_weights']['a']['bucket:' + bucket], 0)

    async def test_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            path = directory + '/smart.sock'
            for address in ('unix://' + path, 'tcp://127.0.0.1:0'):
                archived = asyncio.Queue()
                controller = Controller(WindowBandit(), archived.put)
                async with await controller.listen(address) as server:
                    if address.startswith('unix:'):
                        reader, writer = await asyncio.open_unix_connection(path)
                    else:
                        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
                    self.assertEqual(json.loads(await reader.readline())['feature_weights'], {})
                    line = json.dumps(EVENT).encode() + b'\n'
                    writer.write(b'not json\n{}\n' + line)
                    self.assertEqual(await asyncio.wait_for(archived.get(), 2), line)
                    self.assertEqual(list(controller.events), [EVENT])
                    writer.close()
                    await writer.wait_closed()
