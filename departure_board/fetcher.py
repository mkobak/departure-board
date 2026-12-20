"""Fetching departures and weather for the screen on display, in a background thread.

The board asks for fetches (schedule) and calls run() on every pass of its main loop;
run() starts scheduled fetches and decides when data needs refreshing. Results land in
small caches (departures per screen, weather per city). New departures for the screen on
display are handed to on_departures, new weather triggers on_weather (both run in the
fetch thread). Failures are retried with a growing pause; offline() says whether they have
been failing long enough to mark the board as offline.
"""
from __future__ import annotations

import argparse
import sys
import threading
import time
from typing import Any, Callable, Dict, List, Optional

import fetch_departures as fd

from .drawing import DEPARTURE_PAGES, TRAIN_PAGES, TRAIN_ROWS
from .weather import WeatherData, fetch_weather

DEP_CACHE_MAX_AGE_S = 600.0   # a screen's last departures are reused this long when switching back
WEATHER_MAX_AGE_S = 600.0     # refresh the weather of the shown city after this
WEATHER_RETRY_S = 60.0        # wait this long after a failed weather fetch
# Offline marker: fetches have failed for this long without a success in between
# (shown data may be outdated; departure minutes still count down).
OFFLINE_AFTER_S = 120.0

Screen = Dict[str, Any]
Rows = List[Dict[str, Any]]


