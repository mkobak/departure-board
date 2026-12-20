"""The board's main loop end to end: navigation, the hold menu with brightness, waking from
the screensaver, the offline marker (see board_harness.py)."""
import json

from rgbmatrix import RGBMatrix  # the fake from tests/fakes

import departure_board.app as A
import departure_board.fetcher as fetcher


def test_navigation_and_pages(start_board):
    b = start_board('--screensaver-timeout', '0')
    b.wait_frame('draw_home_frame', loading_phase=None)
    b.turn(1)
    b.wait_frame('draw_frame', page=0, pages=3)
    b.click()
    b.wait_frame('draw_frame', page=1, pages=3)
    b.turn(1)
    b.wait_frame('draw_train_frame', page=0, pages=2)
    b.click()
    b.wait_frame('draw_train_frame', page=1, pages=2)
    b.turn(1)
    b.wait_frame('draw_weather_frame', page=0)
    b.turn(1)                                      # wraps around to home
    b.wait_frame('draw_home_frame')


def test_hold_menu_and_brightness(start_board, tmp_path):
    b = start_board('--screensaver-timeout', '0')
    b.wait_frame('draw_home_frame')
    b.hold()
    b.wait_frame('draw_board_menu_frame')
    b.turn(1)                                      # Brightness
    b.click()
    b.wait_frame('draw_level_frame')
    before = RGBMatrix.last.brightness
    b.turn(1)
    assert RGBMatrix.last.brightness > before
    b.click()                                      # keep it, back to the menu
    b.wait_frame('draw_board_menu_frame')
    assert json.loads((tmp_path / 'settings.json').read_text())['brightness_level'] == 4
    b.hold()                                       # holding again leaves the menu
    b.wait_frame('draw_home_frame')


def test_wake_from_screensaver_shows_home(start_board):
    b = start_board('--screensaver-timeout', '1')
    b.turn(1)
    b.wait_frame('draw_frame')
    b.wait_frame('draw_screensaver_frame', timeout=3)
    b.click()
    b.wait_frame('draw_home_frame')


def test_offline_marker(start_board, monkeypatch):
    monkeypatch.setattr(fetcher, 'OFFLINE_AFTER_S', 0.5)
    b = start_board('--screensaver-timeout', '0')
    b.offline = True
    b.turn(1)                                      # fetches for the stop now fail
    b.wait_frame('draw_frame', offline=True, timeout=8)
    b.offline = False
    b.wait_frame('draw_frame', offline=False, timeout=8)


def test_shut_down_asks_first(start_board, monkeypatch):
    calls = []
    monkeypatch.setattr(A.subprocess, 'run', lambda cmd, **kw: calls.append(cmd) or
                        type('Result', (), {'returncode': 0, 'stderr': b''})())
    b = start_board('--screensaver-timeout', '0')
    b.wait_frame('draw_home_frame')
    b.hold()
    b.wait_frame('draw_board_menu_frame')
    b.turn(1)
    b.turn(1)                                      # Shut down
    b.click()
    b.wait_frame('draw_board_menu_frame')
    assert b.last_args[4] == ['No', 'Yes'] and b.last_args[5] == 0
    b.click()                                      # No: back to the menu, still on Shut down
    assert b.last_args[4][b.last_args[5]] == 'Shut down' and not calls
    b.click()
    b.turn(1)                                      # Yes
    b.click()
    b._wait(lambda: calls, 'poweroff')
    assert calls == [['sudo', '-n', '/sbin/poweroff']]


def test_menu_back_and_timeout(start_board, monkeypatch):
    monkeypatch.setattr(A, 'MENU_IDLE_S', 3.0)      # (counts from the press that opened the menu)
    b = start_board('--screensaver-timeout', '0')
    b.wait_frame('draw_home_frame')
    b.hold()
    for _ in range(3):
        b.turn(1)                                  # Back
    b.click()
    b.wait_frame('draw_home_frame')
    b.hold()
    b.click()                                      # Games: the player list ...
    b.wait_frame('players')
    b.wait_frame('draw_home_frame', timeout=6)     # ... closes by itself
