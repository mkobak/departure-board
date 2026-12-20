"""The menu screens: the board menu (hold the button) and everything it opens.

Each menu is a small class: turn() for the knob, click() for a short press, draw(), and
optionally leave() (called when the menu is left by holding the button or by sitting
idle) and message() (a Telegram message arriving while it is open). Menus move on by
calling the board through `host`:

  host.open(menu)                    show another menu
  host.close()                       back to the departure board
  host.start_game(game_cls, player)  start a game
  host.shutdown()                    shut the Pi down
  host.brightness() / host.set_brightness(level)

Adding a board menu entry: one line in BoardMenu.ITEMS. Adding a setting with levels:
a LevelSetting subclass (see BrightnessSetting) plus its line in ITEMS.
"""
from __future__ import annotations

from typing import Any, Callable, List, Optional, Tuple, Type

from .brightness import BRIGHTNESS_STEPS
from .drawing import (MAX_VISIBLE_USERNAMES, draw_board_menu_frame, draw_level_frame, draw_menu_frame,
                      draw_username_frame)
from .games import GAME_LIST, GAMES
from .scores import load_high_scores
from .settings import save_setting
from .usernames import load_usernames, save_username


class Menu:
    SHOWS_CLOCK = False   # draws the header clock: redraw when the minute changes

    def __init__(self, host: Any, parent: Optional['Menu'] = None):
        self.host = host
        self.parent = parent   # where a 'done' click goes back to

    def turn(self, direction: int) -> bool:
        """Knob turned one step (+1 clockwise). Returns whether to redraw."""
        return False

    def click(self) -> None:
        """Short press."""

    def leave(self) -> None:
        """The menu is left for the board (button held, or idle too long)."""

    def message(self, text: str) -> bool:
        """A Telegram message arrived while open. True if the menu used it (otherwise it
        is shown on the board afterwards)."""
        return False

    def draw(self, off, matrix, renderer, night: bool = False):
        raise NotImplementedError


class ListMenu(Menu):
    """A list of entries under the usual header; the knob moves the marker."""
    SHOWS_CLOCK = True
    TITLE = ''

    def __init__(self, host: Any, parent: Optional[Menu] = None):
        super().__init__(host, parent)
        self.sel = 0

    def items(self) -> List[str]:
        raise NotImplementedError

    def turn(self, direction: int) -> bool:
        self.sel = (self.sel + direction) % len(self.items())
        return True

    def draw(self, off, matrix, renderer, night: bool = False):
        return draw_board_menu_frame(off, matrix, renderer, self.TITLE, self.items(), self.sel, night=night)


# --- Settings ------------------------------------------------------------------------

class LevelSetting(Menu):
    """A setting with levels 1..LEVELS: turn to change (takes effect at once), press to
    keep it and go back. Saved to .settings.json under KEY, also when left by holding
    the button or sitting idle."""
    SHOWS_CLOCK = True
    TITLE = ''
    KEY = ''
    LEVELS = 5

    def __init__(self, host: Any, parent: Optional[Menu] = None):
        super().__init__(host, parent)
        self.level = self.current()

    def current(self) -> int:
        """The level in use when the setting is opened."""
        raise NotImplementedError

    def apply(self, level: int) -> None:
        """Make `level` take effect."""

    def turn(self, direction: int) -> bool:
        level = max(1, min(self.LEVELS, self.level + direction))
        if level == self.level:
            return False
        self.level = level
        self.apply(level)
        return True

    def click(self) -> None:
        self.leave()
        self.host.open(self.parent)

    def leave(self) -> None:
        save_setting(self.KEY, self.level)

    def draw(self, off, matrix, renderer, night: bool = False):
        return draw_level_frame(off, matrix, renderer, self.TITLE, self.level, self.LEVELS, night=night)


class BrightnessSetting(LevelSetting):
    TITLE = 'Brightness'
    KEY = 'brightness_level'
    LEVELS = len(BRIGHTNESS_STEPS)

    def current(self) -> int:
        return self.host.brightness()

    def apply(self, level: int) -> None:
        self.host.set_brightness(level)


# --- Shutting down ---------------------------------------------------------------------

class ShutdownMenu(ListMenu):
    TITLE = 'Shut down?'

    def items(self) -> List[str]:
        return ['No', 'Yes']

    def click(self) -> None:
        if self.sel == 1:
            self.host.shutdown()
        else:
            self.host.open(self.parent)


# --- Games: player -> game -> high scores -> play ----------------------------------------

class PlayerMenu(Menu):
    """Who is playing. A Telegram message adds a player name."""

    def __init__(self, host: Any, parent: Optional[Menu] = None):
        super().__init__(host, parent)
        self.names: List[str] = load_usernames()
        self.sel = 0
        self.scroll = 0

    def turn(self, direction: int) -> bool:
        if self.names:
            self.sel = (self.sel + direction) % len(self.names)
            if self.sel >= self.scroll + MAX_VISIBLE_USERNAMES:
                self.scroll = self.sel - MAX_VISIBLE_USERNAMES + 1
            elif self.sel < self.scroll:
                self.scroll = self.sel
        return True

    def click(self) -> None:
        player = self.names[self.sel] if self.names else 'Player'
        self.host.open(GameListMenu(self.host, self, player))

    def message(self, text: str) -> bool:
        name = text.strip()
        if name and name not in self.names:
            self.names.append(name)
            save_username(name)
        return True

    def draw(self, off, matrix, renderer, night: bool = False):
        return draw_username_frame(off, matrix, renderer, self.names, self.sel, self.scroll)


class _PlayerMessage(Menu):
    """Game list and pre-game screen: a Telegram message renames the player."""
    player = 'User'

    def message(self, text: str) -> bool:
        self.player = text.strip()[:6] or 'User'
        return True


class GameListMenu(_PlayerMessage):
    def __init__(self, host: Any, parent: Optional[Menu], player: str):
        super().__init__(host, parent)
        self.player = player
        self.sel = 0

    def turn(self, direction: int) -> bool:
        self.sel = (self.sel + direction) % len(GAME_LIST)
        return True

    def click(self) -> None:
        self.host.open(PregameMenu(self.host, self, GAMES[GAME_LIST[self.sel]], self.player))

    def draw(self, off, matrix, renderer, night: bool = False):
        return draw_menu_frame(off, matrix, renderer, GAME_LIST, self.sel)


class PregameMenu(_PlayerMessage):
    """The game's high scores; a press starts it."""

    def __init__(self, host: Any, parent: Optional[Menu], game_cls: Type, player: str):
        super().__init__(host, parent)
        self.game_cls = game_cls
        self.player = player
        self.scores = load_high_scores(game_cls.name)

    def click(self) -> None:
        self.host.start_game(self.game_cls, self.player)

    def draw(self, off, matrix, renderer, night: bool = False):
        return self.game_cls.draw_pregame(off, matrix, renderer, self.scores)


# --- The board menu ------------------------------------------------------------------------

class BoardMenu(ListMenu):
    """Opened by holding the button on the board. Entries: label and the menu it opens
    (None: back to the board)."""
    TITLE = 'Menu'
    ITEMS: List[Tuple[str, Optional[Callable[..., Menu]]]] = [
        ('Games', PlayerMenu),
        ('Brightness', BrightnessSetting),
        ('Shut down', ShutdownMenu),
        ('Back', None),
    ]

    def items(self) -> List[str]:
        return [label for label, _ in self.ITEMS]

    def click(self) -> None:
        opens = self.ITEMS[self.sel][1]
        if opens is None:
            self.host.close()
        else:
            self.host.open(opens(self.host, self))
