"""Stops and weather locations shown on the board, read from a local JSON file.

The real file (locations.json in the repo root) is git-ignored so personal
locations stay out of the public repository; locations.example.json documents the
format and is used when no local file exists.

Format:
{
  "home": {"weather": "Zürich", "stop": "Zürich, Central"},
  "stops": [
    {"stop": "Zürich, Central"},
    {"stop": "Basel SBB", "header": "Basel → Zürich", "dest": "Zürich HB", "transport": ["train"]}
  ],
  "weather": [
    {"name": "Zürich", "lat": 47.3769, "lon": 8.5417}
  ],
  "pickups": [
    {"label": "Trash", "weekdays": ["Mon", "Thu"]},
    {"label": "Paper", "every_days": 14, "anchor": "2026-01-07"}
  ]
}
stops:   "stop" is the transport.opendata.ch station name. Optional: "header" (text in
         the header, default = stop), "dest" (turns the screen into a table of the next
         direct trains to that station, also ones that continue beyond it; "transport" is
         then ignored), "transport" (list such as ["tram", "train"]; default tram + train,
         all with --all).
weather: "name" is shown in the header; "lat"/"lon" in decimal degrees.
pickups: optional screensaver reminders ("Reminder: Trash") from 20:00 the evening
         before until 09:00 on the day. Either "weekdays" (Mon..Sun) or "every_days"
         with "anchor" (a known pickup date, YYYY-MM-DD). Listed in file order.
home:    optional overview screen, first in the rotation and shown at start and after
         the screensaver: current weather of the "weather" entry with that name, and the
         next departures from "stop" (any station name) in each direction.
Screens appear in this order when turning the encoder: home, all stops, then all weather.
"""
from __future__ import annotations

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_PATH = REPO_DIR / 'locations.json'
EXAMPLE_PATH = REPO_DIR / 'locations.example.json'


def _stops(raw: Any) -> List[Dict[str, Any]]:
    out = []
    for i, s in enumerate(raw or []):
        name = str((s or {}).get('stop') or '').strip()
        if not name:
            raise ValueError(f"stops[{i}] has no 'stop' name")
        transport = s.get('transport')
        out.append({
            'stop': name,
            'header': str(s.get('header') or name),
            'dest': (str(s['dest']).strip() or None) if s.get('dest') else None,
            'transport': [str(t) for t in transport] if isinstance(transport, list) else None,
        })
    return out


def _weather(raw: Any) -> List[Dict[str, Any]]:
    out = []
    for i, w in enumerate(raw or []):
        name = str((w or {}).get('name') or '').strip()
        try:
            lat, lon = float(w['lat']), float(w['lon'])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"weather[{i}] needs numeric 'lat' and 'lon'") from None
        if not name:
            raise ValueError(f"weather[{i}] has no 'name'")
        out.append({'name': name, 'lat': lat, 'lon': lon})
    return out


_WEEKDAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']


def _pickups(raw: Any) -> List[Dict[str, Any]]:
    out = []
    for i, r in enumerate(raw or []):
        label = str((r or {}).get('label') or '').strip()
        if not label:
            raise ValueError(f"pickups[{i}] has no 'label'")
        if 'weekdays' in r:
            days = set()
            for d in r['weekdays'] or []:
                key = str(d).strip().lower()[:3]
                if key not in _WEEKDAYS:
                    raise ValueError(f"pickups[{i}]: unknown weekday {d!r} (use Mon..Sun)")
                days.add(_WEEKDAYS.index(key))
            out.append({'label': label, 'weekdays': days})
        elif 'every_days' in r:
            try:
                every = int(r['every_days'])
                anchor = date.fromisoformat(str(r['anchor']))
            except (KeyError, TypeError, ValueError):
                raise ValueError(f"pickups[{i}] needs 'every_days' (number) and 'anchor' (YYYY-MM-DD)") from None
            if every <= 0:
                raise ValueError(f"pickups[{i}]: 'every_days' must be positive")
            out.append({'label': label, 'every_days': every, 'anchor': anchor})
        else:
            raise ValueError(f"pickups[{i}] needs 'weekdays' or 'every_days' + 'anchor'")
    return out


def _home(raw: Any, weather: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if raw is None:
        return None
    if not isinstance(raw, dict) or not str(raw.get('stop') or '').strip() or not str(raw.get('weather') or '').strip():
        raise ValueError("home needs 'weather' (a name from the weather list) and 'stop'")
    name = str(raw['weather']).strip()
    city = next((w for w in weather if w['name'] == name), None)
    if city is None:
        raise ValueError(f"home: weather {name!r} is not in the weather list")
    return {'stop': str(raw['stop']).strip(), 'weather': city}


def load_locations(path: Optional[str] = None) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[Dict[str, Any]],
                                                       Optional[Dict[str, Any]], Path]:
    """Return (stops, weather, pickups, home or None, file used). Falls back to the
    example file with a warning."""
    p = Path(path).expanduser() if path else DEFAULT_PATH
    if not p.exists():
        if path:
            raise FileNotFoundError(f"locations file not found: {p}")
        print(f"[locations] {p.name} not found, using {EXAMPLE_PATH.name}. "
              f"Copy it to {p.name} and put your own stops and cities there.", file=sys.stderr)
        p = EXAMPLE_PATH
    with open(p, encoding='utf-8') as f:
        data = json.load(f)
    stops, weather = _stops(data.get('stops')), _weather(data.get('weather'))
    if not stops and not weather:
        raise ValueError(f"{p} defines no stops and no weather locations")
    return stops, weather, _pickups(data.get('pickups')), _home(data.get('home'), weather), p
