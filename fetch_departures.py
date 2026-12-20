#!/usr/bin/env python3

"""Simple script to fetch and print the next Swiss public transport departures.

Format per line:
  line destination minutes_until_departure

Usage:
  python fetch_departures.py

Adjust STOP, LIMIT, and TRANSPORTS constants below as desired.
"""
from __future__ import annotations

import sys
import argparse
import re
import time
import unicodedata
from datetime import datetime
from typing import List, Optional, Dict, Any, Tuple

import os
import requests


API_URL = "https://transport.opendata.ch/v1/stationboard"

# Predefined stop (can be station or stop name). Examples:
#   "Zürich, Central" (tram hub) or "Zürich HB" (main station)
STOP = "Zürich, Central"

# Optional predefined destination filter. Set to a station name (e.g. "Zürich HB")
# to only show direct departures ending there. Leave as None to show all.
DESTINATION_FILTER: Optional[str] = None

# Number of departures to fetch
LIMIT = 5
# Departures closer than this are dropped (not reachable in time).
MIN_MINS = 3

# Restrict to certain transport types (API expects repeated key transportations[])
# Examples: ["tram"], ["bus"], ["train"], ["tram", "train"]. Set to None for all.
TRANSPORTS: Optional[List[str]] = ["tram", "train"]


def _default_ca_bundle() -> str | None:
    """Return a usable CA bundle path if certifi path is broken.

    Tries:
      1. certifi.where()
      2. /etc/ssl/certs/ca-certificates.crt (Debian/RPi OS default)
    Returns None if neither exists (requests will then raise).
    """
    try:
        import certifi  # type: ignore
        path = certifi.where()
        if os.path.exists(path):
            return path
    except Exception:  # noqa: BLE001
        pass
    fallback = "/etc/ssl/certs/ca-certificates.crt"
    if os.path.exists(fallback):
        return fallback
    return None


_SESSION: Optional["requests.Session"] = None


def _session() -> "requests.Session":
    """Shared keep-alive session: skips DNS + TLS handshake on repeat fetches."""
    global _SESSION
    if _SESSION is None:
        _SESSION = requests.Session()
    return _SESSION


