# Instalación y configuración detallada de GeoCattle

Esta guía reúne la puesta en marcha desde cero en Windows nativo, el despliegue por perfiles con Docker Compose en Windows y Linux, la preparación de cartografía local y las variables clave de entorno.

## Instalación desde cero en Windows

El entorno nativo de desarrollo en Windows ejecuta PostgreSQL 16 + PostGIS desde `.runtime/postgres16/pgsql` sin alterar otra instalación previa del sistema, y sirve la aplicación web en `http://localhost:8084/`.

1. Prepara Python 3.11+ en `.venv` dentro de la raíz del repositorio e instala las dependencias de [backend/requirements.lock](../backend/requirements.lock) y [adapters/requirements.txt](../adapters/requirements.txt).
2. Descarga los binarios portables de PostgreSQL 16 y PostGIS para Windows y extráelos en `.runtime/postgres16/pgsql` (deben existir `bin/pg_ctl.exe` y `share/extension/postgis.control`).
3. Genera el archivo privado `.env.academic` sin sobrescribir configuraciones previas:

```powershell
.\.venv\Scripts\python.exe scripts\configure.py --environment development --output .env.academic
```

4. Inicializa el clúster local en `.runtime/pgdata-academic`:

```powershell
.\.venv\Scripts\python.exe scripts\prototype_windows.py init
```

5. Inicia la base local, las migraciones, la API y el worker en `http://localhost:8084/`:

```powershell
.\Abrir-GeoCattle.cmd
```

6. Para recibir telemetría real desde la placa receptora conectada por USB, abre `Iniciar-Captura.cmd` y selecciona el modo **Directo** o **Gateways**. Para reiniciar todos los procesos locales usa `Detener-Prototipo.ps1`.

> En instalaciones nuevas, `.env.academic` configura `DB_PORT=5434` para evitar conflictos con rangos reservados por Hyper-V/WSL2 en Windows. Detalles sobre `.wslconfig` y topes de Docker Desktop en [Desarrollo local](DESARROLLO_LOCAL.md).

## Docker Compose por perfiles y entorno

`scripts/docker_project.py` orquesta `compose.yaml` y sus superposiciones según entorno (`simulation`, `development`, `production`) y perfiles opcionales:

| Perfil / Archivo | Propósito |
|---|---|
| Base (`compose.yaml`) | PostgreSQL/PostGIS (`16-3.4`), migrador, API FastAPI, worker periódico y Nginx. |
| `iot` | Agrega el broker MQTT y el ingestor para tópicos LoRaWAN/académicos. |
| `lorawan` | Habilita los servicios de ChirpStack junto al flujo de downlinks. |
| `cloudflare` (`compose.cloudflare.yaml`) | Publica el origen web mediante Cloudflare Tunnel sin abrir puertos entrantes. |
| `caddy` (`compose.caddy.yaml`) | Terminación HTTPS directa con Caddy en puertos 80 y 443. |
| `mirror` (`compose.mirror.yaml`) | Activa el servidor web réplica con canal SSH `espejo-ssh` y suscripción lógica. |

### Arranque rápido en Linux (`localhost:8084`)

```bash
./Abrir-GeoCattle.sh
```

El script prepara `.env.docker` en modo `development` fijando `WEB_PORT=8084`, registra `http://localhost:8084` y `http://127.0.0.1:8084` en `ALLOWED_ORIGINS` e inicializa el primer propietario si aún no existe el marcador local.

### Simulación o producción manual con `docker_project.py`

```bash
# Simulación con datos sintéticos en http://localhost:8080
python3 scripts/docker_project.py start --environment simulation

# Producción con Cloudflare Tunnel y servidor espejo
python3 scripts/docker_project.py start --environment production --env-file .env.pilot \
  --profile cloudflare --profile mirror
```

