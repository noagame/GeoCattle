import io
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing, nullcontext
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from urllib.error import HTTPError

from adapters.delivery_queue import DeliveryQueue, retry_delay
from adapters.academic_bridge import Spool
from geocattle import ingestor


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'queue.db'
        self.payload = {'hardware_id': 'A', 'session_id': 'boot', 'seq': 1,
                        'observed_at': '2026-10-07T12:00:00Z'}

    def test_identity_receipt_and_retention(self):
        queue = DeliveryQueue(self.path)
        row, inserted = queue.save(self.payload)
        self.assertTrue(inserted)
        self.assertFalse(queue.save(dict(self.payload))[1])
        with self.assertRaises(ValueError):
            queue.save({**self.payload, 'seq': 1, 'value': 2})
        queue.confirm(row['id'], {'id': 'candidate', 'status': 'candidate'})
        reopened = DeliveryQueue(self.path)
        stored, inserted = reopened.save(self.payload)
        self.assertFalse(inserted)
        self.assertEqual(stored['status'], 'delivered')
        self.assertEqual(reopened.receipt(stored)['status'], 'candidate')
        self.assertEqual(stored['backend_id'], 'candidate')

    def test_retry_policy(self):
        self.assertEqual([retry_delay(n, now=0) for n in range(9)], [5, 10, 20, 40, 80, 160, 300, 300, 300])
        self.assertEqual(retry_delay(0, '999999', now=0), 3600)
        self.assertEqual(retry_delay(0, 'Thu, 01 Jan 1970 00:01:00 GMT', now=0), 60)
        self.assertEqual(retry_delay(0, 'invalid', now=0), 5)

    def test_http_pause_and_permanent(self):
        queue = DeliveryQueue(self.path)
        first, _ = queue.save(self.payload)
        queue.save({**self.payload, 'seq': 2})
        with patch('adapters.delivery_queue.time.time', return_value=100):
            error = HTTPError('http://test', 401, 'unauthorized', {}, io.BytesIO())
            self.assertEqual(queue.fail_http(first['id'], error), ('HTTP 401', 5, True))
            self.assertEqual(queue.ready(10), [])
        with patch('adapters.delivery_queue.time.time', return_value=106):
            error = HTTPError('http://test', 429, 'busy', {'Retry-After': '60'}, io.BytesIO())
            self.assertEqual(queue.fail_http(first['id'], error), ('HTTP 429', 60, True))
        for code in (400, 403, 404, 409, 422):
            row, _ = queue.save({**self.payload, 'seq': code})
            error = HTTPError('http://test', code, 'bad', {}, io.BytesIO())
            self.assertEqual(queue.fail_http(row['id'], error), (f'HTTP {code}', None, False))
        with queue.connection() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM readings WHERE status='failed'").fetchone()[0], 5)

    def test_migrate_legacy_bridge_pending(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE queue (id INTEGER PRIMARY KEY, hardware_id TEXT NOT NULL, session_id TEXT NOT NULL, seq INTEGER NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, UNIQUE(hardware_id,session_id,seq))")
            payload = {**self.payload, 'schema_version': 1, 'source': 'academic'}
            db.execute('INSERT INTO queue(hardware_id,session_id,seq,payload) VALUES(?,?,?,?)', ('A', 'boot', 1, json.dumps(payload, sort_keys=True, separators=(',', ':'))))
        queue = Spool(self.path)
        queue.enqueue(dict(self.payload))
        self.assertEqual(queue.remaining(), 1)
        self.assertEqual(len(queue.ready(10)), 1)

    def test_bridge_pause_and_duplicate_candidate_ack(self):
        spool = Spool(self.path)
        spool.enqueue(dict(self.payload))
        spool.enqueue({**self.payload, 'seq': 2})
        acks = []
        with patch('adapters.delivery_queue.time.time', return_value=100), patch('adapters.academic_bridge.urllib.request.urlopen', side_effect=HTTPError('http://test', 401, 'no', {}, io.BytesIO())) as send:
            self.assertEqual(spool.deliver('http://test', 'key', acks.append), 0)
            self.assertEqual(spool.deliver('http://test', 'key', acks.append), 0)
            self.assertEqual(send.call_count, 1)
        response = MagicMock()
        response.__enter__.return_value = io.BytesIO(b'{"id":"candidate-id","status":"candidate"}')
        with patch('adapters.delivery_queue.time.time', return_value=106), patch('adapters.academic_bridge.urllib.request.urlopen', return_value=response) as send:
            # A fresh response for each request is supplied by using a single queued row.
            with spool.connection() as db:
                db.execute('DELETE FROM queue WHERE seq=2')
            self.assertEqual(spool.deliver('http://test', 'key', acks.append), 1)
            spool.enqueue(dict(self.payload), acks.append)
            self.assertEqual(spool.deliver('http://test', 'key', acks.append), 0)
            self.assertEqual(send.call_count, 1)
        self.assertEqual(acks[-1]['status'], 'candidate')
        self.assertTrue(acks[-1]['duplicate'])

    def test_mqtt_identity_and_transport_acknowledgements(self):
        spool = ingestor.Spool(self.path)
        first, _ = spool.receive('topic', b'raw', 1, 1, 9)
        spool.receive('topic', b'raw', 2, 1, 9)
        self.assertEqual({tuple(r) for r in spool.done(first)}, {(9, 1, 1), (9, 2, 1)})
        runner = object.__new__(ingestor.Ingestor)
        runner.spool = spool
        body = SimpleNamespace(hardware_id='A', session_id='boot', seq=1,
                               model_dump=lambda **_: dict(self.payload))
        with patch.object(ingestor.SessionLocal, 'begin', return_value=nullcontext(object())), patch.object(ingestor, 'decode', return_value=body), patch.object(ingestor, 'ingest', return_value={'id': 'stored'}) as ingest:
            self.assertEqual(runner._persist('topic', b'first', 100)['id'], 'stored')
            self.assertTrue(runner._persist('topic', b'different wrapper', 101)['duplicate'])
            self.assertEqual(ingest.call_count, 1)


if __name__ == '__main__':
    unittest.main()
