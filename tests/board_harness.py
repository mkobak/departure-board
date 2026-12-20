"""Runs the real main loop (app.run_loop) in a thread with the fake panel and encoder and
canned data, records which draw function produced each frame, and stops the board the way
systemd does (SIGTERM). Used by test_board.py and test_games.py."""
import json
import signal
import threading
import time

import rotary_encoder  # the fake from tests/fakes

import departure_board.app as A
import departure_board.cli as cli
import departure_board.fetcher as fetcher
import departure_board.scores as scores
import departure_board.screens as screens
import departure_board.menus as menus
import departure_board.settings as S
import departure_board.usernames as usernames
from departure_board import drawing
from departure_board.games import breakout, snake
from sample_data import dep_row, train_row, weather

LOCATIONS = {
    'home': {'weather': 'Testcity', 'stop': 'Town, Square'},
    'stops': [{'stop': 'Town, Square'},
              {'stop': 'Town, Station', 'header': 'Town → City', 'dest': 'City HB', 'transport': ['train']}],
    'weather': [{'name': 'Testcity', 'lat': 47.0, 'lon': 7.0}],
}
# Frames are recorded under a label: (module, function, label). Each function is patched in
# the module that defines it and under any name the board's modules imported it as.
USERS = [A, screens, menus]
DRAWS = [(drawing, name, name) for name in (
    'draw_frame', 'draw_train_frame', 'draw_home_frame', 'draw_weather_frame', 'draw_screensaver_frame',
    'draw_board_menu_frame', 'draw_level_frame')] + [
                (drawing, 'draw_username_frame', 'players'), (drawing, 'draw_menu_frame', 'games'),
                (snake, 'draw_pregame_frame', 'snake_pregame'), (snake, 'draw_snake_frame', 'snake'),
                (snake, 'draw_game_over_frame', 'snake_over'),
                (breakout, 'draw_pregame_frame', 'breakout_pregame'), (breakout, 'draw_breakout_frame', 'breakout'),
                (breakout, 'draw_game_over_frame', 'breakout_over')]
PLAYERS = ['Ann', 'Bo']
PAUSE = 0.4   # between inputs: longer than the app's rotation cooldown (0.3 s)


class Board:
    def __init__(self, monkeypatch, tmp_path, *args):
        self.offline = False
        self.frames = []          # (draw function name, kwargs) in order
        loc = tmp_path / 'locations.json'
        loc.write_text(json.dumps(LOCATIONS), encoding='utf-8')
        monkeypatch.setattr(S, 'SETTINGS_FILE', str(tmp_path / 'settings.json'))
        monkeypatch.setattr(scores, 'SCORES_FILE', str(tmp_path / 'highscores.json'))
        monkeypatch.setattr(usernames, 'USERNAMES_FILE', str(tmp_path / 'usernames.json'))
        (tmp_path / 'usernames.json').write_text(json.dumps(PLAYERS))
        monkeypatch.setattr(A.fd, 'fetch_stationboard', self._stationboard)
        monkeypatch.setattr(A.fd, 'fetch_direct_trains', self._trains)
        monkeypatch.setattr(fetcher, 'fetch_weather', self._weather)
        for module, name, label in DRAWS:
            original = getattr(module, name)
            recorder = self._recorder(label, original)
            monkeypatch.setattr(module, name, recorder)
            for user in USERS:
                for alias in [n for n in dir(user) if getattr(user, n) is original]:
                    monkeypatch.setattr(user, alias, recorder)
        self.handlers = {}
        monkeypatch.setattr(A.signal, 'signal', lambda sig, handler: self.handlers.__setitem__(sig, handler))
        rotary_encoder.RotaryEncoder.inst = None
        opts = cli.parse_args(['--locations', str(loc), '--no-audio', '--audio-bootup-delay', '0',
                             '--ntp-wait-mode', 'skip', '--encoder-delay', '0', '--rotate-fetch-delay', '0.05',
                             '--brightness', '60', '--night-start', '0', '--night-end', '0', *args])
        self.thread = threading.Thread(target=A.run_loop, args=(opts,), daemon=True)
        self.thread.start()
        self.encoder = self._wait(lambda: rotary_encoder.RotaryEncoder.inst, 'encoder start')

    # canned network
    def _check(self):
        if self.offline:
            raise ConnectionError('simulated outage')

    def _stationboard(self, station, limit, transportations=None, timeout=None):
        self._check()
        return [dep_row('T', '8', 'North', 4), dep_row('T', '8', 'South', 6)] + \
               [dep_row('T', str(n), f'Place {n}', 7 + n) for n in range(12)]

    def _trains(self, station, dest, limit=48, timeout=None):
        self._check()
        return [train_row(f'IR{n}', f'17:{10 + n:02d}') for n in range(10)]

    def _weather(self, lat, lon, timeout=6.0):
        self._check()
        return weather()

    def _recorder(self, name, draw):
        def record(*args, **kwargs):
            self.frames.append((name, kwargs))
            self.last_args = args
            return draw(*args, **kwargs)
        return record

    # helpers
    def _wait(self, cond, what, timeout=5.0):
        end = time.time() + timeout
        while time.time() < end:
            value = cond()
            if value:
                return value
            time.sleep(0.02)
        raise AssertionError(f'timed out waiting for {what}; last frames: {self.frames[-3:]}')

    def wait_frame(self, name, timeout=5.0, **kw):
        """Wait until the frame on screen was drawn by `name` with keyword arguments including `kw`."""
        def match():
            if not self.frames:
                return False
            n, k = self.frames[-1]
            return n == name and all(k.get(a) == v for a, v in kw.items())
        self._wait(match, f'{name} {kw}', timeout)

    def turn(self, d):
        self.encoder.turn(d)
        time.sleep(PAUSE)

    def click(self):
        self.encoder.click()
        time.sleep(PAUSE)

    def hold(self):
        self.encoder.press()
        time.sleep(1.2)            # the board opens the menu after 1 s held (MENU_HOLD_S)
        self.encoder.release()
        time.sleep(PAUSE)

    def stop(self):
        self.handlers[signal.SIGTERM](signal.SIGTERM, None)
        self.thread.join(5)
        assert not self.thread.is_alive()