Para detalles completos de Debian 12/13, SSH fijado y `pc-connect`, consulta [Despliegue en Debian con Cloudflare](DESPLIEGUE_DEBIAN_CLOUDFLARE.md) y [Despliegue del servidor espejo](DESPLIEGUE_SERVIDOR_ESPEJO.md).

## Acceso de administrador

Al inicializar un entorno por primera vez, las contraseñas autogeneradas se guardan fuera de Git en el archivo privado del entorno (`.env.academic`, `.env.docker` o `.env.pilot`):

- **`ADMIN_PASSWORD`**: contraseña inicial de la cuenta propietaria de prueba/desarrollo en entornos locales.
- **`V3_ADMIN_PASSWORD`**: credencial para aprovisionar el perfil administrador V3 en producción (mínimo 12 caracteres cuando se usa `--admin-email`).
- **TOTP (MFA)**: en `production` la verificación en dos pasos es obligatoria al iniciar sesión (`admin_login_requires_mfa`); en entornos locales puede exigirse con `ADMIN_LOGIN_MFA=true`.

Las cuentas de colaboradores y veterinarios se incorporan mediante enlaces de invitación emitidos desde la aplicación (`INVITATION_BASE_URL`). Ver reglas de cuentas en [Usuarios y registro](USUARIOS_Y_REGISTRO.md).

## Mapa local y traslado de collares

Los mosaicos locales se almacenan fuera de Git bajo `.runtime/` para mantener ligero el repositorio e imágenes Docker:

- **Satelital local (La Araucanía)**: genera teselas WebP (z8–z14, detalle en Temuco) en `.runtime/mapa-satelital/`:

```bash
python scripts/preparar_mapa_satelital.py --araucania
```

  Instrucciones de recorte regional y cache de fuentes COG en [Mapa satelital](MAPA_SATELITAL.md).
- **OpenStreetMap local (Chile completo)**: construye teselas PNG en `.runtime/mapa-osm/` mediante `scripts/preparar_mapa_osm.py`. Ver [Mapa OpenStreetMap local](MAPA_OSM_LOCAL.md).

Tanto Nginx, FastAPI nativo y el servidor de desarrollo Vite publican ambos catálogos bajo `/mapa-local/satelite/` y `/mapa-local/osm/`.

Para preparar o reasignar placas antes de trasladarlas a terreno, utiliza `Registrar-Collar-USB.cmd` o `Registrar-Gateway-USB.cmd` (ver contratos USB en [Guía USB COM5](USB_COM5.md)).

## Recarga en caliente con Vite y variables principales

Para iterar sobre la interfaz React + TypeScript con recarga en caliente mientras la API responde en `127.0.0.1:8000`:

```bash
cd frontend
npm ci
npm run dev
```

`frontend/vite.config.ts` redirige `/api` hacia `http://127.0.0.1:8000` y sirve localmente las teselas de `.runtime/mapa-satelital/` y `.runtime/mapa-osm/`.

| Variable | Uso principal | Referencia |
|---|---|---|
| `APP_ENV` | Perfil de ejecución (`simulation`, `development`, `production`). | [.env.example](../.env.example) |
| `SIMULATION_ENABLED` | Habilita carga sintética; debe ir en `false` para datos físicos. | [settings.py](../backend/geocattle/settings.py) |
| `DATABASE_URL` | Cadena SQLAlchemy + psycopg hacia PostgreSQL/PostGIS 16. | [compose.yaml](../compose.yaml) |
| `WEB_PORT` | Puerto HTTP expuesto por Nginx (`8080` defecto, `8084` desarrollo). | [Abrir-GeoCattle.sh](../Abrir-GeoCattle.sh) |
| `MIRROR_MODE` | Rol de sincronización (`off`, `field`, `replica`). | [ADR 001](adr/001-postgis-y-modo-espejo.md) |
| `ALLOWED_ORIGINS` / `ALLOWED_HOSTS` | Orígenes CORS y hosts permitidos por la API. | [.env.example](../.env.example) |
