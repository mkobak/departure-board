"""The screens the knob turns through, built from locations.json, and drawing one of them.

A screen is a dict with a 'type':
  home     overview: weather of one city + next departures from one stop per direction
  stop     departures from a stop, DEPARTURE_PAGES pages of --limit rows
  trains   the next direct trains from a station to 'dest_filter', TRAIN_PAGES pages
  weather  WEATHER_PAGES weather pages for a city
Stop-like screens (home, stop, trains) carry 'origin', 'header', 'city_ref',
'transportations', 'dest_filter', 'pages', 'page_rows'; home and weather carry 'city',
'lat', 'lon'.
"""
from __future__ import annotations

import argparse
from typing import Any, Dict, List, Optional

from .drawing import (DEPARTURE_PAGES, TRAIN_PAGES, TRAIN_ROWS, draw_frame, draw_home_frame, draw_train_frame,
                      draw_weather_frame)
from .weather import WeatherData

Screen = Dict[str, Any]


def stop_screen(opts: argparse.Namespace, name: str, header: Optional[str] = None, dest: Optional[str] = None,
                transport: Optional[List[str]] = None) -> Screen:
    """A stop's departures, or with `dest` the table of direct trains to it."""
    default_transport = None if opts.all else ['tram', 'train']
    return {
        'type': 'trains' if dest else 'stop',
        'origin': name,
        'header': header or name,
        'city_ref': name,
        'transportations': transport if transport is not None else default_transport,
        'dest_filter': dest,
        'pages': TRAIN_PAGES if dest else DEPARTURE_PAGES,
        'page_rows': TRAIN_ROWS if dest else opts.limit,
    }


def build_screens(opts: argparse.Namespace, stops: List[Dict[str, Any]], weather: List[Dict[str, Any]],
                  home: Optional[Dict[str, Any]]) -> List[Screen]:
    """Home first (if configured), then the stops, then the weather cities, in file order.
    A --stop that is not in the locations file gets its own screen before the others."""
    screens: List[Screen] = []
    if home:
        # Fetched like a stop (its departures), plus the city's weather when that is stale
        screen = stop_screen(opts, home['stop'], 'Home')
        screen.update({'type': 'home', 'pages': 1, 'page_rows': 99, 'city': home['weather']['name'],
                       'lat': home['weather']['lat'], 'lon': home['weather']['lon']})
        screens.append(screen)
    if opts.stop and not any(s['stop'] == opts.stop and not s['dest'] for s in stops):
        screens.append(stop_screen(opts, opts.stop))
    for s in stops:
        screens.append(stop_screen(opts, s['stop'], s['header'], s['dest'], s['transport']))
    for w in weather:
        screens.append({'type': 'weather', 'header': w['name'], 'city': w['name'], 'lat': w['lat'], 'lon': w['lon']})
    return screens


def start_index(screens: List[Screen], opts: argparse.Namespace) -> int:
    """The home screen if there is one, else the --stop (or first) stop."""
    if screens and screens[0]['type'] == 'home':
        return 0
    return next((i for i, s in enumerate(screens) if s['type'] == 'stop' and s['origin'] == opts.stop), 0)


def draw_screen(off, matrix, renderer, screen: Screen, departures: List[Dict[str, Any]],
                weather: Optional[WeatherData], page: int = 0, weather_page: int = 0, **common):
    """Draw `screen`: departures are the rows of the current page (stop, trains) or all
    rows (home). common: now_text, audio_warning, loading_phase, night, offline."""
    kind = screen['type']
    if kind == 'weather':
        return draw_weather_frame(off, matrix, renderer, screen['header'], weather, page=weather_page, **common)
    if kind == 'home':
        return draw_home_frame(off, matrix, renderer, departures, screen['origin'], weather, **common)
    if kind == 'trains':
        return draw_train_frame(off, matrix, renderer, departures, screen['header'], page=page,
                                pages=screen['pages'], **common)
    return draw_frame(off, matrix, renderer, departures, screen['header'], screen['city_ref'], page=page,
                      pages=screen['pages'], **common)
