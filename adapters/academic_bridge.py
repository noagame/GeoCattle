#!/usr/bin/env python3
"""Puente NDJSON XBee/USB o stdin → API, con cola persistente y ACK de escritura.

No decodifica Zigbee ni una carga LoRaWAN. El receptor entrega el contrato lógico
documentado; `observed_at`, sesión y secuencia deben proceder del nodo.
"""
import argparse
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import threading
import urllib.error
import urllib.request

from adapters.private_config import read as read_private
from adapters.delivery_queue import DeliveryQueue


class Spool(DeliveryQueue):
    def __init__(self, path: Path):
        super().__init__(path, 'queue', capacity=10000)
        self.path.chmod(0o600)
        self._deliver_lock = threading.Lock()

    def enqueue(self, payload, on_ack=None):
        instant = datetime.fromisoformat(payload['observed_at'].replace('Z', '+00:00'))
        if instant.tzinfo is None:
            raise ValueError('observed_at requiere zona horaria')
        payload.setdefault('schema_version', 1)
        payload.setdefault('source', 'academic')
        row, inserted = self.save(payload)
        if not inserted and row['status'] == 'delivered' and on_ack is not None:
            on_ack(self._ack(row, self.receipt(row), duplicate=True))

    @staticmethod
    def _ack(row, receipt, *, duplicate=False):
        ack = {'persisted': True, 'id': receipt['id'], 'hardware_id': row['hardware_id'],
               'session_id': row['session_id'], 'seq': row['seq'],
               'duplicate': duplicate or bool(receipt.get('duplicate'))}
        if receipt.get('status') == 'candidate':
            ack['status'] = 'candidate'
        return ack

    def deliver(self, url, key, on_ack, farm_id=None):
        headers = {'Content-Type': 'application/json', 'X-Ingest-Key': key}
        if farm_id:
            headers['X-Farm-ID'] = farm_id
        committed = 0
        with self._deliver_lock:
            for row in self.ready(100):
                request = urllib.request.Request(url, row['payload'].encode(), headers, method='POST')
                try:
                    with urllib.request.urlopen(request, timeout=5) as response:
                        result = json.load(response)
                    self.confirm(row['id'], result)
                except (TimeoutError, ValueError, OSError) as error:
                    reason, delay, pause_batch = self.fail_http(row['id'], error)
                    if pause_batch:
                        print(f'Entrega en pausa por {reason}. Próximo intento en {delay} s.', file=sys.stderr)
                        break
                    if delay is None:
                        print(f"Captura {row['id']} conservada para revisión: {reason}", file=sys.stderr)
                    continue
                on_ack(self._ack(row, result))
                committed += 1
        return committed

    def remaining(self):
        with self.connection() as db:
            return self.unresolved(db)


def read_private_env(path):
    if not path:
        return
    for key, value in read_private(path).items():
        os.environ.setdefault(key, value)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--port', help='USB/serial, ej. /dev/ttyUSB0; sin valor lee stdin')
    parser.add_argument('--baud', type=int, default=115200)
    parser.add_argument('--env-file', help='Configuración privada del ambiente, sin ejecutar su contenido')
    parser.add_argument('--url', default='http://localhost:8080/api/v1/ingest/telemetry')
    parser.add_argument('--spool', type=Path, default=Path('.runtime/academic-spool.sqlite3'))
    parser.add_argument('--retry-only', action='store_true', help='Reintentar cola existente sin leer mensajes')
    args = parser.parse_args()
    read_private_env(args.env_file)
    key = os.environ.get('INGEST_KEY')
    if not key:
        parser.error('Defina INGEST_KEY en entorno o --env-file. No se acepta por argumento.')
    farm_id = os.environ.get('INGEST_FARM_ID')
    spool = Spool(args.spool)
    serial_port = None
    if args.port:
        try:
            import serial
        except ImportError:
            parser.error('Instale adapters/requirements.txt para utilizar USB/serial')
        serial_port = serial.Serial(args.port, args.baud, timeout=1, write_timeout=2)
    stop = threading.Event()
    lock = threading.Lock()

    def acknowledge(value):
        encoded = (json.dumps(value, separators=(',', ':')) + '\n').encode()
        with lock:
            if serial_port:
                serial_port.write(encoded)
                serial_port.flush()
            else:
                sys.stdout.buffer.write(encoded)
                sys.stdout.buffer.flush()

    def retry():
        while not stop.wait(2):
            spool.deliver(args.url, key, acknowledge, farm_id)

    thread = threading.Thread(target=retry, daemon=True)
    if not args.retry_only:
        thread.start()
    try:
        if not args.retry_only:
            stream = serial_port or sys.stdin.buffer
            buffer = b''
            while True:
                raw = stream.read(1) if serial_port else stream.readline(65537)
                if not raw:
                    if serial_port:
                        continue
                    break
                buffer += raw
                if len(buffer) > 65536:
                    raise ValueError('Mensaje NDJSON excede 64 KiB')
                if not buffer.endswith(b'\n'):
                    continue
                try:
                    payload = json.loads(buffer)
                    if not isinstance(payload, dict):
                        raise ValueError('Mensaje debe ser objeto JSON')
                    spool.enqueue(payload, acknowledge)
                except (ValueError, KeyError, TypeError, OverflowError) as error:
                    print(f'Mensaje rechazado, sin ACK: {error}', file=sys.stderr)
                buffer = b''
        # Evitar dos entregas concurrentes del mismo spool al terminar stdin.
        stop.set()
        if thread.is_alive():
            thread.join(timeout=7)
        while spool.deliver(args.url, key, acknowledge, farm_id):
            pass
        remaining = spool.remaining()
        if remaining:
            print(f'{remaining} mensajes conservados; reintente con --retry-only.', file=sys.stderr)
            return 1
        return 0
    except KeyboardInterrupt:
        print('Puente detenido; cola conservada.', file=sys.stderr)
        return 0
    finally:
        stop.set()
        if thread.is_alive():
            thread.join(timeout=7)
        if serial_port:
            serial_port.close()


if __name__ == '__main__':
    raise SystemExit(main())

