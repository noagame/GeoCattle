"""Inicio local Windows: PostgreSQL/PostGIS, GeoCattle y captura USB.

Los binarios PostgreSQL estan en .runtime/postgres16/pgsql; no modifica el
PostgreSQL instalado en Windows. Para COM5 ejecutar con el usuario de Windows.
"""
import argparse
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from adapters.lora_usb import load_env


def environment(migration=False):
    values = load_env(ROOT / '.env.academic')
    user = values['POSTGRES_USER'] if migration else 'geocattle_app'
    password = values['POSTGRES_PASSWORD'] if migration else values['APP_DATABASE_PASSWORD']
    from sqlalchemy import URL
    url = URL.create('postgresql+psycopg', username=user, password=password,
                     host='127.0.0.1', port=int(values['DB_PORT']), database=values['POSTGRES_DB'])
    env = {**os.environ, **values, 'DATABASE_URL': url.render_as_string(hide_password=False),
           'PYTHONPATH': str(ROOT / 'backend'), 'PYTHONUTF8': '1',
           'TEMP': str(ROOT / '.runtime/tmp'), 'TMP': str(ROOT / '.runtime/tmp'),
           'USB_STATUS_PATH': str(ROOT / '.runtime/capture/status.json')}
    return env


def listening(port):
    with socket.socket() as sock:
        sock.settimeout(.5)
        return sock.connect_ex(('127.0.0.1', port)) == 0


PG_HOME = ROOT / '.runtime/postgres16/pgsql'
PG_DATA = ROOT / '.runtime/pgdata-academic'
CONFIG = ROOT / '.env.academic'


def require_installation(database=True):
    """Explain the missing first-install step instead of failing with a traceback."""
    if not CONFIG.exists():
        raise SystemExit('Falta .env.academic. Ejecuta: .venv\\Scripts\\python.exe scripts\\configure.py --environment development')
    if not (PG_HOME / 'bin/pg_ctl.exe').exists():
        raise SystemExit('Faltan los binarios de PostgreSQL 16 en .runtime\\postgres16\\pgsql. Consulta la instalación desde cero del README.')
    if not (PG_HOME / 'share/extension/postgis.control').exists():
        raise SystemExit('Falta PostGIS en .runtime\\postgres16\\pgsql. Copia el paquete PostGIS para PostgreSQL 16 sobre esa carpeta.')
    if database and not (PG_DATA / 'PG_VERSION').exists():
        raise SystemExit('La base local no está inicializada. Ejecuta: .venv\\Scripts\\python.exe scripts\\prototype_windows.py init')


def initialize_database():
    require_installation(database=False)
    if (PG_DATA / 'PG_VERSION').exists():
        print('La base local ya está inicializada. Se conserva sin cambios.')
        return
    values = load_env(CONFIG)
    temporary = ROOT / '.runtime/tmp'
    temporary.mkdir(parents=True, exist_ok=True)
    password_file = temporary / f'initdb-{os.getpid()}.txt'
    password_file.write_text(values['POSTGRES_PASSWORD'] + '\n', encoding='utf-8')
    try:
        subprocess.run([str(PG_HOME / 'bin/initdb.exe'), '-D', str(PG_DATA), '-U', values['POSTGRES_USER'],
                        f'--pwfile={password_file}', '--auth=scram-sha-256', '--encoding=UTF8', '--locale=C'],
                       check=True)
    finally:
        password_file.unlink(missing_ok=True)
    print('Base local inicializada en .runtime\\pgdata-academic. Abre Abrir-GeoCattle.cmd.')


def start_database():
    require_installation()
    values = load_env(CONFIG)
    port = int(values['DB_PORT'])
    if listening(port):
        return
    subprocess.run([str(PG_HOME / 'bin/pg_ctl.exe'),
        '-D', str(PG_DATA),
        '-l', str(ROOT / '.runtime/postgres-academic.log'),
        '-o', f'-p {port} -h 127.0.0.1', '-w', 'start'], check=True,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)


