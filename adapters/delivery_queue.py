"""Cola SQLite de lecturas identificadas por collar, sesión y secuencia."""
from contextlib import contextmanager
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re
import sqlite3
import time
from urllib.error import HTTPError


PERMANENT_CODES = frozenset({400, 403, 404, 409, 422})


def canonical_json(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False)


def retry_delay(attempts, retry_after=None, *, now):
    delay = min(300, 5 * 2 ** min(attempts, 6))
    if not retry_after:
        return delay
    if re.fullmatch(r'[0-9]+', retry_after):
        seconds = int(retry_after.lstrip('0')[:5] or '0')
    else:
        try:
            target = parsedate_to_datetime(retry_after)
            if target.tzinfo is None:
                target = target.replace(tzinfo=timezone.utc)
            seconds = target.timestamp() - now
        except (ValueError, OverflowError, OSError):
            return delay
    return max(delay, min(3600, seconds))


class DeliveryQueue:
    def __init__(self, path, table='readings', *, columns=(), capacity=None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._table = table
        self._capacity = capacity
        with self.connection() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('BEGIN IMMEDIATE')
            fields = ''.join(f'{column}, ' for column in columns)
            db.execute(f'''CREATE TABLE IF NOT EXISTS {table} (
                id INTEGER PRIMARY KEY, hardware_id TEXT NOT NULL,
                session_id TEXT NOT NULL, seq INTEGER NOT NULL,
                payload TEXT NOT NULL, {fields}
                status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
                last_error TEXT, UNIQUE(hardware_id, session_id, seq))''')
            existing = {row['name'] for row in db.execute(f'PRAGMA table_info({table})')}
            for name, kind in (
                ('wire', 'TEXT'), ('next_attempt', 'REAL NOT NULL DEFAULT 0'),
                ('backend_id', 'TEXT'), ('delivered_at', 'TEXT'), ('receipt', 'TEXT'),
            ):
                if name not in existing:
                    db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {kind}')
            db.execute(f"CREATE INDEX IF NOT EXISTS {table}_pending ON {table}(id) WHERE status='pending'")
            if capacity is not None:
                db.execute(f"CREATE INDEX IF NOT EXISTS {table}_unresolved ON {table}(id) WHERE status<>'delivered'")
            db.execute('''CREATE TABLE IF NOT EXISTS delivery_config (
                id INTEGER PRIMARY KEY CHECK(id = 1), destination TEXT NOT NULL, paused_capture_id INTEGER)''')

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            db.execute('PRAGMA synchronous=FULL')
            with db:
                yield db
        finally:
            db.close()

    def save(self, payload, *, wire=None, metadata=None):
        """Devuelve la fila original y si fue insertada, incluso si ya fue entregada."""
        hardware, session, seq = (payload[key] for key in ('hardware_id', 'session_id', 'seq'))
        if not all(isinstance(value, str) and value for value in (hardware, session)):
            raise ValueError('Identidad y sesión requeridas')
        if type(seq) is not int or not 0 <= seq <= 2**63 - 1:
            raise ValueError('Secuencia entera no negativa fuera de rango')
        identity = hardware, session, seq
        body = canonical_json(payload)
        wire = body if wire is None else wire
        fields = dict(hardware_id=hardware, session_id=session, seq=seq, payload=body, wire=wire)
        fields.update(metadata or {})
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(f'SELECT * FROM {self._table} WHERE hardware_id=? AND session_id=? AND seq=?',
                             identity).fetchone()
            if row is not None:
                original = row['wire'] if row['wire'] is not None else row['payload']
                if original != wire:
                    raise ValueError('Secuencia repetida con contenido diferente')
                return row, False
            if self._capacity is not None and self.unresolved(db) >= self._capacity:
                raise OverflowError('Cola llena: no se confirma ni descarta la captura')
            markers = ','.join('?' for _ in fields)
            row = db.execute(f"INSERT INTO {self._table} ({','.join(fields)}) VALUES ({markers}) RETURNING *",
                             tuple(fields.values())).fetchone()
            return row, True

    def unresolved(self, db):
        return db.execute(f"SELECT count(*) FROM {self._table} WHERE status<>'delivered'").fetchone()[0]

    def bind_destination(self, url, farm_id=None):
        destination = json.dumps([url, farm_id or None])
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            bound = db.execute('SELECT destination FROM delivery_config WHERE id=1').fetchone()
            if bound and bound['destination'] and bound['destination'] != destination:
                raise ValueError('La cola pertenece a otra URL o predio. Usa otro directorio de captura.')
            db.execute('''INSERT INTO delivery_config(id,destination) VALUES (1,?)
                          ON CONFLICT(id) DO UPDATE SET destination=excluded.destination
                          WHERE delivery_config.destination='' ''', (destination,))

    def ready(self, limit):
        now = time.time()
        with self.connection() as db:
            return db.execute(f'''SELECT * FROM {self._table}
                WHERE status='pending' AND next_attempt<=?
                AND NOT EXISTS (
                    SELECT 1 FROM delivery_config AS config
                    JOIN {self._table} AS paused ON paused.id=config.paused_capture_id
                    WHERE paused.status='pending' AND paused.next_attempt>?
                )
                ORDER BY id LIMIT ?''', (now, now, limit)).fetchall()

    def confirm(self, row_id, receipt):
        if not isinstance(receipt, dict) or not receipt.get('id'):
            raise ValueError('La API no confirmó identidad persistida')
        with self.connection() as db:
            db.execute(f"""UPDATE {self._table} SET status='delivered', backend_id=?, delivered_at=?,
                        receipt=?, last_error=NULL WHERE id=? AND status='pending'""",
                       (str(receipt['id']), datetime.now(timezone.utc).isoformat(),
                        canonical_json(receipt), row_id))

    @staticmethod
    def receipt(row):
        return json.loads(row['receipt']) if row['receipt'] else None

    def reject(self, row_id, reason):
        with self.connection() as db:
            db.execute(f"""UPDATE {self._table} SET status='failed', attempts=attempts+1, last_error=?
                        WHERE id=? AND status='pending'""", (reason[:2000], row_id))

    def fail_http(self, row_id, error):
        """Registra el fallo y devuelve motivo, espera y si debe detenerse el lote."""
        code = error.code if isinstance(error, HTTPError) else None
        reason = f'HTTP {code}' if code is not None else type(error).__name__
        retry_after = None
        if isinstance(error, HTTPError):
            if error.headers is not None and (code == 429 or 500 <= code < 600):
                retry_after = error.headers.get('Retry-After')
            error.close()
        if code in PERMANENT_CODES:
            self.reject(row_id, reason)
            return reason, None, False
        pause = code is None or code in (401, 429) or 500 <= code < 600
        delay = self.defer(row_id, reason, retry_after, pause=pause)
        return reason, delay, pause

    def defer(self, row_id, reason, retry_after=None, *, pause=False):
        with self.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute(f"SELECT attempts FROM {self._table} WHERE id=? AND status='pending'",
                             (row_id,)).fetchone()
            if row is None:
                return None
            now = time.time()
            delay = retry_delay(row['attempts'], retry_after, now=now)
            db.execute(f'UPDATE {self._table} SET attempts=attempts+1,last_error=?,next_attempt=? WHERE id=?',
                       (reason[:2000], now + delay, row_id))
            if pause:
                db.execute("""INSERT INTO delivery_config(id,destination,paused_capture_id) VALUES (1,'',?)
                              ON CONFLICT(id) DO UPDATE SET paused_capture_id=excluded.paused_capture_id""",
                           (row_id,))
            return delay