class Fetcher:
    def __init__(self, opts: argparse.Namespace, current_screen: Callable[[], Screen],
                 on_departures: Callable[[Rows], None], on_weather: Callable[[], None]):
        self.opts = opts
        self.current_screen = current_screen
        self.on_departures = on_departures
        self.on_weather = on_weather
        self.interval = max(15.0, float(opts.refresh))   # periodic refresh (>= 15 s)
        self.dep_cache: Dict[str, Dict[str, Any]] = {}     # screen header -> {'rows', 'ts'}
        self.weather_cache: Dict[str, Dict[str, Any]] = {} # city -> {'data', 'ts'}
        self.weather_retry_at: Dict[str, float] = {}       # city -> earliest attempt after a failure
        self.failing_since = 0.0      # first failure since the last success (0 = fine)
        self.in_flight = False
        self.next_at = 0.0            # when the next fetch is due (0 = none scheduled)
        self.started = time.time()
        self.last_fetch = 0.0         # last fetch that delivered (or, for weather, was tried)
        self.next_refresh = self.started + self.interval
        self.backoff = 1.0            # start very small on boot; ramp up with failures
        self.timeout = 2.5            # short at boot to avoid long stalls; grows after a success
        self.schedule(0.0)            # fetch right away

    # --- asking for data ---------------------------------------------------------------
    def schedule(self, delay: float = 0.0) -> None:
        """Fetch the screen on display after `delay` seconds (an earlier request wins)."""
        t = time.time() + delay
        if self.next_at == 0.0 or t < self.next_at:
            self.next_at = t

    def run(self, now: float, has_rows: bool, clock_ok: bool) -> None:
        """Called on every pass of the board's main loop (normal mode). has_rows: the
        screen shows departures; clock_ok: the system time can be trusted."""
        screen = self.current_screen()
        if self.next_at and now >= self.next_at:
            if clock_ok:
                self.next_at = 0.0
                self._start(screen)
            else:
                self.next_at = now + min(5.0, self.backoff)   # wait for the clock
        # Periodic refresh while departures are shown
        if has_rows and now >= self.next_refresh and not self.in_flight:
            self.schedule(0.0)
            self.next_refresh = now + self.interval
        if not clock_ok or self.in_flight or self.next_at:
            return
        if screen.get('type') in ('weather', 'home'):
            # While fetches are failing, retry every WEATHER_RETRY_S even with recent data,
            # so the offline marker clears soon after the connection is back.
            entry = self.weather_cache.get(screen['city'])
            stale = entry is None or now - entry['ts'] >= WEATHER_MAX_AGE_S or bool(self.failing_since)
            if stale and now >= self.weather_retry_at.get(screen['city'], 0.0):
                self.schedule(0.0)
                return
        # No departures and nothing pending: fetch (e.g. the clock just became trusted). Once
        # per interval, so a legitimately empty stationboard (late night) is not hammered.
        if not has_rows and screen.get('type') != 'weather' and now - self.last_fetch >= self.interval:
            self.schedule(0.0)

    @property
    def pending(self) -> bool:
        """A fetch is running or scheduled."""
        return self.in_flight or bool(self.next_at)

    def wait_time(self, now: float) -> float:
        """Seconds until the next scheduled fetch (1 s when none is)."""
        return max(0.0, self.next_at - now) if self.next_at else 1.0

    # --- reading results ---------------------------------------------------------------
    def cached_rows(self, screen: Screen, now: float) -> Optional[Rows]:
        """The screen's last fetched departures if recent enough to show, else None."""
        entry = self.dep_cache.get(screen.get('header', ''))
        if entry and now - entry['ts'] < DEP_CACHE_MAX_AGE_S:
            return entry['rows']
        return None

    def known_empty(self, screen: Screen, now: float) -> bool:
        """A recent fetch for this screen found no departures."""
        rows = self.cached_rows(screen, now)
        return rows is not None and not rows

    def weather(self, city: str) -> Optional[WeatherData]:
        entry = self.weather_cache.get(city)
        return entry['data'] if entry else None

    def offline(self, now: float) -> bool:
        return bool(self.failing_since) and now - self.failing_since >= OFFLINE_AFTER_S

    # --- fetching ----------------------------------------------------------------------
    def _start(self, screen: Screen) -> None:
        if self.in_flight:
            return
        self.in_flight = True
        threading.Thread(target=self._worker, args=(dict(screen),), daemon=True).start()

    def _worker(self, screen: Screen) -> None:
        try:
            if screen.get('type') == 'weather':
                self._fetch_weather(screen, count_failure=True)
                self.last_fetch = time.time()
                self.backoff = 5.0
                return
            rows = self.fetch_rows(screen, timeout=self.timeout)
            self.failing_since = 0.0
            self.dep_cache[screen.get('header', '')] = {'rows': list(rows), 'ts': time.time()}
            if screen.get('header') == self.current_screen().get('header'):
                self.on_departures(rows)
                self.last_fetch = time.time()
                self.backoff = 5.0
                self.next_refresh = self.last_fetch + self.interval
                self.timeout = min(10.0, max(self.timeout, 3.0))   # more patience once it works
            else:
                # The screen changed while this fetch was running: its own scheduled fetch
                # was dropped (only one runs at a time), so fetch the new screen right away.
                self.schedule(0.0)
            if screen.get('type') == 'home':
                entry = self.weather_cache.get(screen['city'])
                if ((entry is None or time.time() - entry['ts'] >= WEATHER_MAX_AGE_S)
                        and time.time() >= self.weather_retry_at.get(screen['city'], 0.0)):
                    self._fetch_weather(screen, count_failure=False)
        except Exception as e:  # noqa: BLE001
            print(f"[fetch] Error fetching departures for '{screen.get('header', '?')}': {e}", file=sys.stderr)
            self.failing_since = self.failing_since or time.time()
            # Retry with a growing pause (snappy in the first 20 s after boot, then up to
            # 60 s) and a little more patience each time.
            if time.time() - self.started < 20.0:
                self.backoff = min(2.0, max(0.5, self.backoff * 1.5))
            else:
                self.backoff = min(60.0, max(2.0, self.backoff * 1.5))
            self.timeout = min(10.0, self.timeout + 1.0)
            self.schedule(self.backoff)
        finally:
            self.in_flight = False

    def _fetch_weather(self, screen: Screen, count_failure: bool) -> None:
        """Weather for a weather or home screen. Failures are retried after
        WEATHER_RETRY_S; they count towards the offline marker only on weather screens
        (the home screen's departures already tell whether the board is online)."""
        city = screen['city']
        try:
            data = fetch_weather(float(screen['lat']), float(screen['lon']), timeout=6.0)
        except Exception as e:  # noqa: BLE001
            print(f"[weather] fetch error for {city}: {e}", file=sys.stderr)
            self.weather_retry_at[city] = time.time() + WEATHER_RETRY_S
            if count_failure:
                self.failing_since = self.failing_since or time.time()
            return
        self.weather_cache[city] = {'data': data, 'ts': time.time()}
        self.weather_retry_at.pop(city, None)
        if count_failure:
            self.failing_since = 0.0
        self.on_weather()

    def fetch_rows(self, screen: Screen, timeout: float = 10.0) -> Rows:
        """Departures for a stop screen, or the direct trains for a train screen."""
        opts = self.opts
        # A short connect timeout and a moderate read timeout avoid long stalls at boot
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
        rows = fd.fetch_stationboard(screen['origin'], opts.limit * DEPARTURE_PAGES + 4,
                                     transportations=screen.get('transportations'),
                                     timeout=(connect_timeout, read_timeout))
        # Global CLI destination filter (--dest) as an additional constraint
        if getattr(opts, 'dest', ''):
            want = fd._normalize(opts.dest)
            rows = [r for r in rows if fd._normalize(r.get('dest') or '') == want]
        rows.sort(key=lambda r: r.get('mins', 0))   # stable order across pages
        return rows[:max(opts.limit * DEPARTURE_PAGES + 2, 14)]