def provision():
    import psycopg
    from psycopg import sql
    values = load_env(ROOT / '.env.academic')
    args = dict(host='127.0.0.1', port=int(values['DB_PORT']),
                user=values['POSTGRES_USER'], password=values['POSTGRES_PASSWORD'])
    with psycopg.connect(**args, dbname='postgres', autocommit=True) as db:
        if not db.execute('SELECT 1 FROM pg_database WHERE datname=%s', (values['POSTGRES_DB'],)).fetchone():
            db.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(values['POSTGRES_DB'])))
    env = environment(migration=True)
    subprocess.run([sys.executable, '-m', 'geocattle.migrate'], cwd=ROOT, env=env, check=True)
    # La cuenta y el dispositivo físico inicial son idempotentes. Sin animales ficticios.
    code = '''
import json,os
from pathlib import Path
from sqlalchemy import select
from geocattle.db import SessionLocal
from geocattle.models import User,Device,Farm
from geocattle.bootstrap import bootstrap
from geocattle.seed_v3 import reconcile_legacy
from geocattle.domain import append_audit
username='prototipo@geocattle.local'
with SessionLocal() as db:
    exists=db.scalar(select(User).where(User.username==username))
if not exists:
    bootstrap(username,'Prototipo físico GeoCattle',os.environ['ADMIN_PASSWORD'])
    Path('.runtime/acceso_prototipo.json').write_text(json.dumps({'url':'http://localhost:8084','usuario':username,'contrasena':os.environ['ADMIN_PASSWORD']},indent=2),encoding='utf-8')
with SessionLocal.begin() as db:
    reconcile_legacy(db)
    user=db.scalar(select(User).where(User.username==username))
    if not user or not user.farm_id: raise RuntimeError('Cuenta de prototipo sin predio')
    existing=db.scalar(select(Device).where(Device.hardware_id=='REAL01'))
    if existing and existing.farm_id!=user.farm_id: raise RuntimeError('REAL01 ya pertenece a otro predio')
    if not existing:
        device=Device(farm_id=user.farm_id,hardware_id='REAL01',name='Collar físico REAL01',transport='academic',interval_seconds=30)
        db.add(device);db.flush()
        append_audit(db,user.farm_id,user.id,'device',device.id,'prototype_provision',after={'hardware_id':'REAL01','interval_seconds':30,'note':'Ventana de supervision; firmware informa su periodo real en quality.period_ms. No es confirmacion remota.'})
print('Cuenta, predio y REAL01 preparados. Sin asignacion a bovino.')
'''
    subprocess.run([sys.executable, '-c', code], cwd=ROOT, env=env, check=True)


