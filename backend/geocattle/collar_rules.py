"""Reglas de las lecturas de collar, sin base de datos.

Única fuente de los plazos que dependen del intervalo del collar y de las decisiones
de alerta. ``domain.ingest`` consulta PostGIS y guarda; aquí se decide.

Plazos (``interval`` en segundos):
- ``reading_window``: 2 × intervalo + 30 s. Una lectura sigue vigente, la posición es
  fresca y un hueco mayor reinicia el conteo de escape o invalida la ventana de actividad.
- ``offline_after``: 3 × intervalo + 30 s. Sin recepción durante este plazo el collar
  queda sin comunicación y se abre la alerta de desconexión.
"""


def reading_window(interval):
    return 2 * interval + 30


def offline_after(interval):
    return 3 * interval + 30


def freshness(observed_at, received_at, interval, now):
    position = "unknown" if observed_at is None else (
        "fresh" if (now - observed_at).total_seconds() <= reading_window(interval) else "stale")
    communication = "unknown" if received_at is None else (
        "recent" if (now - received_at).total_seconds() <= offline_after(interval) else "absent")
    return position, communication


def is_recent(observed_at, now, interval):
    """La lectura llega dentro de su plazo y puede actualizar el estado del collar."""
    return (now - observed_at).total_seconds() <= reading_window(interval)


def is_offline(baseline, now, interval):
    return (now - baseline).total_seconds() > offline_after(interval)


def rule_position(outside_count, valid, inside):
    """Escape tras dos posiciones válidas consecutivas fuera de la geocerca.

    Devuelve (nuevo conteo, estado 'unknown'|'inside'|'pending'|'outside',
    evidencia True/False o None si no cambia la alerta).
    """
    if not valid:
        return 0, "unknown", None
    if inside:
        return 0, "inside", False
    count = outside_count + 1
    return count, "outside" if count >= 2 else "pending", True if count >= 2 else None


def escape_count_after_gap(outside_count, previous_observed_at, observed_at, interval):
    """Un hueco mayor que el plazo de lectura reinicia las posiciones consecutivas."""
    if previous_observed_at and (observed_at - previous_observed_at).total_seconds() > reading_window(interval):
        return 0
    return outside_count


def temperature_alert(value, threshold):
    return None if value is None or threshold is None else value >= threshold


def low_activity_alert(average, threshold):
    return None if average is None or threshold is None else average < threshold


def activity_average(samples, observed_at, window_minutes, interval):
    """Promedio de actividad de una ventana completa y sin huecos, o ``None``.

    ``samples`` son pares (observado, índice) ordenados por fecha dentro de la ventana.
    """
    if len(samples) < 2 or any(value is None for _, value in samples):
        return None
    if (observed_at - samples[0][0]).total_seconds() < max(0, window_minutes * 60 - interval):
        return None
    if any((b - a).total_seconds() > reading_window(interval) for (a, _), (b, _) in zip(samples, samples[1:], strict=False)):
        return None
    return sum(value for _, value in samples) / len(samples)


def proximity_alert(inside, distance_meters, threshold_meters):
    return bool(inside and distance_meters <= threshold_meters)
