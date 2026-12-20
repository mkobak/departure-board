"""Fetcher on its own (synchronously, no thread): failed weather is retried once a minute,
not in a loop; failing fetches mark the board offline until one succeeds."""
import argparse
import types

import fetch_departures as fd
import departure_board.fetcher as F
from sample_data import dep_row

HOME = {'type': 'home', 'header': 'Home', 'origin': 'Town, Square', 'city': 'Testcity', 'lat': 47.0, 'lon': 7.0}
WEATHER = {'type': 'weather', 'header': 'Testcity', 'city': 'Testcity', 'lat': 47.0, 'lon': 7.0}


class Clock:
    """Fake time for the fetcher module: advanced by the test."""
    def __init__(self):
        self.now = 1_000_000.0

    def time(self):
        return self.now


def make(monkeypatch, screen, weather_ok=True, departures_ok=True):
    calls = {'weather': 0, 'departures': 0}
    clock = Clock()
    monkeypatch.setattr(F, 'time', types.SimpleNamespace(time=clock.time))

    def weather(lat, lon, timeout=6.0):
        calls['weather'] += 1
        if not weather_ok:
            raise ConnectionError('down')
        return {'now_temp': 8}

    def stationboard(*args, **kwargs):
        calls['departures'] += 1
        if not departures_ok:
            raise ConnectionError('down')
        return [dep_row('T', '8', 'North', 5)]
    monkeypatch.setattr(F, 'fetch_weather', weather)
    monkeypatch.setattr(fd, 'fetch_stationboard', stationboard)
    opts = argparse.Namespace(refresh=30, limit=5, dest='')
    f = F.Fetcher(opts, current_screen=lambda: screen, on_departures=lambda rows: None, on_weather=lambda: None)
    f._start = f._worker          # run fetches inline
    f.clock = clock
    return f, calls


def spin(f, seconds=1.0, n=50, has_rows=False):
    """n passes of the main loop spread over `seconds`."""
    for _ in range(n):
        f.clock.now += seconds / n
        f.run(f.clock.now, has_rows=has_rows, clock_ok=True)


def test_failed_weather_is_retried_once_a_minute(monkeypatch):
    f, calls = make(monkeypatch, WEATHER, weather_ok=False)
    spin(f)
    assert calls['weather'] == 1
    spin(f, seconds=F.WEATHER_RETRY_S - 5)
    assert calls['weather'] == 1                     # not before the minute is up
    spin(f, seconds=10)
    assert calls['weather'] == 2


def test_home_with_weather_down_does_not_refetch_departures(monkeypatch):
    f, calls = make(monkeypatch, HOME, weather_ok=False)
    spin(f, has_rows=True)
    assert calls == {'weather': 1, 'departures': 1}
    assert not f.offline(f.clock.now + F.OFFLINE_AFTER_S)   # departures work: not offline


def test_offline_after_failures_until_a_success(monkeypatch):
    f, calls = make(monkeypatch, HOME, departures_ok=False)
    spin(f, n=1)
    assert calls['departures'] == 1 and not f.offline(f.clock.now)
    assert f.offline(f.clock.now + F.OFFLINE_AFTER_S)
    f.next_at = 0.0                                  # skip the backoff pause
    monkeypatch.setattr(fd, 'fetch_stationboard', lambda *a, **k: [dep_row('T', '8', 'North', 5)])
    f.schedule(0.0)
    spin(f, n=1)
    assert not f.offline(f.clock.now + F.OFFLINE_AFTER_S)
