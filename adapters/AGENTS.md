# Adaptadores de captura

## Propósito y alcance

`serial_receiver.py` maneja el descubrimiento USB. `receiver_profiles.py` y `lora_bus.py` cubren selección y decodificación para gateways. `collar_reading.py` es el único módulo que conoce la forma de un paquete del collar: decodifica CSV V4 y JSON V5 al contrato de API. `lora_bus.py` desarma el sobre bus_v1 y `lora_usb.py` integra el lector, el archivo local y la entrega HTTP; ambos reutilizan `collar_reading.py`. `private_config.py` lee la configuración privada `.env*` de los scripts, el capturador y el puente (BOM, comentarios y comillas), arma `DATABASE_URL` con credenciales escapadas, define el archivo de cada arranque (`.env.academic` nativo, `.env.docker` en Docker de desarrollo) y el puerto `8084` del prototipo; `lora_usb.load_env` queda como alias. `lora_json.py` reexporta `decode_json` por compatibilidad y `academic_bridge.py` cubre la entrega compatible.

## Contratos locales

- Para cambiar un formato, revisa el [contrato de API](../docs/CONTRATO_API.md), las [instrucciones de captura](../docs/USB_COM5.md) y los consumidores en [backend](../backend/geocattle/AGENTS.md). Conserva la compatibilidad de lecturas previas y evita depender de un número COM fijo.
- JSON V5 admite voltaje y porcentaje estimado cuando la presencia de batería es desconocida (`-1`), como ocurre con el ADC del perfil T3. La API conserva los estados desconocidos como `null`. CSV V4 exige presencia confirmada para transmitir voltaje y porcentaje.
- Distingue recepción, persistencia local y entrega confirmada. Conserva el bloqueo del capturador, la identidad de mensajes y las lecturas pendientes al reintentar o reiniciar.
- `delivery_queue.py` comparte la identidad, recibos, conservación de entregadas y política de reintento entre USB, puente y MQTT. Migra las colas SQLite existentes sin perder pendientes; el transporte pertenece a cada llamador.
- El puente conserva entregadas y devuelve su recibo ante reenvíos idénticos; limita a 10.000 las lecturas sin resolver. Tanto el puente como USB frenan el lote ante 401, errores temporales y 429, con espera exponencial y `Retry-After` acotado.
- La API de captura confirma detecciones con `status:"candidate"` y un ID persistido. Completa la entrega durable con ese recibo. Envía `X-Farm-ID` cuando la configuración privada fija `INGEST_FARM_ID`.
- El capturador USB entrega al entorno local. Su cola se vincula a la URL y predio configurados y aplica espera de lote ante 429 y 5xx. El backend de producción reutiliza `decode_many` para los sobres bus_v1 que la T3 entrega por WiFi. Conserva el mismo identificador collar/sesión/secuencia.
- `lora_usb.py` escribe `status.json` con `updated_at` en UTC, el modo de recepción y los contadores de captura y entrega. El worker del campo consume ese archivo para el espejo. [Contrato de API](../docs/CONTRATO_API.md#estado-usb-en-modo-espejo)

## Verificación

Ejecuta el bloque `captura_contratos` de [CI](../.github/workflows/validacion.yml), incluidas las extensiones presentes en la rama. Usa fixtures seriales y HTTP para las comprobaciones sin placas.
