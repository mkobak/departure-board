"""What the games share: play until the game is lost, a short red flash, then a
'Play again' / 'Exit' choice. The board (app.py) feeds input and time and draws."""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple


class Game:
    name = ''                     # key in the high-score file
    LOST_SOUND = ''               # played when the game is lost
    ROTATE_MIN_INTERVAL = 0.08    # seconds between accepted knob detents while playing
    GAME_OVER_FLASH_S = 0.5       # the lost frame (red) shows this long before the choice

    def __init__(self, sound: Optional[Callable[[str], None]] = None):
        self.sound = sound or (lambda name: None)
        self.over = False         # lost
        self.over_ts = 0.0
        self.over_screen = False  # after the flash: Play again / Exit
        self.over_sel = 0         # 0 = Play again, 1 = Exit
        self.new_high = False     # set by the board when the score beats the best so far

    # --- implemented by each game -------------------------------------------------
    score = 0

    def advance(self, now: float) -> Optional[bool]:
        """Move the game on if a step is due: None = not due, True = moved, False = lost."""
        raise NotImplementedError

    def next_step_in(self, now: float) -> float:
        """Seconds until the next step is due."""
        raise NotImplementedError

    def turn(self, direction: int, now: float) -> bool:
        """Knob detent while playing (+1 clockwise). Returns True when a redraw is needed."""
        raise NotImplementedError

    def click(self, now: float) -> bool:
        """Button while playing. Returns True when a redraw is needed."""
        return False

    def draw(self, off, matrix, renderer, username: str, high_scores: List[Dict[str, Any]], game_over: bool = False):
        raise NotImplementedError

    def draw_over(self, off, matrix, renderer):
        raise NotImplementedError

    @staticmethod
    def draw_pregame(off, matrix, renderer, high_scores: List[Dict[str, Any]]):
        raise NotImplementedError

    # --- shared flow ---------------------------------------------------------------
    def update(self, now: float) -> Tuple[bool, bool]:
        """Advance the game. Returns (redraw, just_lost)."""
        if self.over:
            if not self.over_screen and now - self.over_ts >= self.GAME_OVER_FLASH_S:
                self.over_screen = True
                return True, False
            return False, False
        moved = self.advance(now)
        if moved is False:
            self.over, self.over_ts = True, now
            self.sound(self.LOST_SOUND)
            return True, True
        return bool(moved), False

    def choose(self, direction: int) -> bool:
        """Knob on the game-over screen: switch between Play again and Exit."""
        if not self.over_screen:
            return False
        self.over_sel = (self.over_sel + direction) % 2
        return True

    def render(self, off, matrix, renderer, username: str, high_scores: List[Dict[str, Any]]):
        if self.over_screen:
            return self.draw_over(off, matrix, renderer)
        return self.draw(off, matrix, renderer, username, high_scores, game_over=self.over)
