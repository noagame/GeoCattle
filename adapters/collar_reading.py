"""Lectura de collar: el único módulo que conoce la forma de un paquete del collar.

Convierte CSV V4 (21 o 23 campos) y JSON V5 (compacto o con sobre ``packet``/``radio``)
en el mismo diccionario del contrato de API, más el texto canónico para el archivo
duradero. El sobre bus_v1 de la T3 (``lora_bus.py``), el capturador USB
(``lora_usb.py``) y los registros por USB reutilizan estas funciones.

- ``decode(linea, recibido)``: una línea de receptor; ``None`` para diagnósticos.
- ``decode_json(texto, recibido)``: un paquete JSON V5.
- ``decode_fields(campos, ...)``: validación común de los campos V4/V5.
"""
import json
import math
import re


def number(value, low, high):
    if value.lower() == 'nan':
        return None
    result = float(value)
    if not math.isfinite(result) or not low <= result <= high:
        raise ValueError('Medicion fuera de rango')
    return result


def integer(value, low, high):
    if not re.fullmatch(r'-?\d+', value):
        raise ValueError('Entero invalido')
    result = int(value)
    if not low <= result <= high:
        raise ValueError('Entero fuera de rango')
    return result


def decode(line, received_at, radio=None, receiver='PC-COM5'):
    """Devuelve None para diagnosticos; valida estrictamente los paquetes V4."""
    text = line.strip()
    if text.startswith('Contenido:'):
        text = text.split(':', 1)[1].strip()
    if text.startswith('{'):
        return decode_json(text, received_at, radio, receiver)
    if not text.startswith('4,'):
        return None
    return decode_fields(text.split(','), received_at, radio, receiver, wire_protocol_version=4)


def decode_fields(fields, received_at, radio, receiver, *, wire_protocol_version):
    if len(fields) not in (21, 23):
        raise ValueError('CSV V4 requiere 21 o 23 campos')
    if not re.fullmatch(r'[A-Za-z0-9_:-]{1,100}', fields[1]):
        raise ValueError('Identidad de collar invalida')
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,100}', fields[2]):
        raise ValueError('Sesion invalida')
    # No convertir simulacion en mediciones reales.
    if fields[4] != 'device':
        raise ValueError('Este puente admite exclusivamente origen device')
    seq = integer(fields[3], 0, 2**63 - 1)
    uptime = integer(fields[5], 0, 2**32 - 1)
    fix = integer(fields[6], 0, 1) == 1
    gps_age = integer(fields[7], -1, 2**32 - 1)
    lat = number(fields[8], -90, 90)
    lon = number(fields[9], -180, 180)
    if fix and (lat is None or lon is None):
        raise ValueError('Fix valido sin coordenadas')
    temperature = number(fields[10], -60, 100)
    axes = [number(value, -32, 32) for value in fields[11:14]]
    activity = number(fields[14], 0, 1000000)
    flags = integer(fields[15], 0, 65535)
    period = integer(fields[16], 1, 86400000)
    mv = integer(fields[17], -1, 4350)
    pct = integer(fields[18], -1, 100)
    present = integer(fields[19], -1, 1)
    charging = integer(fields[20], -1, 1)
    if mv != -1 and mv < 2500:
        raise ValueError('Voltaje de bateria invalido')
    if (mv == -1) != (pct == -1):
        raise ValueError('Voltaje y porcentaje inconsistentes')
    # JSON V5 admite un ADC de bateria que no puede detectar su presencia.
    can_measure_battery = present == 1 or (present == -1 and wire_protocol_version == 5)
    if (mv != -1 and not can_measure_battery) or (charging == 1 and present != 1):
        raise ValueError('Datos de bateria sin bateria presente')
    quality = {
        'wire_protocol_version': wire_protocol_version, 'uptime_ms': uptime,
        'gps_age_ms': None if gps_age == -1 else gps_age,
        'acceleration_g': dict(zip(('x', 'y', 'z'), axes)),
        'battery_pct_est': None if pct == -1 else pct,
        'battery_present': None if present == -1 else bool(present),
        'battery_charging': None if charging == -1 else bool(charging),
        'flags': flags, 'period_ms': period,
        'time_basis': 'pc_first_reception', 'observed_at_estimated': True,
        'capture_received_at': received_at.isoformat(),
        'receiver_label': receiver,
    }
    if len(fields) == 23:
        radio = {'rssi_dbm': number(fields[21], -200, 20),
                 'snr_db': number(fields[22], -100, 100)}
    if radio:
        quality['radio'] = radio
    return {
        'schema_version': 1, 'hardware_id': fields[1], 'session_id': fields[2],
        'seq': seq, 'observed_at': received_at.isoformat(),
        'gnss_valid': fix, 'latitude': lat if fix else None,
        'longitude': lon if fix else None,
        'surface_temperature_c': temperature, 'activity_index': activity,
        'battery_mv': None if mv == -1 else mv,
        'source': 'academic', 'quality': quality,
    }, ','.join(fields[:21])


