# ADR 001: PostgreSQL + PostGIS y modo espejo PC-servidor

- **Estado**: Aceptada
- **Ámbito**: `database/`, `backend/geocattle/`, `adapters/`, `infrastructure/`, `scripts/`

## Contexto

GeoCattle opera simultáneamente en dos realidades distintas:

1. **Predios rurales en La Araucanía**: un PC local (Windows o Linux) recibe tramas LoRa por USB o puente serial incluso cuando la conexión a Internet falla o presenta latencia alta. Las consultas operativas combinan geocercas poligonales, ubicación de gateways, asignaciones activas de collares, alertas espaciales e historial clínico/administrativo auditado.
2. **Consulta y coordinación remota**: veterinarios, colaboradores y dueños necesitan revisar el estado del rebaño y emitir solicitudes desde fuera del predio sin abrir puertos del PC de campo ni perder trazabilidad cuando el enlace cae.

## Decisiones

### 1. PostgreSQL 16 + PostGIS 3.4 como estado operativo y SQLite solo para colas de captura

- **Decisión**: almacenar el estado operativo multi-predio en PostgreSQL 16 con PostGIS 3.4, aplicando migraciones SQL ordenadas (`database/migrations/001` a `020`) e índices `GIST`/parciales explícitos. Reservar SQLite únicamente para el buffer durable de recepción local (`adapters/` y `MQTT_SPOOL_PATH`) previo al `POST` hacia la API.
- **Alternativas descartadas**:
  - Usar SQLite/SpatiaLite como base principal: dificulta concurrencia entre API, `worker` y replicación lógica, además de exigir extensiones nativas menos uniformes entre Windows y contenedores Debian.
  - Delegar cálculo geométrico solo a Python en memoria: rompe integridad referencial, impide filtros espaciales indexados (`ST_Contains` sobre `geofences.geom` y `animal_telemetry.geom`) y complica reportes de auditoría.
- **Consecuencias**:
  - Disparadores en base de datos (`006_immutable_change_history.sql`, `audit_log`) garantizan inmutabilidad incluso fuera de la ruta HTTP habitual.
  - Todas las pruebas de integración requieren PostGIS real (`postgis/postgis:16-3.4`), aislando reglas puras de dominio en `test_rules.py` para ejecución rápida sin base.

### 2. Modo espejo (`field` primario + `replica` web) en lugar de nube única o túnel inverso abierto

- **Decisión**: mantener el PC del campo (`MIRROR_MODE=field`) como autoridad única de escritura y captura USB, replicando cambios hacia el servidor público (`MIRROR_MODE=replica`) mediante publicación/suscripción lógica de PostgreSQL sobre un salto SSH iniciado desde el campo (`scripts/mirror.py` / `pc-connect`). Las acciones emitidas desde la web espejo (solicitudes veterinarias, soporte o cambios administrativos) se encolan en `mirror_outbox` y son consumidas y validadas por el `worker` del PC de campo con `MIRROR_SYNC_KEY`.
- **Alternativas descartadas**:
  - Operar exclusivamente en un servidor en la nube: deja el predio ciego si cae Internet o el enlace móvil rural.
  - Exponer directamente el PC Windows del campo a Internet o habilitar escritura multi-maestro: multiplica riesgos de seguridad física/red y abre conflictos de estado entre telemetría local y ediciones remotas.
- **Consecuencias**:
  - Si Internet se corta en el campo, la captura USB y la operación local siguen funcionando y la publicación retiene cambios (hasta el límite configurado) hasta reconectar.
  - La réplica pública puede mostrar siempre el último estado replicado junto a la antigüedad del último pulso del campo, manteniendo explícito cuándo una operación quedó pendiente en bandeja (`202`) en lugar de confirmarse localmente.
