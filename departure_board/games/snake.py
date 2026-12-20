"""Snake game: rendering and logic."""
from __future__ import annotations

import random
import time
from typing import Any, Dict, List, Optional, Tuple

from ..font import CHAR_H, LINE_SPACING
from ..constants import BOARD_MARGIN
from ..renderer import Renderer, make_draw_helpers
from ..drawing import _normalize_for_display
from .base import Game


def draw_pregame_frame(off, matrix, renderer: Renderer, high_scores: List[Dict[str, Any]]):
    """Draw the pre-game screen with > Play and top 3 high scores."""
    off.Fill(0, 0, 0)
    _, draw_text, measure = make_draw_helpers(off, renderer)
    line_h = CHAR_H + LINE_SPACING
    cx = lambda t: max(BOARD_MARGIN, (renderer.cols - measure(t)) // 2)
    y = BOARD_MARGIN + 4

    play_text = _normalize_for_display("> Play")
    draw_text(cx(play_text), y, play_text)
    y += line_h + 4

    top3 = high_scores[:3]
    if top3:
        for i, entry in enumerate(top3):
            hs_name = _normalize_for_display(entry['name'])
            hs_text = _normalize_for_display(f"{i + 1}. {hs_name} {entry['score']}")
            draw_text(cx(hs_text), y, hs_text)
            y += line_h
            if y + CHAR_H > renderer.rows - BOARD_MARGIN:
                break

    return matrix.SwapOnVSync(off)


def draw_game_over_frame(off, matrix, renderer: Renderer, score: int, sel: int, is_new_high_score: bool):
    """Draw the game over screen with 4 lines: title, score, Play again, Exit."""
    off.Fill(0, 0, 0)
    _, draw_text, measure = make_draw_helpers(off, renderer)
    line_h = CHAR_H + LINE_SPACING
    cx = lambda t: max(BOARD_MARGIN, (renderer.cols - measure(t)) // 2)
    y = BOARD_MARGIN + 4

    title = _normalize_for_display("Game over")
    draw_text(cx(title), y, title)
    y += line_h + 2

    score_line = _normalize_for_display(f"New high score: {score}" if is_new_high_score else f"Score: {score}")
    draw_text(cx(score_line), y, score_line)
    y += line_h + 2

    play_again = _normalize_for_display(">Play again" if sel == 0 else " Play again")
    draw_text(cx(play_again), y, play_again)
    y += line_h

    exit_text = _normalize_for_display(">Exit" if sel == 1 else " Exit")
    draw_text(cx(exit_text), y, exit_text)

    return matrix.SwapOnVSync(off)


def draw_snake_frame(off, matrix, renderer: Renderer,
                     snake_body: List[Tuple[int, int]], snake_food: Optional[Tuple[int, int]],
                     game_over: bool = False, cell: int = 2,
                     game_x_offset: int = 44,
                     username: str = "Anonymous", score: int = 0,
                     high_scores: Optional[List[Dict[str, Any]]] = None, **_kw):
    """Draw the snake game with left score panel and right play area."""
    off.Fill(0, 0, 0)

    panel_x = BOARD_MARGIN + 2  # left margin for score panel content
    panel_width = game_x_offset - panel_x - 1  # usable panel content width
    separator_x = game_x_offset - 1  # vertical divider line

    # --- Score Panel (left side) ---
    _, draw_text, measure = make_draw_helpers(off, renderer)
    line_h = CHAR_H + LINE_SPACING
    y = BOARD_MARGIN + 1

    # Player name (truncate to fit panel)
    name_display = _normalize_for_display(username)
    truncated = ""
    for ch in name_display:
        if measure(truncated + ch) > panel_width:
            break
        truncated += ch
    draw_text(panel_x, y, truncated)
    y += line_h

    # Score
    score_text = _normalize_for_display(str(score))
    draw_text(panel_x, y, score_text)
    y += line_h + 3  # gap before high scores

    # Top 3 high scores (numbers only)
    top3 = (high_scores or [])[:3]
    if top3:
        for i, entry in enumerate(top3):
            hs_text = _normalize_for_display(f"{i + 1}. {entry['score']}")
            draw_text(panel_x, y, hs_text)
            y += line_h

    # Separator line (dim amber)
    for py in range(renderer.rows):
        off.SetPixel(separator_x, py, 80, 40, 0)

    # --- Game Area (right side) ---
    def fill_cell(gx: int, gy: int, r: int, g: int, b: int) -> None:
        for dy in range(cell):
            for dx in range(cell):
                px = game_x_offset + gx * cell + dx
                py = gy * cell + dy
                if px < renderer.cols and py < renderer.rows:
                    off.SetPixel(px, py, r, g, b)

    if game_over:
        for gx, gy in snake_body:
            fill_cell(gx, gy, 255, 0, 0)  # flash red on death
    else:
        if snake_food:
            fill_cell(snake_food[0], snake_food[1], 255, 255, 0)  # yellow food
        for i, (gx, gy) in enumerate(snake_body):
            if i == 0:
                fill_cell(gx, gy, 255, 140, 0)   # head: full amber
            else:
                fill_cell(gx, gy, 160, 80, 0)    # body: dimmer amber
    return matrix.SwapOnVSync(off)


class SnakeGame(Game):
    """Snake on a grid of 2x2 cells right of the score panel; wraps at the edges, the knob
    turns it left / right, eating speeds it up until score MAX_SCORE_FOR_SPEED."""
    name = 'snake'
    LOST_SOUND = 'snake_die'
    ROTATE_MIN_INTERVAL = 0.03    # fast consecutive turns at high speed
    X_OFFSET = 44                 # play area starts here (score panel on the left)
    BASE_INTERVAL = 0.125         # seconds per step at the start
    MIN_INTERVAL = 0.05           # fastest, reached at MAX_SCORE_FOR_SPEED
    MAX_SCORE_FOR_SPEED = 50

    def __init__(self, cols: int = 128, rows: int = 64, sound=None, now: Optional[float] = None):
        super().__init__(sound)
        self.game_cols = cols - self.X_OFFSET          # 84
        self.grid_cols = self.game_cols // 2           # 42
        self.grid_rows = rows // 2                     # 32
        self.interval = self.BASE_INTERVAL
        self.speed_step = (self.BASE_INTERVAL - self.MIN_INTERVAL) / self.MAX_SCORE_FOR_SPEED
        cx, cy = self.grid_cols // 2, self.grid_rows // 2
        self.body: List[Tuple[int, int]] = [(cx, cy), (cx - 1, cy), (cx - 2, cy)]
        self.dir: Tuple[int, int] = (1, 0)             # moving right
        self.food = self.new_food()
        self.last_move = time.time() if now is None else now

    @property
    def score(self) -> int:
        return len(self.body) - 3

    def new_food(self) -> Tuple[int, int]:
        while True:
            cell = (random.randint(0, self.grid_cols - 1), random.randint(0, self.grid_rows - 1))
            if cell not in self.body:
                return cell

    def turn(self, direction: int, now: float) -> bool:
        dx, dy = self.dir
        new_dir = (-dy, dx) if direction > 0 else (dy, -dx)   # clockwise: right -> down -> left -> up
        # Reject a turn that would walk the head straight into its neck — this
        # happens when two 90° turns land between the same snake tick (fast
        # rocking of the knob, or a spurious duplicate pulse from one physical
        # detent) and together form a 180° reversal. A true U-turn across two
        # ticks moves the neck first, so the check passes; same-tick double
        # turns are dropped and the snake keeps the first turn.
        if len(self.body) >= 2:
            hx, hy = self.body[0]
            if ((hx + new_dir[0]) % self.grid_cols, (hy + new_dir[1]) % self.grid_rows) == self.body[1]:
                return False
        self.dir = new_dir
        return False   # shows with the next step

    def advance(self, now: float) -> Optional[bool]:
        if now < self.last_move + self.interval:
            return None
        # Deterministic timing: advance by interval (avoids drift accumulation)
        if self.last_move < now - self.interval:
            self.last_move = now - self.interval
        self.last_move += self.interval
        hx, hy = self.body[0]
        dx, dy = self.dir
        head = ((hx + dx) % self.grid_cols, (hy + dy) % self.grid_rows)
        if head in self.body[:-1]:      # self-collision (the tail moves away this tick)
            return False
        self.body.insert(0, head)
        if head == self.food:
            self.food = self.new_food()
            self.sound('snake_eat')
            # Smooth speed progression: constant decrease per food eaten, capped at min interval
            self.interval = max(self.MIN_INTERVAL, self.BASE_INTERVAL - self.score * self.speed_step)
        else:
            self.body.pop()
        return True

    def next_step_in(self, now: float) -> float:
        return self.last_move + self.interval - now

    def draw(self, off, matrix, renderer, username, high_scores, game_over=False):
        return draw_snake_frame(off, matrix, renderer, self.body, self.food, game_over=game_over,
                                game_x_offset=self.X_OFFSET, game_cols=self.game_cols,
                                username=username, score=self.score, high_scores=high_scores)

    def draw_over(self, off, matrix, renderer):
        return draw_game_over_frame(off, matrix, renderer, self.score, self.over_sel, self.new_high)

    @staticmethod
    def draw_pregame(off, matrix, renderer, high_scores):
        return draw_pregame_frame(off, matrix, renderer, high_scores)
