"""Plazos y decisiones de alerta de las lecturas de collar, sin PostgreSQL."""
from datetime import datetime, timedelta, timezone

from geocattle.collar_rules import (activity_average, escape_count_after_gap, is_offline, is_recent, offline_after,
                                    proximity_alert, reading_window)

NOW = datetime(2026, 12, 1, 12, tzinfo=timezone.utc)


def seconds(value):
    return timedelta(seconds=value)


def test_windows_follow_the_collar_interval():
    assert reading_window(60) == 150 and offline_after(60) == 210
    assert is_recent(NOW - seconds(150), NOW, 60) and not is_recent(NOW - seconds(151), NOW, 60)
    assert not is_offline(NOW - seconds(210), NOW, 60) and is_offline(NOW - seconds(211), NOW, 60)


def test_long_gap_restarts_consecutive_outside_positions():
    assert escape_count_after_gap(1, NOW - seconds(150), NOW, 60) == 1
    assert escape_count_after_gap(1, NOW - seconds(151), NOW, 60) == 0
    assert escape_count_after_gap(1, None, NOW, 60) == 1


def window(*points):
    return [(NOW - seconds(age), value) for age, value in points]


def test_activity_requires_a_complete_window_without_gaps():
    assert activity_average(window((600, 2.0), (450, 4.0), (300, 6.0), (150, 8.0), (0, 10.0)), NOW, 10, 150) == 6.0
    assert activity_average(window((0, 1.0)), NOW, 10, 150) is None
    assert activity_average(window((300, 1.0), (0, 1.0)), NOW, 10, 150) is None
    assert activity_average(window((600, 1.0), (300, None), (0, 1.0)), NOW, 10, 150) is None
    assert activity_average(window((600, 1.0), (0, 1.0)), NOW, 10, 150) is None


def test_proximity_only_inside_and_within_threshold():
    assert proximity_alert(True, 5, 10)
    assert not proximity_alert(True, 11, 10)
    assert not proximity_alert(False, 0, 10)
