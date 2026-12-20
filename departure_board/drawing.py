"""All draw_* functions for the RGB LED matrix (except game-specific ones)."""
from __future__ import annotations

import math
import queue
import random
import sys
import time
import unicodedata
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

import requests

import fetch_departures as fd

from .font import ADV_WIDTH, BITMAP, CHAR_H, CHAR_SPACING, CHAR_W, DESCENDERS, LINE_SPACING, TINY_FONT, TINY_H
from .constants import (BOARD_MARGIN, CONTENT_TOP, DEPARTURE_PITCH, DEST_MINS_GAP, HEADER_Y,
                        LINE_ID_DEST_GAP, RULE_Y)
from .renderer import Renderer, make_draw_helpers
from .weather import (ICON_COLORS, ICON_SIZE, POLLEN_WORDS, SYNODIC_DAYS, WEATHER_ICONS, WeatherData, aqi_word,
                      days_from, hours_from, moon_phase)
from .reminders import handle_reminder_command


def _overlay_audio_warning(off, renderer: Renderer) -> None:
    """Paint a tiny red 'speaker with slash' icon in the bottom-right corner
    to signal that the configured audio device is missing. 5x5 pixels.
    """
    # Pattern: speaker triangle with a diagonal slash across it.
    #  X = red
    pattern = [
        "..X.X",
        ".XX.X",
        "XXXX.",
        ".XX.X",
        "..X.X",
    ]
    red = (200, 0, 0)
    x0 = renderer.cols - BOARD_MARGIN - 5
    y0 = renderer.rows - BOARD_MARGIN - 5
    for dy, row in enumerate(pattern):
        for dx, ch in enumerate(row):
            if ch == 'X':
                off.SetPixel(x0 + dx, y0 + dy, *red)


SPINNER_RADIUS = 6
SPINNER_DOTS = 12
SPINNER_TAIL = 4


def _draw_spinner(off, cx: int, cy: int, phase: int, color: Tuple[int, int, int]) -> None:
    """Small loading circle: SPINNER_DOTS points on a circle, SPINNER_TAIL of them lit,
    rotating clockwise as phase increases. Full-brightness pixels only (dim levels can
    fall below the panel's PWM floor)."""
    import math
    for k in range(SPINNER_TAIL):
        i = (phase - k) % SPINNER_DOTS
        ang = 2 * math.pi * i / SPINNER_DOTS - math.pi / 2
        x = cx + int(round(SPINNER_RADIUS * math.cos(ang)))
        y = cy + int(round(SPINNER_RADIUS * math.sin(ang)))
        off.SetPixel(x, y, *color)


DEPARTURE_PAGES = 3  # stop screens: pages of departures, cycled with the button


def draw_page_dots(off, right_x: int, y: int, n: int, page: int, on: Tuple[int, int, int], dim: Tuple[int, int, int]) -> int:
    """Draw n 2x2 page dots (4 px pitch) ending at column right_x, top row y.
    The current page is lit in `on`, the others in `dim`. Returns the left x."""
    left = right_x - (n * 4 - 2) + 1
    for i in range(n):
        col = on if i == page else dim
        for dx in range(2):
            for dy in range(2):
                off.SetPixel(left + i * 4 + dx, y + dy, *col)
    return left


def content_x1(renderer: Renderer) -> int:
    """Last content column (126 on a 128-wide panel)."""
    return renderer.cols - 1 - BOARD_MARGIN


def _draw_header(p: '_WeatherPainter', title: str, now_txt: str, pages: int = 1, page: int = 0,
                 dots: bool = True) -> None:
    """Shared header of the departure, train and weather screens: title left, page dots
    (when pages > 1 and dots) and clock right, rule underneath. The title is cut to leave
    at least 4 blank columns before the dots or the clock."""
    x0, x1 = BOARD_MARGIN, content_x1(p.r)
    time_x = x1 - p.measure(now_txt) + 1
    p.text(time_x, HEADER_Y, now_txt, W_AMBER)
    right = time_x
    if pages > 1 and dots:
        right = draw_page_dots(p.off, time_x - 7, HEADER_Y + 3, pages, page, W_AMBER, p.dim)
    title = title.strip()
    while title and p.measure(title) > right - 4 - x0:
        title = title[:-1]
    p.text(x0, HEADER_Y, title, W_AMBER)
    for x in range(p.r.cols):              # the rule runs edge to edge
        p.px(x, RULE_Y, W_AMBER)


def departure_header_name(header_text: str, city_reference: str) -> str:
    """Stop name for the header: the part after the comma ('Basel, Denkmal' -> 'Denkmal'),
    unless that is just the city again."""
    station_city = fd._station_city(city_reference)
    display_header = header_text.strip()
    if ',' in display_header:
        parts = [q.strip() for q in display_header.split(',')]
        stop_name = (parts[1] or parts[0]) if len(parts) >= 2 else parts[0]
    else:
        stop_name = display_header
    if station_city and stop_name.lower() == station_city.lower():
        alts = [q.strip() for q in header_text.split(',') if q.strip().lower() != station_city.lower()]
        if alts:
            stop_name = alts[-1]
    return stop_name


