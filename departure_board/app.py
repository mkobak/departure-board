"""Main event loop, argument parsing, and entry point."""
from __future__ import annotations

import argparse
import os
import queue
import random
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import fetch_departures as fd

try:
    from rotary_encoder import RotaryEncoder  # type: ignore
    _HAVE_ENCODER = True
except Exception:  # noqa: BLE001
    RotaryEncoder = None  # type: ignore
    _HAVE_ENCODER = False

try:
    from rgbmatrix import RGBMatrix, RGBMatrixOptions  # type: ignore
    MATRIX_AVAILABLE = True
except Exception:  # noqa: BLE001
    MATRIX_AVAILABLE = False

from .constants import DEFAULT_COLS, DEFAULT_ROWS
from .renderer import Renderer
from .weather import WeatherData, fetch_weather
from .locations import load_locations
from .scores import load_high_scores, save_high_score
from .usernames import load_usernames, save_username
from .games import GAME_LIST
from .games.snake import draw_pregame_frame, draw_snake_frame, draw_game_over_frame
from .games import breakout as bo
from .games.breakout import (
    draw_pregame_frame as draw_breakout_pregame_frame,
    draw_game_over_frame as draw_breakout_game_over_frame,
    draw_breakout_frame,
)
from .drawing import (
    draw_frame, draw_weather_frame, draw_train_frame, draw_screensaver_frame, WEATHER_PAGES,
    draw_board_menu_frame, draw_brightness_frame, draw_home_frame, TRAIN_PAGES,
    DEPARTURE_PAGES, TRAIN_ROWS,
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
    # Build the screen list from the locations file: stops first, then weather
    default_transport = None if opts.all else ['tram', 'train']

    def _make_stop_screen(name: str, header: Optional[str] = None, dest: Optional[str] = None,
                          transport: Optional[List[str]] = None) -> Dict[str, Any]:
        return {
            'origin': name,
            'header': header or name,
            'city_ref': name,
            'transportations': transport if transport is not None else default_transport,
            # With a destination the screen is a table of the next direct trains there
            'dest_filter': dest,
            'pages': TRAIN_PAGES if dest else DEPARTURE_PAGES,
            'page_rows': TRAIN_ROWS if dest else opts.limit,
        }
    screens: List[Dict[str, Any]] = []
    # Home screen first: weather of one city + next departures from one stop per direction.
    # Fetched like a stop (its departures), plus the city's weather when that is stale.
    if home_cfg:
        home_screen = _make_stop_screen(home_cfg['stop'], 'Home')
        home_screen.update({'type': 'home', 'pages': 1, 'page_rows': 99, 'city': home_cfg['weather']['name'],
                            'lat': home_cfg['weather']['lat'], 'lon': home_cfg['weather']['lon']})
        screens.append(home_screen)
    # A --stop that isn't in the locations file gets its own screen in front
    if opts.stop and not any(sc['stop'] == opts.stop and not sc['dest'] for sc in stop_cfg):
        screens.append(_make_stop_screen(opts.stop))
    for sc in stop_cfg:
        screens.append(_make_stop_screen(sc['stop'], sc['header'], sc['dest'], sc['transport']))
    for w in weather_cfg:
        screens.append({
            'type': 'weather',
            'header': w['name'],
            'city': w['name'],
            'lat': w['lat'],
            'lon': w['lon'],
        })

    # --- Simplified State Machine --------------------------------------------------
    # Initial active screen index (prefer the one matching --stop without dest filter)
    # (the home screen, if there is one, always comes first)
    current_index = 0
    if not home_cfg:
        current_index = next((i for i, sc in enumerate(screens)
                              if sc.get('origin') == opts.stop and sc.get('dest_filter') is None), 0)
    active_screen = screens[current_index]
    # Display rows currently shown (page slice) and the full fetched list for current screen
    departures: List[Dict[str, Any]] = []          # current page slice to render
    departures_all: List[Dict[str, Any]] = []      # full list from last fetch for current screen
    page_toggle: int = 0                           # current departure page, 0..screen['pages']-1
    force_first_page: bool = False                 # after a stop change, hold page 0 until next rotation
    weather_page: int = 0                          # weather screens: 0 now, 1 details, 2 rain, 3 temp, 4 days
    WEATHER_PAGE_IDLE_S: float = 60.0              # back to the first weather page after this long without input
    last_fetch_time = 0.0                          # timestamp of last successful fetch
    next_scheduled_fetch = 0.0                     # when to fetch (rotation delay, periodic refresh)
    fetch_interval = max(15.0, float(opts.refresh))  # periodic refresh (>=15s)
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
    game_mode: str = "normal"  # "normal" | "username" | "menu" | "pregame" | "snake" | "breakout"
    menu_selection: int = 0    # index into GAME_LIST
    menu_username: str = "User"

    # Username selection state
    username_list: List[str] = load_usernames()
    username_index: int = 0
    username_scroll_offset: int = 0
    cached_high_scores: List[Dict[str, Any]] = []
    pregame_game: str = "Snake"  # which game the current pregame screen represents

    # Snake easter egg state
    snake_body: List[Tuple[int, int]] = []
    snake_dir: Tuple[int, int] = (1, 0)
    snake_food: Optional[Tuple[int, int]] = None
    snake_last_move: float = 0.0
    snake_move_interval: float = 0.125     # seconds per step
    snake_base_interval: float = 0.125     # starting interval
    snake_min_interval: float = 0.05      # fastest interval (reached at score 50)
    snake_max_score_for_speed: int = 50   # score at which max speed is reached
    snake_speed_step: float = 0.0         # per-food interval decrease (computed at game start)
    snake_game_over: bool = False
    snake_game_over_ts: float = 0.0
    snake_game_over_screen: bool = False  # True after red flash: showing Play again/Exit menu
    snake_game_over_sel: int = 0          # 0 = Play again, 1 = Exit
    snake_is_new_high_score: bool = False

    # Snake game grid dimensions (right 2/3 of screen)
    SNAKE_GAME_X_OFFSET = 44
    SNAKE_GAME_COLS = opts.cols - SNAKE_GAME_X_OFFSET  # 84
    SNAKE_GRID_COLS = SNAKE_GAME_COLS // 2  # 42
    SNAKE_GRID_ROWS = opts.rows // 2        # 32

    # Breakout easter egg state
    breakout_ball_x: float = 0.0        # top-left of 2x2 ball within play area (0..PLAY_W-2)
    breakout_ball_y: float = 0.0
    breakout_ball_vx: float = 0.0       # pixels per second
    breakout_ball_vy: float = 0.0
    breakout_paddle_x: int = 0          # left edge within play area (0..PLAY_W-PADDLE_W)
    breakout_bricks: List[List[int]] = []  # 2D grid: 1 = alive, 0 = broken
    breakout_lives: int = 3
    breakout_score: int = 0
    breakout_level: int = 1
    breakout_ball_stuck: bool = True    # glued to paddle; button launches
    breakout_last_tick: float = 0.0
    breakout_tick_interval: float = 0.02  # 50 Hz physics
    breakout_base_speed: float = 30.0     # pixels per second at level 1
    breakout_level_speed_bump: float = 5.0
    breakout_max_speed: float = 60.0
    breakout_game_over: bool = False
    breakout_game_over_ts: float = 0.0
    breakout_game_over_screen: bool = False
    breakout_game_over_sel: int = 0
    breakout_is_new_high_score: bool = False
    BREAKOUT_PADDLE_STEP_PX: int = 3
    # Paddle direction stabilization.
    # Quadrature encoders sample DT on CLK edges; at high rotation speeds that
    # sample is unreliable (up to ~50% of pulses get the wrong direction bit).
    # Strategy: a pulse commits a new direction only when it's well-separated in
    # time from the previous pulse (slow/deliberate). Pulses arriving within the
    # "fast spin" window reuse the last committed direction, so a continuous
    # high-speed spin always moves the paddle one way regardless of DT noise.
    breakout_paddle_committed_dir: int = 0
    breakout_paddle_last_pulse_ts: float = 0.0
    breakout_paddle_opposite_count: int = 0
    BREAKOUT_FAST_SPIN_GAP_S: float = 0.1
    # How many consecutive opposite-direction pulses force a direction flip even
    # inside the fast-spin window. 1 would be too jumpy (single noise pulse
    # reverses); 2 catches a real reversal after one confirming pulse.
    BREAKOUT_REVERSE_CONFIRM_PULSES: int = 1  # quadrature decoder is bounce-free: trust reversals at once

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

    def schedule_fetch(delay: float = 0.0):
        nonlocal next_scheduled_fetch
        t = time.time() + delay
        if next_scheduled_fetch == 0.0 or t < next_scheduled_fetch:
            next_scheduled_fetch = t

    # Weather cache
    weather_cache: Dict[str, Dict[str, Any]] = {}
    # keys -> {'data': WeatherData|None, 'ts': float}
    # Departures cache per screen (key: header). When switching back to a stop seen
    # recently, its last list is shown immediately (minutes recomputed locally) while
    # a fresh fetch runs, instead of a loading spinner.
    dep_cache: Dict[str, Dict[str, Any]] = {}
    # keys -> {'rows': List[row], 'ts': float}
    DEP_CACHE_MAX_AGE_S: float = 600.0
    WEATHER_MAX_AGE_S: float = 600.0          # refresh the weather of the shown city after this
    WEATHER_RETRY_S: float = 60.0             # wait this long after a failed weather fetch
    weather_retry_at: Dict[str, float] = {}   # city -> earliest next attempt after a failure
    # Offline marker: the header clock turns red once fetches have failed for OFFLINE_AFTER_S
    # without a success in between (shown data may be outdated; minutes still count down).
    OFFLINE_AFTER_S: float = 120.0
    failing_since: float = 0.0                # first failure since the last success (0 = fine)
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
            schedule_fetch(0.0)  # then refresh departures from the API

    # --- Snake game helpers ---

    def _snake_new_food() -> Tuple[int, int]:
        while True:
            x = random.randint(0, SNAKE_GRID_COLS - 1)
            y = random.randint(0, SNAKE_GRID_ROWS - 1)
            if (x, y) not in snake_body:
                return (x, y)

    def _snake_turn(direction: int):
        nonlocal snake_dir
        dx, dy = snake_dir
        if direction > 0:   # clockwise: right -> down -> left -> up
            new_dir = (-dy, dx)
        else:               # counter-clockwise
            new_dir = (dy, -dx)
        # Reject a turn that would walk the head straight into its neck — this
        # happens when two 90° turns land between the same snake tick (fast
        # rocking of the knob, or a spurious duplicate pulse from one physical
        # detent) and together form a 180° reversal. A true U-turn across two
        # ticks moves the neck first, so the check passes; same-tick double
        # turns are dropped and the snake keeps the first turn.
        if len(snake_body) >= 2:
            hx, hy = snake_body[0]
            nx = (hx + new_dir[0]) % SNAKE_GRID_COLS
            ny = (hy + new_dir[1]) % SNAKE_GRID_ROWS
            if (nx, ny) == snake_body[1]:
                return
        snake_dir = new_dir

    def _snake_step() -> bool:
        nonlocal snake_body, snake_food, snake_move_interval, display_dirty
        hx, hy = snake_body[0]
        dx, dy = snake_dir
        nx = (hx + dx) % SNAKE_GRID_COLS
        ny = (hy + dy) % SNAKE_GRID_ROWS
        # Self-collision: ignore tail (it moves away this tick)
        if (nx, ny) in snake_body[:-1]:
            return False
        ate = (nx, ny) == snake_food
        snake_body.insert(0, (nx, ny))
        if not ate:
            snake_body.pop()
        else:
            snake_food = _snake_new_food()
            audio.play('snake_eat')
            # Smooth speed progression: constant decrease per food eaten, capped at min interval
            current_score = len(snake_body) - 3
            snake_move_interval = max(snake_min_interval, snake_base_interval - current_score * snake_speed_step)
        display_dirty = True
        return True

    def _enter_snake():
        nonlocal game_mode, snake_body, snake_dir, snake_food, snake_move_interval, snake_speed_step
        nonlocal snake_last_move, snake_game_over, snake_game_over_ts, display_dirty, cached_high_scores
        nonlocal snake_game_over_screen, snake_game_over_sel, snake_is_new_high_score
        game_mode = "snake"
        snake_game_over = False
        snake_game_over_ts = 0.0
        snake_game_over_screen = False
        snake_game_over_sel = 0
        snake_is_new_high_score = False
        snake_move_interval = snake_base_interval
        snake_speed_step = (snake_base_interval - snake_min_interval) / snake_max_score_for_speed
        cx, cy = SNAKE_GRID_COLS // 2, SNAKE_GRID_ROWS // 2
        snake_body = [(cx, cy), (cx - 1, cy), (cx - 2, cy)]
        snake_dir = (1, 0)  # start moving right
        snake_food = _snake_new_food()
        snake_last_move = time.time()
        cached_high_scores = load_high_scores("snake")
        display_dirty = True

    def _exit_game():
        """'Exit' on a game-over screen (the score is already saved)."""
        nonlocal game_mode, menu_username, display_dirty
        game_mode = "normal"
        menu_username = "User"
        display_dirty = True
        schedule_fetch(0.0)

    # --- Breakout game helpers ---

    def _breakout_current_speed() -> float:
        spd = breakout_base_speed + (breakout_level - 1) * breakout_level_speed_bump
        return min(spd, breakout_max_speed)

    def _breakout_reset_ball():
        """Glue ball to paddle top-center, clear velocity."""
        nonlocal breakout_ball_x, breakout_ball_y, breakout_ball_vx, breakout_ball_vy, breakout_ball_stuck
        breakout_ball_x = float(breakout_paddle_x + (bo.PADDLE_W - bo.BALL_SIZE) // 2)
        breakout_ball_y = float(bo.PADDLE_Y - bo.BALL_SIZE)
        breakout_ball_vx = 0.0
        breakout_ball_vy = 0.0
        breakout_ball_stuck = True

    def _breakout_launch():
        """Launch ball upward with a slight random horizontal angle."""
        nonlocal breakout_ball_vx, breakout_ball_vy, breakout_ball_stuck
        speed = _breakout_current_speed()
        # Angle in radians measured from straight up: pick within +/- 30 degrees
        import math
        angle = random.uniform(-math.pi / 6, math.pi / 6)
        breakout_ball_vx = speed * math.sin(angle)
        breakout_ball_vy = -speed * math.cos(angle)
        breakout_ball_stuck = False
        audio.play('breakout_launch')

    def _breakout_new_level(bump_level: bool):
        """Populate bricks, reset ball position. Optionally bump level for speed ramp."""
        nonlocal breakout_bricks, breakout_level
        if bump_level:
            breakout_level += 1
        breakout_bricks = [[1] * bo.BRICK_COLS for _ in range(bo.BRICK_ROWS)]
        _breakout_reset_ball()

    def _breakout_center_paddle():
        nonlocal breakout_paddle_x
        breakout_paddle_x = (bo.PLAY_W - bo.PADDLE_W) // 2

    def _breakout_reflect_off_paddle():
        """Redirect ball based on where it hit the paddle: edges -> steep angles."""
        nonlocal breakout_ball_vx, breakout_ball_vy
        import math
        ball_center = breakout_ball_x + bo.BALL_SIZE / 2.0
        paddle_center = breakout_paddle_x + bo.PADDLE_W / 2.0
        offset = ball_center - paddle_center
        half = bo.PADDLE_W / 2.0
        norm = max(-1.0, min(1.0, offset / half))
        # Enforce minimum horizontal bias so the ball never returns straight up.
        # A straight-up ball leads to paddle-center ping-pong and stuck states.
        min_norm = 0.2
        if abs(norm) < min_norm:
            if norm == 0:
                norm = min_norm if breakout_ball_vx >= 0 else -min_norm
            else:
                norm = min_norm if norm > 0 else -min_norm
        max_angle = math.radians(60)
        angle = norm * max_angle
        speed = math.hypot(breakout_ball_vx, breakout_ball_vy) or _breakout_current_speed()
        breakout_ball_vx = speed * math.sin(angle)
        breakout_ball_vy = -abs(speed * math.cos(angle))

    def _breakout_brick_rect(col: int, row: int) -> Tuple[int, int, int, int]:
        x = bo.BRICK_SIDE_MARGIN + col * (bo.BRICK_W + bo.BRICK_GAP_X)
        y = bo.BRICK_TOP + row * (bo.BRICK_H + bo.BRICK_GAP_Y)
        return x, y, bo.BRICK_W, bo.BRICK_H

    def _breakout_all_cleared() -> bool:
        for row in breakout_bricks:
            if any(row):
                return False
        return True

    def _breakout_advance_substep(dx: float, dy: float) -> bool:
        """Move the ball by (dx, dy) with collision resolution.

        Returns False if the ball fell past the paddle (life lost).
        """
        nonlocal breakout_ball_x, breakout_ball_y, breakout_ball_vx, breakout_ball_vy, breakout_score

        prev_x = breakout_ball_x
        prev_y = breakout_ball_y
        new_x = prev_x + dx
        new_y = prev_y + dy

        # --- Wall collisions (left/right/top) ---
        if new_x < 0:
            new_x = -new_x
            breakout_ball_vx = -breakout_ball_vx
        elif new_x > bo.PLAY_W - bo.BALL_SIZE:
            over = new_x - (bo.PLAY_W - bo.BALL_SIZE)
            new_x = (bo.PLAY_W - bo.BALL_SIZE) - over
            breakout_ball_vx = -breakout_ball_vx
        if new_y < 0:
            new_y = -new_y
            breakout_ball_vy = -breakout_ball_vy

        # --- Paddle collision (only when descending) ---
        # Use a full AABB overlap test against the paddle rect rather than a
        # "vertical crossing plus horizontal overlap at end-of-step" check.
        # The old crossing test missed diagonal approaches that clipped the
        # paddle's top corner: the ball could cross paddle_top just outside the
        # paddle horizontally, then slide in from the side on the next substep
        # — by which point the "crossed this substep" condition no longer held
        # and the ball passed straight through. Substeps are capped at ≤0.5 px
        # so the ball can't tunnel through the 2 px-tall paddle in one step.
        if breakout_ball_vy > 0:
            paddle_top = bo.PADDLE_Y
            paddle_bot = paddle_top + bo.PADDLE_H
            paddle_left = breakout_paddle_x
            paddle_right = breakout_paddle_x + bo.PADDLE_W
            if (new_x + bo.BALL_SIZE > paddle_left and new_x < paddle_right and
                    new_y + bo.BALL_SIZE > paddle_top and new_y < paddle_bot):
                # Always snap the ball to rest on top of the paddle and apply
                # angle reflection. Side-edge hits produce steep angles (the
                # offset formula maxes out near the paddle end), which is the
                # natural Breakout feel for corner hits.
                new_y = paddle_top - bo.BALL_SIZE
                # Clamp horizontal position so the ball sits within the paddle
                # span — prevents visual overlap with the paddle on edge hits.
                if new_x + bo.BALL_SIZE <= paddle_left:
                    new_x = paddle_left
                elif new_x >= paddle_right:
                    new_x = paddle_right - bo.BALL_SIZE
                breakout_ball_x = new_x
                breakout_ball_y = new_y
                _breakout_reflect_off_paddle()
                audio.play('breakout_paddle')
                return True

        # --- Ball fell past paddle (bottom of play area) ---
        if new_y >= bo.PLAY_H:
            breakout_ball_x = new_x
            breakout_ball_y = new_y
            return False

        # --- Brick collision ---
        # Find the first brick whose rect overlaps the ball's new AABB.
        ball_rect = (new_x, new_y, bo.BALL_SIZE, bo.BALL_SIZE)
        hit_brick = None
        for row_idx, row in enumerate(breakout_bricks):
            for col_idx, alive in enumerate(row):
                if not alive:
                    continue
                bx, by, bw, bh = _breakout_brick_rect(col_idx, row_idx)
                if (ball_rect[0] < bx + bw and ball_rect[0] + ball_rect[2] > bx and
                        ball_rect[1] < by + bh and ball_rect[1] + ball_rect[3] > by):
                    hit_brick = (col_idx, row_idx, bx, by, bw, bh)
                    break
            if hit_brick is not None:
                break

        if hit_brick is not None:
            col_idx, row_idx, bx, by, bw, bh = hit_brick
            # Decide axis of reflection by comparing prior overlap on each axis
            prev_overlap_x = (prev_x < bx + bw) and (prev_x + bo.BALL_SIZE > bx)
            prev_overlap_y = (prev_y < by + bh) and (prev_y + bo.BALL_SIZE > by)
            if prev_overlap_x and not prev_overlap_y:
                # Came vertically into the brick
                breakout_ball_vy = -breakout_ball_vy
                if dy > 0:
                    new_y = by - bo.BALL_SIZE
                else:
                    new_y = by + bh
            elif prev_overlap_y and not prev_overlap_x:
                breakout_ball_vx = -breakout_ball_vx
                if dx > 0:
                    new_x = bx - bo.BALL_SIZE
                else:
                    new_x = bx + bw
            else:
                # Corner hit: flip both
                breakout_ball_vx = -breakout_ball_vx
                breakout_ball_vy = -breakout_ball_vy
                if dx > 0:
                    new_x = bx - bo.BALL_SIZE
                elif dx < 0:
                    new_x = bx + bw
                if dy > 0:
                    new_y = by - bo.BALL_SIZE
                elif dy < 0:
                    new_y = by + bh
            breakout_bricks[row_idx][col_idx] = 0
            tier_idx = row_idx if row_idx < len(bo.ROW_TIERS) else len(bo.ROW_TIERS) - 1
            breakout_score += bo.ROW_TIERS[tier_idx][1]
            audio.play(f'breakout_brick_{tier_idx}')

        breakout_ball_x = new_x
        breakout_ball_y = new_y
        return True

    def _breakout_step(now: float) -> bool:
        """Advance physics by tick_interval. Returns False if game over (lives exhausted)."""
        nonlocal breakout_last_tick, breakout_lives, display_dirty
        nonlocal breakout_ball_vx, breakout_ball_vy
        breakout_last_tick = now
        if breakout_ball_stuck:
            # Ball follows paddle while stuck
            _breakout_reset_ball_on_paddle_only()
            display_dirty = True
            return True

        import math
        # Renormalize speed to the current target so floating-point drift doesn't
        # gradually stall the ball (which caused it to slow down and stop in corners).
        target_speed = _breakout_current_speed()
        cur_speed = math.hypot(breakout_ball_vx, breakout_ball_vy)
        if cur_speed > 1e-6:
            breakout_ball_vx *= target_speed / cur_speed
            breakout_ball_vy *= target_speed / cur_speed
        else:
            # Velocity collapsed — re-launch from paddle to recover.
            _breakout_reset_ball()
            display_dirty = True
            return True

        remaining_t = breakout_tick_interval
        max_step_dist = 0.5
        # Safety cap on substeps (prevents infinite loops if geometry misbehaves).
        for _ in range(256):
            if remaining_t <= 1e-6:
                break
            speed = math.hypot(breakout_ball_vx, breakout_ball_vy)
            if speed < 1e-6:
                break
            # Step size that caps per-substep distance at max_step_dist, using CURRENT velocity
            step_t = min(remaining_t, max_step_dist / speed)
            step_dx = breakout_ball_vx * step_t
            step_dy = breakout_ball_vy * step_t
            alive = _breakout_advance_substep(step_dx, step_dy)
            if not alive:
                breakout_lives -= 1
                if breakout_lives <= 0:
                    display_dirty = True
                    return False
                audio.play('breakout_lose_life')
                _breakout_reset_ball()
                display_dirty = True
                return True
            remaining_t -= step_t

        if _breakout_all_cleared():
            audio.play('breakout_level')
            _breakout_new_level(bump_level=True)

        display_dirty = True
        return True

    def _breakout_reset_ball_on_paddle_only():
        """While ball is stuck, keep it glued to the paddle's current position."""
        nonlocal breakout_ball_x, breakout_ball_y
        breakout_ball_x = float(breakout_paddle_x + (bo.PADDLE_W - bo.BALL_SIZE) // 2)
        breakout_ball_y = float(bo.PADDLE_Y - bo.BALL_SIZE)

    def _enter_breakout():
        nonlocal game_mode, breakout_lives, breakout_score, breakout_level
        nonlocal breakout_game_over, breakout_game_over_ts, breakout_game_over_screen
        nonlocal breakout_game_over_sel, breakout_is_new_high_score
        nonlocal breakout_last_tick, display_dirty, cached_high_scores
        game_mode = "breakout"
        breakout_lives = 3
        breakout_score = 0
        breakout_level = 1
        breakout_game_over = False
        breakout_game_over_ts = 0.0
        breakout_game_over_screen = False
        breakout_game_over_sel = 0
        breakout_is_new_high_score = False
        breakout_last_tick = time.time()
        _breakout_center_paddle()
        _breakout_new_level(bump_level=False)
        cached_high_scores = load_high_scores("breakout")
        display_dirty = True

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
        cached = dep_cache.get(active_screen.get('header', ''))
        if cached and (time.time() - cached['ts']) < DEP_CACHE_MAX_AGE_S:
            departures_all = fd.refresh_mins(cached['rows'])
        else:
            departures_all = []
        departures = _page_slice()
        display_dirty = True
        schedule_fetch(rotate_fetch_delay)

    def _on_rotate(raw_delta: int):  # noqa: D401
        nonlocal last_rotation_accept, last_rotation_action, menu_selection, display_dirty
        nonlocal snake_game_over_sel, last_interaction
        nonlocal breakout_game_over_sel, breakout_paddle_x, breakout_ball_x, breakout_ball_y
        nonlocal breakout_paddle_committed_dir, breakout_paddle_last_pulse_ts
        nonlocal breakout_paddle_opposite_count
        nonlocal username_index, username_scroll_offset
        nonlocal board_menu_sel, shutdown_sel
        now = time.time()
        # Guard: ignore rotation shortly after a button press (mechanical press can jiggle encoder)
        if (now - last_button_event) < rotate_guard_after_button:
            return
        # Breakout live paddle wants every detent — the 80 ms debounce used for
        # navigation would drop most pulses during a fast spin and leave the
        # paddle stationary. Snake wants fast consecutive turns at high speed,
        # which the 80 ms debounce + 300 ms action cooldown together prevent.
        # Use a tight debounce in both game modes (still filters electrical
        # noise) and the normal value for menus/navigation.
        is_breakout_live = (
            game_mode == "breakout"
            and not breakout_game_over
            and not screensaver_active
        )
        is_snake_live = (
            game_mode == "snake"
            and not snake_game_over_screen
            and not screensaver_active
        )
        if is_breakout_live:
            min_interval = 0.005
        elif is_snake_live:
            min_interval = 0.03
        else:
            min_interval = rotation_min_interval
        if now - last_rotation_accept < min_interval:
            return  # debounce / noise filter
        last_rotation_accept = now
        last_interaction = now  # any real rotation resets the screensaver idle timer
        # Screensaver: any rotation wakes it, regardless of current mode
        if screensaver_active:
            _wake_from_screensaver()
            last_rotation_action = now
            return
        # Breakout live paddle: every detent counts — bypass the action cooldown
        if is_breakout_live:
            raw_dir = 1 if raw_delta > 0 else -1
            dt_pulse = now - breakout_paddle_last_pulse_ts
            breakout_paddle_last_pulse_ts = now
            # Commit a new direction when the pulse is slow/isolated (DT is
            # reliable then) or when no direction is committed yet. Within the
            # fast-spin window, pulses normally inherit the last committed
            # direction to ignore noisy DT flips — but if we see several
            # consecutive opposite-direction pulses, that's a real reversal, so
            # flip. This keeps fast spins stable while still letting the user
            # reverse direction mid-spin without a delay.
            if dt_pulse > BREAKOUT_FAST_SPIN_GAP_S or breakout_paddle_committed_dir == 0:
                breakout_paddle_committed_dir = raw_dir
                breakout_paddle_opposite_count = 0
            elif raw_dir == breakout_paddle_committed_dir:
                breakout_paddle_opposite_count = 0
            else:
                breakout_paddle_opposite_count += 1
                if breakout_paddle_opposite_count >= BREAKOUT_REVERSE_CONFIRM_PULSES:
                    breakout_paddle_committed_dir = raw_dir
                    breakout_paddle_opposite_count = 0
            direction = breakout_paddle_committed_dir
            max_x = bo.PLAY_W - bo.PADDLE_W
            breakout_paddle_x = max(0, min(max_x, breakout_paddle_x + direction * BREAKOUT_PADDLE_STEP_PX))
            if breakout_ball_stuck:
                breakout_ball_x = float(breakout_paddle_x + (bo.PADDLE_W - bo.BALL_SIZE) // 2)
                breakout_ball_y = float(bo.PADDLE_Y - bo.BALL_SIZE)
            display_dirty = True
            return
        # Snake mode: dial steers the snake. Bypass the action cooldown so the
        # player can chain rapid turns at high snake speed — turn rate is still
        # gated by the 30 ms debounce above. Without this, the 300 ms cooldown
        # caps turns at ~3/sec while the snake ticks up to 20/sec at top speed.
        if is_snake_live:
            direction = 1 if raw_delta > 0 else -1
            _snake_turn(direction)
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
        # Snake game over screen: dial switches between Play again / Exit
        if game_mode == "snake" and snake_game_over_screen:
            direction = 1 if raw_delta > 0 else -1
            snake_game_over_sel = (snake_game_over_sel + direction) % 2
            display_dirty = True
            last_rotation_action = now
            return
        # Breakout game over screen: dial switches between Play again / Exit
        if game_mode == "breakout" and breakout_game_over_screen:
            direction = 1 if raw_delta > 0 else -1
            breakout_game_over_sel = (breakout_game_over_sel + direction) % 2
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
        pages = active_screen.get('pages', DEPARTURE_PAGES)
        if pages <= 1:
            return  # single-page screen (direct trains): nothing to flip
        # Once user toggles, we no longer force page 0
        if force_first_page:
            force_first_page = False
        page_toggle = (page_toggle + 1) % pages
        if getattr(opts, 'encoder_debug', False):
            print(f"[encoder] page toggle -> page {page_toggle}", file=sys.stderr)
        if page_toggle > 0 and len(departures_all) <= page_toggle * active_screen.get('page_rows', opts.limit):
            schedule_fetch(0.0)  # not enough rows fetched for this page yet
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
        if game_mode == "snake" and not snake_game_over:
            save_high_score("snake", menu_username, len(snake_body) - 3)
            cached_high_scores = load_high_scores("snake")
        elif game_mode == "breakout" and not breakout_game_over:
            save_high_score("breakout", menu_username, breakout_score)
            cached_high_scores = load_high_scores("breakout")
        elif game_mode == "brightness":
            save_setting('brightness_level', brightness_level)
        game_mode = "normal"
        menu_username = "User"
        display_dirty = True
        schedule_fetch(0.0)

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
        nonlocal snake_game_over_sel, pregame_game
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
                schedule_fetch(0.0)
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
        # Single click in menu: go to pregame screen for the selected game
        if game_mode == "menu":
            selected = GAME_LIST[menu_selection]
            if selected == "Snake":
                cached_high_scores = load_high_scores("snake")
                pregame_game = "Snake"
                game_mode = "pregame"
                display_dirty = True
            elif selected == "Breakout":
                cached_high_scores = load_high_scores("breakout")
                pregame_game = "Breakout"
                game_mode = "pregame"
                display_dirty = True
            return
        # Single click in pregame: start the selected game
        if game_mode == "pregame":
            if pregame_game == "Breakout":
                _enter_breakout()
            else:
                _enter_snake()
            return
        # Single click while snake game over screen active: confirm selection
        if game_mode == "snake" and snake_game_over_screen:
            if snake_game_over_sel == 0:
                _enter_snake()
            else:
                _exit_game()
            return
        # Single click while snake active: ignored
        if game_mode == "snake":
            return
        # Single click while breakout game over screen active: confirm selection
        if game_mode == "breakout" and breakout_game_over_screen:
            if breakout_game_over_sel == 0:
                _enter_breakout()
            else:
                _exit_game()
            return
        # Single click while breakout active: launch the ball if stuck, otherwise ignored
        if game_mode == "breakout":
            if breakout_ball_stuck:
                _breakout_launch()
                display_dirty = True
            return
        _wake_from_screensaver()  # reset inactivity timer
        if active_screen.get('type') == 'weather':
            _next_weather_page()
        else:
            _toggle_page()

    # Early encoder init (before RGBMatrix) if requested
    if _HAVE_ENCODER and RotaryEncoder is not None and not getattr(opts, 'no_encoder', False) and getattr(opts, 'encoder_early', False):
        if opts.encoder_debug:
            print("[encoder] Early init requested before RGBMatrix", file=sys.stderr)
        try:
            if opts.encoder_delay > 0:
                if opts.encoder_debug:
                    print(f"[encoder] Sleeping {opts.encoder_delay:.3f}s before early init", file=sys.stderr)
                time.sleep(opts.encoder_delay)
            encoder = RotaryEncoder(
                pin_clk=opts.enc_clk,
                pin_dt=opts.enc_dt,
                pin_sw=opts.enc_sw,
                on_rotate=_on_rotate,
                on_button=_on_button,
                force_polling=opts.enc_poll,
                debug=opts.encoder_debug,
                steps_per_detent=max(1, int(getattr(opts, 'enc_steps_per_detent', 2))),
                directionless=False,
                decoder=getattr(opts, 'enc_decoder', 'quadrature'),
            )
            encoder.start()
            encoder_started_early = True
            print("Rotary encoder active (early)", file=sys.stderr)
        except Exception as e:  # noqa: BLE001
            print(f"[encoder] Early init failed: {e}", file=sys.stderr)

    # Matrix path
    options = RGBMatrixOptions()
    options.rows = opts.rows
    options.cols = opts.cols
    # The rgbmatrix library uses 'hardware_mapping' (older docs sometimes refer to gpio-mapping)
    # Accept --gpio-mapping CLI for user familiarity but map to hardware_mapping attribute.
    try:
        options.hardware_mapping = opts.gpio_mapping  # type: ignore[attr-defined]
    except AttributeError:  # Fallback if attribute name differs in older lib
        # Some very old versions used 'gpio_mapping'; if present, set it dynamically.
        if hasattr(options, 'gpio_mapping'):
            setattr(options, 'gpio_mapping', opts.gpio_mapping)
    options.brightness = day_brightness  # configured value scaled by the menu brightness level
    # Allow user override of PWM / refresh tuning.
    if opts.pwm_lsb_ns is not None:
        # The library rejects values outside 50..3000 and the Python binding then
        # segfaults on the unusable matrix object, so fail with a clear message.
        if not (50 <= int(opts.pwm_lsb_ns) <= 3000):
            print(f"[matrix] --pwm-lsb-ns {opts.pwm_lsb_ns} out of range (50..3000)", file=sys.stderr)
            sys.exit(2)
        options.pwm_lsb_nanoseconds = opts.pwm_lsb_ns
    else:
        options.pwm_lsb_nanoseconds = 130
    if opts.dither_bits is not None:
        options.pwm_dither_bits = opts.dither_bits
    else:
        options.pwm_dither_bits = 1
    # Only set explicit refresh limit if the user asked; letting the library pick often yields less flicker
    if opts.limit_refresh_hz is not None:
        options.limit_refresh_rate_hz = opts.limit_refresh_hz
    # Optional: PWM bit depth (lower can reduce LSB flicker at very low brightness)
    if getattr(opts, 'pwm_bits', None) is not None:
        options.pwm_bits = int(opts.pwm_bits)
    if opts.slowdown_gpio is not None:
        options.gpio_slowdown = opts.slowdown_gpio
    # Debug: print the achieved refresh rate to stdout (manual runs only; spams the journal)
    if getattr(opts, 'show_refresh', False):
        options.show_refresh_rate = True
    # Only set multiplexing/scan parameters if provided; defaults vary by panel generation
    if getattr(opts, 'multiplexing', None) is not None:
        options.multiplexing = int(opts.multiplexing)
    if getattr(opts, 'scan_mode', None) is not None:
        options.scan_mode = int(opts.scan_mode)
    if getattr(opts, 'row_addr_type', None) is not None:
        options.row_address_type = int(opts.row_addr_type)
    # Panel/controller specific tweaks
    if getattr(opts, 'panel_type', None):
        options.panel_type = opts.panel_type
    if getattr(opts, 'led_rgb_sequence', None):
        options.led_rgb_sequence = opts.led_rgb_sequence
    if getattr(opts, 'disable_hardware_pulsing', False):
        options.disable_hardware_pulsing = True
    options.pixel_mapper_config = ""
    if opts.chain > 1:
        options.chain_length = opts.chain
    if opts.parallel > 1:
        options.parallel = opts.parallel

    matrix = RGBMatrix(options = options)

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

    # Rotary encoder integration (post-matrix init if not early) ----------------------
    if _HAVE_ENCODER and RotaryEncoder is not None and not getattr(opts, 'no_encoder', False) and not encoder_started_early:
        def _start_encoder():
            nonlocal encoder
            if opts.encoder_debug:
                print("[encoder] Delayed post-matrix init start", file=sys.stderr)
            time.sleep(0.25 if opts.encoder_delay is None else opts.encoder_delay)
            try:
                # Many pins are used by the RGB matrix HAT. Avoid common conflicts.
                conflict_pins = {4,5,6,12,13,16,17,18,19,20,21,22,23,24,25,26,27}
                user_pins = {opts.enc_clk, opts.enc_dt, opts.enc_sw}
                if conflict_pins & user_pins:
                    print(f"[encoder] Warning: chosen pins {user_pins & conflict_pins} likely conflict with the RGB matrix HAT. Try different GPIOs (e.g., 7, 14, 15) and reboot.", file=sys.stderr)
                # Warn about UART pins - GPIO14/15 are TXD/RXD and may toggle due to serial console
                uart_pins = {14, 15}
                if uart_pins & user_pins:
                    print("[encoder] Warning: using UART pins (GPIO14/15). They can show activity/noise unless serial console/UART is disabled. Prefer other GPIOs for CLK/DT or disable serial.", file=sys.stderr)
                encoder = RotaryEncoder(
                    pin_clk=opts.enc_clk,
                    pin_dt=opts.enc_dt,
                    pin_sw=opts.enc_sw,
                    on_rotate=_on_rotate,  # type: ignore[operator]
                    on_button=_on_button,
                    force_polling=opts.enc_poll,
                    debug=opts.encoder_debug,
                    steps_per_detent=max(1, int(getattr(opts, 'enc_steps_per_detent', 2))),
                    directionless=False,
                    decoder=getattr(opts, 'enc_decoder', 'quadrature'),
                )
                encoder.start()
                print("Rotary encoder active (events or polling)", file=sys.stderr)
            except RuntimeError as e:
                print(f"Rotary encoder event init failed ({e}); continuing without encoder.", file=sys.stderr)
                encoder = None
            except Exception as e:  # noqa: BLE001
                print(f"Failed to init rotary encoder: {e}", file=sys.stderr)
                encoder = None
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

    # Fetch helpers
    def fetch_rows(screen: Dict[str, Any], timeout: float = 10.0) -> List[Dict[str, Any]]:
        # Use a short connect timeout and a moderate read timeout to avoid long stalls on boot
        connect_timeout = min(1.0, max(0.2, timeout / 3.0))
        read_timeout = max(2.5, timeout)
        dest_filter = screen.get('dest_filter')
        if dest_filter:
            # Direct trains: 64 stationboard rows (~300 KB) hold about 12 trains to a big
            # destination, enough for both pages plus spares that let departed trains drop
            # off between fetches.
            rows = fd.fetch_direct_trains(screen['origin'], dest_filter, limit=64,
                                          timeout=(connect_timeout, read_timeout))
            return rows[:TRAIN_ROWS * TRAIN_PAGES + 4]
        # DEPARTURE_PAGES pages of opts.limit rows plus a few spares. The transport filter
        # is applied server-side, so little over-fetch is needed.
        fetch_size = opts.limit * DEPARTURE_PAGES + 4
        rows = fd.fetch_stationboard(
            screen['origin'],
            fetch_size,
            transportations=screen.get('transportations'),
            timeout=(connect_timeout, read_timeout),
        )
        # Apply global CLI destination filter as an additional constraint if provided
        if getattr(opts, 'dest', ''):
            nf_cli = fd._normalize(opts.dest)
            rows = [r for r in rows if fd._normalize(r.get('dest') or '') == nf_cli]
        # Sort strictly by minutes-to-departure for stable ordering across pages
        rows.sort(key=lambda r: r.get('mins', 0))
        # Return enough rows for all pages (and a small safety buffer)
        return rows[: max(opts.limit * DEPARTURE_PAGES + 2, 14)]

    def fetch_weather_for_screen(screen: Dict[str, Any], timeout: float = 6.0) -> WeatherData:
        return fetch_weather(float(screen['lat']), float(screen['lon']), timeout=timeout)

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

    # --- Initial fetch scheduling --------------------------------------------------
    schedule_fetch(0.0)  # fetch immediately on start
    next_periodic_refresh = time.time() + fetch_interval
    process_start_time = time.time()
    fetch_backoff = 1.0  # start very small on boot; ramp up with failures
    # Background fetch control
    fetch_in_flight = False
    current_fetch_timeout = 2.5  # short initial timeout to avoid long stalls at boot

    def start_fetch():
        nonlocal fetch_in_flight, departures, last_fetch_time, fetch_backoff, next_periodic_refresh, current_fetch_timeout
        if fetch_in_flight:
            return
        # Snapshot the active screen at start to fetch a consistent target
        screen_snapshot = dict(active_screen)
        fetch_in_flight = True
        def _worker():
            nonlocal fetch_in_flight, departures, last_fetch_time, fetch_backoff, next_periodic_refresh, current_fetch_timeout, display_dirty
            nonlocal failing_since
            try:
                if screen_snapshot.get('type') == 'weather':
                    # Fetch and cache weather
                    key = f"{screen_snapshot.get('city','')}"
                    try:
                        w_new = fetch_weather_for_screen(screen_snapshot)
                        weather_cache[key] = {'data': w_new, 'ts': time.time()}
                        weather_retry_at.pop(key, None)
                        failing_since = 0.0
                        display_dirty = True
                    except Exception as we:  # noqa: BLE001
                        print(f"[weather] fetch error for {key}: {we}", file=sys.stderr)
                        weather_retry_at[key] = time.time() + WEATHER_RETRY_S
                        failing_since = failing_since or time.time()
                    # Keep departures untouched
                    last_fetch_time = time.time()
                    fetch_backoff = 5.0
                else:
                    rows_local = fetch_rows(screen_snapshot, timeout=current_fetch_timeout)
                    failing_since = 0.0
                    # Only apply if still on the same screen
                    dep_cache[screen_snapshot.get('header', '')] = {'rows': list(rows_local), 'ts': time.time()}
                    if screen_snapshot is active_screen or screen_snapshot.get('header') == active_screen.get('header'):
                        departures_all[:] = rows_local
                        _update_display_rows_from_page()
                        last_fetch_time = time.time()
                        fetch_backoff = 5.0
                        next_periodic_refresh = last_fetch_time + fetch_interval
                        # Gradually increase timeout after a success (cap at 10s)
                        current_fetch_timeout = min(10.0, max(current_fetch_timeout, 3.0))
                    else:
                        # Screen changed while this fetch was running: its own scheduled
                        # fetch was dropped (start_fetch ignores requests while in flight),
                        # so fetch the new screen right away.
                        schedule_fetch(0.0)
                    if screen_snapshot.get('type') == 'home':
                        key = screen_snapshot['city']
                        w_entry = weather_cache.get(key)
                        if ((w_entry is None or (time.time() - w_entry['ts']) >= WEATHER_MAX_AGE_S)
                                and time.time() >= weather_retry_at.get(key, 0.0)):
                            try:
                                weather_cache[key] = {'data': fetch_weather_for_screen(screen_snapshot), 'ts': time.time()}
                                display_dirty = True
                            except Exception as we:  # noqa: BLE001
                                print(f"[weather] fetch error for {key} (home): {we}", file=sys.stderr)
                                weather_retry_at[key] = time.time() + WEATHER_RETRY_S
            except Exception as e:  # noqa: BLE001
                print(f"[fetch] Error fetching departures for '{screen_snapshot.get('header','?')}': {e}", file=sys.stderr)
                failing_since = failing_since or time.time()
                # Quick retry with exponential backoff (cap 60s); also slightly increase timeout
                elapsed = time.time() - process_start_time
                # During the first 20s after boot, keep retries snappy (<= 2s)
                if elapsed < 20.0:
                    fetch_backoff = min(2.0, max(0.5, fetch_backoff * 1.5))
                else:
                    fetch_backoff = min(60.0, max(2.0, fetch_backoff * 1.5))
                current_fetch_timeout = min(10.0, current_fetch_timeout + 1.0)
                schedule_fetch(fetch_backoff)
            finally:
                fetch_in_flight = False
        threading.Thread(target=_worker, daemon=True).start()

    # Single off-screen canvas reused (fix for CreateFrameCanvas spam)
    offscreen = matrix.CreateFrameCanvas()
    # On very early boot, show real clock immediately in auto/skip modes; placeholder only in strict mode without sync
    initial_now = None if time_is_synchronized() else ("--:--" if ntp_wait_mode == 'strict' else None)
    offscreen = draw_frame(offscreen, matrix, renderer, departures, active_screen['header'], active_screen['city_ref'], now_text=initial_now, audio_warning=_audio_warning_active(), loading_phase=0)  # first frame, clears stale panel content
    # Kick off the first fetch immediately if clock is usable
    if time_is_synchronized():
        start_fetch()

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
            # --- Snake game mode ---
            if game_mode == "snake":
                if snake_game_over:
                    if snake_game_over_screen:
                        # Interactive game over menu — wait for player input
                        if display_dirty:
                            score = len(snake_body) - 3
                            offscreen = draw_game_over_frame(offscreen, matrix, renderer,
                                score, snake_game_over_sel, snake_is_new_high_score)
                            display_dirty = False
                    else:
                        # Red flash phase: show for 0.5s then transition to game over menu
                        if now - snake_game_over_ts >= 0.5:
                            snake_game_over_screen = True
                            display_dirty = True
                    time.sleep(poll_interval)
                    continue
                if now >= snake_last_move + snake_move_interval:
                    # Deterministic timing: advance by interval (avoids drift accumulation)
                    if snake_last_move < now - snake_move_interval:
                        snake_last_move = now - snake_move_interval
                    snake_last_move += snake_move_interval
                    alive = _snake_step()
                    if not alive:
                        score = len(snake_body) - 3
                        prev_best = cached_high_scores[0]['score'] if cached_high_scores else -1
                        snake_is_new_high_score = score > prev_best
                        save_high_score("snake", menu_username, score)
                        cached_high_scores = load_high_scores("snake")
                        snake_game_over = True
                        snake_game_over_ts = now
                        audio.play('snake_die')
                        snake_game_over_screen = False
                        offscreen = draw_snake_frame(offscreen, matrix, renderer,
                            snake_body, snake_food, game_over=True,
                            game_x_offset=SNAKE_GAME_X_OFFSET, game_cols=SNAKE_GAME_COLS,
                            username=menu_username, score=score,
                            high_scores=cached_high_scores)
                        time.sleep(poll_interval)
                        continue
                if display_dirty:
                    offscreen = draw_snake_frame(offscreen, matrix, renderer,
                        snake_body, snake_food,
                        game_x_offset=SNAKE_GAME_X_OFFSET, game_cols=SNAKE_GAME_COLS,
                        username=menu_username, score=len(snake_body) - 3,
                        high_scores=cached_high_scores)
                    display_dirty = False
                # Sleep only until next move is due (not a fixed poll_interval),
                # so move timing stays accurate at high speeds
                time_until_move = max(0.005, (snake_last_move + snake_move_interval) - time.time())
                time.sleep(min(time_until_move, poll_interval))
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
                    if pregame_game == "Breakout":
                        offscreen = draw_breakout_pregame_frame(offscreen, matrix, renderer,
                            cached_high_scores)
                    else:
                        offscreen = draw_pregame_frame(offscreen, matrix, renderer,
                            cached_high_scores)
                    display_dirty = False
                time.sleep(poll_interval)
                continue
            # --- Breakout game mode ---
            if game_mode == "breakout":
                if breakout_game_over:
                    if breakout_game_over_screen:
                        if display_dirty:
                            offscreen = draw_breakout_game_over_frame(offscreen, matrix, renderer,
                                breakout_score, breakout_game_over_sel, breakout_is_new_high_score)
                            display_dirty = False
                    else:
                        # Red flash phase: show for 0.5s then transition to game over menu
                        if now - breakout_game_over_ts >= 0.5:
                            breakout_game_over_screen = True
                            display_dirty = True
                    time.sleep(poll_interval)
                    continue
                # Physics tick
                if now >= breakout_last_tick + breakout_tick_interval:
                    alive = _breakout_step(now)
                    if not alive:
                        prev_best = cached_high_scores[0]['score'] if cached_high_scores else -1
                        breakout_is_new_high_score = breakout_score > prev_best
                        save_high_score("breakout", menu_username, breakout_score)
                        cached_high_scores = load_high_scores("breakout")
                        breakout_game_over = True
                        breakout_game_over_ts = now
                        audio.play('breakout_game_over')
                        breakout_game_over_screen = False
                        offscreen = draw_breakout_frame(offscreen, matrix, renderer,
                            (breakout_ball_x, breakout_ball_y), breakout_paddle_x,
                            breakout_bricks, lives=breakout_lives, score=breakout_score,
                            username=menu_username, high_scores=cached_high_scores,
                            game_over=True)
                        time.sleep(poll_interval)
                        continue
                if display_dirty:
                    offscreen = draw_breakout_frame(offscreen, matrix, renderer,
                        (breakout_ball_x, breakout_ball_y), breakout_paddle_x,
                        breakout_bricks, lives=breakout_lives, score=breakout_score,
                        username=menu_username, high_scores=cached_high_scores)
                    display_dirty = False
                time_until_tick = max(0.005, (breakout_last_tick + breakout_tick_interval) - time.time())
                time.sleep(min(time_until_tick, poll_interval))
                continue
            # --- Normal mode ---
            # Fetch if scheduled
            if next_scheduled_fetch and now >= next_scheduled_fetch:
                if not time_is_synchronized():
                    schedule_fetch(min(5.0, fetch_backoff))
                    next_scheduled_fetch = 0.0
                else:
                    start_fetch()
                    next_scheduled_fetch = 0.0
            # Periodic refresh if stale (even without rotation)
            if departures and now >= next_periodic_refresh and not fetch_in_flight:
                schedule_fetch(0.0)
                next_periodic_refresh = now + fetch_interval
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
            if active_screen.get('type') in ('weather', 'home'):
                w_entry = weather_cache.get(f"{active_screen['city']}")
                w_data = w_entry['data'] if w_entry else None
                # While updates are failing, retry every WEATHER_RETRY_S even with recent data,
                # so the offline marker clears soon after the connection is back.
                w_stale = (w_entry is None) or ((now - w_entry['ts']) >= WEATHER_MAX_AGE_S) or bool(failing_since)
                if w_stale and now >= weather_retry_at.get(active_screen['city'], 0.0) \
                        and not fetch_in_flight and not next_scheduled_fetch and time_is_synchronized():
                    schedule_fetch(0.0)
            pending = fetch_in_flight or bool(next_scheduled_fetch)
            if active_screen.get('type') == 'weather':
                loading = (w_data is None) and pending
            else:
                # A recent fetch that found nothing shows 'No departures' instead of a spinner
                # during each re-check.
                c = dep_cache.get(active_screen.get('header', ''))
                known_empty = c is not None and not c['rows'] and (now - c['ts']) < DEP_CACHE_MAX_AGE_S
                loading = (not departures) and pending and not known_empty
            offline = bool(failing_since) and (now - failing_since) >= OFFLINE_AFTER_S and now_txt_override is None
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
                common = dict(now_text=now_txt_override, audio_warning=_audio_warning_active(),
                              loading_phase=spinner_phase if loading else None, night=_label_night(), offline=offline)
                page = 0 if force_first_page else page_toggle
                if active_screen.get('type') == 'weather':
                    offscreen = draw_weather_frame(offscreen, matrix, renderer, active_screen['header'], w_data,
                                                   page=weather_page, **common)
                elif active_screen.get('type') == 'home':
                    offscreen = draw_home_frame(offscreen, matrix, renderer, departures, active_screen['origin'], w_data,
                                                **common)
                elif active_screen.get('dest_filter'):
                    offscreen = draw_train_frame(offscreen, matrix, renderer, departures, active_screen['header'],
                                                 page=page, pages=active_screen.get('pages', 1), **common)
                else:
                    offscreen = draw_frame(offscreen, matrix, renderer, departures, active_screen['header'],
                                           active_screen['city_ref'], page=page,
                                           pages=active_screen.get('pages', DEPARTURE_PAGES), **common)
                drawn_offline = offline
                last_rendered_minute = current_minute
                display_dirty = False
            # No departures and nothing pending: fetch (e.g. time just became synchronized, or a
            # scheduled fetch was dropped because another was in flight). Guarded by the last
            # successful fetch time so a legitimately empty stationboard (late night) is
            # re-checked once per refresh interval instead of in a tight loop.
            if (now_txt_override is None) and not departures and not next_scheduled_fetch and not fetch_in_flight \
                    and active_screen.get('type') != 'weather' and (now - last_fetch_time) >= fetch_interval:
                schedule_fetch(0.0)
            # Sleep until the next interesting event
            t_until_fetch = max(0.0, (next_scheduled_fetch - time.time()) if next_scheduled_fetch else 1.0)
            time.sleep(min(t_until_fetch, poll_interval))
    finally:
        if encoder:
            try:
                encoder.stop()
            except Exception:  # noqa: BLE001
                pass


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description='Show departures on RGB LED matrix')
    p.add_argument('--stop', default=None, help='Stop to start on (default: first stop in the locations file)')
    p.add_argument('--locations', default=None, help='Locations JSON file (default: locations.json in the repo, see locations.example.json)')
    p.add_argument('--dest', default='', help='Optional exact destination filter')
    p.add_argument('--limit', type=int, default=fd.LIMIT, help='Number of departures to display')
    p.add_argument('--refresh', type=int, default=30, help='Refresh interval seconds')
    p.add_argument('--brightness', type=int, default=40, help='Panel brightness (0-100)')
    p.add_argument('--rows', type=int, default=DEFAULT_ROWS, help='Panel rows (height)')
    p.add_argument('--cols', type=int, default=DEFAULT_COLS, help='Panel columns (width)')
    p.add_argument('--gpio-mapping', default='adafruit-hat', help='GPIO mapping (e.g. adafruit-hat)')
    p.add_argument('--chain', type=int, default=1, help='Number of daisy-chained panels')
    p.add_argument('--parallel', type=int, default=1, help='Parallel chains')
    p.add_argument('--all', action='store_true', help='Include all transport types (ignore default tram/train)')
    # Advanced tuning flags (optional)
    p.add_argument('--slowdown-gpio', type=int, choices=[0,1,2,3,4], default=None,
                   help='GPIO slowdown (increase if you see flicker/noise)')
    p.add_argument('--pwm-lsb-ns', type=int, default=None,
                   help='Override pwm_lsb_nanoseconds (timing of LSB pulse)')
    p.add_argument('--limit-refresh-hz', type=int, default=None,
                   help='Hard limit on refresh rate Hz (lower to reduce CPU/flicker)')
    p.add_argument('--show-refresh', action='store_true',
                   help='Debug: continuously print the achieved panel refresh rate (use in a manual run to pick --limit-refresh-hz)')
    p.add_argument('--dither-bits', type=int, default=None,
                   help='Override pwm dither bits (0 to disable, higher = smoother dims)')
    p.add_argument('--pwm-bits', type=int, default=None,
                   help='PWM bit depth (default panel-specific). Try 8-11 to reduce low-brightness flicker')
    p.add_argument('--multiplexing', type=int, default=None,
                   help='Forced multiplexing scheme (e.g., 0/8/16/32/64). Only set if you know your panel spec')
    p.add_argument('--scan-mode', type=int, choices=[0,1], default=None,
                   help='Scan mode: 0 = progressive, 1 = interlaced. Some panels flicker less with 1')
    p.add_argument('--row-addr-type', type=int, choices=[0,1,2,3,4], default=None,
                   help='Row address type (A/B/C/... lines). Matches panel controller generation')
    p.add_argument('--panel-type', default=None,
                   help='Panel type hint (e.g., FM6126A, ICN2038S). Enables panel-specific init sequences')
    p.add_argument('--led-rgb-sequence', default=None,
                   help='Override LED color sequence (e.g., RGB, RBG, GBR). Can affect ghosting/flicker')
    p.add_argument('--disable-hardware-pulsing', action='store_true',
                   help='Disable HAT hardware pulsing; may help on some clones at the cost of CPU')
    # Rotary encoder options
    p.add_argument('--no-encoder', action='store_true', help='Disable rotary encoder even if library present')
    p.add_argument('--enc-clk', type=int, default=10, help='Rotary encoder CLK (A) GPIO (BCM numbering)')
    p.add_argument('--enc-dt', type=int, default=9, help='Rotary encoder DT (B) GPIO (BCM numbering)')
    p.add_argument('--enc-sw', type=int, default=11, help='Rotary encoder switch GPIO (BCM numbering)')
    p.add_argument('--enc-poll', action='store_true', help='Force polling mode instead of interrupt events')
    p.add_argument('--enc-decoder', choices=['quadrature', 'edge'], default='quadrature',
                   help="Rotation decoder (polling mode): 'quadrature' = full CLK/DT state machine, immune to "
                        "contact bounce (default); 'edge' = legacy CLK-rising-edge + DT sample")
    p.add_argument('--encoder-early', action='store_true', help='Initialize rotary encoder before RGBMatrix (try if normal init fails)')
    p.add_argument('--encoder-delay', type=float, default=0.0, help='Delay seconds before encoder init (early or delayed)')
    p.add_argument('--encoder-debug', action='store_true', help='Verbose encoder debug messages')
    p.add_argument('--rotate-fetch-delay', type=float, default=0.5,
                   help='Delay seconds after rotation before fetching new departures (immediate header update)')
    p.add_argument('--rotate-min-interval', type=float, default=0.08,
                   help='Minimum seconds between accepted detents (debounce at app level)')
    p.add_argument('--enc-steps-per-detent', type=int, default=1,
                   help='Quadrature decoder: 4 = one detent per full CLK/DT cycle (KY-040 style, default), '
                        '2 = encoders with a detent every half cycle. Edge decoder: CLK rising edges per detent (usually 1).')
    p.add_argument('--ntp-wait-mode', choices=['auto','strict','skip'], default='auto',
                   help="Time sync strategy at boot: 'auto' (default) trusts RTC or plausible clock, 'strict' waits for NTP, 'skip' never waits")
    # Screensaver options
    p.add_argument('--screensaver-timeout', type=int, default=600,
                   help='Seconds of inactivity before screensaver activates (0 to disable, default 600 = 10min)')
    p.add_argument('--screensaver-brightness', type=int, default=15,
                   help='Screensaver brightness during the day (0-100 of full panel output, default 15). '
                        'With --pwm-bits 7 values below 13 lose the green channel and below 8 vanish.')
    p.add_argument('--screensaver-brightness-night', type=int, default=None,
                   help='Screensaver brightness during night hours (default: same as --screensaver-brightness)')
    p.add_argument('--force-reminder', default='',
                   help='Debug: always show this text as the screensaver reminder line, e.g. "Reminder: Compost"')
    # Dark screensaver options (on top of night dimming)
    p.add_argument('--dark-start', type=int, default=22,
                   help='Hour (0-23) when the dark screensaver mode begins (darkest colours, red reminders). Default 22.')
    p.add_argument('--dark-end', type=int, default=6,
                   help='Hour (0-23) when the dark screensaver mode ends. Default 6. Set start == end to disable.')
    p.add_argument('--dark-pwm-bits', type=int, default=9,
                   help='PWM bit depth used while the dark screensaver is shown (must exceed --pwm-bits to matter; '
                        'each extra bit halves the smallest brightness step and costs ~10 Hz refresh). Default 9, 0 = off.')
    # Night dimming options
    p.add_argument('--night-brightness', type=int, default=None,
                   help='Hardware panel brightness during night hours (0-100, default: same as --brightness)')
    p.add_argument('--night-start', type=int, default=21,
                   help='Hour (0-23) when night dimming begins. Default 21 (9pm).')
    p.add_argument('--night-end', type=int, default=6,
                   help='Hour (0-23) when night dimming ends. Default 6 (6am). Set start == end to disable.')
    # Telegram bot options
    p.add_argument('--telegram-token', default='',
                   help='Telegram Bot API token (enables message overlay feature)')
    p.add_argument('--telegram-chat-id', default='',
                   help='Comma-separated Telegram chat IDs to accept messages from (leave empty to allow all)')
    # Audio options (notification chime + game sounds). Uses ALSA aplay.
    p.add_argument('--no-audio', action='store_true',
                   help='Disable all sound output (notification chime and game sounds)')
    p.add_argument('--audio-device', default='',
                   help='ALSA device for audio output, e.g. "plughw:CARD=USB,DEV=0". '
                        'Run "aplay -l" on the Pi to list cards. Leave empty for system default.')
    p.add_argument('--telegram-sound', default='',
                   help='Path to a custom WAV file to play on incoming Telegram messages. '
                        'Leave empty to use the built-in chime.')
    p.add_argument('--audio-quiet-start', type=int, default=22,
                   help='Hour (0-23) when quiet hours begin and audio is silenced. Default 22 (10pm).')
    p.add_argument('--audio-quiet-end', type=int, default=8,
                   help='Hour (0-23) when quiet hours end. Default 8 (8am). '
                        'Set start == end to disable quiet hours entirely.')
    p.add_argument('--audio-bootup-delay', type=float, default=4.0,
                   help='Seconds to wait after startup before playing the bootup chime. '
                        'Gives USB audio time to enumerate on cold boot. Default 4.0.')
    return p.parse_args(argv)


def _load_dotenv(path: str = '.env') -> Dict[str, str]:
    """Parse a simple KEY=VALUE .env file, ignoring comments and blank lines."""
    env: Dict[str, str] = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if '=' not in line:
                    continue
                key, _, value = line.partition('=')
                env[key.strip()] = value.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return env


def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover
    opts = parse_args(argv)
    # Fall back to .env for Telegram credentials if not supplied via CLI
    env = _load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env'))
    if not opts.telegram_token and env.get('TELEGRAM_TOKEN'):
        opts.telegram_token = env['TELEGRAM_TOKEN']
    if not opts.telegram_chat_id and env.get('TELEGRAM_CHAT_ID'):
        opts.telegram_chat_id = env['TELEGRAM_CHAT_ID']
    if not getattr(opts, 'audio_device', '') and env.get('AUDIO_DEVICE'):
        opts.audio_device = env['AUDIO_DEVICE']
    if not getattr(opts, 'telegram_sound', '') and env.get('TELEGRAM_SOUND'):
        opts.telegram_sound = env['TELEGRAM_SOUND']
    if env.get('NO_AUDIO', '').strip().lower() in ('1', 'true', 'yes'):
        opts.no_audio = True
    if env.get('AUDIO_QUIET_START', '').strip():
        try:
            opts.audio_quiet_start = int(env['AUDIO_QUIET_START'])
        except ValueError:
            pass
    if env.get('AUDIO_QUIET_END', '').strip():
        try:
            opts.audio_quiet_end = int(env['AUDIO_QUIET_END'])
        except ValueError:
            pass
    if env.get('AUDIO_BOOTUP_DELAY', '').strip():
        try:
            opts.audio_bootup_delay = float(env['AUDIO_BOOTUP_DELAY'])
        except ValueError:
            pass
    run_loop(opts)
    return 0
