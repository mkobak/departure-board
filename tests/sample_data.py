"""Canned API data for tests: stationboard JSON, departure rows and weather."""
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from departure_board.weather import WeatherData


def journey(category: str, number: str, to: str, mins: int, stops=(), origin: str = 'Basel SBB',
            platform: str = '', new_platform: Optional[str] = None, delay: int = 0) -> Dict[str, Any]:
    """One stationboard entry as transport.opendata.ch returns it (only the fields used)."""
    now = datetime.now(timezone.utc).replace(microsecond=0)
    planned = now + timedelta(minutes=mins, seconds=30)
    expected = planned + timedelta(minutes=delay)
    return {
        'category': category, 'number': number, 'to': to,
        'stop': {'departure': planned.isoformat(), 'delay': delay, 'platform': platform,
                 'prognosis': {'departure': expected.isoformat(), 'platform': new_platform}},
        'passList': [{'station': {'name': n}} for n in (origin, *stops)],
    }


class FakeSession:
    """requests.Session stand-in returning one JSON payload and recording the params."""
    def __init__(self, payload: Dict[str, Any]):
        self.payload, self.params = payload, []

    def get(self, url, params=None, **kwargs):
        self.params.append(params)
        payload = self.payload
        return type('Response', (), {'raise_for_status': lambda self: None, 'json': lambda self: payload})()


def dep_row(category: str, number: str, dest: str, mins: int) -> Dict[str, Any]:
    """A departure row as fetch_departures.fetch_stationboard returns it."""
    return {'line': category + number, 'category': category, 'number': number, 'dest': dest,
            'mins': mins, 'delay': 0, 'plat': '', 'dep_ts': datetime.now().timestamp() + mins * 60 + 30}


def train_row(line: str, dep: str, delay: int = 0, plat: str = '7', plat_changed: bool = False) -> Dict[str, Any]:
    """A row as fetch_departures.fetch_direct_trains returns it."""
    return {'line': line, 'dep': dep, 'delay': delay, 'plat': plat, 'plat_changed': plat_changed,
            'dest': 'Zürich HB', 'mins': 20, 'dep_ts': datetime.now().timestamp() + 1200}


def weather(now: Optional[datetime] = None) -> WeatherData:
    """A day and a half of hourly weather and a week of daily values, some rain included."""
    now = now or datetime.now()
    start = now.replace(minute=0, second=0, microsecond=0) - timedelta(hours=2)
    hours: List = [(start + timedelta(hours=i), [0, 0, 0.4, 1.8, 0.2][i % 5], (i * 17) % 100, 4.0 + (i % 9))
                   for i in range(36)]
    today = now.date()
    days = [{'date': today + timedelta(days=i), 'kind': ['sunny', 'rain', 'cloudy'][i % 3], 'tmax': 9 + i, 'tmin': -2 + i,
             'mm': 1.5 * (i % 2), 'sunrise': datetime.combine(today + timedelta(days=i), datetime.min.time()) + timedelta(hours=8),
             'sunset': datetime.combine(today + timedelta(days=i), datetime.min.time()) + timedelta(hours=16, minutes=40),
             'sunshine_h': 3.5, 'uv': 1} for i in range(-1, 6)]
    return WeatherData(now_temp=8, app_temp=5, rh=81, dew=4, pressure=1018, wind=12, gust=30, wind_dir='SW',
                       code=61, kind='rain', tmin=2, tmax=9, hours=hours, days=days, aqi=24, pollen=('Grass', 1))
