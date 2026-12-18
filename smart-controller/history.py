import asyncio
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def now_us():
    return time.time_ns() // 1000


class History:
    def __init__(self, path):
        self.path = Path(path).resolve()
        self.pending = asyncio.Queue(maxsize=4096)

    def initialize(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path.touch(mode=0o600, exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript('''
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS events (
                    seq INTEGER PRIMARY KEY, event_id TEXT UNIQUE,
                    decision_us INTEGER NOT NULL, available_us INTEGER NOT NULL,
                    raw BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS by_feedback ON events(available_us, seq);
            ''')

    async def record(self, event, line):
        received = now_us()
        duration = event['duration_us']
        decision = event.get('decision_us', received - duration)
        # A remote clock may be ahead. Never use a result before either clock permits it.
        available = max(received, decision + duration)
        await self.pending.put((event.get('event_id'), decision, available, line))

    def insert(self, rows):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executemany('''INSERT INTO events(event_id, decision_us, available_us, raw)
                              VALUES (?, ?, ?, ?) ON CONFLICT(event_id) DO NOTHING''', rows)

    async def write(self):
        while True:
            batch = [await self.pending.get()]
            while len(batch) < 256 and not self.pending.empty():
                batch.append(self.pending.get_nowait())
            await asyncio.to_thread(self.insert, batch)
            for _ in batch:
                self.pending.task_done()

    def window(self, at, limit=4096):
        # Use the same read-only point-in-time query on restart, live and in replay.
        with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True)) as db:
            rows = db.execute('''SELECT raw, decision_us, available_us FROM events
                                 WHERE available_us <= ? ORDER BY available_us DESC, seq DESC
                                 LIMIT ?''', (at, limit)).fetchall()
        return [json.loads(raw) | dict(decision_us=decision, available_us=available)
                for raw, decision, available in reversed(rows)]
