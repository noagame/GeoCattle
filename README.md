# GeoCattle

Sistema de monitoreo ganadero con telemetría LoRa, geocercas PostGIS, flujo veterinario auditable y sincronización espejo para operación en predios rurales.

GeoCattle resuelve el control diario de ganado bovino en zonas con conectividad intermitente: registra lecturas de collares ESP32 por radio LoRa (recepción directa USB o malla de gateways), evalúa salida de potrero, batería y estado de señal, separa la gestión por predio y rol, y mantiene el PC del campo como fuente principal frente a un servidor espejo web cuando se necesita acceso remoto.

![Panel principal del dueño en GeoCattle](docs/evidencias/revision-2026-10-23/GeoCattle-perfil-dueno-QA.png)

## Desarrollo local en el puerto 8084

El flujo habitual de desarrollo levanta el entorno físico/local en `http://localhost:8084/`.

### Windows nativo

Requisitos previos: Python 3.11+ en `.venv`, binarios PostgreSQL 16 + PostGIS en `.runtime/postgres16/pgsql`, `.env.academic` generado con `scripts/configure.py` y clúster inicializado con `scripts/prototype_windows.py init`.

```powershell
.\Abrir-GeoCattle.cmd
```

Abre `http://localhost:8084/` con PostgreSQL local, API FastAPI y worker de alertas. Para captura USB desde receptora T3, abre `Iniciar-Captura.cmd`.

### Linux con Docker Compose (`.env.docker`)

Requisitos previos: Python 3.11+ y Docker Engine con el plugin Compose.

```bash
./Abrir-GeoCattle.sh
```

Configura `.env.docker` en modo `development` sobre `WEB_PORT=8084`, aplica migraciones PostGIS, levanta API + worker + Nginx y abre `http://localhost:8084/`.

### Recarga en caliente con Vite

Para desarrollar cambios de interfaz con recarga en caliente mientras la API atiende en `http://127.0.0.1:8000`:

```bash
cd frontend
npm ci
npm run dev
```

Vite expone el cliente con proxy `/api` hacia la API y sirve los catálogos locales de mapas desde `.runtime/`. Para la instalación desde cero, creación de administrador V3, perfiles Docker (`simulation`, `production`, `cloudflare`, `caddy`, `mirror`) y cartografía offline, revisa [la guía completa de instalación](docs/INSTALACION.md).

### Simulación rápida sin hardware (`localhost:8080`)

Si solo quieres levantar la aplicación con datos sintéticos para explorar pantallas y rutas:

```bash
python3 scripts/docker_project.py start --environment simulation
```

## Stack tecnológico

| Capa | Tecnología principal | Dónde vive |
|---|---|---|
| Backend API y worker | Python 3.11+, FastAPI, SQLAlchemy 2, psycopg 3, Pydantic Settings | [backend/geocattle/](backend/geocattle/) |
| Base de datos espacial | PostgreSQL 16 + PostGIS 3.4, migraciones SQL idempotentes (`001`–`020`), triggers de inmutabilidad | [database/migrations/](database/migrations/) |
| Frontend web | React 18, TypeScript, Vite, Leaflet (`leaflet-draw` / mapas locales y en línea) | [frontend/src/](frontend/src/) |
| Captura USB y colas | Python, `pyserial`, cola durable SQLite, bridge MQTT | [adapters/](adapters/) |
| Firmware | Sketches Arduino para ESP32 / LILYGO T-Beam, T3 V1.6.1 y Seeed XIAO ESP32S3 (LoRa 915,5 MHz) | [firmware/](firmware/) |
| Infraestructura | Docker Compose por perfiles, Nginx, Caddy, Cloudflare Tunnel, canal SSH espejo | [compose.yaml](compose.yaml) · [infrastructure/](infrastructure/) |

## Arquitectura y decisiones de diseño

```text
Collares ESP32 (LoRa 915,5 MHz)
   ├─► Receptora / Base T3 USB ──► adapters/ (SQLite spool durable) ──► API FastAPI ──► PostgreSQL/PostGIS (PC campo)
   └─► T3 Nube / ChirpStack (WiFi / MQTT) ────────────────────────────────┘                  │
                                                                                              ▼
                                                    Replicación lógica + SSH (`pc-connect`) ──► Servidor espejo Debian (Nginx/Caddy/Cloudflare)
                                                    Bandeja `mirror_outbox` ◄─────────────────  Consultas y solicitudes web
```

- [Diagrama UML de componentes](docs/diagramas/componentes_uml.svg) · [Modelo de base de datos](docs/diagramas/modelo_bd_completo.svg)
- [Arquitectura del sistema](docs/ARQUITECTURA.md) · [Contrato API](docs/CONTRATO_API.md)
- [ADR 001: PostgreSQL/PostGIS y modo espejo](docs/adr/001-postgis-y-modo-espejo.md)

