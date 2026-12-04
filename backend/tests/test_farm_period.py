"""Período del predio sin PostgreSQL: días locales, cambios de horario y topes."""
from datetime import date, datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from geocattle.farm_period import check_instants, day_bounds, farm_days, instant_range, today

ZONE = 'America/Santiago'
NOW = datetime(2026, 11, 23, 1, tzinfo=timezone.utc)  # 22 de noviembre en Chile.


def test_local_day_follows_daylight_saving_changes():
    start, end = day_bounds(date(2026, 11, 22), ZONE)
    assert end - start == timedelta(hours=24) and start.hour == 3
    lengths = {end - start for start, end in (day_bounds(date(2026, 9, 1) + timedelta(days=n), ZONE) for n in range(14))}
    assert timedelta(hours=23) in lengths


def test_days_default_to_today_and_accept_last_days():
    assert today(ZONE, NOW) == date(2026, 11, 22)
    single = farm_days(None, None, ZONE, now=NOW)
    assert single.start == single.end == date(2026, 11, 22)
    week = farm_days(None, None, ZONE, now=NOW, last_days=7)
    assert (week.start, week.end) == (date(2026, 11, 16), date(2026, 11, 22))
    assert week.end_at - week.start_at == timedelta(days=7)


@pytest.mark.parametrize('start,end,last_days', [
    (date(2026, 11, 22), date(2026, 11, 1), None),
    (date(2026, 1, 1), date(2027, 1, 2), None),
    (None, date.max, None),
    (date(2026, 11, 1), None, 7),
])
def test_invalid_day_ranges_are_rejected(start, end, last_days):
    with pytest.raises(HTTPException) as error:
        farm_days(start, end, ZONE, now=NOW, last_days=last_days)
    assert error.value.status_code == 422


def test_instants_require_zone_and_order():
    check_instants(None, None)
    with pytest.raises(HTTPException):
        check_instants(datetime(2026, 1, 1), None)
    with pytest.raises(HTTPException):
        check_instants(NOW, NOW)
    start, end = instant_range(None, None, 30, NOW)
    assert (end, end - start) == (NOW, timedelta(days=30))
    with pytest.raises(HTTPException):
        instant_range(NOW - timedelta(days=367), NOW, 30, NOW)
