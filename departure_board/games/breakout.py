"""Breakout / DX-Ball game: rendering and logic."""
from __future__ import annotations

import math
import random
import time
from typing import Any, Dict, List, Optional, Tuple

from ..font import CHAR_H, LINE_SPACING
from ..constants import BOARD_MARGIN
from ..renderer import Renderer, make_draw_helpers
from ..drawing import _normalize_for_display
from .base import Game


# Layout constants (right-side play area is 84x64, matching Snake)
PLAY_X = 44
PLAY_W = 84
PLAY_H = 64

BRICK_ROWS = 5
BRICK_COLS = 6
BRICK_W = 12
BRICK_H = 3
BRICK_TOP = 8          # first brick row y offset (top wall gap for ball tunneling)
BRICK_SIDE_MARGIN = 6  # gap between play-area edge and outermost brick column
BRICK_GAP_X = 0        # bricks sit flush horizontally; row colors give separation
BRICK_GAP_Y = 0

PADDLE_W = 14
PADDLE_H = 2
PADDLE_Y = 60          # top row of paddle

BALL_SIZE = 2

# Row tier -> (color_rgb, score_value). Tier 1 is top row, 5 is bottom.
ROW_TIERS: List[Tuple[Tuple[int, int, int], int]] = [
    ((255, 60, 0),    5),    # red
    ((255, 140, 0),   3),    # orange
    ((220, 180, 0),   2),    # yellow
    ((80, 200, 80),   1),    # green
    ((80, 120, 255),  1),    # blue
]


