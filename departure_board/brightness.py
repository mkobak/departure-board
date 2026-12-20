"""Night-time dimming schedule and LED visibility checks.

The hzeller rpi-rgb-led-matrix library maps each 8-bit colour channel to an
11-bit PWM level through a CIE1931 curve:

    v     = c * brightness / 255          (brightness is 0-100)
    level = round(2047 * ((v + 16) / 116) ** 3)   (v / 902.3 for v <= 8)

``--pwm-bits N`` then drops the lowest ``11 - N`` bit planes, so any level
below ``2 ** (11 - N)`` is rendered as fully OFF. With the service's
``--pwm-bits 7`` that floor is 16/2047. This is why very low brightness
settings used to make the panel go completely dark.

This module is stdlib-only so it can be unit-tested without the matrix library.
"""
from __future__ import annotations

import sys
from datetime import datetime
from typing import Optional, Tuple

K_BIT_PLANES = 11


def is_night(now: Optional[datetime], start_hour: int, end_hour: int) -> bool:
    """True when ``now`` falls in [start_hour, end_hour), wrapping past midnight.

    start_hour == end_hour disables night mode entirely.
    """
    start = int(start_hour) % 24
    end = int(end_hour) % 24
    if start == end:
        return False
    h = (now or datetime.now()).hour
    if start < end:
        return start <= h < end
    return h >= start or h < end


def pwm_level(c: int, brightness: int, pwm_bits: int = K_BIT_PLANES) -> int:
    """Effective 11-bit PWM level the library will output for one channel."""
    c = max(0, min(255, int(c)))
    brightness = max(0, min(100, int(brightness)))
    v = c * brightness / 255.0
    if v <= 8:
        frac = v / 902.3
    else:
        frac = ((v + 16) / 116.0) ** 3
    level = int(round((2 ** K_BIT_PLANES - 1) * frac))
    dropped = max(0, K_BIT_PLANES - max(1, min(K_BIT_PLANES, int(pwm_bits))))
    return (level >> dropped) << dropped


def check_visibility(label: str, color: Tuple[int, int, int], brightness: int,
                     pwm_bits: int) -> bool:
    """Warn on stderr if any lit channel of ``color`` would render as OFF.

    Returns True when every non-zero channel is visible.
    """
    names = ("red", "green", "blue")
    ok = True
    for name, c in zip(names, color):
        if c <= 0:
            continue
        lvl = pwm_level(c, brightness, pwm_bits)
        if lvl == 0:
            ok = False
            print(f"[brightness] WARNING: {label}: {name}={c} at hw brightness {brightness} "
                  f"with pwm-bits {pwm_bits} maps to PWM level 0 (invisible). Raise the value.",
                  file=sys.stderr)
    if ok:
        levels = ','.join(str(pwm_level(c, brightness, pwm_bits)) for c in color)
        print(f"[brightness] {label}: color={color} hw={brightness} -> PWM levels ({levels})/2047",
              file=sys.stderr)
    return ok


def pwm_quantum(pwm_bits: int) -> int:
    """Smallest non-zero PWM level at this bit depth (11-bit scale)."""
    return 1 << max(0, K_BIT_PLANES - max(1, min(K_BIT_PLANES, int(pwm_bits))))


def darkest_channel(brightness: int, pwm_bits: int, quanta: int = 1) -> int:
    """Smallest 8-bit channel value that still lights at ``quanta`` PWM steps."""
    target = quanta * pwm_quantum(pwm_bits)
    for c in range(1, 256):
        if pwm_level(c, brightness, pwm_bits) >= target:
            return c
    return 255


def darkest_amber(brightness: int, pwm_bits: int) -> Tuple[int, int, int]:
    """Dimmest amber the panel can show: red at 2 steps, green at 1 step (2:1)."""
    return (darkest_channel(brightness, pwm_bits, 2), darkest_channel(brightness, pwm_bits, 1), 0)


def darkest_red(brightness: int, pwm_bits: int) -> Tuple[int, int, int]:
    """Dimmest pure red the panel can show (one PWM step)."""
    return (darkest_channel(brightness, pwm_bits, 1), 0, 0)


def screensaver_color(dim: int, hw_brightness: int) -> Tuple[int, int, int]:
    """Amber colour the screensaver draws for ``dim`` at the given hw brightness.

    Mirrors the scaling in drawing.draw_screensaver_frame so the visibility
    check can evaluate exactly what will be drawn.
    """
    h = max(1, int(hw_brightness))
    scale = min(1.0, max(0.0, min(100.0, float(dim))) / h)
    return (int(255 * scale), int(140 * scale), 0)


# --- User brightness setting (menu) ----------------------------------------------
# Five levels; 3 is the configured brightness (--brightness / --night-brightness /
# --screensaver-brightness*). The others scale all of it by these factors.
BRIGHTNESS_STEPS = (0.7, 0.85, 1.0, 1.2, 1.4)
DEFAULT_BRIGHTNESS_LEVEL = 3
# Below this hardware brightness the dim label colours (green ~90) fall to the lowest PWM
# step at --pwm-bits 7 and flicker, so lower levels stop here (night is 40 already).
MIN_STEADY_HW = 37
# From this hardware brightness up, the darker day shade of the label colour stays steady.
LABEL_DAY_MIN_HW = 50


def clamp_level(level: int) -> int:
    return max(1, min(len(BRIGHTNESS_STEPS), int(level)))


def scaled_brightness(base: int, level: int) -> int:
    """Hardware brightness for a configured value at a menu level, kept at or above
    MIN_STEADY_HW (or the configured value, if that is lower) and at most 100."""
    base = int(base)
    f = BRIGHTNESS_STEPS[clamp_level(level) - 1]
    return max(min(base, MIN_STEADY_HW), min(100, int(round(base * f))))


def scaled_screensaver_dim(base: int, level: int, hw: int, base_hw: int, pwm_bits: int) -> int:
    """Screensaver brightness for a menu level. Scales like the panel, but never so low
    that the clock's green channel drops below the PWM level it had as configured
    (capped at two steps), which would make it flicker or turn red."""
    f = BRIGHTNESS_STEPS[clamp_level(level) - 1]
    want = pwm_level(screensaver_color(base, base_hw)[1], base_hw, pwm_bits)
    want = min(want, 2 * pwm_quantum(pwm_bits))
    dim = max(1, min(100, int(round(int(base) * f))))
    while dim < 100 and pwm_level(screensaver_color(dim, hw)[1], hw, pwm_bits) < want:
        dim += 1
    return dim
