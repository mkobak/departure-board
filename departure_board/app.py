"""Main event loop, argument parsing, and entry point."""
from __future__ import annotations

import argparse
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import fetch_departures as fd

from .hardware import MATRIX_AVAILABLE, encoder_wanted, make_matrix, start_encoder
from .renderer import Renderer
from .fetcher import Fetcher
from .screens import build_screens, draw_screen, start_index
from .weather import WeatherData
from .locations import load_locations
from .scores import load_high_scores, save_high_score
from .usernames import load_usernames, save_username
from .games import GAME_LIST, GAMES
from .games.base import Game
from .drawing import (
    draw_screensaver_frame, WEATHER_PAGES, draw_board_menu_frame, draw_brightness_frame,
    draw_telegram_frame, draw_menu_frame, draw_username_frame,
    draw_shutdown_frame, MAX_VISIBLE_USERNAMES,
    screensaver_random_pos, screensaver_reminder_pos, screensaver_bottom_reserved,
    fit_screensaver_line, _start_telegram_poller,
)
from .audio import AudioPlayer
from .reminders import reminder_lines, reminders_version, set_pickups
from .brightness import is_night, check_visibility, screensaver_color, darkest_amber, darkest_red, pwm_level
from .brightness import (BRIGHTNESS_STEPS, DEFAULT_BRIGHTNESS_LEVEL, LABEL_DAY_MIN_HW, clamp_level,
                         scaled_brightness, scaled_screensaver_dim)
from .settings import load_settings, save_setting


