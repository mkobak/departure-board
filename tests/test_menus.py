"""Menu classes on their own, with a fake board (host)."""
import json

import pytest

import departure_board.menus as M
import departure_board.scores as scores
import departure_board.settings as settings
import departure_board.usernames as usernames
from departure_board.games import SnakeGame


class Host:
    def __init__(self):
        self.menu = None
        self.closed = self.shut_down = False
        self.level = 3
        self.started = None

    def open(self, menu):
        self.menu = menu

    def close(self):
        self.closed = True

    def start_game(self, game_cls, player):
        self.started = (game_cls, player)

    def shutdown(self):
        self.shut_down = True

    def brightness(self):
        return self.level

    def set_brightness(self, level):
        self.level = level


@pytest.fixture
def host(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'SETTINGS_FILE', str(tmp_path / 'settings.json'))
    monkeypatch.setattr(scores, 'SCORES_FILE', str(tmp_path / 'scores.json'))
    monkeypatch.setattr(usernames, 'USERNAMES_FILE', str(tmp_path / 'usernames.json'))
    return Host()


def open_entry(host, label):
    board = M.BoardMenu(host)
    while board.items()[board.sel] != label:
        board.turn(1)
    board.click()
    return board


def test_brightness_stays_in_range_and_is_saved(host, tmp_path):
    board = open_entry(host, 'Brightness')
    setting = host.menu
    for _ in range(10):
        setting.turn(1)
    assert host.level == setting.LEVELS
    assert not setting.turn(1)                     # already at the top: nothing to redraw
    setting.click()
    assert host.menu is board                      # back to the menu, still on Brightness
    assert json.loads((tmp_path / 'settings.json').read_text())['brightness_level'] == setting.LEVELS


def test_back_closes_and_shut_down_needs_yes(host):
    open_entry(host, 'Back')
    assert host.closed
    board = open_entry(host, 'Shut down')
    host.menu.click()                              # No
    assert host.menu is board and not host.shut_down
    board.click()
    host.menu.turn(1)
    host.menu.click()                              # Yes
    assert host.shut_down


def test_games_path_and_telegram_names(host):
    open_entry(host, 'Games')
    players = host.menu
    assert players.message('Cleo\n') and players.names == ['Cleo']   # a Telegram message adds a player
    assert usernames.load_usernames() == ['Cleo']
    players.click()
    assert host.menu.player == 'Cleo'
    host.menu.click()                              # first game in the list
    pregame = host.menu
    pregame.message('Dominika')                    # renames the player (6 characters fit)
    pregame.click()
    assert host.started == (SnakeGame, 'Domini')
