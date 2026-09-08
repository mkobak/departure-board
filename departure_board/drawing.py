"""All draw_* functions for the RGB LED matrix (except game-specific ones)."""
from __future__ import annotations

import queue
import random
import sys
import time
import unicodedata
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import requests

import fetch_departures as fd

from .font import ADV_WIDTH, BITMAP, CHAR_H, CHAR_SPACING, CHAR_W, DESCENDERS, LINE_SPACING
from .constants import BOARD_MARGIN, DEST_MINS_GAP, LINE_ID_DEST_GAP, RIGHT_MARGIN
from .renderer import Renderer, make_draw_helpers
from .weather import ICON_SIZE, WEATHER_ICONS, WeatherData, precip_summary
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


def draw_frame(off, matrix, renderer: Renderer, rows: List[Dict[str, Any]], header_text: str, city_reference: str, now_text: Optional[str] = None, audio_warning: bool = False,
               loading_phase: Optional[int] = None):
    """Draw a complete departure frame.

    off: off-screen canvas (re-used each frame)
    rows: departures (empty => blank list area)
    header_text: text to render in the header (e.g., "Basel SBB -> Zurich HB")
    city_reference: station name used for same-city destination stripping
    loading_phase: when not None, draw a loading spinner (this animation step)
                   centred in the list area (used while waiting for data)
    """
    # Clear quickly using Fill (avoid per-pixel loops that cost CPU and can stutter PWM thread)
    off.Fill(0, 0, 0)
    amber = (255, 140, 0)

    r = renderer

    # Layout constants:
    HEADER_BASELINE_Y = 2
    RULE_Y = HEADER_BASELINE_Y + CHAR_H + 3  # 2 + 7 + 3 = 12
    DEPARTURES_START_Y = RULE_Y + 1 + 4      # 12 + 1 + 4 = 17
    cap = r.rows_capacity(DEPARTURES_START_Y)
    prepared = r.prepare_rows(rows, city_reference, cap)

    # Drawing helpers --------------------------------------------------
    def glyph_width(ch: str) -> int:
        return r.glyph_width(ch)

    def draw_glyph(x: int, y: int, ch: str):
        bmp = BITMAP.get(ch, BITMAP[' '])
        # Descender whole glyph downward shift per demo for specific chars
        whole_offset = 2 if ch in DESCENDERS else (1 if ch == ',' else 0)
        for dy, brow in enumerate(bmp):
            for dx, bit in enumerate(brow[:glyph_width(ch)]):
                if bit:
                    off.SetPixel(x+dx, y+dy+whole_offset, *amber)

    def measure(text: str) -> int:
        return r.measure(text)

    def draw_text(x: int, y: int, text: str):
        cur = x
        for i, ch in enumerate(text):
            draw_glyph(cur, y, ch)
            cur += glyph_width(ch)
            if i != len(text) - 1:
                cur += CHAR_SPACING
        return cur - x

    # Header: time right, stop name left truncated, 1px padding on each side.
    now_txt = now_text if now_text is not None else datetime.now().strftime('%H:%M')
    inner_left = BOARD_MARGIN + 1
    # Header-specific left margin for stop name: 3px from the edge (includes 1px border + 2px padding)
    header_left = BOARD_MARGIN + 2
    inner_right = r.cols - BOARD_MARGIN - 1  # last drawable column inside header margin
    inner_width = r.cols - 2 * BOARD_MARGIN - 1
    time_w = measure(now_txt)
    # leave 1px gap before inner_right
    time_x = inner_right - time_w  # already leaves gap since inner_right not drawn on
    # Determine stop name similarly to demo logic
    station_city = fd._station_city(city_reference)
    # Derive a display-friendly header: if it contains a comma, prefer the part after the comma
    display_header = header_text.strip()
    if ',' in display_header:
        parts = [p.strip() for p in display_header.split(',')]
        if len(parts) >= 2:
            stop_name = parts[1] or parts[0]
        else:
            stop_name = parts[0]
    else:
        stop_name = display_header
    if station_city and stop_name.lower() == station_city.lower():
        alts = [p.strip() for p in header_text.split(',') if p.strip().lower() != station_city.lower()]
        if alts:
            stop_name = alts[-1]

    # Truncate stop name to fit before time with at least 1px spacing
    # Use header_left to achieve a 3px left margin (vs. 1px general board margin)
    available_w = time_x - header_left - CHAR_SPACING
    if available_w < 0:
        available_w = 0

    def truncate(text: str, max_w: int) -> str:
        acc = []
        cur = 0
        for ch in text:
            w = glyph_width(ch)
            add = w if not acc else CHAR_SPACING + w
            if cur + add > max_w:
                break
            acc.append(ch)
            cur += add
        return ''.join(acc)

    stop_name = truncate(stop_name, available_w)

    header_baseline = HEADER_BASELINE_Y
    # Draw stop name with 3px left margin
    draw_text(header_left, header_baseline, stop_name)
    draw_text(time_x, header_baseline, now_txt)

    # Rule line
    rule_y = RULE_Y
    for x in range(0, r.cols):  # full-width line (ignores horizontal margins)
        off.SetPixel(x, rule_y, *amber)

    # Departure rows start at:
    rows_start_y = DEPARTURES_START_Y
    line_height = CHAR_H + LINE_SPACING
    for idx, row in enumerate(prepared):
        y = rows_start_y + idx * line_height
        ident_col_chars = int(row['ident_col_chars'])
        ident_w = measure('X' * ident_col_chars)
        ident = row['ident_display']
        # Right-align ident within the fixed column width
        pad = max(0, ident_w - measure(ident))
        draw_text(inner_left + pad, y, ident)
        dest_start_x = inner_left + ident_w + LINE_ID_DEST_GAP
        draw_text(dest_start_x, y, row['dest'])
        mins = row['mins']
        digits_w = measure(mins)
        apostrophe_w = glyph_width("'")
        total_minutes_w = digits_w + CHAR_SPACING + apostrophe_w + RIGHT_MARGIN
        digits_start_x = inner_left + inner_width - total_minutes_w
        apostrophe_x = inner_left + inner_width - RIGHT_MARGIN - apostrophe_w
        # Draw digits
        x_cur = digits_start_x
        for i, dch in enumerate(mins):
            draw_glyph(x_cur, y, dch)
            x_cur += glyph_width(dch)
            if i != len(mins) - 1:
                x_cur += CHAR_SPACING
        # Apostrophe after spacing
        # ensure one spacing pixel exists (already accounted in total width calc)
        draw_glyph(apostrophe_x, y, "'")

    if loading_phase is not None:
        _draw_spinner(off, r.cols // 2, rows_start_y + (r.rows - rows_start_y) // 2, loading_phase, amber)

    if audio_warning:
        _overlay_audio_warning(off, renderer)

    return matrix.SwapOnVSync(off)


def draw_weather_frame(off, matrix, renderer: Renderer, header_text: str, weather: Optional[WeatherData], now_text: Optional[str] = None, audio_warning: bool = False,
                       loading_phase: Optional[int] = None):
    """Draw a weather screen with header and a simple pictogram.

    loading_phase: when not None, draw only the header and a loading spinner
                   (this animation step) instead of the weather content.
    """
    off.Fill(0, 0, 0)
    amber = (255, 140, 0)
    r = renderer

    HEADER_BASELINE_Y = 2
    RULE_Y = HEADER_BASELINE_Y + CHAR_H + 3
    CONTENT_Y = RULE_Y + 1 + 6

    def glyph_width(ch: str) -> int:
        return r.glyph_width(ch)

    def draw_glyph(x: int, y: int, ch: str):
        bmp = BITMAP.get(ch, BITMAP[' '])
        whole_offset = 2 if ch in DESCENDERS else (1 if ch == ',' else 0)
        for dy, brow in enumerate(bmp):
            for dx, bit in enumerate(brow[:glyph_width(ch)]):
                if bit:
                    off.SetPixel(x+dx, y+dy+whole_offset, *amber)

    def measure(text: str) -> int:
        return r.measure(text)

    def draw_text(x: int, y: int, text: str):
        cur = x
        for i, ch in enumerate(text):
            draw_glyph(cur, y, ch)
            cur += glyph_width(ch)
            if i != len(text) - 1:
                cur += CHAR_SPACING
        return cur - x

    def truncate(text: str, max_w: int) -> str:
        acc = []
        cur = 0
        for ch in text:
            w = glyph_width(ch)
            add = w if not acc else CHAR_SPACING + w
            if cur + add > max_w:
                break
            acc.append(ch)
            cur += add
        return ''.join(acc)

    # Header
    now_txt = now_text if now_text is not None else datetime.now().strftime('%H:%M')
    inner_left = BOARD_MARGIN + 2
    inner_right = r.cols - BOARD_MARGIN - 1
    inner_width = r.cols - 2 * BOARD_MARGIN - 1
    time_w = measure(now_txt)
    time_x = inner_right - time_w
    city = header_text.strip()
    city = truncate(city, max(0, time_x - inner_left - CHAR_SPACING))
    draw_text(inner_left, HEADER_BASELINE_Y, city)
    draw_text(time_x, HEADER_BASELINE_Y, now_txt)

    # Rule
    for x in range(0, r.cols):
        off.SetPixel(x, RULE_Y, *amber)

    if loading_phase is not None:
        _draw_spinner(off, r.cols // 2, CONTENT_Y + (r.rows - CONTENT_Y) // 2, loading_phase, amber)
        if audio_warning:
            _overlay_audio_warning(off, renderer)
        return matrix.SwapOnVSync(off)

    # Icon painter from predefined bitmap
    def draw_icon(x0: int, y0: int, kind: str):
        bmp = WEATHER_ICONS.get(kind) or WEATHER_ICONS.get('cloudy')
        if not bmp:
            return
        for yy, row in enumerate(bmp):
            for xx, ch in enumerate(row[:ICON_SIZE]):
                if ch == '1':
                    off.SetPixel(x0 + xx, y0 + yy, *amber)

    # Content layout: all text lines start at the same left edge; the current
    # temperature and the icon sit in a right-hand column so the precipitation
    # line at the bottom can run full width underneath the icon.
    kind = weather['kind'] if weather else 'cloudy'
    left_x = BOARD_MARGIN + 2
    icon_x = r.cols - BOARD_MARGIN - 2 - ICON_SIZE      # 2px right padding like the header
    icon_y = CONTENT_Y + CHAR_H + 2
    nowt = weather.get('now_temp') if weather else None
    cur_temp = f"{nowt}\u00b0" if nowt is not None else "--\u00b0"
    # Temperature right-aligned to the icon's right edge, above it
    draw_text(icon_x + ICON_SIZE - measure(cur_temp), CONTENT_Y, cur_temp)
    draw_icon(icon_x, icon_y, kind)

    # Left column: Min/Max, Wind, Real feel (kept clear of the right column)
    tmin = weather.get('tmin') if weather else None
    tmax = weather.get('tmax') if weather else None
    wind = weather.get('wind') if weather else None
    app = weather.get('app_temp') if weather else None

    line1 = f"Min/Max: {tmin if tmin is not None else '--'}\u00b0/{tmax if tmax is not None else '--'}\u00b0"
    line2 = f"Wind: {wind if wind is not None else '--'}" + (" km/h" if wind is not None else "")
    line3 = f"Real feel: {app if app is not None else '--'}\u00b0"

    left_max_w = max(0, icon_x - 4 - left_x)
    draw_text(left_x, CONTENT_Y, truncate(line1, left_max_w))
    draw_text(left_x, CONTENT_Y + CHAR_H + 3, truncate(line2, left_max_w))
    draw_text(left_x, CONTENT_Y + 2*(CHAR_H + 3), truncate(line3, left_max_w))

    # Bottom line (full width, below the icon): precipitation outlook
    line4 = precip_summary(weather.get('slots') if weather else None)
    if line4:
        draw_text(left_x, CONTENT_Y + 3*(CHAR_H + 3), truncate(line4, max(0, r.cols - left_x - BOARD_MARGIN)))

    if audio_warning:
        _overlay_audio_warning(off, renderer)

    return matrix.SwapOnVSync(off)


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
