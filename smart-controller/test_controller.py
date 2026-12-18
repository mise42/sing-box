import asyncio
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from unittest.mock import patch

from controller import Controller, DiscountedThompson, WindowBandit, instant
from experiment import metrics, traffic
from history import History, now_us


EVENT = dict(site='example.org', target='www.example.org', tag='a', network='tcp',
             up=30, down=10000, handshake_us=50, duration_us=100000, ttfb_us=500, status='ok')


class ControllerTest(unittest.IsolatedAsyncioTestCase):
    def test_reward(self):
        scorer = WindowBandit()
        for change in (dict(ttfb_us=90000), dict(down=100), dict(status='io_error')):
            self.assertGreater(scorer.reward(EVENT), scorer.reward(EVENT | change))
        row = EVENT | dict(available_us=1)
        snapshot = scorer.snapshot([row, row | dict(tag='b', status='dial_error')], 1)
        self.assertEqual(snapshot['feature_weights']['b']['bias'], -0.6)
        bucket = snapshot['context_buckets']['example.org']
        self.assertGreater(snapshot['feature_weights']['a']['bucket:' + bucket], 0)

    async def test_streams(self):
        with tempfile.TemporaryDirectory() as directory:
            path = directory + '/smart.sock'
            for address in ('unix://' + path, 'tcp://127.0.0.1:0'):
                history = History(directory + '/' + address[:3] + '.db')
                history.initialize()
                controller = Controller(WindowBandit(), history)
                async with await controller.listen(address) as server:
                    if address.startswith('unix:'):
                        reader, writer = await asyncio.open_unix_connection(path)
                    else:
                        reader, writer = await asyncio.open_connection(*server.sockets[0].getsockname())
                    self.assertEqual(json.loads(await reader.readline())['feature_weights'], {})
                    line = json.dumps(EVENT).encode() + b'\n'
                    writer.write(b'not json\n{}\n' + line)
                    row = await asyncio.wait_for(history.pending.get(), 2)
                    self.assertEqual(row[-1], line)
                    self.assertEqual(row[2] - row[1], EVENT['duration_us'])
                    writer.close()
                    await writer.wait_closed()

    async def test_restart_and_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            history = History(directory + '/history.db')
            history.initialize()
            row = EVENT | dict(decision_us=1_000_000, event_id='id1', extra='preserve')
            line = json.dumps(row, indent=None).encode() + b'  \n'
            async with asyncio.TaskGroup() as group:
                worker = group.create_task(history.write())
                with patch('history.now_us', return_value=5_000_000):
                    await history.record(row, line)
                    await history.record(row, line)
                later = row | dict(event_id='id2', decision_us=6_000_000)
                with patch('history.now_us', return_value=5_500_000):
                    await history.record(later, json.dumps(later).encode() + b'\n')
                await asyncio.wait_for(history.pending.join(), 3)
                worker.cancel()
            restored = History(history.path)
            restored.initialize()
            self.assertEqual(restored.window(4_999_999), [])
            self.assertEqual(restored.window(5_000_000), [row | dict(available_us=5_000_000)])
            self.assertEqual(len(restored.window(6_099_999)), 1)
            self.assertEqual(restored.window(6_100_000, 1)[0]['event_id'], 'id2')
            self.assertEqual(len(restored.window(now_us())), 2)
            with closing(sqlite3.connect(history.path)) as db:
                self.assertEqual(db.execute('SELECT raw FROM events ORDER BY seq').fetchone()[0], line)
            policy = json.loads(Controller(WindowBandit(), restored).encode())
            self.assertIn('a', policy['feature_weights'])

    def test_delayed_feedback_and_discount(self):
        event = EVENT | dict(decision_us=1_000_000, available_us=10_000_000, status='io_error')
        scorer = DiscountedThompson(9, sample=False)
        for model in (WindowBandit(), scorer):
            self.assertEqual(model.snapshot([event, event], 9_999_999), model.snapshot([], 9_999_999))
        self.assertAlmostEqual(scorer.snapshot([event], 10_000_000)['feature_weights']['a']['bias'],
                               -1.5 / 4.5)
        with self.assertRaises(ValueError):
            DiscountedThompson(0)

    def test_snapshot_sampling(self):
        model = DiscountedThompson(60, tags=['a', 'b'])
        first = model.snapshot([], 100)
        self.assertEqual(first, model.snapshot([], 100))
        self.assertNotEqual(first, model.snapshot([], 101))
        self.assertNotEqual(first['feature_weights']['a'], first['feature_weights']['b'])

    def test_local_slots_and_sparse_fallback(self):
        at = instant('2026-01-09T16:30:00Z')  # Saturday 00:30 in Shanghai
        model = DiscountedThompson(86400, sample=False, period='both', timezone='Asia/Shanghai', minimum=1)
        self.assertEqual(model.slot(at), (0, True))
        self.assertEqual(model.slot(at - 3600_000_000), (23, False))
        match = EVENT | dict(decision_us=at - 1_000_000, available_us=at)
        other = match | dict(decision_us=at - 3600_000_000, status='io_error')
        base = DiscountedThompson(86400, sample=False)
        self.assertEqual(model.snapshot([other, match], at), base.snapshot([other, match], at))
        self.assertEqual(model.snapshot([other, match, match], at), base.snapshot([match, match], at))

    def test_experiment(self):
        self.assertEqual(next(traffic(42)), next(traffic(42)))
        self.assertEqual(metrics([EVENT, EVENT | dict(status='io_error')]),
                         (2, 1, 50, .5, .5, .5, .8))
