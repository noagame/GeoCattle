"""Período del predio: convierte lo que pide el usuario en un intervalo UTC validado.

- ``day_bounds(día, zona)``: el día local del predio como ``[inicio, fin)`` en UTC,
  correcto también en los cambios de horario.
- ``today(zona)``: el día de hoy en la zona del predio.
- ``farm_days(desde, hasta, zona, ...)``: días locales inclusivos, o los últimos N días,
  con el máximo común de 366 días.
- ``check_instants`` y ``instant_range``: marcas de tiempo con zona que envía el cliente.

Los reportes, la exportación del dueño, Hardware y la auditoría usan este módulo; ninguno
vuelve a calcular días locales ni topes de período.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import HTTPException

MAX_DAYS = 366
INVALID_DAYS = f'Selecciona un período válido de hasta {MAX_DAYS} días'


@dataclass(frozen=True)
class FarmPeriod:
    start: date
    end: date
    start_at: datetime  # Inclusivo, UTC.
    end_at: datetime  # Exclusivo, UTC.


def day_bounds(day, timezone_name):
    zone = ZoneInfo(timezone_name)
    return (datetime.combine(day, time.min, zone).astimezone(timezone.utc),
            datetime.combine(day + timedelta(days=1), time.min, zone).astimezone(timezone.utc))


def today(timezone_name, now=None):
    return (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(timezone_name)).date()


def farm_days(start, end, timezone_name, *, now=None, last_days=None):
    """Días locales inclusivos. Sin fechas usa hoy; ``last_days`` toma los últimos N días."""
    if last_days is not None:
        if start is not None or end is not None:
            raise HTTPException(422, 'Selecciona un período predefinido o un rango, no ambos')
        end = today(timezone_name, now)
        start = end - timedelta(days=last_days - 1)
    end = end or start or today(timezone_name, now)
    start = start or end
    if end < start or (end - start).days >= MAX_DAYS or end == date.max:
        raise HTTPException(422, INVALID_DAYS)
    return FarmPeriod(start, end, day_bounds(start, timezone_name)[0], day_bounds(end, timezone_name)[1])


def _aware(value):
    return value is None or (value.tzinfo is not None and value.utcoffset() is not None)


def check_instants(start, end):
    """Intervalo abierto opcional: exige zona horaria y orden, sin topes."""
    if not (_aware(start) and _aware(end)):
        raise HTTPException(422, 'Rango UTC requiere zona horaria')
    if start and end and start >= end:
        raise HTTPException(422, 'Inicio debe preceder al fin')


def instant_range(start, end, default_days, now):
    """Intervalo cerrado: completa el fin con ``now`` y el inicio con ``default_days`` antes."""
    if not _aware(start):
        raise HTTPException(422, 'Inicio requiere zona horaria')
    if not _aware(end):
        raise HTTPException(422, 'Fin requiere zona horaria')
    end = end or now
    start = start or end - timedelta(days=default_days)
    if start >= end or end - start > timedelta(days=MAX_DAYS):
        raise HTTPException(422, f'El período debe ser positivo y no superar {MAX_DAYS} días')
    return start, end
