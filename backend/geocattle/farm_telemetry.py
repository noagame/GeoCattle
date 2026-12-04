"""Telemetría del predio: una sola definición de lectura y de registro diario.

- ``READING_KEYS``: campos de una lectura que devuelve la API.
- ``scope(...)``: parámetros comunes de las consultas: predio, origen físico o simulado
  según el entorno del predio, corte ``as_of`` y collar opcional.
- ``daily(...)``: acumulado por día local y collar. Lo comparten Hardware y la
  exportación del dueño, por eso cuentan lo mismo.
"""
from .v3_security import rows

READING_KEYS = ('id', 'device_id', 'animal_id', 'session_id', 'seq', 'observed_at', 'received_at', 'longitude',
                'latitude', 'gnss_valid', 'surface_temperature_c', 'activity_index', 'battery_mv', 'source', 'quality')


def reading_json(sample, *extra):
    """Lectura como diccionario de la API; ``extra`` agrega campos propios del llamador."""
    return {key: getattr(sample, key) for key in (*READING_KEYS, *extra)}


TELEMETRY_SCOPE = """
    FROM telemetry t JOIN devices d ON d.id=t.device_id AND d.farm_id=t.farm_id
    WHERE t.farm_id=:farm AND (t.source='sim')=:simulation AND t.received_at<=:as_of
      AND t.observed_at>=:start_at AND t.observed_at<:stop_at
      AND (CAST(:hardware AS text) IS NULL OR d.hardware_id=CAST(:hardware AS text))
"""
TELEMETRY_SUMMARY = """SELECT count(*) AS readings,count(DISTINCT t.device_id) AS collars,
    count(DISTINCT date(timezone(:tz,t.observed_at))) AS days,min(t.observed_at) AS first_at,max(t.observed_at) AS last_at
""" + TELEMETRY_SCOPE
TELEMETRY_DAILY = """SELECT date(timezone(:tz,t.observed_at)) AS day,d.hardware_id,d.name,count(*) AS samples,
    count(*) FILTER (WHERE t.gnss_valid AND t.latitude IS NOT NULL AND t.longitude IS NOT NULL) AS positions,
    count(t.surface_temperature_c) AS temperatures,
    min(t.surface_temperature_c) AS temperature_min,max(t.surface_temperature_c) AS temperature_max,
    count(*) FILTER (WHERE t.quality->>'movement_state'='rest') AS rest_samples,
    count(*) FILTER (WHERE t.quality->>'movement_state'='moving') AS moving_samples,
    min(t.battery_mv) AS battery_min_mv,max(t.battery_mv) AS battery_max_mv,
    min(t.observed_at) AS first_at,max(t.observed_at) AS last_at
""" + TELEMETRY_SCOPE + """    GROUP BY 1,d.hardware_id,d.name ORDER BY 1 DESC,d.hardware_id LIMIT :limit"""
TELEMETRY_READINGS = """SELECT d.hardware_id,a.diio,a.name AS animal_name,t.seq,t.observed_at,t.received_at,
    t.gnss_valid,t.latitude,t.longitude,t.surface_temperature_c,t.activity_index,
    CASE t.quality->>'movement_state' WHEN 'rest' THEN 'Reposo' WHEN 'moving' THEN 'Movimiento' END AS movement_state,t.battery_mv
""" + TELEMETRY_SCOPE.replace('    WHERE', '    LEFT JOIN animals a ON a.id=t.animal_id AND a.farm_id=t.farm_id\n    WHERE') + \
    """    ORDER BY t.observed_at,d.hardware_id,t.id LIMIT :limit"""

DAILY_FIELDS = {
    'day': 'Día', 'hardware_id': 'ID de hardware', 'name': 'Collar', 'samples': 'Lecturas',
    'positions': 'Con posición', 'temperatures': 'Con temperatura', 'temperature_min': 'Temp. mínima (°C)',
    'temperature_max': 'Temp. máxima (°C)', 'rest_samples': 'Muestras en reposo',
    'moving_samples': 'Muestras en movimiento', 'battery_min_mv': 'Batería mínima (mV)',
    'battery_max_mv': 'Batería máxima (mV)', 'first_at': 'Primera lectura', 'last_at': 'Última lectura',
}
READING_FIELDS = {
    'hardware_id': 'ID de hardware', 'diio': 'DIIO', 'animal_name': 'Bovino', 'seq': 'Secuencia',
    'observed_at': 'Observación', 'received_at': 'Recepción', 'gnss_valid': 'GPS válido', 'latitude': 'Latitud',
    'longitude': 'Longitud', 'surface_temperature_c': 'Temperatura superficial (°C)',
    'activity_index': 'Actividad RMS (g)', 'movement_state': 'Movimiento', 'battery_mv': 'Batería (mV)',
}


def scope(farm, start_at, stop_at, as_of, hardware_id=None):
    return dict(farm=farm.id, simulation=farm.environment == 'simulation', as_of=as_of, start_at=start_at,
                stop_at=stop_at, tz=farm.timezone, hardware=hardware_id or None)


def daily(db, farm, start_at, stop_at, as_of, *, hardware_id=None, limit):
    return rows(db, TELEMETRY_DAILY, **scope(farm, start_at, stop_at, as_of, hardware_id), limit=limit)