def fetch_stationboard(
    station: str,
    limit: int = 8,
    transportations: Optional[List[str]] = None,
    timeout: float | Tuple[float, float] = 10.0,
    verify: bool | str = True,
) -> List[Dict[str, Any]]:
    """Return a simplified list of upcoming departures for a station.

    Each row dict contains: line, dest, mins, delay, plat.
    Logic details:
      - Over-fetch from the API (limit + buffer) so after filtering out imminent
        departures (<3 mins) we can still present the desired number of rows.
      - Rows with mins < 3 are excluded.
    timeout can be a single float (seconds) or a (connect, read) tuple forwarded
    to requests.get for finer control during boot.
    """
    # Each stationboard row is ~7-8 KB of JSON (full pass list), so keep the
    # over-fetch small: a few extra rows cover departures dropped by the MIN_MINS filter.
    display_limit = limit
    fetch_buffer = 4
    fetch_limit = display_limit + fetch_buffer
    params: Dict[str, Any] = {"station": station, "limit": fetch_limit}
    if transportations:
        params["transportations[]"] = transportations

    # Decide verification behavior
    if verify is True:
        # Attempt to ensure a valid CA bundle even if certifi path is missing
        ca = _default_ca_bundle()
        verify_param: bool | str = ca if ca else True
    else:  # verify explicitly False or custom path string
        verify_param = verify if verify is not None else True
    r = _session().get(API_URL, params=params, timeout=timeout, verify=verify_param)
    r.raise_for_status()
    data = r.json()
    rows: List[Dict[str, Any]] = []
    for j in data.get("stationboard", []):
        stop = j.get("stop", {}) or {}
        when = (stop.get("prognosis") or {}).get("departure") or stop.get("departure")
        if not when:
            continue
        when = when.replace("Z", "+00:00")
        try:
            dep = datetime.fromisoformat(when)
        except ValueError:
            continue
        now = datetime.now(dep.tzinfo)
        mins = max(0, int((dep - now).total_seconds() // 60))
        delay = stop.get("delay") or 0
        category = (j.get("category") or "").strip()
        number = (j.get("number") or "").strip()
        line = f"{category}{number}".strip()
        dest = j.get("to") or ""
        plat = stop.get("platform") or ""
        rows.append({
            "line": line,
            "category": category,
            "number": number,
            "dest": dest,
            "mins": mins,
            "delay": delay,
            "plat": plat,
            "dep_ts": dep.timestamp(),  # absolute departure time (POSIX) for local re-computation
        })
    rows = [r for r in rows if r["mins"] >= MIN_MINS]
    # Sort by actual minutes-to-departure. 'mins' is computed from prognosis/departure,
    # which already reflects delays when prognosis is present. Sorting by 'mins' avoids
    # inversions like 4' appearing below 5' when a separate 'delay' is added to the key.
    rows.sort(key=lambda r: r.get("mins", 0))
    return rows


def _train_label(category: str, number: str) -> str:
    """Train name as shown on station boards: 'IC3', 'IR37', 'S3'. Long-distance trains
    without a line number (ICE, TGV, EC) carry their train number instead ('000373'),
    which nobody reads, so those show just the category."""
    category, number = category.strip(), number.strip()
    if number.isdigit() and (len(number) >= 4 or number.startswith("0")):
        return category
    return f"{category}{number}"


def fetch_direct_trains(
    station: str,
    dest: str,
    limit: int = 48,
    timeout: float | Tuple[float, float] = 10.0,
) -> List[Dict[str, Any]]:
    """Return upcoming trains from `station` that stop at `dest` without a change of
    train (non-stop or with stops, also trains that continue beyond `dest`).

    Uses the stationboard and checks each train's list of stops. The connections API
    would be smaller, but it leaves out slower direct trains that leave at the same time
    as a faster one. Each row: line ('IC3'), dep (scheduled 'HH:MM'), delay (minutes),
    plat, plat_changed, dest (final destination), mins, dep_ts (expected departure, POSIX).
    Trains closer than MIN_MINS are dropped, same as fetch_stationboard.
    """
    params: Dict[str, Any] = {"station": station, "limit": limit, "transportations[]": ["train"]}
    ca = _default_ca_bundle()
    r = _session().get(API_URL, params=params, timeout=timeout, verify=ca if ca else True)
    r.raise_for_status()
    want = _normalize(dest)
    rows: List[Dict[str, Any]] = []
    for j in r.json().get("stationboard", []):
        stops = [((p.get("station") or {}).get("name") or "") for p in (j.get("passList") or [])[1:]]
        if not any(_normalize(n) == want for n in stops):
            continue
        stop = j.get("stop", {}) or {}
        prog = stop.get("prognosis") or {}
        try:
            planned = datetime.fromisoformat(stop["departure"].replace("Z", "+00:00"))
            expected = datetime.fromisoformat((prog.get("departure") or stop["departure"]).replace("Z", "+00:00"))
        except (KeyError, TypeError, ValueError):
            continue
        delay = stop.get("delay")
        if delay is None:
            delay = int(round((expected - planned).total_seconds() / 60))
        plat = (stop.get("platform") or "").strip()
        new_plat = (prog.get("platform") or "").strip()
        rows.append({
            "line": _train_label(j.get("category") or "", j.get("number") or ""),
            "dep": planned.strftime("%H:%M"),
            "delay": max(0, int(delay or 0)),
            "plat": new_plat or plat,
            "plat_changed": bool(new_plat and plat and new_plat != plat),
            "dest": j.get("to") or "",
            "mins": int((expected - datetime.now(expected.tzinfo)).total_seconds() // 60),
            "dep_ts": expected.timestamp(),
        })
    rows = [r for r in rows if r["mins"] >= MIN_MINS]
    rows.sort(key=lambda r: r["dep_ts"])
    return rows


def refresh_mins(rows: List[Dict[str, Any]], now_ts: Optional[float] = None) -> List[Dict[str, Any]]:
    """Recompute 'mins' for each row from its absolute departure time and drop
    departures that are now closer than MIN_MINS (same rule as fetch_stationboard).

    Lets the display stay accurate between fetches and immediately after waking
    from the screensaver, instead of showing minute values frozen at fetch time.
    Rows without 'dep_ts' are kept unchanged.
    """
    now_ts = time.time() if now_ts is None else now_ts
    out: List[Dict[str, Any]] = []
    for r in rows:
        ts = r.get("dep_ts")
        if ts is None:
            out.append(r)
            continue
        mins = int((float(ts) - now_ts) // 60)
        if mins < MIN_MINS:
            continue
        nr = dict(r)
        nr["mins"] = mins
        out.append(nr)
    out.sort(key=lambda r: r.get("mins", 0))
    return out


def _station_city(station_name: str) -> str:
    """Extract city part (text before first comma) from a station name."""
    if "," in station_name:
        return station_name.split(",", 1)[0].strip()
    return station_name.strip()


def _strip_same_city(dest: str, station_city: str) -> str:
    """Remove leading '<city>, ' from destination if same city.

    Extended to be accent/diacritic-insensitive: 'Zürich, Central' will
    match station city 'Zurich' or 'Zürich'. We normalize both sides by
    decomposing Unicode characters and stripping combining marks before
    lowercasing for comparison. The original (unmodified) destination
    substring after the comma is returned to preserve accents.
    """
    d = dest.strip()
    sc = station_city.strip()
    if not sc or "," not in d:
        return d
    city_part, remainder = d.split(",", 1)

    def _fold(s: str) -> str:
        # Normalize to NFKD then remove combining marks (category 'Mn')
        nk = unicodedata.normalize("NFKD", s)
        return "".join(ch for ch in nk if unicodedata.category(ch) != "Mn").lower().strip()

    if _fold(city_part) == _fold(sc):
        return remainder.strip()
    return d


BAHNHOF_PATTERN = re.compile(r"bahnhof", re.IGNORECASE)
STRASSE_PATTERN = re.compile(r"strasse", re.IGNORECASE)



def format_departure(row: Dict[str, Any], station_name: str = STOP) -> str:
    """Format a single departure line:

    - Tram: show just the numeric part (no 'T')
    - Train/other: show category+number
    - Destination: strip city if same as station's city
    - Minutes: single integer minutes until (no delay suffix)
    """
    category = (row.get("category") or "").strip()
    number = (row.get("number") or "").strip()
    if category.upper() in {"T", "TRAM"} and number:
        line = number  # tram => just number
    else:
        # Keep original combined line (already built) if present, else fallback to category/number
        line = row.get("line") or f"{category}{number}" or "?"

    station_city = _station_city(station_name)
    dest_raw = (row.get("dest") or "").replace("\n", " ")
    dest = _strip_same_city(dest_raw, station_city)
    # Abbreviate 'Bahnhof' -> 'Bhf.'
    dest = BAHNHOF_PATTERN.sub("Bhf.", dest)
    dest = STRASSE_PATTERN.sub("Str.", dest)

    mins = row.get("mins", 0)
    return f"{line} {dest} {mins}'".strip()


def _normalize(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Fetch Swiss public transport departures.")
    parser.add_argument("origin", nargs="?", default=STOP, help="Origin station name (default: %(default)s)")
    parser.add_argument(
        "destination",
        nargs="?",
    default=DESTINATION_FILTER,
        help="Optional destination station to filter direct train departures.")
    parser.add_argument("--limit", type=int, default=LIMIT, help="Number of departures to fetch (default: %(default)s)")
    parser.add_argument("--all", action="store_true", help="Include all transport types (override default tram/train filter).")
    args = parser.parse_args(argv)

    origin = args.origin
    dest_filter = args.destination
    transports = None if args.all else TRANSPORTS

    try:
        if dest_filter:
            # Progressive enlargement strategy to find enough direct trains:
            needed = args.limit
            nf = _normalize(dest_filter)
            fetch_size = max(needed * 6, 60)  # start fairly large for busy hubs
            max_fetch = 240  # hard ceiling to avoid excessive API load
            filtered: List[Dict[str, Any]] = []
            attempt = fetch_size
            while attempt <= max_fetch and len(filtered) < needed:
                broad_rows = fetch_stationboard(origin, attempt, transports)
                # Filter trains only (exclude trams) and exact destination match
                filtered = [
                    r for r in broad_rows
                    if (r.get("category") or "").upper() not in {"T", "TRAM"}
                    and _normalize(r.get("dest") or "") == nf
                ]
                if len(filtered) >= needed:
                    break
                # Increase attempt size (add another large chunk)
                attempt += max(needed * 4, 40)
            rows = filtered[:needed]
        else:
            rows_all = fetch_stationboard(origin, args.limit, transports)
            rows = rows_all[: args.limit]
    except requests.RequestException as e:
        print(f"Error fetching departures: {e}", file=sys.stderr)
        return 1

    if not rows:
        if dest_filter:
            print(f"No direct departures from '{origin}' to '{dest_filter}'.")
        else:
            print("No departures found.")
        return 0
    for row in rows:
        print(format_departure(row, origin))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