def draw_pregame_frame(off, matrix, renderer: Renderer, high_scores: List[Dict[str, Any]]):
    """Pre-game screen with '> Play' and top 3 high scores."""
    off.Fill(0, 0, 0)
    _, draw_text, measure = make_draw_helpers(off, renderer)
    line_h = CHAR_H + LINE_SPACING
    cx = lambda t: max(BOARD_MARGIN, (renderer.cols - measure(t)) // 2)
    y = BOARD_MARGIN + 4

    play_text = _normalize_for_display("> Play")
    draw_text(cx(play_text), y, play_text)
    y += line_h + 4

    top3 = high_scores[:3]
    for i, entry in enumerate(top3):
        hs_name = _normalize_for_display(entry['name'])
        hs_text = _normalize_for_display(f"{i + 1}. {hs_name} {entry['score']}")
        draw_text(cx(hs_text), y, hs_text)
        y += line_h
        if y + CHAR_H > renderer.rows - BOARD_MARGIN:
            break

    return matrix.SwapOnVSync(off)


def draw_game_over_frame(off, matrix, renderer: Renderer, score: int, sel: int, is_new_high_score: bool):
    """Game over screen."""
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


def _draw_rect(off, x: int, y: int, w: int, h: int, color: Tuple[int, int, int], bounds_w: int, bounds_h: int) -> None:
    r, g, b = color
    for py in range(y, y + h):
        if py < 0 or py >= bounds_h:
            continue
        for px in range(x, x + w):
            if px < 0 or px >= bounds_w:
                continue
            off.SetPixel(px, py, r, g, b)


def draw_breakout_frame(off, matrix, renderer: Renderer,
                        ball_xy: Tuple[float, float],
                        paddle_x: int,
                        bricks: List[List[int]],
                        lives: int = 3,
                        score: int = 0,
                        username: str = "Anonymous",
                        high_scores: Optional[List[Dict[str, Any]]] = None,
                        game_over: bool = False,
                        **_kw):
    """Draw the active Breakout game: left score panel, right play area."""
    off.Fill(0, 0, 0)

    panel_x = BOARD_MARGIN + 2  # left margin for score panel content
    panel_width = PLAY_X - panel_x - 1
    separator_x = PLAY_X - 1

    # --- Score Panel (left side) ---
    _, draw_text, measure = make_draw_helpers(off, renderer)
    line_h = CHAR_H + LINE_SPACING
    y = BOARD_MARGIN + 1

    # Player name (truncated to fit)
    name_display = _normalize_for_display(username)
    truncated = ""
    for ch in name_display:
        if measure(truncated + ch) > panel_width:
            break
        truncated += ch
    draw_text(panel_x, y, truncated)
    y += line_h

    # Score
    draw_text(panel_x, y, _normalize_for_display(str(score)))
    y += line_h

    # Lives
    draw_text(panel_x, y, _normalize_for_display(f"Lives {lives}"))
    y += line_h + 2

    # Top 3 high scores (numbers only)
    top3 = (high_scores or [])[:3]
    for i, entry in enumerate(top3):
        hs_text = _normalize_for_display(f"{i + 1}. {entry['score']}")
        draw_text(panel_x, y, hs_text)
        y += line_h
        if y + CHAR_H > renderer.rows - BOARD_MARGIN:
            break

    # Separator line (dim amber)
    for py in range(renderer.rows):
        off.SetPixel(separator_x, py, 80, 40, 0)

    # --- Play area (right side) ---
    cols, rows = renderer.cols, renderer.rows

    # Bricks
    for row_idx, row in enumerate(bricks):
        color, _pts = ROW_TIERS[row_idx] if row_idx < len(ROW_TIERS) else ROW_TIERS[-1]
        if game_over:
            color = (255, 0, 0)
        by = BRICK_TOP + row_idx * (BRICK_H + BRICK_GAP_Y)
        for col_idx, alive in enumerate(row):
            if not alive:
                continue
            bx = PLAY_X + BRICK_SIDE_MARGIN + col_idx * (BRICK_W + BRICK_GAP_X)
            _draw_rect(off, bx, by, BRICK_W, BRICK_H, color, cols, rows)

    # Paddle (amber)
    paddle_color = (255, 0, 0) if game_over else (255, 140, 0)
    _draw_rect(off, PLAY_X + paddle_x, PADDLE_Y, PADDLE_W, PADDLE_H, paddle_color, cols, rows)

    # Ball (bright amber)
    bx = PLAY_X + int(ball_xy[0])
    by = int(ball_xy[1])
    ball_color = (255, 0, 0) if game_over else (255, 220, 100)
    _draw_rect(off, bx, by, BALL_SIZE, BALL_SIZE, ball_color, cols, rows)

    return matrix.SwapOnVSync(off)


class BreakoutGame(Game):
    """Breakout: the knob moves the paddle, the button launches the ball; 3 lives, a new
    faster level when all bricks are gone."""
    name = 'breakout'
    LOST_SOUND = 'breakout_game_over'
    ROTATE_MIN_INTERVAL = 0.005   # the paddle wants every detent of a fast spin
    TICK_INTERVAL = 0.02          # 50 Hz physics
    BASE_SPEED = 30.0             # pixels per second at level 1
    LEVEL_SPEED_BUMP = 5.0
    MAX_SPEED = 60.0
    PADDLE_STEP_PX = 3
    # Paddle direction stabilization.
    # Quadrature encoders sample DT on CLK edges; at high rotation speeds that
    # sample is unreliable (up to ~50% of pulses get the wrong direction bit).
    # Strategy: a pulse commits a new direction only when it's well-separated in
    # time from the previous pulse (slow/deliberate). Pulses arriving within the
    # "fast spin" window reuse the last committed direction, so a continuous
    # high-speed spin always moves the paddle one way regardless of DT noise.
    FAST_SPIN_GAP_S = 0.1
    # How many consecutive opposite-direction pulses force a direction flip even
    # inside the fast-spin window. 1 would be too jumpy (single noise pulse
    # reverses); 2 catches a real reversal after one confirming pulse.
    REVERSE_CONFIRM_PULSES = 1    # quadrature decoder is bounce-free: trust reversals at once

    def __init__(self, cols: int = 128, rows: int = 64, sound=None, now: Optional[float] = None):
        super().__init__(sound)
        self.ball_x = self.ball_y = 0.0   # top-left of the 2x2 ball within the play area
        self.ball_vx = self.ball_vy = 0.0  # pixels per second
        self.paddle_x = 0                  # left edge within the play area
        self.bricks: List[List[int]] = []  # 1 = alive, 0 = broken
        self.lives, self.score, self.level = 3, 0, 1
        self.ball_stuck = True             # glued to the paddle; the button launches
        self.last_tick = time.time() if now is None else now
        self.paddle_dir = 0                # committed paddle direction (see FAST_SPIN_GAP_S)
        self.paddle_last_pulse = 0.0
        self.paddle_opposite = 0
        self.center_paddle()
        self.new_level(bump_level=False)

    def advance(self, now: float) -> Optional[bool]:
        if now < self.last_tick + self.TICK_INTERVAL:
            return None
        return self.step(now)

    def next_step_in(self, now: float) -> float:
        return self.last_tick + self.TICK_INTERVAL - now

    def turn(self, direction: int, now: float) -> bool:
        dt_pulse = now - self.paddle_last_pulse
        self.paddle_last_pulse = now
        # Commit a new direction when the pulse is slow/isolated (DT is reliable then)
        # or when none is committed yet. Within the fast-spin window pulses inherit the
        # committed direction to ignore noisy DT flips, unless several consecutive
        # opposite pulses show a real reversal.
        if dt_pulse > self.FAST_SPIN_GAP_S or self.paddle_dir == 0:
            self.paddle_dir, self.paddle_opposite = direction, 0
        elif direction == self.paddle_dir:
            self.paddle_opposite = 0
        else:
            self.paddle_opposite += 1
            if self.paddle_opposite >= self.REVERSE_CONFIRM_PULSES:
                self.paddle_dir, self.paddle_opposite = direction, 0
        self.paddle_x = max(0, min(PLAY_W - PADDLE_W, self.paddle_x + self.paddle_dir * self.PADDLE_STEP_PX))
        if self.ball_stuck:
            self.reset_ball_on_paddle_only()
        return True

    def click(self, now: float) -> bool:
        if self.ball_stuck:
            self.launch()
            return True
        return False

    def draw(self, off, matrix, renderer, username, high_scores, game_over=False):
        return draw_breakout_frame(off, matrix, renderer, (self.ball_x, self.ball_y), self.paddle_x, self.bricks,
                                   lives=self.lives, score=self.score, username=username,
                                   high_scores=high_scores, game_over=game_over)

    def draw_over(self, off, matrix, renderer):
        return draw_game_over_frame(off, matrix, renderer, self.score, self.over_sel, self.new_high)

    @staticmethod
    def draw_pregame(off, matrix, renderer, high_scores):
        return draw_pregame_frame(off, matrix, renderer, high_scores)

    # --- physics -----------------------------------------------------------------
    def current_speed(self) -> float:
        spd = self.BASE_SPEED + (self.level - 1) * self.LEVEL_SPEED_BUMP
        return min(spd, self.MAX_SPEED)

    def reset_ball(self):
        """Glue ball to paddle top-center, clear velocity."""
        self.ball_x = float(self.paddle_x + (PADDLE_W - BALL_SIZE) // 2)
        self.ball_y = float(PADDLE_Y - BALL_SIZE)
        self.ball_vx = 0.0
        self.ball_vy = 0.0
        self.ball_stuck = True

    def launch(self):
        """Launch ball upward with a slight random horizontal angle."""
        speed = self.current_speed()
        # Angle in radians measured from straight up: pick within +/- 30 degrees
        angle = random.uniform(-math.pi / 6, math.pi / 6)
        self.ball_vx = speed * math.sin(angle)
        self.ball_vy = -speed * math.cos(angle)
        self.ball_stuck = False
        self.sound('breakout_launch')

    def new_level(self, bump_level: bool):
        """Populate bricks, reset ball position. Optionally bump level for speed ramp."""
        if bump_level:
            self.level += 1
        self.bricks = [[1] * BRICK_COLS for _ in range(BRICK_ROWS)]
        self.reset_ball()

    def center_paddle(self):
        self.paddle_x = (PLAY_W - PADDLE_W) // 2

    def reflect_off_paddle(self):
        """Redirect ball based on where it hit the paddle: edges -> steep angles."""
        ball_center = self.ball_x + BALL_SIZE / 2.0
        paddle_center = self.paddle_x + PADDLE_W / 2.0
        offset = ball_center - paddle_center
        half = PADDLE_W / 2.0
        norm = max(-1.0, min(1.0, offset / half))
        # Enforce minimum horizontal bias so the ball never returns straight up.
        # A straight-up ball leads to paddle-center ping-pong and stuck states.
        min_norm = 0.2
        if abs(norm) < min_norm:
            if norm == 0:
                norm = min_norm if self.ball_vx >= 0 else -min_norm
            else:
                norm = min_norm if norm > 0 else -min_norm
        max_angle = math.radians(60)
        angle = norm * max_angle
        speed = math.hypot(self.ball_vx, self.ball_vy) or self.current_speed()
        self.ball_vx = speed * math.sin(angle)
        self.ball_vy = -abs(speed * math.cos(angle))

    def brick_rect(self, col: int, row: int) -> Tuple[int, int, int, int]:
        x = BRICK_SIDE_MARGIN + col * (BRICK_W + BRICK_GAP_X)
        y = BRICK_TOP + row * (BRICK_H + BRICK_GAP_Y)
        return x, y, BRICK_W, BRICK_H

    def all_cleared(self) -> bool:
        for row in self.bricks:
            if any(row):
                return False
        return True

    def advance_substep(self, dx: float, dy: float) -> bool:
        """Move the ball by (dx, dy) with collision resolution.

        Returns False if the ball fell past the paddle (life lost).
        """

        prev_x = self.ball_x
        prev_y = self.ball_y
        new_x = prev_x + dx
        new_y = prev_y + dy

        # --- Wall collisions (left/right/top) ---
        if new_x < 0:
            new_x = -new_x
            self.ball_vx = -self.ball_vx
        elif new_x > PLAY_W - BALL_SIZE:
            over = new_x - (PLAY_W - BALL_SIZE)
            new_x = (PLAY_W - BALL_SIZE) - over
            self.ball_vx = -self.ball_vx
        if new_y < 0:
            new_y = -new_y
            self.ball_vy = -self.ball_vy

        # --- Paddle collision (only when descending) ---
        # Use a full AABB overlap test against the paddle rect rather than a
        # "vertical crossing plus horizontal overlap at end-of-step" check.
        # The old crossing test missed diagonal approaches that clipped the
        # paddle's top corner: the ball could cross paddle_top just outside the
        # paddle horizontally, then slide in from the side on the next substep
        # — by which point the "crossed this substep" condition no longer held
        # and the ball passed straight through. Substeps are capped at ≤0.5 px
        # so the ball can't tunnel through the 2 px-tall paddle in one step.
        if self.ball_vy > 0:
            paddle_top = PADDLE_Y
            paddle_bot = paddle_top + PADDLE_H
            paddle_left = self.paddle_x
            paddle_right = self.paddle_x + PADDLE_W
            if (new_x + BALL_SIZE > paddle_left and new_x < paddle_right and
                    new_y + BALL_SIZE > paddle_top and new_y < paddle_bot):
                # Always snap the ball to rest on top of the paddle and apply
                # angle reflection. Side-edge hits produce steep angles (the
                # offset formula maxes out near the paddle end), which is the
                # natural Breakout feel for corner hits.
                new_y = paddle_top - BALL_SIZE
                # Clamp horizontal position so the ball sits within the paddle
                # span — prevents visual overlap with the paddle on edge hits.
                if new_x + BALL_SIZE <= paddle_left:
                    new_x = paddle_left
                elif new_x >= paddle_right:
                    new_x = paddle_right - BALL_SIZE
                self.ball_x = new_x
                self.ball_y = new_y
                self.reflect_off_paddle()
                self.sound('breakout_paddle')
                return True

        # --- Ball fell past paddle (bottom of play area) ---
        if new_y >= PLAY_H:
            self.ball_x = new_x
            self.ball_y = new_y
            return False

        # --- Brick collision ---
        # Find the first brick whose rect overlaps the ball's new AABB.
        ball_rect = (new_x, new_y, BALL_SIZE, BALL_SIZE)
        hit_brick = None
        for row_idx, row in enumerate(self.bricks):
            for col_idx, alive in enumerate(row):
                if not alive:
                    continue
                bx, by, bw, bh = self.brick_rect(col_idx, row_idx)
                if (ball_rect[0] < bx + bw and ball_rect[0] + ball_rect[2] > bx and
                        ball_rect[1] < by + bh and ball_rect[1] + ball_rect[3] > by):
                    hit_brick = (col_idx, row_idx, bx, by, bw, bh)
                    break
            if hit_brick is not None:
                break

        if hit_brick is not None:
            col_idx, row_idx, bx, by, bw, bh = hit_brick
            # Decide axis of reflection by comparing prior overlap on each axis
            prev_overlap_x = (prev_x < bx + bw) and (prev_x + BALL_SIZE > bx)
            prev_overlap_y = (prev_y < by + bh) and (prev_y + BALL_SIZE > by)
            if prev_overlap_x and not prev_overlap_y:
                # Came vertically into the brick
                self.ball_vy = -self.ball_vy
                if dy > 0:
                    new_y = by - BALL_SIZE
                else:
                    new_y = by + bh
            elif prev_overlap_y and not prev_overlap_x:
                self.ball_vx = -self.ball_vx
                if dx > 0:
                    new_x = bx - BALL_SIZE
                else:
                    new_x = bx + bw
            else:
                # Corner hit: flip both
                self.ball_vx = -self.ball_vx
                self.ball_vy = -self.ball_vy
                if dx > 0:
                    new_x = bx - BALL_SIZE
                elif dx < 0:
                    new_x = bx + bw
                if dy > 0:
                    new_y = by - BALL_SIZE
                elif dy < 0:
                    new_y = by + bh
            self.bricks[row_idx][col_idx] = 0
            tier_idx = row_idx if row_idx < len(ROW_TIERS) else len(ROW_TIERS) - 1
            self.score += ROW_TIERS[tier_idx][1]
            self.sound(f'breakout_brick_{tier_idx}')

        self.ball_x = new_x
        self.ball_y = new_y
        return True

    def step(self, now: float) -> bool:
        """Advance physics by tick_interval. Returns False if game over (lives exhausted)."""
        self.last_tick = now
        if self.ball_stuck:
            # Ball follows paddle while stuck
            self.reset_ball_on_paddle_only()
            return True

        # Renormalize speed to the current target so floating-point drift doesn't
        # gradually stall the ball (which caused it to slow down and stop in corners).
        target_speed = self.current_speed()
        cur_speed = math.hypot(self.ball_vx, self.ball_vy)
        if cur_speed > 1e-6:
            self.ball_vx *= target_speed / cur_speed
            self.ball_vy *= target_speed / cur_speed
        else:
            # Velocity collapsed — re-launch from paddle to recover.
            self.reset_ball()
            return True

        remaining_t = self.TICK_INTERVAL
        max_step_dist = 0.5
        # Safety cap on substeps (prevents infinite loops if geometry misbehaves).
        for _ in range(256):
            if remaining_t <= 1e-6:
                break
            speed = math.hypot(self.ball_vx, self.ball_vy)
            if speed < 1e-6:
                break
            # Step size that caps per-substep distance at max_step_dist, using CURRENT velocity
            step_t = min(remaining_t, max_step_dist / speed)
            step_dx = self.ball_vx * step_t
            step_dy = self.ball_vy * step_t
            alive = self.advance_substep(step_dx, step_dy)
            if not alive:
                self.lives -= 1
                if self.lives <= 0:
                    return False
                self.sound('breakout_lose_life')
                self.reset_ball()
                return True
            remaining_t -= step_t

        if self.all_cleared():
            self.sound('breakout_level')
            self.new_level(bump_level=True)

        return True

    def reset_ball_on_paddle_only(self):
        """While ball is stuck, keep it glued to the paddle's current position."""
        self.ball_x = float(self.paddle_x + (PADDLE_W - BALL_SIZE) // 2)
        self.ball_y = float(PADDLE_Y - BALL_SIZE)
