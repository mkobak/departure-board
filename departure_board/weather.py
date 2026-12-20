"""Weather integration using Open-Meteo (no API key needed).

One forecast request per city returns everything the five weather pages need
(current conditions, hourly rain/temperature, 6 days of daily values); the
European air-quality index comes from a second, hourly-cached request.
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import requests

TZ = 'Europe/Zurich'
# Today plus 5 days: page 5 shows 5 days, and the 12-hour graphs need tomorrow's
# hours late in the evening.
FORECAST_DAYS = 6
# The air-quality index changes slowly; refetch at most hourly, keep using the
# last value for up to AQI_KEEP_S when a refetch fails.
AQI_MAX_AGE_S = 3600
AQI_KEEP_S = 6 * 3600

_SESSION: Optional["requests.Session"] = None
_AQI_CACHE: Dict[Tuple[float, float], Tuple[float, Dict[str, Any]]] = {}


def _session() -> "requests.Session":
    """Shared keep-alive session (skips TLS handshake on repeat fetches)."""
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
    return _SESSION


class WeatherData(Dict[str, Any]):
    pass


# The cities shown come from the locations file (see departure_board/locations.py).

# One hour of the forecast: (start of the hour, rain in mm during that hour,
# chance of rain in % during that hour (None if unknown), temperature at the start).
HourSlot = Tuple[datetime, float, Optional[float], Optional[float]]


def weather_kind(code: int, is_day: bool = True) -> str:
    """Map an Open-Meteo weather_code (WMO) to an icon name in WEATHER_ICONS."""
    if code in (0, 1):                      # clear, mainly clear
        return 'sunny' if is_day else 'moon'
    if code == 2:                           # partly cloudy
        return 'partly' if is_day else 'partly_night'
    if code == 3:
        return 'cloudy'
    if code in (45, 48):
        return 'fog'
    if code in (51, 53, 55):
        return 'drizzle'
    if code in (56, 57, 66, 67):            # freezing drizzle / freezing rain
        return 'sleet'
    if code in (61, 63, 65):
        return 'rain'
    if code in (80, 81, 82):                # rain showers (sun between them by day)
        return 'showers' if is_day else 'rain'
    if code in (71, 73, 75, 77, 85, 86):
        return 'snow'
    if code in (95, 96, 99):
        return 'thunder'
    return 'cloudy'


# 15x15 pixel icons. '0' = off, other letters pick a colour from ICON_COLORS:
# c = cloud, y = sun / lightning, m = moon, b = rain, w = snow.
ICON_SIZE = 15
ICON_COLORS: Dict[str, Tuple[int, int, int]] = {
    'c': (140, 140, 140),
    'y': (255, 210, 0),
    'm': (255, 230, 140),
    'b': (30, 80, 255),
    'w': (165, 165, 165),
}
WEATHER_ICONS: Dict[str, List[str]] = {
    'sunny': [
        "000000000000000",
        "0000000y0000000",
        "00y0000y0000y00",
        "000y0000000y000",
        "000000yyy000000",
        "00000y000y00000",
        "0000y00000y0000",
        "0yy0y00000y0yy0",
        "0000y00000y0000",
        "00000y000y00000",
        "000000yyy000000",
        "000y0000000y000",
        "00y0000y0000y00",
        "0000000y0000000",
        "000000000000000",
    ],
    'moon': [
        "000000000000000",
        "000000000000000",
        "00000mm00000000",
        "0000mm000000000",
        "000mmm000000000",
        "000mmm000000000",
        "000mmm000000000",
        "00mmmm000000000",
        "000mmmm00000000",
        "000mmmmm0000000",
        "000mmmmmm000000",
        "0000mmmmmmmmm00",
        "00000mmmmmmm000",
        "00000000m000000",
        "000000000000000",
    ],
    'partly': [
        "000000000000000",
        "0000000y0000000",
        "00y0000y0000y00",
        "000y0000000y000",
        "000000yyy000000",
        "00000y000y00000",
        "0000y00000y0000",
        "0yy0y0000ccc000",
        "0000y00cc000c00",
        "00000cc0000ccc0",
        "00000c0000c000c",
        "000y0c00000000c",
        "00y000c0000000c",
        "0000000ccccccc0",
        "000000000000000",
    ],
    'partly_night': [
        "000000000000000",
        "000mm0000000000",
        "00mm00000000000",
        "0mmm00000000000",
        "0mmm00000000000",
        "0mmm00000000000",
        "mmmm00000000000",
        "0mmmm0000ccc000",
        "0mmmmm0cc000c00",
        "0mmmmcc0000ccc0",
        "00mmmc0000c000c",
        "000mmc00000000c",
        "000000c0000000c",
        "0000000ccccccc0",
        "000000000000000",
    ],
    'cloudy': [
        "000000000000000",
        "000000000000000",
        "00000ccc0000000",
        "0000c000cc00000",
        "00cc000000c0000",
        "0c0000000ccc000",
        "c000000cc000c00",
        "c0000cc0000ccc0",
        "c000c00000c000c",
        "0c00c00000c000c",
        "00ccc000000000c",
        "0000c00000000c0",
        "00000cccccccc00",
        "000000000000000",
        "000000000000000",
    ],
    'fog': [
        "000000000000000",
        "000000000000000",
        "000000000000000",
        "0000cccccccccc0",
        "000000000000000",
        "0ccccccccccc000",
        "000000000000000",
        "000cccccccccccc",
        "000000000000000",
        "ccccccccccc0000",
        "000000000000000",
        "00ccccccccccc00",
        "000000000000000",
        "000000000000000",
        "000000000000000",
    ],
    'drizzle': [
        "00000ccc0000000",
        "0000c000cc00000",
        "00cc000000c0000",
        "0c0000000ccc000",
        "c000000cc000c00",
        "c0000cc0000ccc0",
        "c000c00000c000c",
        "0c00c00000c000c",
        "00ccc000000000c",
        "0000c00000000c0",
        "00000cccccccc00",
        "000000000000000",
        "0000b0000b00000",
        "000000000000b00",
        "00b0000b0000000",
    ],
    'rain': [
        "00000ccc0000000",
        "0000c000cc00000",
        "00cc000000c0000",
        "0c0000000ccc000",
        "c000000cc000c00",
        "c0000cc0000ccc0",
        "c000c00000c000c",
        "0c00c00000c000c",
        "00ccc000000000c",
        "0000c00000000c0",
        "00000cccccccc00",
        "000000000000000",
        "000b00b00b00b00",
        "00b00b00b00b000",
        "0b00b00b00b0000",
    ],
    'showers': [
        "000000y00000000",
        "0y0000y0000y000",
        "00y0000000y0000",
        "00000yyy0000000",
        "0000y000y000000",
        "000y00000y00000",
        "yy0y00000ccc000",
        "000y000cc000c00",
        "0000ycc0000ccc0",
        "00000c0000c000c",
        "00y00c00000000c",
        "0y0000c0000000c",
        "0000000ccccccc0",
        "00000000b000b00",
        "0000000b000b000",
    ],
    'sleet': [
        "00000ccc0000000",
        "0000c000cc00000",
        "00cc000000c0000",
        "0c0000000ccc000",
        "c000000cc000c00",
        "c0000cc0000ccc0",
        "c000c00000c000c",
        "0c00c00000c000c",
        "00ccc000000000c",
        "0000c00000000c0",
        "00000cccccccc00",
        "000000000000000",
        "0000b00w00b0000",
        "000b00000b00w00",
        "00b00w00b000000",
    ],
    'snow': [
        "00000ccc0000000",
        "0000c000cc00000",
        "00cc000000c0000",
        "0c0000000ccc000",
        "c000000cc000c00",
        "c0000cc0000ccc0",
        "c000c00000c000c",
        "0c00c00000c000c",
        "00ccc000000000c",
        "0000c00000000c0",
        "0w000cccccccc00",
        "000000000000000",
        "000w000w0000w00",
        "w00000000w00000",
        "00000w0000000w0",
    ],
    'thunder': [
        "00000ccc0000000",
        "0000c000cc00000",
        "00cc000000c0000",
        "0c0000000ccc000",
        "c000000cc000cc0",
        "c0000cc0000c00c",
        "0c00c000000000c",
        "00ccc000000000c",
        "0000c0000y000c0",
        "00000cc0y0ccc00",
        "0000000y0000000",
        "000000yyyyy0000",
        "000000000y00000",
        "00000000y000000",
        "0000000y0000000",
    ],
}


COMPASS = ['N', 'NE', 'E', 'SE', 'S', 'SW', 'W', 'NW']


def compass(deg: Optional[float]) -> str:
    if deg is None:
        return ''
    return COMPASS[int((float(deg) + 22.5) // 45) % 8]


def aqi_word(aqi: Optional[int]) -> str:
    """European AQI bands (0-20 good, 20-40 fair, 40-60 moderate, 60-80 poor, above: very poor)."""
    if aqi is None:
        return '--'
    if aqi <= 20:
        return 'good'
    if aqi <= 40:
        return 'fair'
    if aqi <= 60:
        return 'mid'
    if aqi <= 80:
        return 'poor'
    return 'bad'


def _num(v: Any) -> Optional[float]:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _int(v: Any) -> Optional[int]:
    f = _num(v)
    return None if f is None else int(round(f))


def _at(lst: List[Any], i: int) -> Any:
    return lst[i] if 0 <= i < len(lst) else None


def _ts(v: Any) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None


def _split_timeout(timeout: float) -> Tuple[float, float]:
    return min(1.0, max(0.2, timeout / 3.0)), max(2.5, timeout)


def fetch_weather(lat: float, lon: float, timeout: float = 6.0) -> WeatherData:
    params = {
        'latitude': lat,
        'longitude': lon,
        'current': 'temperature_2m,apparent_temperature,relative_humidity_2m,dew_point_2m,weather_code,'
                   'is_day,pressure_msl,wind_speed_10m,wind_gusts_10m,wind_direction_10m',
        'hourly': 'temperature_2m,precipitation,precipitation_probability',
        'daily': 'weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,'
                 'sunrise,sunset,sunshine_duration,uv_index_max',
        'forecast_days': FORECAST_DAYS,
        'timezone': TZ,
    }
    r = _session().get('https://api.open-meteo.com/v1/forecast', params=params, timeout=_split_timeout(timeout))
    r.raise_for_status()
    j = r.json()
    cur = j.get('current') or {}
    code = _int(cur.get('weather_code')) or 0
    is_day = cur.get('is_day', 1) != 0
    days = _parse_daily(j.get('daily') or {})
    today = days[0] if days else {}
    return WeatherData(
        now_temp=_int(cur.get('temperature_2m')),
        app_temp=_int(cur.get('apparent_temperature')),
        rh=_int(cur.get('relative_humidity_2m')),
        dew=_int(cur.get('dew_point_2m')),
        pressure=_int(cur.get('pressure_msl')),
        wind=_int(cur.get('wind_speed_10m')),
        gust=_int(cur.get('wind_gusts_10m')),
        wind_dir=compass(_num(cur.get('wind_direction_10m'))),
        code=code,
        kind=weather_kind(code, is_day),
        tmin=today.get('tmin'),
        tmax=today.get('tmax'),
        hours=_parse_hourly(j.get('hourly') or {}),
        days=days,
        **_air_quality(lat, lon, timeout),
    )


def _parse_hourly(h: Dict[str, Any]) -> List[HourSlot]:
    """Hourly slots keyed by the hour's START.

    Open-Meteo reports precipitation and its probability for the PRECEDING hour,
    so the rain for 14:00-15:00 is the value stamped 15:00. Temperature is the
    instantaneous value at the timestamp.
    """
    times = h.get('time') or []
    precip = h.get('precipitation') or []
    prob = h.get('precipitation_probability') or []
    temp = h.get('temperature_2m') or []
    out: List[HourSlot] = []
    for i in range(len(times) - 1):
        ts = _ts(times[i])
        if ts is None:
            continue
        out.append((ts, _num(_at(precip, i + 1)) or 0.0, _num(_at(prob, i + 1)), _num(_at(temp, i))))
    return out


def _parse_daily(d: Dict[str, Any]) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for i, t in enumerate(d.get('time') or []):
        try:
            day = date.fromisoformat(t)
        except (TypeError, ValueError):
            continue
        sunshine = _num(_at(d.get('sunshine_duration') or [], i))
        out.append({
            'date': day,
            'kind': weather_kind(_int(_at(d.get('weather_code') or [], i)) or 0, True),
            'tmax': _int(_at(d.get('temperature_2m_max') or [], i)),
            'tmin': _int(_at(d.get('temperature_2m_min') or [], i)),
            'mm': _num(_at(d.get('precipitation_sum') or [], i)),
            'sunrise': _ts(_at(d.get('sunrise') or [], i)),
            'sunset': _ts(_at(d.get('sunset') or [], i)),
            'sunshine_h': None if sunshine is None else sunshine / 3600.0,
            'uv': _int(_at(d.get('uv_index_max') or [], i)),
        })
    return out


# Pollen (grains/m³) from the same air-quality API (CAMS, Europe only, 0 out of season).
# Per plant: (display name, start of low, mid, high), roughly MeteoSwiss's bands.
POLLEN_TYPES = {
    'alder_pollen': ('Alder', 1, 10, 70),
    'birch_pollen': ('Birch', 1, 10, 70),
    'grass_pollen': ('Grass', 1, 20, 50),
    'mugwort_pollen': ('Mugw.', 1, 10, 50),
    'ragweed_pollen': ('Ragw.', 1, 6, 11),
}
POLLEN_WORDS = ['none', 'low', 'mid', 'high']


def pollen_level(current: Dict[str, Any]) -> Optional[Tuple[str, int]]:
    """(plant, level 0-3) of the worst pollen now; ('Pollen', 0) when there is none,
    None when the API sent no pollen values at all."""
    best: Optional[Tuple[int, float, str]] = None
    for key, (name, *bands) in POLLEN_TYPES.items():
        v = _num(current.get(key))
        if v is None:
            continue
        level = sum(1 for b in bands if v >= b)
        rank = (level, v / bands[-1], name)
        if best is None or rank > best:
            best = rank
    if best is None:
        return None
    return (best[2], best[0]) if best[0] > 0 else ('Pollen', 0)


def _air_quality(lat: float, lon: float, timeout: float) -> Dict[str, Any]:
    """{'aqi': European AQI (0 = clean air), 'pollen': pollen_level()}, cached per
    location; values are None if unavailable."""
    key = (lat, lon)
    now = time.time()
    cached = _AQI_CACHE.get(key)
    if cached and now - cached[0] < AQI_MAX_AGE_S:
        return cached[1]
    try:
        r = _session().get('https://air-quality-api.open-meteo.com/v1/air-quality',
                           params={'latitude': lat, 'longitude': lon, 'timezone': TZ,
                                   'current': 'european_aqi,' + ','.join(POLLEN_TYPES)},
                           timeout=_split_timeout(timeout))
        r.raise_for_status()
        cur = r.json().get('current') or {}
        value = {'aqi': _int(cur.get('european_aqi')), 'pollen': pollen_level(cur)}
        _AQI_CACHE[key] = (now, value)
        return value
    except Exception:  # noqa: BLE001 - air quality is optional
        if cached and now - cached[0] < AQI_KEEP_S:
            return cached[1]
        return {'aqi': None, 'pollen': None}


# Mean synodic month and a known new moon (2000-01-06 18:14 UTC).
SYNODIC_DAYS = 29.530588853
_NEW_MOON_TS = 947182440.0


def moon_phase(ts: Optional[float] = None) -> Tuple[float, float]:
    """(age in days since new moon, lit fraction 0..1). Good to a few hours, plenty
    for a phase picture. Waxing while age < half a synodic month."""
    ts = time.time() if ts is None else ts
    age = ((ts - _NEW_MOON_TS) / 86400.0) % SYNODIC_DAYS
    return age, (1 - math.cos(2 * math.pi * age / SYNODIC_DAYS)) / 2


def hours_from(weather: Optional[WeatherData], now: datetime, n: int) -> List[HourSlot]:
    """The next n hourly slots, starting with the hour that contains `now`."""
    start = now.replace(minute=0, second=0, microsecond=0)
    hours = (weather or {}).get('hours') or []
    return [h for h in hours if h[0] >= start][:n]


def days_from(weather: Optional[WeatherData], today: date, n: int) -> List[Dict[str, Any]]:
    days = (weather or {}).get('days') or []
    return [d for d in days if d['date'] >= today][:n]
