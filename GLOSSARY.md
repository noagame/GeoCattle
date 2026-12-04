# Glosario de GeoCattle

Nombres de los módulos centrales y del dominio que el código y la documentación usan con el mismo significado.

**Acceso al predio**: regla única que decide qué puede hacer un actor según su rol activo en el predio seleccionado. Vive en `backend/geocattle/farm_access.py`. La tabla `CAPABILITIES` asigna permisos (por ejemplo `farm.manage` o `changes.review`) y marca los que exigen doble verificación reciente. La web recibe los permisos resueltos en `user.capabilities`.
_Evitar_: comprobar roles con `user.role in (...)` dentro de un endpoint.

**Predio activo**: predio elegido en la sesión. Sin predio activo, las consultas del predio responden 409.

**Política del espejo**: comportamiento de cada escritura cuando el servidor es réplica del PC del campo. Cada ruta lo declara con `@mirror_write(destino)` en `backend/geocattle/mirror_policy.py`. Los destinos son `local`, `admin_order`, `change`, `draft_revision` y `support_request`. Las rutas sin declaración se rechazan en la réplica.

**Registro de auditoría**: anotación inmutable de quién hizo qué. Se escribe solo con `backend/geocattle/audit_log.py`, que completa la cuenta del predio, el tipo de actor (persona o sistema) y la tabla de la réplica.

**Período del predio**: intervalo de días locales del predio convertido a UTC, con un máximo de 366 días. Lo resuelve `backend/geocattle/farm_period.py`.

**Registro diario**: acumulado de lecturas por día local y collar. Hardware y la exportación del dueño lo leen de `backend/geocattle/farm_telemetry.py`.

**Configuración privada**: archivo `.env*` de cada despliegue, con secretos fuera de Git. El prototipo nativo usa `.env.academic`, Docker de desarrollo usa `.env.docker` y producción usa `.env.pilot`. Se lee con `adapters/private_config.py`.

**Lectura de collar**: paquete que envía un collar (CSV V4 o JSON V5), ya normalizado al contrato de la API. Se decodifica solo en `adapters/collar_reading.py`.

**Cola de entrega**: almacén SQLite durable donde una Lectura de collar espera hasta que el destino la confirma. Identifica cada lectura por collar, sesión y secuencia, conserva las entregadas para no reenviarlas y aplica la misma espera ante 429, 5xx y 401. Vive en `adapters/delivery_queue.py` y la usan la captura USB, el puente académico y la ingesta MQTT.

**Solicitud de cambio**: propuesta para modificar la ficha, el estado, la sanidad o la agenda de un bovino, o el mantenimiento de un collar. Se aplica directamente o queda pendiente hasta que el dueño la decide. Las reglas para decidirla viven en `backend/geocattle/change_requests.py`, sin base de datos. `v3_api.py` lee los hechos y guarda el resultado.

**Sesión, navegación y datos del predio (web)**: `frontend/src/session.ts` maneja la cuenta, el cambio de predio y el vencimiento. `route.ts` lee y escribe los enlaces `#página?parámetros`. `farmData.ts` comparte las consultas por dirección y predio, y descarta las respuestas del predio anterior.

**Plazo de lectura**: 2 × intervalo + 30 s (`reading_window`). Mientras no se supera, una lectura cuenta como vigente y la posición como fresca. Un hueco mayor reinicia el conteo de escape y la ventana de actividad.

**Plazo de desconexión**: 3 × intervalo + 30 s (`offline_after`). Si pasa ese tiempo sin recepción, el collar queda sin comunicación. Ambos plazos viven en `backend/geocattle/collar_rules.py`.