def run_loop(opts: argparse.Namespace):
    stop_cfg, weather_cfg, pickup_cfg, home_cfg, loc_path = load_locations(getattr(opts, 'locations', None))
    set_pickups(pickup_cfg)
    print(f"[locations] {'home screen, ' if home_cfg else ''}{len(stop_cfg)} stops, {len(weather_cfg)} weather locations, "
          f"{len(pickup_cfg)} pickup reminders from {loc_path}", file=sys.stderr)
    if not opts.stop and stop_cfg:
        opts.stop = stop_cfg[0]['stop']
    if not MATRIX_AVAILABLE:
        opts.stop = opts.stop or fd.STOP
        print("rgbmatrix library not available. Falling back to plain text output (developer mode).", file=sys.stderr)
        while True:
            rows = fd.fetch_stationboard(opts.stop, opts.limit * 4, transportations=None if opts.all else ['tram','train'])
            if opts.dest:
                nf = fd._normalize(opts.dest)
                rows = [r for r in rows if fd._normalize(r.get('dest') or '') == nf]
            # Sort strictly by current minutes-to-departure to avoid inversions
            rows.sort(key=lambda r: r.get('mins', 0))
            rows = rows[:opts.limit]
            for r in rows:
                print(fd.format_departure(r, opts.stop))
            print('-' * 40)
            time.sleep(opts.refresh)
        return
    # The screens the knob turns through (screens.py): home, stops, weather cities
    screens = build_screens(opts, stop_cfg, weather_cfg, home_cfg)
    current_index = start_index(screens, opts)
    active_screen = screens[current_index]
    # Display rows currently shown (page slice) and the full fetched list for current screen
    departures: List[Dict[str, Any]] = []          # current page slice to render
    departures_all: List[Dict[str, Any]] = []      # full list from last fetch for current screen
    page_toggle: int = 0                           # current departure page, 0..screen['pages']-1
    force_first_page: bool = False                 # after a stop change, hold page 0 until next rotation
    weather_page: int = 0                          # weather screens: 0 now, 1 details, 2 rain, 3 temp, 4 days
    WEATHER_PAGE_IDLE_S: float = 60.0              # back to the first weather page after this long without input
    rotate_fetch_delay = max(0.05, getattr(opts, 'rotate_fetch_delay', 0.5))
    encoder = None
    encoder_started_early = False
    last_rotation_accept = 0.0                     # low-level debounce between pulses
    last_rotation_action = 0.0                     # high-level action cooldown to merge bouncy pulses
    rotation_action_cooldown = float(getattr(opts, 'rotate_action_cooldown', 0.3))
    last_button_event = 0.0                        # last button press time (to guard rotations after click)
    rotate_guard_after_button = 0.25               # seconds to ignore rotation after a click
    rotation_min_interval = float(getattr(opts, 'rotate_min_interval', 0.08))
    display_dirty: bool = True                       # redraw only when content changes
    last_rendered_minute: str = ''                   # track clock minute to detect changes
    screensaver_active: bool = False                 # whether screensaver is currently on
    last_interaction: float = time.time()            # last button/rotation time for screensaver timeout
    screensaver_timeout: float = float(getattr(opts, 'screensaver_timeout', 600))  # seconds of inactivity
    screensaver_brightness: int = int(getattr(opts, 'screensaver_brightness', 40))  # dim brightness (0-100)
    screensaver_pos: Optional[Tuple[int, int]] = None  # current clock position on screen
    # Loading spinner (shown while waiting for departures/weather after a stop change, wake, boot)
    SPINNER_STEP_S: float = 0.1
    spinner_phase: int = 0
    spinner_last_step: float = 0.0
    spinner_visible: bool = False
    screensaver_reminders: List[Tuple[str, Tuple[int, int]]] = []  # (text, (x, y)) bottom rows
    logged_reminders: Optional[List[str]] = None     # last reminder lines written to the log
    last_reminders_version: int = -1                 # redraw at once when a custom reminder changes
    force_reminder: str = str(getattr(opts, 'force_reminder', '') or '')  # debug override
    # Night dimming: lower hardware brightness between night_start and night_end.
    day_brightness: int = int(opts.brightness)
    _nb = getattr(opts, 'night_brightness', None)
    night_brightness: int = int(_nb if _nb is not None else day_brightness)
    night_start: int = int(getattr(opts, 'night_start', 21))
    night_end: int = int(getattr(opts, 'night_end', 6))
    _sbn = getattr(opts, 'screensaver_brightness_night', None)
    screensaver_brightness_night: int = int(_sbn if _sbn is not None else screensaver_brightness)
    night_active: bool = is_night(datetime.now(), night_start, night_end)
    last_night_check: float = 0.0
    # Dark mode (screensaver only): darkest possible colours, reminders in pure red, and a
    # deeper PWM bit depth so the smallest brightness step itself gets smaller.
    dark_start: int = int(getattr(opts, 'dark_start', 22))
    dark_end: int = int(getattr(opts, 'dark_end', 6))
    base_pwm_bits: int = int(getattr(opts, 'pwm_bits', None) or 11)
    dark_pwm_bits: int = max(base_pwm_bits, int(getattr(opts, 'dark_pwm_bits', 0) or 0))
    dark_active: bool = is_night(datetime.now(), dark_start, dark_end)
    pwm_bits_target: int = base_pwm_bits
    pwm_bits_swaps_left: int = 0   # SetPWMBits only touches the on-screen buffer: apply on consecutive frames
    # Brightness level from the board menu (1-5, 3 = as configured) scales the day, night
    # and screensaver brightness above. Kept in .settings.json across restarts.
    base_day_brightness, base_night_brightness = day_brightness, night_brightness
    base_ss_brightness, base_ss_brightness_night = screensaver_brightness, screensaver_brightness_night
    brightness_level: int = clamp_level(load_settings().get('brightness_level', DEFAULT_BRIGHTNESS_LEVEL))

    def _scale_brightness_values():
        nonlocal day_brightness, night_brightness, screensaver_brightness, screensaver_brightness_night
        day_brightness = scaled_brightness(base_day_brightness, brightness_level)
        night_brightness = scaled_brightness(base_night_brightness, brightness_level)
        screensaver_brightness = scaled_screensaver_dim(base_ss_brightness, brightness_level, day_brightness,
                                                        base_day_brightness, base_pwm_bits)
        screensaver_brightness_night = scaled_screensaver_dim(base_ss_brightness_night, brightness_level,
                                                              night_brightness, base_night_brightness, base_pwm_bits)
    _scale_brightness_values()

    # Game system state
    game_mode: str = "normal"  # "normal" | "username" | "menu" | "pregame" | "game" (+ the board menus)
    menu_selection: int = 0    # index into GAME_LIST
    menu_username: str = "User"

    # Username selection state
    username_list: List[str] = load_usernames()
    username_index: int = 0
    username_scroll_offset: int = 0
    cached_high_scores: List[Dict[str, Any]] = []
    pregame_game: str = "Snake"  # which game the current pregame screen represents

    game: Optional[Game] = None   # the game being played (game_mode "game")

    # Telegram message overlay
    telegram_queue: queue.Queue = queue.Queue(maxsize=10)
    telegram_msg: Optional[str] = None     # currently displayed message
    telegram_expires: float = 0.0          # epoch time when overlay ends

    # Button: a short press acts on release (click); holding it MENU_HOLD_S opens the
    # board menu, or leaves a game / menu. Waking the screensaver and dismissing a
    # Telegram message still happen at once on press. No double click, so the button
    # can be pressed as fast as you like.
    MENU_HOLD_S: float = 1.0
    MENU_IDLE_S: float = 30.0         # menus go back to the board after this long without input
    BOARD_MENU: List[str] = ['Games', 'Brightness', 'Shut down', 'Back']
    MENU_MODES = ('board_menu', 'brightness', 'confirm_shutdown', 'username', 'menu', 'pregame')
    press_started: float = 0.0        # epoch of a press not yet resolved into click/hold (0 = none)
    board_menu_sel: int = 0
    shutdown_sel: int = 0             # 0 = No, 1 = Yes
    shutdown_requested: bool = False
    shutdown_initiated: bool = False

    # Departures and weather are fetched in the background (fetcher.py). New departures for
    # the screen on display arrive through _apply_departures (in the fetch thread).
    def _apply_departures(rows: List[Dict[str, Any]]) -> None:
        departures_all[:] = rows
        _update_display_rows_from_page()

    def _weather_arrived() -> None:
        nonlocal display_dirty
        display_dirty = True

    fetcher = Fetcher(opts, current_screen=lambda: active_screen,
                      on_departures=lambda rows: _apply_departures(rows), on_weather=_weather_arrived)
    drawn_offline: bool = False

    def _refresh_departure_mins():
        """Recompute minutes-to-departure locally from each row's absolute departure
        time and drop departed rows, so the board never shows values frozen at fetch
        time (e.g. right after waking from a long screensaver). Does not touch
        display_dirty; callers decide when to redraw."""
        nonlocal departures
        if not departures_all:
            return
        departures_all[:] = fd.refresh_mins(departures_all)
        departures = _page_slice()

    def _page_slice() -> List[Dict[str, Any]]:
        """Rows of the current departure page of the active screen."""
        n = active_screen.get('page_rows', opts.limit)
        start = (0 if force_first_page else page_toggle) * n
        return departures_all[start:start + n]

    def _wake_from_screensaver():
        """Wake from screensaver without performing any action."""
        nonlocal screensaver_active, last_interaction, display_dirty
        last_interaction = time.time()
        if screensaver_active:
            screensaver_active = False
            if home_cfg and current_index != 0:
                _show_screen(0)  # waking up shows the home screen
            _refresh_departure_mins()  # show correct minutes right away, not the pre-sleep ones
            display_dirty = True
            fetcher.schedule(0.0)  # then refresh departures from the API

    # --- Games (logic in departure_board/games) ---

    def _start_game(game_cls) -> None:
        nonlocal game_mode, game, display_dirty, cached_high_scores
        game = game_cls(opts.cols, opts.rows, sound=audio.play)
        game_mode = "game"
        cached_high_scores = load_high_scores(game.name)
        display_dirty = True

    def _exit_game():
        """'Exit' on a game-over screen (the score is already saved)."""
        nonlocal game_mode, menu_username, display_dirty
        game_mode = "normal"
        menu_username = "User"
        display_dirty = True
        fetcher.schedule(0.0)

    def _accept_rotation(direction: int):
        _show_screen((current_index + (1 if direction > 0 else -1)) % len(screens))

    def _show_screen(index: int):
        nonlocal current_index, active_screen, departures, departures_all, page_toggle, force_first_page, display_dirty
        nonlocal weather_page
        current_index = index
        active_screen = screens[current_index]
        page_toggle = 0  # reset to first page on stop change
        weather_page = 0
        force_first_page = True  # ensure the new stop displays page 0 until next rotation
        # Show the stop's recently fetched list right away (with minutes recomputed from
        # the absolute departure times); otherwise blank -> loading spinner until the fetch lands.
        cached = fetcher.cached_rows(active_screen, time.time())
        departures_all = fd.refresh_mins(cached) if cached is not None else []
        departures = _page_slice()
        display_dirty = True
        fetcher.schedule(rotate_fetch_delay)

    def _on_rotate(raw_delta: int):  # noqa: D401
        nonlocal last_rotation_accept, last_rotation_action, menu_selection, display_dirty
        nonlocal last_interaction
        nonlocal username_index, username_scroll_offset
        nonlocal board_menu_sel, shutdown_sel
        now = time.time()
        # Guard: ignore rotation shortly after a button press (mechanical press can jiggle encoder)
        if (now - last_button_event) < rotate_guard_after_button:
            return
        # A game in play sets its own debounce: Breakout's paddle wants every detent of a
        # fast spin, Snake fast consecutive turns. The 80 ms debounce + 300 ms action
        # cooldown used for menus/navigation would swallow most of them.
        game_live = game_mode == "game" and game is not None and not game.over and not screensaver_active
        min_interval = game.ROTATE_MIN_INTERVAL if game_live else rotation_min_interval
        if now - last_rotation_accept < min_interval:
            return  # debounce / noise filter
        last_rotation_accept = now
        last_interaction = now  # any real rotation resets the screensaver idle timer
        # Screensaver: any rotation wakes it, regardless of current mode
        if screensaver_active:
            _wake_from_screensaver()
            last_rotation_action = now
            return
        direction = 1 if raw_delta > 0 else -1
        # Game in play: every accepted detent goes to the game (no action cooldown)
        if game_live:
            if game.turn(direction, now):
                display_dirty = True
            last_rotation_action = now
            return
        # All other modes: coalesce multiple pulses from one physical twist
        if now - last_rotation_action < rotation_action_cooldown:
            return
        # Board menu, brightness setting, shut-down confirmation
        if game_mode in ("board_menu", "brightness", "confirm_shutdown"):
            direction = 1 if raw_delta > 0 else -1
            if game_mode == "board_menu":
                board_menu_sel = (board_menu_sel + direction) % len(BOARD_MENU)
            elif game_mode == "brightness":
                _set_brightness_level(brightness_level + direction)
            else:
                shutdown_sel = (shutdown_sel + direction) % 2
            display_dirty = True
            last_rotation_action = now
            return
        # Username mode: dial scrolls the username list
        if game_mode == "username":
            direction = 1 if raw_delta > 0 else -1
            if username_list:
                username_index = (username_index + direction) % len(username_list)
                if username_index >= username_scroll_offset + MAX_VISIBLE_USERNAMES:
                    username_scroll_offset = username_index - MAX_VISIBLE_USERNAMES + 1
                elif username_index < username_scroll_offset:
                    username_scroll_offset = username_index
            display_dirty = True
            last_rotation_action = now
            return
        # Menu mode: dial scrolls the game selection
        if game_mode == "menu":
            direction = 1 if raw_delta > 0 else -1
            menu_selection = (menu_selection + direction) % len(GAME_LIST)
            display_dirty = True
            last_rotation_action = now
            return
        # Pregame: ignore rotation
        if game_mode == "pregame":
            return
        # Game over: the dial switches between Play again / Exit (also nothing else
        # during the short red flash before that choice appears)
        if game_mode == "game":
            if game.choose(direction):
                display_dirty = True
                last_rotation_action = now
            return
        _wake_from_screensaver()  # reset inactivity timer
        direction = 1 if raw_delta > 0 else -1
        if getattr(opts, 'encoder_debug', False):
            print(f"[encoder] detent delta={direction} at {now:.3f}", file=sys.stderr)
        # Directional: CW (+1) = next stop, CCW (-1) = previous stop
        _accept_rotation(direction)
        last_rotation_action = now

    def _update_display_rows_from_page():
        nonlocal departures, display_dirty
        departures = _page_slice()
        display_dirty = True

    def _toggle_page():
        nonlocal page_toggle, force_first_page
        pages = active_screen.get('pages', 1)
        if pages <= 1:
            return  # single-page screen (home): nothing to flip
        # Once user toggles, we no longer force page 0
        if force_first_page:
            force_first_page = False
        page_toggle = (page_toggle + 1) % pages
        if getattr(opts, 'encoder_debug', False):
            print(f"[encoder] page toggle -> page {page_toggle}", file=sys.stderr)
        if page_toggle > 0 and len(departures_all) <= page_toggle * active_screen.get('page_rows', opts.limit):
            fetcher.schedule(0.0)  # not enough rows fetched for this page yet
        _update_display_rows_from_page()

    def _next_weather_page():
        nonlocal weather_page, display_dirty
        weather_page = (weather_page + 1) % WEATHER_PAGES
        display_dirty = True

    def _set_brightness_level(level: int):
        nonlocal brightness_level, display_dirty, last_rendered_minute
        level = clamp_level(level)
        if level == brightness_level:
            return
        brightness_level = level
        _scale_brightness_values()
        target = night_brightness if night_active else day_brightness
        try:
            matrix.brightness = target
        except Exception as e:  # noqa: BLE001
            print(f"[brightness] failed to set brightness {target}: {e}", file=sys.stderr)
        display_dirty = True
        last_rendered_minute = ''
        print(f"[brightness] level {brightness_level}: day {day_brightness}, night {night_brightness}, "
              f"screensaver {screensaver_brightness}/{screensaver_brightness_night} (hw={target})", file=sys.stderr)

    def _label_night() -> bool:
        """Use the brighter label shade: the darker day shade flickers at low hw brightness."""
        return int(getattr(matrix, 'brightness', day_brightness)) < LABEL_DAY_MIN_HW

    def _on_button():
        """Button pressed down (encoder thread). Wakes the screensaver or dismisses a
        Telegram message at once; otherwise the main loop decides on release (click)
        or after MENU_HOLD_S (hold)."""
        nonlocal last_button_event, last_interaction, telegram_msg, telegram_expires, display_dirty
        nonlocal press_started
        nowb = time.time()
        # Noise filter: ignore presses <100ms apart
        if (nowb - last_button_event) < 0.1:
            return
        last_button_event = nowb
        last_interaction = nowb  # any real button press resets the screensaver idle timer
        # Dismiss telegram overlay on any button press
        if telegram_msg is not None:
            telegram_msg = None
            telegram_expires = 0.0
            display_dirty = True
            return
        # Screensaver: any button wakes it, regardless of current mode
        if screensaver_active:
            _wake_from_screensaver()
            return
        press_started = nowb

    def _leave_to_board():
        """Back to the departure board from a game or any menu."""
        nonlocal game_mode, menu_username, display_dirty, cached_high_scores
        if game_mode == "game" and not game.over:    # left mid-game: keep the score
            save_high_score(game.name, menu_username, game.score)
            cached_high_scores = load_high_scores(game.name)
        elif game_mode == "brightness":
            save_setting('brightness_level', brightness_level)
        game_mode = "normal"
        menu_username = "User"
        display_dirty = True
        fetcher.schedule(0.0)

    def _on_hold():
        """Button held MENU_HOLD_S: open the board menu, or leave a game / menu."""
        nonlocal game_mode, board_menu_sel, display_dirty
        if game_mode == "normal":
            game_mode = "board_menu"
            board_menu_sel = 0
            display_dirty = True
            return
        _leave_to_board()

    def _on_click():
        """Short press (acted on at release)."""
        nonlocal game_mode, menu_selection, menu_username, page_toggle
        nonlocal display_dirty, cached_high_scores
        nonlocal pregame_game
        nonlocal username_list, username_index, username_scroll_offset
        nonlocal shutdown_sel, shutdown_requested
        # Board menu: open the selected entry
        if game_mode == "board_menu":
            item = BOARD_MENU[board_menu_sel]
            if item == 'Games':
                game_mode = "username"
                username_index = 0
                username_scroll_offset = 0
                username_list = load_usernames()
            elif item == 'Brightness':
                game_mode = "brightness"
            elif item == 'Shut down':
                game_mode = "confirm_shutdown"
                shutdown_sel = 0
            else:
                game_mode = "normal"
                fetcher.schedule(0.0)
            display_dirty = True
            return
        # Brightness: keep the level and go back to the menu
        if game_mode == "brightness":
            save_setting('brightness_level', brightness_level)
            game_mode = "board_menu"
            display_dirty = True
            return
        # Shut-down confirmation
        if game_mode == "confirm_shutdown":
            if shutdown_sel == 1:
                shutdown_requested = True
            else:
                game_mode = "board_menu"
            display_dirty = True
            return
        # Single click in username mode: confirm selection -> go to game selection
        if game_mode == "username":
            menu_username = username_list[username_index] if username_list else "Player"
            game_mode = "menu"
            menu_selection = 0
            display_dirty = True
            return
        # Single click in menu: go to pregame screen (high scores) of the selected game
        if game_mode == "menu":
            pregame_game = GAME_LIST[menu_selection]
            cached_high_scores = load_high_scores(GAMES[pregame_game].name)
            game_mode = "pregame"
            display_dirty = True
            return
        # Single click in pregame: start the selected game
        if game_mode == "pregame":
            _start_game(GAMES[pregame_game])
            return
        # In a game: game over -> Play again / Exit; while playing it is the game's
        # (Breakout launches the ball)
        if game_mode == "game":
            if game.over_screen:
                if game.over_sel == 0:
                    _start_game(type(game))
                else:
                    _exit_game()
            elif not game.over and game.click(time.time()):
                display_dirty = True
            return
        _wake_from_screensaver()  # reset inactivity timer
        if active_screen['type'] == 'weather':
            _next_weather_page()
        else:
            _toggle_page()

    # Encoder before the matrix only with --encoder-early (try if normal init fails)
    if encoder_wanted(opts) and getattr(opts, 'encoder_early', False):
        encoder = start_encoder(opts, _on_rotate, _on_button, label=' (early)')
        encoder_started_early = True

    matrix = make_matrix(opts, day_brightness)  # configured brightness scaled by the menu level

    renderer = Renderer(opts.cols * opts.chain, opts.rows * opts.parallel)

    # --- Brightness sanity checks + initial night mode -------------------------
    # Warn early (in the journal) if any configured value would render as OFF,
    # instead of finding out via a dark panel. See brightness.py for the math.
    _pwm_bits = int(getattr(opts, 'pwm_bits', None) or 11)
    _amber = (255, 140, 0)
    check_visibility('day brightness', _amber, day_brightness, _pwm_bits)
    check_visibility('night brightness', _amber, night_brightness, _pwm_bits)
    check_visibility('screensaver (day)', screensaver_color(screensaver_brightness, day_brightness), day_brightness, _pwm_bits)
    check_visibility('screensaver (night)', screensaver_color(screensaver_brightness_night, night_brightness), night_brightness, _pwm_bits)
    if night_active:
        try:
            matrix.brightness = night_brightness
        except Exception as e:  # noqa: BLE001
            print(f"[brightness] failed to set night brightness: {e}", file=sys.stderr)
    print(f"[brightness] night mode {'on' if night_active else 'off'} at startup "
          f"(hw={matrix.brightness}, window {night_start:02d}:00-{night_end:02d}:00)", file=sys.stderr)
    if dark_start != dark_end:
        _dc = darkest_amber(night_brightness, dark_pwm_bits)
        _dr = darkest_red(night_brightness, dark_pwm_bits)
        print(f"[brightness] dark screensaver {dark_start:02d}:00-{dark_end:02d}:00 at pwm-bits {dark_pwm_bits}: "
              f"clock {_dc} -> levels ({pwm_level(_dc[0], night_brightness, dark_pwm_bits)},{pwm_level(_dc[1], night_brightness, dark_pwm_bits)}), "
              f"reminders {_dr} -> level {pwm_level(_dr[0], night_brightness, dark_pwm_bits)} (of 2047)", file=sys.stderr)

    # Rotary encoder after the matrix, in the background (the default)
    if encoder_wanted(opts) and not encoder_started_early:
        def _start_encoder():
            nonlocal encoder
            encoder = start_encoder(opts, _on_rotate, _on_button)
        threading.Thread(target=_start_encoder, daemon=True).start()

    # Audio player (notification chime + game sounds). Safe no-op if disabled or aplay missing.
    audio = AudioPlayer(
        enabled=not getattr(opts, 'no_audio', False),
        device=getattr(opts, 'audio_device', '') or None,
        overrides={'notification': getattr(opts, 'telegram_sound', '') or ''},
        quiet_start_hour=getattr(opts, 'audio_quiet_start', 22),
        quiet_end_hour=getattr(opts, 'audio_quiet_end', 8),
    )
    # Bootup chime. We defer the play because on real cold boot the USB audio
    # device may not be enumerated yet when this service starts — firing aplay
    # immediately silently fails. A short delay lets ALSA settle. Skipped at
    # zero so `systemctl restart` doesn't add latency on a warm system.
    _bootup_delay = max(0.0, float(getattr(opts, 'audio_bootup_delay', 4.0)))
    def _play_bootup_deferred():
        if _bootup_delay > 0:
            time.sleep(_bootup_delay)
        # Refresh availability before the first chime; same call is also
        # polled by the main loop so the warning icon stays in sync if the
        # device disappears later.
        audio.check_availability()
        audio.play('bootup')
    threading.Thread(target=_play_bootup_deferred, daemon=True).start()
    last_audio_check_ts: float = 0.0
    AUDIO_CHECK_INTERVAL_S: float = 30.0
    # Warning icon is only shown briefly at boot so the user notices a missing
    # USB DAC; after the window it hides regardless of current availability.
    audio.check_availability()
    audio_startup_ts: float = time.time()
    AUDIO_WARNING_DURATION_S: float = 10.0
    audio_warning_dismissed: bool = False
    def _audio_warning_active() -> bool:
        return (not audio.is_available()) and (time.time() - audio_startup_ts) < AUDIO_WARNING_DURATION_S

    # Telegram bot poller
    _telegram_token = getattr(opts, 'telegram_token', '')
    if _telegram_token:
        threading.Thread(
            target=_start_telegram_poller,
            args=(_telegram_token, getattr(opts, 'telegram_chat_id', ''), telegram_queue),
            daemon=True,
        ).start()
        print('[telegram] bot poller started', file=sys.stderr)

    # Detect whether system time is synchronized; in 'auto' mode trust RTC/plausible clock
    _sync_cached: Optional[bool] = None
    _sync_ts: float = 0.0
    _sync_locked_true: bool = False  # once true, don't spawn subprocesses again
    _sync_min_interval: float = 15.0  # seconds between checks while not yet true

    ntp_wait_mode = getattr(opts, 'ntp_wait_mode', 'auto')  # 'auto' | 'strict' | 'skip'

    def _rtc_present() -> bool:
        try:
            return os.path.exists('/sys/class/rtc/rtc0')
        except Exception:
            return False

    def _time_looks_sane() -> bool:
        try:
            year = datetime.now().year
            return year >= 2023
        except Exception:
            return False

    def time_is_synchronized() -> bool:
        nonlocal _sync_cached, _sync_ts, _sync_locked_true
        # Mode shortcuts
        if ntp_wait_mode == 'skip':
            return True
        if ntp_wait_mode == 'auto':
            # If RTC present or clock looks sane, treat as synced immediately
            if _rtc_present() or _time_looks_sane():
                _sync_locked_true = True
                _sync_cached = True
                _sync_ts = time.time()
                return True
        # 'strict' or didn't pass auto heuristics: actually query NTP status
        now = time.time()
        if _sync_locked_true:
            return True
        if _sync_cached is not None and (now - _sync_ts) < _sync_min_interval:
            return _sync_cached
        result = False
        try:
            out = subprocess.check_output(
                ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=1.2,
            ).strip().lower()
            if out in {"yes", "true", "1"}:
                result = True
        except Exception:
            # Fallback heuristic
            result = _time_looks_sane()
        _sync_cached = result
        _sync_ts = now
        if result:
            _sync_locked_true = True
        return result

    # Single off-screen canvas reused (fix for CreateFrameCanvas spam)
    offscreen = matrix.CreateFrameCanvas()
    # On very early boot, show real clock immediately in auto/skip modes; placeholder only in strict mode without sync
    initial_now = None if time_is_synchronized() else ("--:--" if ntp_wait_mode == 'strict' else None)
    # First frame (loading), clears whatever the panel showed before
    offscreen = draw_screen(offscreen, matrix, renderer, active_screen, [], None, now_text=initial_now,
                            audio_warning=_audio_warning_active(), loading_phase=0)

    running = True
    def _sig_handler(signum, frame):  # noqa: D401, ANN001
        nonlocal running
        running = False
    signal.signal(signal.SIGINT, _sig_handler)
    signal.signal(signal.SIGTERM, _sig_handler)

    try:
        # Dirty-flag rendering: only redraw when content actually changes.
        # The rpi-rgb-led-matrix library continuously refreshes the last-swapped
        # buffer via DMA, so skipping redraws does NOT make the panel go dark.
        poll_interval = 0.05  # 50ms poll - responsive enough for encoder + clock
        while running:
            now = time.time()
            # --- Night dimming: switch hardware brightness on schedule ----------
            # SetBrightness only affects pixels drawn afterwards, so force a full
            # redraw whenever it changes (every draw function does Fill+SetPixel).
            if now - last_night_check >= 1.0:
                last_night_check = now
                dark_active = is_night(datetime.now(), dark_start, dark_end)
                want_night = is_night(datetime.now(), night_start, night_end)
                if want_night != night_active:
                    night_active = want_night
                    target = night_brightness if night_active else day_brightness
                    try:
                        matrix.brightness = target
                    except Exception as e:  # noqa: BLE001
                        print(f"[brightness] failed to set brightness {target}: {e}", file=sys.stderr)
                    display_dirty = True
                    last_rendered_minute = ''
                    print(f"[brightness] night mode {'on' if night_active else 'off'} (hw={target})", file=sys.stderr)
            # --- PWM bit depth: deeper during the dark screensaver, base otherwise ---
            want_bits = dark_pwm_bits if (screensaver_active and dark_active and telegram_msg is None) else base_pwm_bits
            if want_bits != pwm_bits_target:
                pwm_bits_target = want_bits
                pwm_bits_swaps_left = 3
                print(f"[brightness] pwm-bits -> {want_bits}", file=sys.stderr)
            if pwm_bits_swaps_left > 0:
                # Applies to the buffer currently on screen; the frame drawn below swaps the
                # other one in, so repeating this on the next frames covers both buffers.
                try:
                    matrix.pwmBits = pwm_bits_target
                except Exception as e:  # noqa: BLE001
                    print(f"[brightness] failed to set pwm bits {pwm_bits_target}: {e}", file=sys.stderr)
                    pwm_bits_swaps_left = 0
                else:
                    pwm_bits_swaps_left -= 1
                    display_dirty = True
            # --- Telegram queue drain (needed by both menu and normal modes) ---
            try:
                while True:
                    new_msg = telegram_queue.get_nowait()
                    audio.play('notification')
                    if game_mode == "username":
                        new_name = new_msg.strip()
                        if new_name and new_name not in username_list:
                            username_list.append(new_name)
                            save_username(new_name)
                        display_dirty = True
                    elif game_mode in ("menu", "pregame"):
                        # Capture username from telegram message
                        menu_username = new_msg.strip()[:6] or "User"
                        display_dirty = True
                    else:
                        telegram_msg = new_msg
                        telegram_expires = now + 30.0
                        # Shown on top of the screensaver (see overlay block below); the
                        # screensaver state is left as is so it resumes after the message.
                        display_dirty = True
            except queue.Empty:
                pass
            # --- Periodic audio availability poll ---------------------------
            # Only matters during the warning window; cheap so left in place
            # in case future code consumes audio.is_available().
            if (now - last_audio_check_ts) >= AUDIO_CHECK_INTERVAL_S:
                prev = audio.is_available()
                audio.check_availability()
                last_audio_check_ts = now
                if audio.is_available() != prev and not audio_warning_dismissed:
                    display_dirty = True
            # Force one redraw when the warning window closes so a stale icon
            # actually disappears.
            if not audio_warning_dismissed and (now - audio_startup_ts) >= AUDIO_WARNING_DURATION_S:
                audio_warning_dismissed = True
                display_dirty = True
            # --- Button: click on release, hold opens the menu / leaves a game ---------
            if press_started:
                down = encoder is not None and encoder.is_button_down()
                if down and now - press_started >= MENU_HOLD_S:
                    press_started = 0.0
                    _on_hold()
                elif not down:
                    press_started = 0.0
                    _on_click()
            # Menus close by themselves after a while without input
            if game_mode in MENU_MODES and now - last_interaction >= MENU_IDLE_S:
                _leave_to_board()
            # --- Shut down (confirmed in the board menu) -----------------------------
            if shutdown_requested and not shutdown_initiated:
                shutdown_requested = False
                shutdown_initiated = True
                # Final frame so the user sees "Goodbye" before halt. Hold it long
                # enough to read: systemd SIGTERMs us soon after poweroff is called.
                offscreen = draw_shutdown_frame(offscreen, matrix, renderer)
                time.sleep(1.5)
                # sudo -n returns 1 immediately if a password would be required, so a
                # missing sudoers rule is detected instead of leaving a stuck frame.
                try:
                    result = subprocess.run(['sudo', '-n', '/sbin/poweroff'], stdout=subprocess.DEVNULL,
                                            stderr=subprocess.PIPE, timeout=3.0)
                    if result.returncode != 0:
                        err = (result.stderr or b'').decode(errors='replace').strip()
                        print(f'[shutdown] sudo poweroff returned {result.returncode}: {err}', file=sys.stderr)
                        shutdown_initiated = False
                except Exception as e:  # noqa: BLE001
                    print(f'[shutdown] poweroff failed: {e}', file=sys.stderr)
                    shutdown_initiated = False
                if not shutdown_initiated:
                    game_mode = "normal"
                    display_dirty = True
            # If shutdown has been initiated we keep displaying the final frame
            # and skip the rest of the loop until systemd kills us.
            if shutdown_initiated:
                time.sleep(poll_interval)
                continue
            # --- Telegram message overlay (normal mode; also over the screensaver) ---
            # Handled before the screensaver so a message is visible while the board is
            # idle. Games keep running untouched; a message received during a game is
            # shown once the game ends, if it hasn't expired by then.
            if telegram_msg is not None and now >= telegram_expires:
                telegram_msg = None
                display_dirty = True
                last_rendered_minute = ''  # force the screensaver/normal frame to redraw
            if telegram_msg is not None and game_mode == "normal":
                if display_dirty:
                    offscreen = draw_telegram_frame(offscreen, matrix, renderer, telegram_msg)
                    display_dirty = False
                time.sleep(poll_interval)
                continue
            # --- Screensaver activation check (runs from any mode) ---
            if not screensaver_active and screensaver_timeout > 0 and (now - last_interaction) >= screensaver_timeout:
                screensaver_active = True
                weather_page = 0
                display_dirty = True
                last_rendered_minute = ''  # force redraw (positions are picked below)
                print(f"[screensaver] activated (dim={screensaver_brightness_night if night_active else screensaver_brightness})", file=sys.stderr)
            # --- Screensaver mode: show the time at a drifting random position ---
            if screensaver_active:
                now_txt_override = None if time_is_synchronized() else ("--:--" if ntp_wait_mode == 'strict' else None)
                current_minute = now_txt_override or datetime.now().strftime('%H:%M')
                rem_version = reminders_version()
                if current_minute != last_rendered_minute or rem_version != last_reminders_version:
                    display_dirty = True
                    last_reminders_version = rem_version
                    # Reminder rows (custom reminder from Telegram above, pickup reminder
                    # at the bottom). Re-evaluated every minute so they appear and
                    # disappear on schedule; the clock and the rows all jump to a new
                    # spot, the rows only horizontally.
                    lines = reminder_lines(datetime.now(), pickup_override=force_reminder or None)
                    screensaver_reminders = []
                    for row, text in enumerate(reversed(lines)):  # row 0 = bottom line
                        text = fit_screensaver_line(renderer, text)
                        screensaver_reminders.append((text, screensaver_reminder_pos(renderer, text, row)))
                    reserved = screensaver_bottom_reserved(len(screensaver_reminders))
                    screensaver_pos = screensaver_random_pos(renderer, current_minute, bottom_reserved=reserved)
                if display_dirty:
                    try:
                        ss_dim = screensaver_brightness_night if night_active else screensaver_brightness
                        if dark_active:
                            hw_now = int(getattr(matrix, 'brightness', night_brightness))
                            ss_clock = darkest_amber(hw_now, pwm_bits_target)
                            ss_rem = darkest_red(hw_now, pwm_bits_target)
                        else:
                            ss_clock = ss_rem = None
                        offscreen = draw_screensaver_frame(offscreen, matrix, renderer, now_text=now_txt_override, pos=screensaver_pos, dim=ss_dim,
                                                           reminders=screensaver_reminders, clock_color=ss_clock, reminder_color=ss_rem)
                        # Log only when the reminder lines change (not every minute: SD card wear)
                        rem_texts = [t for t, _ in screensaver_reminders]
                        if rem_texts != logged_reminders:
                            logged_reminders = rem_texts
                            print(f"[screensaver] reminders: {rem_texts or 'none'}", file=sys.stderr)
                    except Exception as _ss_err:  # noqa: BLE001
                        import traceback
                        print(f"[screensaver] draw error: {_ss_err}", file=sys.stderr)
                        traceback.print_exc(file=sys.stderr)
                    last_rendered_minute = current_minute
                    display_dirty = False
                time.sleep(poll_interval)
                continue
            # --- A game is being played (logic in departure_board/games) ---
            if game_mode == "game":
                redraw, lost = game.update(now)
                if lost:
                    prev_best = cached_high_scores[0]['score'] if cached_high_scores else -1
                    game.new_high = game.score > prev_best
                    save_high_score(game.name, menu_username, game.score)
                    cached_high_scores = load_high_scores(game.name)
                if redraw or display_dirty:
                    offscreen = game.render(offscreen, matrix, renderer, menu_username, cached_high_scores)
                    display_dirty = False
                # Sleep only until the next step is due, so timing stays accurate at high speed
                wait = poll_interval if game.over else max(0.005, game.next_step_in(time.time()))
                time.sleep(min(wait, poll_interval))
                continue
            # --- Board menu, brightness, shut-down confirmation ---
            if game_mode in ("board_menu", "brightness", "confirm_shutdown"):
                menu_minute = datetime.now().strftime('%H:%M')
                if display_dirty or menu_minute != last_rendered_minute:
                    if game_mode == "board_menu":
                        offscreen = draw_board_menu_frame(offscreen, matrix, renderer, 'Menu', BOARD_MENU,
                                                          board_menu_sel, night=_label_night())
                    elif game_mode == "brightness":
                        offscreen = draw_brightness_frame(offscreen, matrix, renderer, brightness_level,
                                                          len(BRIGHTNESS_STEPS), night=_label_night())
                    else:
                        offscreen = draw_board_menu_frame(offscreen, matrix, renderer, 'Shut down?', ['No', 'Yes'],
                                                          shutdown_sel, night=_label_night())
                    last_rendered_minute = menu_minute
                    display_dirty = False
                time.sleep(poll_interval)
                continue
            # --- Username selection mode ---
            if game_mode == "username":
                if display_dirty:
                    offscreen = draw_username_frame(offscreen, matrix, renderer,
                        username_list, username_index, username_scroll_offset)
                    display_dirty = False
                time.sleep(poll_interval)
                continue
            # --- Game menu mode ---
            if game_mode == "menu":
                if display_dirty:
                    offscreen = draw_menu_frame(offscreen, matrix, renderer,
                        GAME_LIST, menu_selection)
                    display_dirty = False
                time.sleep(poll_interval)
                continue
            # --- Pre-game screen (high scores + Play) ---
            if game_mode == "pregame":
                if display_dirty:
                    offscreen = GAMES[pregame_game].draw_pregame(offscreen, matrix, renderer, cached_high_scores)
                    display_dirty = False
                time.sleep(poll_interval)
                continue
            # --- Normal mode ---
            fetcher.run(now, has_rows=bool(departures), clock_ok=time_is_synchronized())
            # Check if the clock minute changed (triggers redraw for header time)
            now_txt_override = None if time_is_synchronized() else ("--:--" if ntp_wait_mode == 'strict' else None)
            current_minute = now_txt_override or datetime.now().strftime('%H:%M')
            if current_minute != last_rendered_minute:
                display_dirty = True
                _refresh_departure_mins()  # keep minute values accurate between fetches
            # --- Loading spinner state ---
            # Departures: nothing to show yet and a fetch is pending/in flight.
            # Weather: nothing cached for this city (stale data is shown while it refreshes
            # in the background; the fetch worker handles weather screens too).
            w_data: Optional[WeatherData] = None
            if weather_page and (now - last_interaction) >= WEATHER_PAGE_IDLE_S:
                weather_page = 0  # back to the first weather page after a minute without input
                display_dirty = True
            if active_screen['type'] in ('weather', 'home'):
                w_data = fetcher.weather(active_screen['city'])
            if active_screen['type'] == 'weather':
                loading = (w_data is None) and fetcher.pending
            else:
                # A recent fetch that found nothing shows 'No departures' instead of a spinner
                # during each re-check.
                loading = (not departures) and fetcher.pending and not fetcher.known_empty(active_screen, now)
            offline = fetcher.offline(now) and now_txt_override is None
            if offline != drawn_offline:
                display_dirty = True
            if loading:
                if now - spinner_last_step >= SPINNER_STEP_S:
                    spinner_last_step = now
                    spinner_phase = (spinner_phase + 1) % 12
                    display_dirty = True
            elif spinner_visible:
                display_dirty = True  # spinner just disappeared: redraw once without it
            spinner_visible = loading
            # Only redraw when something changed
            if display_dirty:
                offscreen = draw_screen(offscreen, matrix, renderer, active_screen, departures, w_data,
                                        page=0 if force_first_page else page_toggle, weather_page=weather_page,
                                        now_text=now_txt_override, audio_warning=_audio_warning_active(),
                                        loading_phase=spinner_phase if loading else None, night=_label_night(),
                                        offline=offline)
                drawn_offline = offline
                last_rendered_minute = current_minute
                display_dirty = False
            # Sleep until the next interesting event
            time.sleep(min(fetcher.wait_time(time.time()), poll_interval))
    finally:
        if encoder:
            try:
                encoder.stop()
            except Exception:  # noqa: BLE001
                pass