def decode_json(text, received_at, radio=None, receiver='PC-COM5'):
    def unique_keys(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('Clave JSON duplicada')
            result[key] = value
        return result

    def invalid_constant(value):
        raise ValueError('JSON no finito')

    if len(text.encode('utf-8')) > 1024:
        raise ValueError('Linea JSON excesiva')
    message = json.loads(text, object_pairs_hook=unique_keys, parse_constant=invalid_constant)
    if not isinstance(message, dict):
        raise ValueError('Objeto JSON requerido')
    if 'packet' in message:
        if set(message) != {'packet', 'radio'} or not isinstance(message['packet'], dict) or not isinstance(message['radio'], dict):
            raise ValueError('Sobre de receptor invalido')
        radio = message['radio']
        message = message['packet']
    required = {'v', 'id', 's', 'q', 'u', 'g', 't', 'a', 'm', 'b', 'p', 'f', 'e'}
    if not required <= set(message) or set(message) - required - {'d'}:
        raise ValueError('Campos JSON V5 invalidos')
    if type(message['v']) is not int or message['v'] != 5:
        raise ValueError('Version JSON no admitida')
    if not isinstance(message['id'], str) or not re.fullmatch(r'[A-Za-z0-9_-]{1,16}', message['id']):
        raise ValueError('Identidad V5 invalida')
    if not isinstance(message['s'], str) or not re.fullmatch(r'[0-9A-Fa-f]{16}', message['s']):
        raise ValueError('Sesion V5 invalida')

    def arr(key, size):
        value = message[key]
        if not isinstance(value, list) or len(value) != size:
            raise ValueError('Vector JSON invalido: ' + key)
        return value

    def whole(value, low, high):
        if type(value) is not int or not low <= value <= high:
            raise ValueError('Entero JSON invalido')
        return value

    def measurement(value, low, high):
        if value is None:
            return None
        if type(value) not in (float, int) or not math.isfinite(value) or not low <= value <= high:
            raise ValueError('Medicion JSON invalida')
        return value

    whole(message['q'], 0, 2**32 - 1)
    whole(message['u'], 0, 2**32 - 1)
    whole(message['p'], 30000, 45000)
    whole(message['f'], 0, 7)
    reason = whole(message['e'], 0, 2)
    lat, lon, age, sats, hdop = arr('g', 5)
    lat = measurement(lat, -90, 90)
    lon = measurement(lon, -180, 180)
    if (lat is None) != (lon is None):
        raise ValueError('Coordenadas incompletas')
    fix = lat is not None
    age = whole(age, -1, 2**32 - 1)
    sats = whole(sats, -1, 99)
    hdop = measurement(hdop, 0, 999.99)
    if fix and not 0 <= age < 5000:
        raise ValueError('Posicion JSON vencida')
    axes = [measurement(x, -32, 32) for x in arr('a', 3)]
    temp = measurement(message['t'], -60, 100)
    state, score = arr('m', 2)
    state = whole(state, -1, 1)
    score = measurement(score, 0, 100)
    if (state != -1 and score is None) or (state != -1 and any(x is None for x in axes)):
        raise ValueError('Movimiento sin acelerometro valido')
    battery = arr('b', 5)
    for i, value in enumerate(battery):
        whole(value, -1, (4350, 100, 1, 1, 1)[i])
    expected_flags = (0 if fix else 1) | (2 if temp is None else 0) | (4 if any(x is None for x in axes) else 0)
    if message['f'] != expected_flags:
        raise ValueError('Flags JSON inconsistentes')
    diagnostics = message.get('d')
    if diagnostics is not None:
        if not isinstance(diagnostics, list) or len(diagnostics) != 3:
            raise ValueError('Diagnostico GPS invalido')
        for value in diagnostics:
            whole(value, 0, 2**32 - 1)
    if radio is not None:
        if not isinstance(radio, dict) or set(radio) != {'rssi_dbm', 'snr_db'}:
            raise ValueError('Radio JSON invalida')
        radio = {'rssi_dbm': measurement(radio['rssi_dbm'], -200, 20),
                 'snr_db': measurement(radio['snr_db'], -100, 100)}
        if any(x is None for x in radio.values()):
            raise ValueError('Radio JSON sin valores')
    n = lambda v: 'nan' if v is None else str(v)
    fields = ['4', message['id'], message['s'], str(message['q']), 'device', str(message['u']),
              str(int(fix)), str(age), n(lat), n(lon), n(temp), *map(n, axes), n(score),
              str(message['f']), str(message['p']), *map(str, battery[:4])]
    payload, _ = decode_fields(fields, received_at, radio, receiver, wire_protocol_version=5)
    payload['quality'].update(gps_satellites=None if sats == -1 else sats,
                              gps_hdop=hdop, movement_state={-1: 'unknown', 0: 'rest', 1: 'moving'}[state],
                              activity_method='highpass_rms_1s_g', usb_present=None if battery[4] == -1 else bool(battery[4]),
                              tx_reason=('boot', 'periodic', 'movement_start')[reason])
    if diagnostics is not None:
        payload['quality']['gps_diagnostics'] = dict(zip(('bytes', 'valid_sentences', 'failed_checksums'), diagnostics))
    wire = json.dumps(message, sort_keys=True, separators=(',', ':'), allow_nan=False)
    # Limite de radio para el objeto original, no para el sobre USB de RSSI/SNR.
    if len(json.dumps(message, separators=(',', ':'), ensure_ascii=False).encode('utf-8')) > 255:
        raise ValueError('Paquete JSON supera 255 bytes LoRa')
    return payload, wire
