"""Configuración privada: el archivo ``.env*`` de cada despliegue, leído siempre igual.

Está en ``adapters/`` porque los scripts, el capturador USB y el puente académico ya
importan este paquete; no depende de SQLAlchemy ni del backend.

- ``config_file(entorno, docker=False)``: archivo de cada arranque. El prototipo nativo
  de desarrollo usa ``.env.academic``; Docker de desarrollo usa ``.env.docker``. Ambos
  existen a propósito y no deben mezclarse.
- ``read(ruta)``: admite BOM (Bloc de notas), comentarios, espacios y comillas que
  envuelven el valor completo.
- ``database_url(valores, ...)``: URL de PostgreSQL con usuario y contraseña escapados.
- ``PROTOTYPE_WEB_PORT`` y ``prototype_url``: la API del prototipo en el PC.
"""
from pathlib import Path
from urllib.parse import quote

PROTOTYPE_WEB_PORT = 8084
NATIVE_FILES = {'simulation': '.env', 'development': '.env.academic', 'production': '.env.pilot'}
DOCKER_FILES = {'simulation': '.env', 'development': '.env.docker', 'production': '.env.pilot'}


def config_file(environment, *, docker=False):
    return (DOCKER_FILES if docker else NATIVE_FILES)[environment]


def parse(text):
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        key, value = line.split('=', 1)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in '"\'':
            value = value[1:-1]
        values[key.strip()] = value
    return values


def read(path):
    return parse(Path(path).read_text(encoding='utf-8-sig'))


def database_url(values, *, user=None, password=None, host='127.0.0.1', port=None, database=None,
                 driver='postgresql+psycopg'):
    """URL de conexión; por defecto la cuenta de preparación de ``values`` en loopback."""
    user = values['POSTGRES_USER'] if user is None else user
    password = values['POSTGRES_PASSWORD'] if password is None else password
    port = values['DB_PORT'] if port is None else port
    database = values['POSTGRES_DB'] if database is None else database
    return f"{driver}://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{int(port)}/{quote(database, safe='')}"


def prototype_url(path=''):
    return f'http://127.0.0.1:{PROTOTYPE_WEB_PORT}{path}'