def draw_frame(off, matrix, renderer: Renderer, rows: List[Dict[str, Any]], header_text: str, city_reference: str, now_text: Optional[str] = None, audio_warning: bool = False,
               loading_phase: Optional[int] = None, page: int = 0, pages: int = 1, night: bool = False):
    """Draw a complete departure frame.

    off: off-screen canvas (re-used each frame)
    rows: departures (empty => blank list area)
    header_text: text to render in the header (e.g., "Basel, Denkmal")
    city_reference: station name used for same-city destination stripping
    loading_phase: when not None, draw a loading spinner (this animation step)
                   centred in the list area (used while waiting for data)
    page, pages:   current departure page and page count, shown as dots in the
                   header when pages > 1 (hidden while loading)
    night:         use the brighter night shade for the unlit dots
    """
    # Clear quickly using Fill (avoid per-pixel loops that cost CPU and can stutter PWM thread)
    off.Fill(0, 0, 0)
    r = renderer
    p = _WeatherPainter(off, r, night)
    now_txt = now_text if now_text is not None else datetime.now().strftime('%H:%M')
    _draw_header(p, departure_header_name(header_text, city_reference), now_txt, pages, page,
                 dots=loading_phase is None)

    # Rows: line right-aligned in its column, destination, minutes + apostrophe ending at x1
    x0, x1 = BOARD_MARGIN, content_x1(r)
    cap = max(0, (r.rows - BOARD_MARGIN - CONTENT_TOP - CHAR_H) // DEPARTURE_PITCH + 1)
    for idx, row in enumerate(r.prepare_rows(rows, city_reference, cap)):
        y = CONTENT_TOP + idx * DEPARTURE_PITCH
        ident_w = p.measure('X' * int(row['ident_col_chars']))
        ident = row['ident_display']
        p.text(x0 + ident_w - p.measure(ident), y, ident, W_AMBER)
        p.text(x0 + ident_w + LINE_ID_DEST_GAP, y, row['dest'], W_AMBER)
        apostrophe_x = x1 - p.measure("'") + 1
        p.text(apostrophe_x, y, "'", W_AMBER)
        p.rtext(apostrophe_x - CHAR_SPACING - 1, y, row['mins'], W_AMBER)

    if loading_phase is not None:
        _draw_spinner(off, r.cols // 2, CONTENT_TOP + (r.rows - CONTENT_TOP) // 2, loading_phase, W_AMBER)

    if audio_warning:
        _overlay_audio_warning(off, renderer)

    return matrix.SwapOnVSync(off)


# --- Weather pages -------------------------------------------------------------
# Five pages per city, cycled with the button: now, details, rain 12 h, temperature
# 12 h, next 5 days. Same layout as the departure screens (constants.py): one blank
# pixel on every side, header and rule shared, content from 2 rows under the rule.
WEATHER_PAGES = 5
W_AMBER = (255, 140, 0)
# Labels / axes: redder and dimmer than W_AMBER. Separate day and night values because
# the panel runs at different brightness: by day the label needs a bigger gap to the main
# orange, at night it must stay bright enough (green at 2 PWM steps, below that it flickers).
W_DIM_DAY = (180, 65, 0)
W_DIM_NIGHT = (220, 90, 0)
W_WHITE = (165, 165, 165)
W_RAIN = (0, 190, 210)        # bars of light rain (under 0.5 mm/h), cyan to stand apart
W_RAIN_HEAVY = (30, 80, 255)  # rain amounts (text) and bars of 0.5 mm/h and more
W_CHANCE = (150, 150, 150)    # chance of rain
W_HOT = (255, 70, 30)
W_COLD = (80, 160, 255)
W_SUN = (255, 210, 0)
W_SUNSET = (120, 90, 0)
W_DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun']


class _WeatherPainter:
    """Coloured text/pixel helpers for the weather pages."""

    def __init__(self, off, renderer: Renderer, night: bool = False):
        self.off = off
        self.r = renderer
        self.dim = W_DIM_NIGHT if night else W_DIM_DAY

    def px(self, x: int, y: int, col: Tuple[int, int, int]) -> None:
        if 0 <= x < self.r.cols and 0 <= y < self.r.rows:
            self.off.SetPixel(x, y, *col)

    def measure(self, text: str, scale: int = 1) -> int:
        return self.r.measure(text) * scale

    def text(self, x: int, y: int, text: str, col: Tuple[int, int, int], scale: int = 1) -> int:
        cur = x
        for i, ch in enumerate(text):
            bmp = BITMAP.get(ch, BITMAP[' '])
            w = self.r.glyph_width(ch)
            dy0 = 2 if ch in DESCENDERS else (1 if ch == ',' else 0)
            for dy, brow in enumerate(bmp):
                for dx, bit in enumerate(brow[:w]):
                    if bit:
                        for sy in range(scale):
                            for sx in range(scale):
                                self.px(cur + dx * scale + sx, y + (dy + dy0) * scale + sy, col)
            cur += w * scale
            if i != len(text) - 1:
                cur += CHAR_SPACING * scale
        return cur - x

    def rtext(self, x_right: int, y: int, text: str, col: Tuple[int, int, int]) -> int:
        """Right-aligned: the last lit column is x_right. Returns the left x."""
        x = x_right - self.measure(text) + 1
        self.text(x, y, text, col)
        return x

    def tiny_w(self, text: str) -> int:
        return sum(len(TINY_FONT.get(ch, TINY_FONT[' '])[0]) + 1 for ch in text) - 1 if text else 0

    def tiny(self, x: int, y: int, text: str, col: Tuple[int, int, int]) -> None:
        cur = x
        for ch in text:
            g = TINY_FONT.get(ch, TINY_FONT[' '])
            for dy, row in enumerate(g):
                for dx, bit in enumerate(row):
                    if bit == '1':
                        self.px(cur + dx, y + dy, col)
            cur += len(g[0]) + 1

    def icon(self, x0: int, y0: int, kind: str) -> None:
        bmp = WEATHER_ICONS.get(kind) or WEATHER_ICONS['cloudy']
        for yy, row in enumerate(bmp):
            for xx, ch in enumerate(row[:ICON_SIZE]):
                col = ICON_COLORS.get(ch)
                if col:
                    self.px(x0 + xx, y0 + yy, col)


# --- Direct trains table --------------------------------------------------------
# For a stop screen with a destination: the next direct trains as a small timetable
# (train, scheduled departure + delay, platform) under a dim column-header row.
TRAIN_ROWS = 4         # per page
TRAIN_PAGES = 2
TRAIN_COL_DEP = 34     # x of the departure column
TRAIN_HEAD_Y = CONTENT_TOP   # column-header row
TRAIN_ROW0_Y = 25      # first train row (2 blank rows under the 'p' of 'Departure')
TRAIN_PITCH = 10       # rows at 25, 35, 45, 55


def draw_train_frame(off, matrix, renderer: Renderer, rows: List[Dict[str, Any]], header_text: str,
                     now_text: Optional[str] = None, audio_warning: bool = False,
                     loading_phase: Optional[int] = None, night: bool = False, page: int = 0, pages: int = 1):
    """Draw the direct-trains table (rows from fetch_departures.fetch_direct_trains).

    Delays are shown in brackets after the scheduled time, a changed platform in red.
    """
    off.Fill(0, 0, 0)
    p = _WeatherPainter(off, renderer, night)
    X0, X1 = BOARD_MARGIN, content_x1(renderer)
    now_txt = now_text if now_text is not None else datetime.now().strftime('%H:%M')
    _draw_header(p, header_text, now_txt, pages, page, dots=loading_phase is None)

    gleis_w = p.measure('Gleis')
    gleis_cx = X1 - gleis_w // 2            # platforms centred under 'Gleis'
    if loading_phase is not None:
        _draw_spinner(off, renderer.cols // 2, CONTENT_TOP + (renderer.rows - CONTENT_TOP) // 2, loading_phase, W_AMBER)
    else:
        p.text(X0, TRAIN_HEAD_Y, 'Train', p.dim)
        p.text(TRAIN_COL_DEP, TRAIN_HEAD_Y, 'Departure', p.dim)
        p.rtext(X1, TRAIN_HEAD_Y, 'Gleis', p.dim)
        if not rows:
            p.text(X0, TRAIN_ROW0_Y, 'No direct trains', p.dim)
        for i, row in enumerate(rows[:TRAIN_ROWS]):
            y = TRAIN_ROW0_Y + i * TRAIN_PITCH
            p.text(X0, y, str(row.get('line', '')), W_AMBER)
            x = TRAIN_COL_DEP + p.text(TRAIN_COL_DEP, y, str(row.get('dep', '')), W_AMBER)
            delay = int(row.get('delay') or 0)
            if delay > 0:
                p.text(x + 4, y, f"(+{delay})", W_HOT)
            plat = str(row.get('plat') or '-')
            p.text(gleis_cx - (p.measure(plat) - 1) // 2, y, plat, W_HOT if row.get('plat_changed') else W_AMBER)

    if audio_warning:
        _overlay_audio_warning(off, renderer)
    return matrix.SwapOnVSync(off)


# --- Home screen ----------------------------------------------------------------------
# Everything at a glance: date and clock, the current weather of one city with the rain
# of the next 6 hours, and the next departures from one stop in each direction.
HOME_RAIN_X0 = 70       # rain block: label/amount on top, 6 hourly chance cells under it
HOME_DEP_Y = (38, 50)   # the two direction rows


def home_directions(rows: List[Dict[str, Any]], n: int = 2, per: int = 2) -> List[List[Dict[str, Any]]]:
    """Group departures (sorted by time) by line + destination, in order of the first
    departure: the next `per` departures of the first `n` directions."""
    groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    for r in rows:
        key = ((r.get('category') or '') + (r.get('number') or ''), r.get('dest') or '')
        if key not in groups and len(groups) >= n:
            continue
        groups.setdefault(key, [])
        if len(groups[key]) < per:
            groups[key].append(r)
    return list(groups.values())


def draw_home_frame(off, matrix, renderer: Renderer, rows: List[Dict[str, Any]], origin: str,
                    weather: Optional[WeatherData], now_text: Optional[str] = None, audio_warning: bool = False,
                    loading_phase: Optional[int] = None, now: Optional[datetime] = None, night: bool = False):
    """Draw the home screen (rows: departures from `origin`, sorted by time)."""
    off.Fill(0, 0, 0)
    r = renderer
    p = _WeatherPainter(off, r, night)
    now = now or datetime.now()
    X0, X1 = BOARD_MARGIN, content_x1(r)
    date_txt = f"{W_DAY_NAMES[now.weekday()]} {now.day}.{now.month}."   # Sun 20.12.
    _draw_header(p, date_txt, now_text if now_text is not None else now.strftime('%H:%M'))

    # Weather: icon, temperature at double size, rain over the next 6 hours
    w = weather or WeatherData()
    p.icon(X0, CONTENT_TOP, w.get('kind') or 'cloudy')
    p.text(X0 + ICON_SIZE + 4, CONTENT_TOP, _deg(w.get('now_temp')), W_AMBER, scale=2)
    hours = hours_from(weather, now, 6)
    p.text(HOME_RAIN_X0, CONTENT_TOP, 'Rain', p.dim)
    if hours:
        mm = sum(h[1] for h in hours)
        probs = [h[2] or 0 for h in hours]
        if mm < 0.05 and max(probs) < 20:
            p.rtext(X1, CONTENT_TOP, 'dry', W_AMBER)
        else:
            p.rtext(X1, CONTENT_TOP, f"{mm:.1f}mm", W_RAIN_HEAVY)
        base = CONTENT_TOP + ICON_SIZE - 1            # baseline level with the icon's bottom row
        pitch = (X1 - HOME_RAIN_X0 + 1 + 3) // 6      # 10: cells 7 wide, 3 apart
        for k, h in enumerate(hours[:6]):
            x0 = HOME_RAIN_X0 + k * pitch
            hgt = round((h[2] or 0) / 100 * 5)
            for x in range(x0, x0 + pitch - 3):
                p.px(x, base, p.dim)
                for y in range(base - hgt, base):
                    p.px(x, y, W_CHANCE)
    else:
        p.rtext(X1, CONTENT_TOP, '--', W_RAIN_HEAVY)

    # Dotted separator, then one row per direction: line, destination, next two departures
    for x in range(X0, X1 + 1, 2):
        p.px(x, 33, p.dim)
    if loading_phase is not None and not rows:
        _draw_spinner(off, r.cols // 2, 47, loading_phase, W_AMBER)
    else:
        t_w = p.measure("88'")
        col2 = X1                                    # right edge of the second departure
        col1 = X1 - t_w - 6                          # right edge of the first one
        for y, group in zip(HOME_DEP_Y, home_directions(rows)):
            ident, ident_chars, dest = r.ident_and_dest(group[0], origin)
            ident_w = p.measure('X' * ident_chars)
            p.text(X0 + ident_w - p.measure(ident), y, ident, W_AMBER)
            dx = X0 + ident_w + LINE_ID_DEST_GAP
            while dest and dx + p.measure(dest) > col1 - t_w - 4:
                dest = dest[:-1]
            p.text(dx, y, dest.rstrip(), W_AMBER)
            for right, dep, col in zip((col1, col2), group, (W_AMBER, p.dim)):
                ax = right - p.measure("'") + 1
                p.text(ax, y, "'", col)
                p.rtext(ax - CHAR_SPACING - 1, y, str(int(dep.get('mins') or 0)), col)

    if audio_warning:
        _overlay_audio_warning(off, renderer)
    return matrix.SwapOnVSync(off)


def _deg(v: Optional[int]) -> str:
    return f"{v}°" if v is not None else "--°"


def _num_or_dash(v: Optional[int]) -> str:
    return str(v) if v is not None else "--"


def draw_weather_frame(off, matrix, renderer: Renderer, header_text: str, weather: Optional[WeatherData], now_text: Optional[str] = None, audio_warning: bool = False,
                       loading_phase: Optional[int] = None, page: int = 0, now: Optional[datetime] = None,
                       night: bool = False):
    """Draw one of the WEATHER_PAGES weather pages for a city.

    loading_phase: when not None, draw only the header and a loading spinner
                   (this animation step) instead of the weather content.
    page:          0 now, 1 details, 2 rain next 12 h, 3 temperature next 12 h, 4 next 5 days.
    night:         night brightness is active (picks the label colour).
    """
    off.Fill(0, 0, 0)
    r = renderer
    p = _WeatherPainter(off, r, night)
    now = now or datetime.now()
    page = page % WEATHER_PAGES

    TOP = CONTENT_TOP                      # 14
    X0, X1 = BOARD_MARGIN, content_x1(r)   # 1..126
    YMAX = r.rows - 1 - BOARD_MARGIN       # 62: last content row

    now_txt = now_text if now_text is not None else now.strftime('%H:%M')
    _draw_header(p, header_text, now_txt, WEATHER_PAGES, page, dots=loading_phase is None)

    if loading_phase is not None:
        _draw_spinner(off, r.cols // 2, TOP + (r.rows - TOP) // 2, loading_phase, W_AMBER)
        if audio_warning:
            _overlay_audio_warning(off, renderer)
        return matrix.SwapOnVSync(off)

    w = weather or WeatherData()
    today_list = days_from(weather, now.date(), 1)
    today = today_list[0] if today_list else {}

    if page == 0:
        _weather_page_now(p, w, today, hours_from(weather, now, 6), X0, X1, TOP, YMAX)
    elif page == 1:
        _weather_page_details(p, w, today, X0, X1, TOP, now)
    elif page == 2:
        _weather_page_rain(p, hours_from(weather, now, 12), X0, X1, TOP)
    elif page == 3:
        _weather_page_temp(p, hours_from(weather, now, 12), days_from(weather, now.date() - timedelta(days=1), 3), X0, X1, TOP)
    else:
        _weather_page_days(p, days_from(weather, now.date(), 5), X0, TOP)

    if audio_warning:
        _overlay_audio_warning(off, renderer)
    return matrix.SwapOnVSync(off)


def _weather_page_now(p: _WeatherPainter, w: WeatherData, today: Dict[str, Any], hours, X0: int, X1: int, TOP: int, YMAX: int) -> None:
    # Icon and the current temperature at double size
    p.icon(X0, TOP, w.get('kind') or 'cloudy')
    p.text(X0 + ICON_SIZE + 4, TOP, _deg(w.get('now_temp')), W_AMBER, scale=2)
    # Right column: labels left-aligned, values right-aligned
    rx = 66
    wind = w.get('wind')
    wind_txt = f"{wind} {w.get('wind_dir') or ''}".strip() if wind is not None else "--"
    for i, (label, value) in enumerate((('Feels', _deg(w.get('app_temp'))),
                                        ('Wind', wind_txt),
                                        ('Gust', _num_or_dash(w.get('gust'))))):
        y = TOP + i * (CHAR_H + 2)
        p.text(rx, y, label, p.dim)
        p.rtext(X1, y, value, W_AMBER)
    # High / low under the icon, on the Gust row
    y = TOP + 2 * (CHAR_H + 2)
    x = X0 + p.text(X0, y, 'H', p.dim) + 2
    x += p.text(x, y, _deg(today.get('tmax')), W_HOT) + 6
    x += p.text(x, y, 'L', p.dim) + 2
    p.text(x, y, _deg(today.get('tmin')), W_COLD)
    # Rain over the next 6 hours: total amount and the highest hourly chance
    y = TOP + 28
    p.text(X0, y, 'Rain 6h', p.dim)
    if hours:
        mm = sum(h[1] for h in hours)
        probs = [h[2] for h in hours if h[2] is not None]
        p.text(X0 + 43, y, f"{mm:.1f}mm", W_RAIN_HEAVY)
        if probs:
            p.rtext(X1, y, f"{round(max(probs))}%", W_CHANCE)
    else:
        p.text(X0 + 43, y, '--', W_RAIN_HEAVY)
    # Strip: one cell per hour of those 6 hours, height = chance of rain; the cells
    # spread over the full width (gaps of 3-4 px)
    for k, h in enumerate(hours[:6]):
        x0 = X0 + round(k * (X1 - X0 + 1 - 18) / 5)
        hgt = round((h[2] or 0) / 100 * 7)
        for x in range(x0, x0 + 18):
            p.px(x, YMAX, p.dim)
            for yy in range(YMAX - hgt, YMAX):
                p.px(x, yy, W_CHANCE)


W_MOON_DARK = (100, 100, 100)  # unlit part of the moon (dimmest grey that stays steady at night)


def _draw_moon(p: _WeatherPainter, x0: int, y0: int, age: float) -> None:
    """7x7 moon at (x0, y0) for a moon `age` days after new moon: lit from the right
    while waxing, from the left while waning (as seen from the northern hemisphere)."""
    theta = 2 * math.pi * age / SYNODIC_DAYS
    R = 3.5
    for yy in range(7):
        for xx in range(7):
            dx, dy = xx - 3, yy - 3
            if dx * dx + dy * dy > R * R:
                continue
            half = math.sqrt(max(0.0, R * R - dy * dy))      # half-width of this row
            term = half * math.cos(theta)                     # terminator position
            lit = dx >= term if theta < math.pi else dx <= -term   # pixel centre on the lit side
            p.px(x0 + xx, y0 + yy, ICON_COLORS['m'] if lit else W_MOON_DARK)


def _weather_page_details(p: _WeatherPainter, w: WeatherData, today: Dict[str, Any], X0: int, X1: int, TOP: int,
                          now: Optional[datetime] = None) -> None:
    def hhmm(t: Optional[datetime]) -> str:
        return t.strftime('%H:%M') if t else '--:--'
    p.text(X0, TOP, 'Sun', p.dim)
    x = X0 + 24
    x += p.text(x, TOP, hhmm(today.get('sunrise')), W_SUN) + 3
    x += p.text(x, TOP, '→', p.dim) + 3
    p.text(x, TOP, hhmm(today.get('sunset')), W_SUN)
    rh = w.get('rh')
    sun_h = today.get('sunshine_h')
    rows = [(('Hum', f"{rh}%" if rh is not None else '--'), ('Dew', _deg(w.get('dew')))),
            (('Press', _num_or_dash(w.get('pressure'))), ('UV', _num_or_dash(today.get('uv')))),
            (('Sunny', f"{sun_h:.1f}h" if sun_h is not None else '--'), ('Air', aqi_word(w.get('aqi'))))]
    pollen = w.get('pollen')
    rows.append((('Moon', ''), (pollen[0], POLLEN_WORDS[pollen[1]]) if pollen else ('Pollen', '--')))
    for i, ((l1, v1), (l2, v2)) in enumerate(rows):
        y = TOP + 10 * (i + 1)
        p.text(X0, y, l1, p.dim)
        p.rtext(60, y, v1, W_AMBER)
        p.text(68, y, l2, p.dim)
        p.rtext(X1, y, v2, W_AMBER)
    # Moon row: phase picture and how much of it is lit
    age, lit = moon_phase(now.timestamp() if now else None)
    y = TOP + 10 * len(rows)
    x = p.rtext(60, y, f"{round(lit * 100)}%", W_AMBER)
    _draw_moon(p, x - 4 - 7, y, age)


# The two 12-hour graphs share one x layout, so the hour axis does not move when paging
# between them: 12 columns 7 px wide, 10 px apart, 7..123. Centred within a pixel or two:
# the rain graph with its scale digit on the left (2..4), the temperature graph on its own.
GRAPH_PITCH = 10
GRAPH_X0 = 7
GRAPH_LABEL_Y = 58     # hour labels 58..62, on the bottom content row


def _hour_labels(p: _WeatherPainter, hours, gx0: int) -> None:
    for k, h in enumerate(hours):
        if h[0].hour % 3 == 0:
            lbl = f"{h[0].hour:02d}"
            p.tiny(gx0 + k * GRAPH_PITCH + 3 - (p.tiny_w(lbl) - 1) // 2, GRAPH_LABEL_Y, lbl, p.dim)


def _weather_page_rain(p: _WeatherPainter, hours, X0: int, X1: int, TOP: int) -> None:
    tot = sum(h[1] for h in hours)
    probs = [h[2] for h in hours if h[2] is not None]
    x = X0 + p.text(X0, TOP, f"{tot:.1f}mm" if hours else '--', W_RAIN_HEAVY) + 4
    p.text(x, TOP, '12h', p.dim)
    if probs:
        x = p.rtext(X1, TOP, f"{round(max(probs))}%", W_CHANCE)
        p.rtext(x - 5, TOP, 'max', p.dim)
    if not hours:
        return
    label_y, base = TOP + 10, TOP + 34       # scale label 24..28, bars up to 48, baseline 49, chance 51..55
    gtop = label_y + TINY_H // 2              # dotted scale line through the label's middle row (26)
    # Scale: wettest hour rounded up to a whole mm, at least 1 mm (drizzle stays small) and
    # at most 9 mm (one digit fits left of the bars; heavier hours reach the top line)
    mx = min(9, max(1, math.ceil(max(h[1] for h in hours))))
    lab = str(mx)
    gx0 = GRAPH_X0
    p.tiny(gx0 - 2 - p.tiny_w(lab), label_y, lab, W_RAIN_HEAVY)
    p.tiny(gx0 - 2 - p.tiny_w('0'), base + 1 - TINY_H // 2, '0', p.dim)   # centred on the baseline
    for x in range(gx0, gx0 + (len(hours) - 1) * GRAPH_PITCH + 7, 2):
        p.px(x, gtop, p.dim)                 # dotted line at the scale value
    for k, (_, mm, prob, _) in enumerate(hours):
        x0 = gx0 + k * GRAPH_PITCH
        hgt = round(min(mm, mx) / mx * (base - gtop))    # a bar at the scale value ends just under the line
        if mm > 0 and hgt == 0:
            hgt = 1
        ph = round((prob or 0) / 100 * 5)
        for x in range(x0, x0 + 7):
            for y in range(base - hgt + 1, base + 1):
                p.px(x, y, W_RAIN_HEAVY if mm >= 0.5 else W_RAIN)
            p.px(x, base + 1, p.dim)
            for y in range(base + 8 - ph, base + 8):
                p.px(x, y, W_CHANCE)
    _hour_labels(p, hours, gx0)


def _weather_page_temp(p: _WeatherPainter, hours, days, X0: int, X1: int, TOP: int) -> None:
    p.text(X0, TOP, 'Temp 12h', p.dim)
    temps = [h[3] for h in hours if h[3] is not None]
    if not temps:
        return
    tmin, tmax = min(temps), max(temps)
    hi = _deg(round(tmax))
    x = p.rtext(X1, TOP, hi, W_HOT)
    x = p.rtext(x - 5, TOP, '-', p.dim)
    p.rtext(x - 5, TOP, _deg(round(tmin)), W_COLD)
    gx0 = GRAPH_X0
    gtop, gbot = TOP + 12, TOP + 38          # dot centres 26..52
    span = max(3.0, tmax - tmin)
    lo = (tmin + tmax) / 2 - span / 2

    def ty(t: float) -> int:
        return round(gbot - (t - lo) / span * (gbot - gtop))
    # Sunrise / sunset inside the window: dotted vertical line
    start = hours[0][0]
    for d in days:
        for key, col in (('sunrise', W_SUN), ('sunset', W_SUNSET)):
            t = d.get(key)
            if t is None:
                continue
            off_h = (t - start).total_seconds() / 3600
            if 0 <= off_h < len(hours):
                x = gx0 + round(off_h * GRAPH_PITCH) + 3
                for y in range(gtop - 2, gbot + 3, 2):
                    p.px(x, y, col)
    pts = [(gx0 + k * GRAPH_PITCH + 3, ty(h[3]), h[3]) for k, h in enumerate(hours) if h[3] is not None]
    for (xa, ya, _), (xb, yb, _) in zip(pts, pts[1:]):
        n = max(abs(xb - xa), abs(yb - ya), 1)
        for i in range(n + 1):
            p.px(round(xa + (xb - xa) * i / n), round(ya + (yb - ya) * i / n), p.dim)
    for x, y, t in pts:
        # cold blue -> amber -> hot red (a straight blue-red blend looks purple)
        f = max(0.0, min(1.0, (t - lo) / span))
        a, b, f2 = (W_COLD, W_AMBER, f * 2) if f < 0.5 else (W_AMBER, W_HOT, f * 2 - 1)
        col = tuple(round(a[c] + (b[c] - a[c]) * f2) for c in range(3))
        for dx, dy in ((0, 0), (1, 0), (-1, 0), (0, 1), (0, -1)):
            p.px(x + dx, y + dy, col)
    _hour_labels(p, hours, gx0)


def _weather_page_days(p: _WeatherPainter, days, X0: int, TOP: int) -> None:
    for i, d in enumerate(days):
        cx = X0 + 12 + i * 25                 # centres 13..113, even margins
        name = W_DAY_NAMES[d['date'].weekday()]
        p.text(cx - p.measure(name) // 2, TOP, name, W_WHITE if i == 0 else W_AMBER)
        p.icon(cx - ICON_SIZE // 2, TOP + 10, d.get('kind') or 'cloudy')
        hi, lo = _num_or_dash(d.get('tmax')), _num_or_dash(d.get('tmin'))
        p.tiny(cx - p.tiny_w(hi) // 2, TOP + 28, hi, W_HOT)
        p.tiny(cx - p.tiny_w(lo) // 2, TOP + 35, lo, W_COLD)
        # whole mm; "<1mm" for a trace of rain, a dim "0" for a dry day
        mm = d.get('mm') or 0.0
        s = f"{int(mm + 0.5)}mm" if mm >= 0.5 else ('<1mm' if mm >= 0.05 else '0')
        p.tiny(cx - p.tiny_w(s) // 2, TOP + 42, s, W_RAIN_HEAVY if mm >= 0.05 else p.dim)


# Reminder rows at the bottom of the screensaver: row 0 is the bottom text row,
# row 1 the one above it, and so on. Each row has 2px descender room.
SCREENSAVER_REMINDER_PITCH = CHAR_H + 3
SCREENSAVER_SIDE_MARGIN = 3


def screensaver_bottom_reserved(n_lines: int) -> int:
    """Rows at the bottom the clock must keep clear for ``n_lines`` reminder rows
    (glyph height + 2px descender + 4px gap, plus one pitch per extra row)."""
    if n_lines <= 0:
        return 0
    return CHAR_H + 2 + 4 + (n_lines - 1) * SCREENSAVER_REMINDER_PITCH


def fit_screensaver_line(renderer: Renderer, text: str) -> str:
    """Make a reminder line fit the panel width: keep it as is if it fits, else drop
    the "Reminder: " prefix, else truncate."""
    max_w = renderer.cols - 2 * SCREENSAVER_SIDE_MARGIN
    if renderer.measure(text) <= max_w:
        return text
    prefix = "Reminder: "
    if text.startswith(prefix) and renderer.measure(text[len(prefix):]) <= max_w:
        return text[len(prefix):]
    out = []
    w = 0
    for ch in text:
        add = renderer.glyph_width(ch) + (CHAR_SPACING if out else 0)
        if w + add > max_w:
            break
        out.append(ch)
        w += add
    return ''.join(out)


def screensaver_random_pos(renderer: Renderer, now_txt: str, bottom_reserved: int = 0) -> Tuple[int, int]:
    """Return a random (x, y) that keeps the time string fully on screen with a 3px border.

    bottom_reserved: number of rows at the bottom the clock must stay out of
    (used while a reminder line occupies the bottom of the screen).
    """
    time_w = renderer.measure(now_txt)
    min_x = 3
    max_x = max(min_x, renderer.cols - time_w - 3)
    min_y = 3
    max_y = max(min_y, renderer.rows - CHAR_H - 3 - max(0, bottom_reserved))
    return (random.randint(min_x, max_x), random.randint(min_y, max_y))


def screensaver_reminder_pos(renderer: Renderer, text: str, row: int = 0) -> Tuple[int, int]:
    """Position for a reminder line: fixed text row (0 = bottom, 1 = above it, ...),
    random horizontal offset. The bottom row leaves room for a 2px descender (e.g. the
    'p' in Compost) inside the 1px board border.
    """
    text_w = renderer.measure(text)
    min_x = SCREENSAVER_SIDE_MARGIN
    max_x = max(min_x, renderer.cols - text_w - SCREENSAVER_SIDE_MARGIN)
    y = renderer.rows - CHAR_H - 2 - BOARD_MARGIN - 1 - row * SCREENSAVER_REMINDER_PITCH
    return (random.randint(min_x, max_x), max(0, y))


def draw_screensaver_frame(off, matrix, renderer: Renderer, now_text: Optional[str] = None, pos: Optional[Tuple[int, int]] = None, dim: int = 60,
                           reminders: Optional[List[Tuple[str, Tuple[int, int]]]] = None,
                           clock_color: Optional[Tuple[int, int, int]] = None,
                           reminder_color: Optional[Tuple[int, int, int]] = None):
    """Draw a minimal screensaver: the current time at the given position (or centered),
    plus optional reminder lines as (text, (x, y)) pairs (e.g. "Reminder: Compost").

    clock_color / reminder_color: explicit RGB overrides (used by the night dark mode);
    when None both use the amber derived from ``dim``.

    dim: apparent brightness 0-100 as an absolute fraction of the panel's full output.
         Pixel values are divided by the *current* hardware brightness so the screensaver
         looks the same whether the panel is in day or night mode (dim=30 at hw 60 and
         dim=30 at hw 40 draw the same light). See brightness.pwm_level for the floor
         below which the LED library renders a channel as OFF.
    """
    off.Fill(0, 0, 0)
    # Compensate for hardware brightness so dim=40 means 40% of the panel's full output,
    # not 40% of 255 further attenuated by hardware brightness (which would be ~24% effective).
    h_brightness = max(1, getattr(matrix, 'brightness', 100))
    raw_scale = max(0.0, min(100.0, dim)) / h_brightness
    scale = min(1.0, raw_scale)
    amber = (int(255 * scale), int(140 * scale), 0)
    r = renderer

    now_txt = now_text if now_text is not None else datetime.now().strftime('%H:%M')

    def glyph_width(ch: str) -> int:
        return r.glyph_width(ch)

    color = list(clock_color if clock_color is not None else amber)

    def draw_glyph(x: int, y: int, ch: str) -> None:
        bmp = BITMAP.get(ch, BITMAP[' '])
        whole_offset = 2 if ch in DESCENDERS else (1 if ch == ',' else 0)
        for dy, brow in enumerate(bmp):
            for dx, bit in enumerate(brow[:glyph_width(ch)]):
                if bit:
                    off.SetPixel(x + dx, y + dy + whole_offset, *color)

    if pos is not None:
        x, y = pos
    else:
        time_w = r.measure(now_txt)
        x = (r.cols - time_w) // 2
        y = (r.rows - CHAR_H) // 2

    def draw_text(x0: int, y0: int, text: str) -> None:
        cur = x0
        for i, ch in enumerate(text):
            draw_glyph(cur, y0, ch)
            cur += glyph_width(ch)
            if i != len(text) - 1:
                cur += CHAR_SPACING

    draw_text(x, y, now_txt)

    color[:] = reminder_color if reminder_color is not None else (clock_color if clock_color is not None else amber)
    for rtxt, (rx, ry) in (reminders or []):
        draw_text(rx, ry, _normalize_for_display(rtxt))

    return matrix.SwapOnVSync(off)


def _normalize_for_display(text: str) -> str:
    """Map characters not in the font to their closest renderable equivalent.

    1. If the character is already in the font, keep it.
    2. Try NFD decomposition (strips diacritics): u\u0301->u, e\u0301->e, etc.
    3. Try the opposite case as a last resort.
    4. Skip characters that still can't be mapped.
    """
    result = []
    for ch in text:
        if ch in BITMAP:
            result.append(ch)
            continue
        # NFD strips combining diacritical marks (U+0300-U+036F)
        nfd = unicodedata.normalize('NFD', ch)
        base = nfd[0]
        if base in BITMAP:
            result.append(base)
            continue
        alt = base.upper() if base.islower() else base.lower()
        if alt in BITMAP:
            result.append(alt)
            continue
        # Unknown - skip silently
    return ''.join(result)


def draw_telegram_frame(off, matrix, renderer: Renderer, message: str):
    """Draw a Telegram message overlay with word-wrap, no header."""
    off.Fill(0, 0, 0)
    amber = (255, 140, 0)
    r = renderer

    MSG_START_Y = 3
    inner_width = r.cols - 6

    def glyph_width(ch: str) -> int:
        return r.glyph_width(ch)

    def draw_glyph(x: int, y: int, ch: str) -> None:
        bmp = BITMAP.get(ch, BITMAP[' '])
        whole_offset = 2 if ch in DESCENDERS else (1 if ch == ',' else 0)
        for dy, brow in enumerate(bmp):
            for dx, bit in enumerate(brow[:glyph_width(ch)]):
                if bit:
                    off.SetPixel(x + dx, y + dy + whole_offset, *amber)

    def draw_text(x: int, y: int, text: str) -> None:
        cur = x
        for i, ch in enumerate(text):
            draw_glyph(cur, y, ch)
            cur += glyph_width(ch)
            if i != len(text) - 1:
                cur += CHAR_SPACING

    def wrap(text: str, max_w: int) -> List[str]:
        lines: List[str] = []
        current = ''
        for word in text.split():
            candidate = (current + ' ' + word).strip()
            if r.measure(candidate) <= max_w:
                current = candidate
            else:
                if current:
                    lines.append(current)
                if r.measure(word) > max_w:
                    partial = ''
                    for ch in word:
                        if r.measure(partial + ch) > max_w:
                            break
                        partial += ch
                    current = partial
                else:
                    current = word
        if current:
            lines.append(current)
        return lines

    line_height = CHAR_H + LINE_SPACING
    available = r.rows - MSG_START_Y - 3
    max_lines = available // line_height
    if available - max_lines * line_height >= CHAR_H + 1:
        max_lines += 1

    normalized = _normalize_for_display(message)
    for i, line in enumerate(wrap(normalized, inner_width)[:max_lines]):
        draw_text(3, MSG_START_Y + i * line_height, line)

    return matrix.SwapOnVSync(off)


def draw_shutdown_frame(off, matrix, renderer: Renderer, progress: float, halting: bool = False):
    """Draw a centered 'Shutting down' message with a hold-progress bar.

    ``progress`` is clamped to [0.0, 1.0]; the bar fills as the button is held.
    When ``halting=True`` (poweroff already triggered), text reads 'Goodbye'
    and the bar is full so the user gets clear feedback before the panel dies.
    """
    off.Fill(0, 0, 0)
    _, draw_text, measure = make_draw_helpers(off, renderer)
    line_h = CHAR_H + LINE_SPACING

    title = _normalize_for_display("Goodbye" if halting else "Shutting down")
    sub = _normalize_for_display("hold to power off" if not halting else "Unplug when dark")

    title_x = max(BOARD_MARGIN, (renderer.cols - measure(title)) // 2)
    sub_x = max(BOARD_MARGIN, (renderer.cols - measure(sub)) // 2)

    text_block_h = CHAR_H + line_h
    bar_h = 4
    gap = 4
    total_h = text_block_h + gap + bar_h
    y0 = max(BOARD_MARGIN, (renderer.rows - total_h) // 2)

    draw_text(title_x, y0, title)
    draw_text(sub_x, y0 + line_h, sub)

    bar_y = y0 + text_block_h + gap
    bar_w = renderer.cols - 2 * (BOARD_MARGIN + 2)
    bar_x = BOARD_MARGIN + 2
    p = max(0.0, min(1.0, progress))
    filled = int(round(bar_w * p))
    # Outline
    for x in range(bar_w):
        off.SetPixel(bar_x + x, bar_y, 80, 40, 0)
        off.SetPixel(bar_x + x, bar_y + bar_h - 1, 80, 40, 0)
    for y in range(bar_h):
        off.SetPixel(bar_x, bar_y + y, 80, 40, 0)
        off.SetPixel(bar_x + bar_w - 1, bar_y + y, 80, 40, 0)
    # Fill
    for x in range(filled):
        for y in range(1, bar_h - 1):
            off.SetPixel(bar_x + x, bar_y + y, 255, 140, 0)

    return matrix.SwapOnVSync(off)


# --- Board menu (hold the button) --------------------------------------------------
MENU_PITCH = 12


def _menu_list(p: '_WeatherPainter', items: List[str], selection: int, y0: int = CONTENT_TOP) -> None:
    """Menu entries one per row: the selected one amber with a '>' marker, others dim."""
    for i, item in enumerate(items):
        y = y0 + i * MENU_PITCH
        if i == selection:
            p.text(BOARD_MARGIN, y, '>', W_AMBER)
        p.text(BOARD_MARGIN + 9, y, item, W_AMBER if i == selection else p.dim)


def draw_board_menu_frame(off, matrix, renderer: Renderer, title: str, items: List[str], selection: int,
                          now_text: Optional[str] = None, night: bool = False):
    """A list menu under the usual header (main menu, shut-down confirmation)."""
    off.Fill(0, 0, 0)
    p = _WeatherPainter(off, renderer, night)
    _draw_header(p, title, now_text if now_text is not None else datetime.now().strftime('%H:%M'))
    _menu_list(p, items, selection)
    return matrix.SwapOnVSync(off)


def draw_brightness_frame(off, matrix, renderer: Renderer, level: int, levels: int,
                          now_text: Optional[str] = None, night: bool = False):
    """Brightness setting: one segment per level, lit up to the current one."""
    off.Fill(0, 0, 0)
    p = _WeatherPainter(off, renderer, night)
    _draw_header(p, 'Brightness', now_text if now_text is not None else datetime.now().strftime('%H:%M'))
    x0, x1 = BOARD_MARGIN, content_x1(renderer)
    gap = 4
    seg_w = (x1 - x0 + 1 - gap * (levels - 1)) // levels
    left = x0 + (x1 - x0 + 1 - (seg_w * levels + gap * (levels - 1))) // 2
    for i in range(levels):
        sx = left + i * (seg_w + gap)
        for yy in range(CONTENT_TOP, CONTENT_TOP + 10):
            for xx in range(sx, sx + seg_w):
                edge = yy in (CONTENT_TOP, CONTENT_TOP + 9) or xx in (sx, sx + seg_w - 1)
                if i < level:
                    p.px(xx, yy, W_AMBER)
                elif edge:
                    p.px(xx, yy, p.dim)
    for i, hint in enumerate(('Turn to adjust', 'Press when done')):
        p.text((renderer.cols - p.measure(hint)) // 2, CONTENT_TOP + 18 + i * MENU_PITCH, hint, p.dim)
    return matrix.SwapOnVSync(off)


def draw_menu_frame(off, matrix, renderer: Renderer, game_list: List[str], selection: int):
    """Draw the game selection menu."""
    off.Fill(0, 0, 0)
    draw_glyph, draw_text, measure = make_draw_helpers(off, renderer)
    line_h = CHAR_H + LINE_SPACING
    cx = lambda t: max(BOARD_MARGIN, (renderer.cols - measure(t)) // 2)
    y = BOARD_MARGIN + 4

    header = "Choose game:"
    draw_text(cx(header), y, header)
    y += line_h + 4

    for i, game_name in enumerate(game_list):
        prefix = "> " if i == selection else "  "
        text = _normalize_for_display(prefix + game_name)
        draw_text(cx(text), y, text)
        y += line_h
        if y + CHAR_H > renderer.rows - BOARD_MARGIN:
            break

    return matrix.SwapOnVSync(off)


_MAX_VISIBLE_USERNAMES = 6


def draw_username_frame(off, matrix, renderer: Renderer,
                        username_list: List[str], selection: int, scroll_offset: int):
    """Draw the username selection screen."""
    off.Fill(0, 0, 0)
    draw_glyph, draw_text, measure = make_draw_helpers(off, renderer)
    line_h = CHAR_H + LINE_SPACING
    cx = lambda t: max(BOARD_MARGIN, (renderer.cols - measure(t)) // 2)
    HEADER_Y = 4
    ENTRIES_START = 16  # HEADER_Y + CHAR_H + 5px gap

    header = "Player:"
    draw_text(cx(header), HEADER_Y, header)

    if not username_list:
        hint1 = "Text bot to"
        hint2 = "add names"
        draw_text(cx(hint1), ENTRIES_START, hint1)
        draw_text(cx(hint2), ENTRIES_START + line_h, hint2)
        return matrix.SwapOnVSync(off)

    visible = username_list[scroll_offset: scroll_offset + _MAX_VISIBLE_USERNAMES]
    for i, name in enumerate(visible):
        abs_idx = scroll_offset + i
        prefix = "> " if abs_idx == selection else "  "
        text = _normalize_for_display(prefix + name)
        draw_text(cx(text), ENTRIES_START + i * line_h, text)

    # Scroll indicators at right edge
    if scroll_offset > 0:
        draw_text(renderer.cols - 6, ENTRIES_START, "^")
    if scroll_offset + _MAX_VISIBLE_USERNAMES < len(username_list):
        draw_text(renderer.cols - 6, ENTRIES_START + (_MAX_VISIBLE_USERNAMES - 1) * line_h, "v")

    return matrix.SwapOnVSync(off)


def _start_telegram_poller(token: str, allowed_chat_ids: str, msg_queue: 'queue.Queue[str]') -> None:
    """Long-poll the Telegram Bot API in a daemon thread and push received messages to msg_queue."""
    allowed = {s.strip() for s in allowed_chat_ids.split(',') if s.strip()}
    base_url = f'https://api.telegram.org/bot{token}'
    offset = 0
    while True:
        try:
            resp = requests.get(
                f'{base_url}/getUpdates',
                params={'timeout': 25, 'offset': offset},
                timeout=30,
            )
            resp.raise_for_status()
            data = resp.json()
            if not data.get('ok'):
                time.sleep(5)
                continue
            for update in data.get('result', []):
                offset = update['update_id'] + 1
                msg = update.get('message') or update.get('channel_post')
                if msg is None:
                    continue
                text = (msg.get('text') or '').strip()
                if not text:
                    continue
                chat_id = str(msg.get('chat', {}).get('id', ''))
                if allowed and chat_id not in allowed:
                    print(f'[telegram] ignoring message from chat {chat_id}', file=sys.stderr)
                    continue
                print(f'[telegram] message from {chat_id}: {text!r}', file=sys.stderr)
                # "!reminder ..." commands set/clear the custom screensaver reminder and
                # are answered here instead of being shown on the board.
                reply = handle_reminder_command(text)
                if reply is not None:
                    print(f'[telegram] reminder command -> {reply!r}', file=sys.stderr)
                    try:
                        requests.post(f'{base_url}/sendMessage',
                                      json={'chat_id': chat_id, 'text': reply}, timeout=10)
                    except Exception as se:  # noqa: BLE001
                        print(f'[telegram] reply failed: {se}', file=sys.stderr)
                    continue
                try:
                    msg_queue.put_nowait(text)
                except queue.Full:
                    pass
        except Exception as e:  # noqa: BLE001
            print(f'[telegram] polling error: {e}', file=sys.stderr)
            time.sleep(5)