## Pruebas y verificación

Las suites automatizadas cubren reglas de dominio sin base de datos, integración completa sobre PostGIS 16 + PostGIS 3.4, integridad de migraciones SQL, contratos de captura serial/HTTP y pruebas unitarias del frontend:

```bash
# 1. Reglas de dominio sin base operativa (última ejecución local: 9 passed)
PYTHONPATH=backend APP_ENV=development SIMULATION_ENABLED=false \
  pytest backend/tests/test_rules.py -q

# 2. Integridad SQL V3 y suite completa contra PostGIS (última ejecución local: 23 checks SQL + 342 passed)
PYTHONPATH=backend APP_ENV=development SIMULATION_ENABLED=false \
  python database/tests/verify_v3_integrity.py
PYTHONPATH=backend APP_ENV=development SIMULATION_ENABLED=false \
  pytest backend/tests -q -rs

# 3. Frontend: tipos TypeScript, pruebas unitarias y build (última ejecución local: 72 tests OK)
cd frontend && npm test && npm run build

# 4. Contratos de captura serial y cola durable (ejecutado en CI con adapters/requirements.txt)
python -m unittest qa.test_capture_startup qa.test_serial_receiver qa.test_capture_runtime \
  qa.test_capture_portability qa.test_lora_json qa.test_register_collar_usb qa.test_register_gateway_usb \
  qa.test_lora_usb qa.test_esp32_contract qa.test_academic_bridge qa.test_private_config \
  qa.test_serve_lan qa.test_delivery_queue qa.test_lora_bus qa.test_receiver_profiles \
  qa.test_receiver_switching
```

El flujo de integración continua está definido en [.github/workflows/validacion.yml](.github/workflows/validacion.yml).

## Mi aporte y créditos del equipo

Este repositorio corresponde a un proyecto colaborativo iniciado por [@noagame](https://github.com/noagame) (**Fabián Del Villar**), propietario del repositorio, quien impulsó la base inicial del proyecto (`4ed3447`), el modelo 3D del collar (`f54320b`), el CRUD completo e historial de gateways LoRa en backend, PostGIS y mapas (`2f89d09`, `ee81832`, `d7f29b7`, `dda2ba7`, `8d15510`), correcciones de geocercas y posición histórica de alertas (`b477a0d`) y documentación en código (`37c3d87`, `a237f63`, `6354b97`).

### Mi aporte (`BorBP`)

- **Ingesta física y resiliencia de captura**: integración de recepción USB/LoRa con parsers CSV V4 y JSON V5, identificación por identidad USB del hardware y cola SQLite con reintentos ante cortes (`3bf3d19`, `969b1ce`, `fd552a4`, `d042f6d`).
- **Operación V3, roles y auditoría**: flujo veterinario y solicitudes sobre historial inmutable (`47b953a`), indicadores y reportes del rebaño/dueño con exportación Excel y CSV (`1dc5faf`, `c685a53`), gestión de invitaciones por predio, TOTP y registro de bajas de animales (`1718237`, `52d5b74`, `4d6dca8`).
- **Modo espejo y operación local**: sincronización PC de campo <-> servidor espejo Debian con `pc-connect` (`b6ff786`, `9f5bdba`, `9f4ff8b`), extracción de cartografía local fuera de Git (`7a64307`) y lanzadores de desarrollo en `localhost:8084` (`86c5292`, `3489650`).
- **Endurecimiento de seguridad y consultas**: aislamiento de `farm_scope` en auditoría y limitación de tasa en rutas públicas (`9657163`), índices PostGIS/FK/parciales, reducción de consultas N+1 y pool acotado de conexiones (`c840ed7`).

### Uso de IA y límites conocidos

- **Uso transparente de IA**: se emplearon asistentes de IA como apoyo para redacción técnica, generación de casos de prueba y revisión de refactorizaciones; toda decisión arquitectónica, contrato de captura y criterio de seguridad fue revisado y validado mediante ejecución real de las pruebas automatizadas.
- **Límites conocidos**:
  - La recepción física real depende de placas ESP32/LoRa conectadas por USB; en entorno sin hardware, la verificación cubre contratos de protocolo y almacenamiento, no propagación RF en terreno.
  - Las alertas preventivas de temperatura y actividad (`PROTOTYPE_TEMPERATURE_ENABLED`, `PROTOTYPE_ACTIVITY_ENABLED`, `PREVENTIVE_RULES_VALIDATED`) se mantienen desactivadas por defecto hasta completar su validación veterinaria.
  - En despliegues espejo, las escrituras directas permanecen concentradas en el PC de campo; las acciones enviadas desde la web réplica dependen del ciclo de consumo del `worker` cuando el enlace está conectado.

## Licencia

Distribuido bajo licencia MIT. Ver [LICENSE](LICENSE).