def spawn(name, arguments, env):
    folder = ROOT / '.runtime'
    pidfile = folder / f'{name}.pid'
    if pidfile.exists():
        try:
            # Windows: OpenProcess comprueba que el proceso registrado sigue vivo.
            if os.name == 'nt':
                import ctypes
                api = ctypes.WinDLL('kernel32', use_last_error=True)
                api.OpenProcess.restype = ctypes.c_void_p
                handle = api.OpenProcess(0x1000, False, int(pidfile.read_text()))
                if handle:
                    exit_code = ctypes.c_ulong()
                    api.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(exit_code))
                    api.CloseHandle(ctypes.c_void_p(handle))
                    if exit_code.value == 259:
                        print(f'{name}: ya esta ejecutandose')
                        return
        except (ValueError, OSError):
            pass
    with (folder / f'{name}.log').open('a', encoding='utf-8') as log:
        process = subprocess.Popen(arguments, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
            stdout=log, stderr=subprocess.STDOUT,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
    pidfile.write_text(str(process.pid))
    print(f'{name}: iniciado PID {process.pid}')


FRONTEND = ROOT / 'frontend'
FRONTEND_SOURCES = ('src', 'public', 'index.html', 'package.json', 'package-lock.json', 'vite.config.ts', 'tsconfig.json')
NODE_IMAGE = 'node:22-alpine'


def newest(paths, pattern='*'):
    stamp = 0.0
    for path in paths:
        if path.is_file():
            stamp = max(stamp, path.stat().st_mtime)
        elif path.is_dir():
            stamp = max([stamp, *(item.stat().st_mtime for item in path.rglob(pattern) if item.is_file())])
    return stamp


def frontend_stale():
    built = FRONTEND / 'dist' / 'index.html'
    return not built.exists() or newest(FRONTEND / name for name in FRONTEND_SOURCES) > built.stat().st_mtime


def ensure_frontend():
    """Recompila la interfaz si el código es más nuevo que frontend/dist (con npm o, sin Node, con Docker)."""
    if not frontend_stale():
        return
    print('Interfaz: hay cambios sin compilar; compilando (puede tardar uno o dos minutos)...', flush=True)
    import shutil
    try:
        npm = shutil.which('npm')
        if npm:
            # Una instalación hecha desde Linux/WSL deja los atajos sin .cmd y Windows no encuentra tsc.
            tools = FRONTEND / 'node_modules' / '.bin'
            if not all((tools / (name + ('.cmd' if os.name == 'nt' else ''))).exists() for name in ('tsc', 'vite')):
                subprocess.run([npm, 'ci'], cwd=FRONTEND, check=True)
            subprocess.run([npm, 'run', 'build'], cwd=FRONTEND, check=True)
        elif shutil.which('docker'):
            # Copia sin node_modules (binarios de Windows) y deja el resultado en una carpeta temporal.
            output = ROOT / '.runtime' / 'tmp' / 'frontend-dist'
            shutil.rmtree(output, ignore_errors=True)
            output.mkdir(parents=True)
            script = ('tar -C /src --exclude=node_modules --exclude=dist -cf - . | (mkdir /w && tar -C /w -xf -) '
                      '&& cd /w && npm ci --no-audit --no-fund --loglevel=error && npm run build && cp -r dist/. /out/')
            subprocess.run(['docker', 'run', '--rm', '-v', f'{FRONTEND}:/src:ro', '-v', f'{output}:/out',
                            '-v', 'geocattle-npm-cache:/root/.npm', NODE_IMAGE, 'sh', '-c', script], check=True)
            if not (output / 'index.html').exists():
                raise OSError('la compilación no produjo index.html')
            shutil.rmtree(FRONTEND / 'dist', ignore_errors=True)
            shutil.copytree(output, FRONTEND / 'dist')
            shutil.rmtree(output, ignore_errors=True)
        else:
            raise OSError('no hay npm ni Docker para compilar')
        print('Interfaz: compilada.', flush=True)
    except (OSError, subprocess.CalledProcessError) as error:
        if not (FRONTEND / 'dist' / 'index.html').exists():
            raise SystemExit(f'No se pudo compilar la interfaz ({error}). Instala Node.js 22 o Docker Desktop.')
        print(f'Aviso: no se pudo recompilar la interfaz ({error}); se usa la versión anterior.', flush=True)


def alive(pid):
    if os.name != 'nt':
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    api = ctypes.WinDLL('kernel32', use_last_error=True)
    api.OpenProcess.restype = ctypes.c_void_p
    handle = api.OpenProcess(0x1000, False, pid)
    if not handle:
        return False
    code = ctypes.c_ulong()
    api.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
    api.CloseHandle(ctypes.c_void_p(handle))
    return code.value == 259


def restart_if_outdated(names, *, reload_configuration=False):
    """Detiene la API y el worker si el código del backend cambió después de iniciarlos."""
    updated = newest([ROOT / 'backend' / 'geocattle', ROOT / 'adapters'], '*.py')
    if reload_configuration:
        updated = max(updated, CONFIG.stat().st_mtime)
    stopped = False
    for name in names:
        pidfile = ROOT / '.runtime' / f'{name}.pid'
        try:
            pid = int(pidfile.read_text())
        except (OSError, ValueError):
            continue
        if alive(pid) and updated > pidfile.stat().st_mtime:
            print(f'{name}: hay cambios pendientes; reiniciando', flush=True)
            if os.name == 'nt':
                subprocess.run(['taskkill', '/PID', str(pid), '/T', '/F'], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                os.kill(pid, 15)
            for _ in range(40):
                if not alive(pid):
                    break
                time.sleep(0.25)
            pidfile.unlink(missing_ok=True)
            stopped = True
    if stopped:
        for _ in range(40):
            if not listening(8084):
                break
            time.sleep(0.25)


def start_app(*, reload_configuration=False):
    restart_if_outdated(('prototype-api', 'prototype-worker'), reload_configuration=reload_configuration)
    env = environment()
    if not listening(8084):
        spawn('prototype-api', [sys.executable, '-m', 'uvicorn', 'geocattle.local_app:app',
                               '--host', '127.0.0.1', '--port', '8084'], env)
    spawn('prototype-worker', [sys.executable, '-m', 'geocattle.worker'], env)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['init', 'start', 'prepare', 'capture', 'status'])
    parser.add_argument('--stay', action='store_true', help='Mantener supervisor en primer plano')
    parser.add_argument('--no-usb', action='store_true', help='Captura iniciada aparte con el usuario Windows')
    args = parser.parse_args()
    os.chdir(ROOT)
    (ROOT / '.runtime/capture').mkdir(parents=True, exist_ok=True)
    if args.action == 'status':
        print('PostgreSQL:', listening(55434), 'GeoCattle:', listening(8084))
        path = ROOT / '.runtime/capture/status.json'
        print(path.read_text() if path.exists() else 'Sin estado del capturador')
        return
    if args.action == 'init':
        initialize_database()
        return
    if args.action in ('prepare', 'start'):
        start_database()
        provision()
    if args.action == 'start':
        ensure_frontend()
        start_app()
    if args.action in ('capture', 'start') and not args.no_usb:
        active = False
        try:
            from datetime import datetime, timezone
            status = json.loads((ROOT / '.runtime/capture/status.json').read_text(encoding='utf-8'))
            fresh = 0 <= (datetime.now(timezone.utc) - datetime.fromisoformat(status['updated_at'])).total_seconds() < 15
            active = fresh and (status.get('connected') or (status.get('capture_version') == 2 and status.get('state') != 'stopped' and not str(status.get('error') or '').startswith(('Captura pausada', 'Captura detenida'))))
        except (OSError, ValueError, KeyError):
            pass
        if active:
            print('Captura USB: ya iniciada; se espera la receptora por identidad')
        else:
            spawn('prototype-usb', [sys.executable, '-u', '-m', 'adapters.lora_usb', '--port', 'auto'], environment())
    if args.action == 'start':
        print('GeoCattle: http://localhost:8084/#hardware')
        print('Acceso privado: .runtime/acceso_prototipo.json')
    if args.stay:
        print('Supervisor activo. Ctrl+C termina el supervisor.', flush=True)
        while True:
            time.sleep(5)


if __name__ == '__main__':
    main()
