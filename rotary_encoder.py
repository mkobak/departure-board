#!/usr/bin/env python3
"""Simple rotary encoder interface for Raspberry Pi.

Hardware – all on LEFT column of header (odd-numbered pins 17–25):
    VCC (+)        -> 3V3    (BOARD pin 17)  IMPORTANT: use 3.3V, not 5V
    CLK (A phase)  -> GPIO10 (BOARD pin 19)
    DT  (B phase)  -> GPIO9  (BOARD pin 21)
    SW  (switch)   -> GPIO11 (BOARD pin 23)
    GND            -> GND    (BOARD pin 25)

IMPORTANT: The right column (even pins 18–26) is directly adjacent.
Verify clips are on the LEFT (odd) column, not the right (even) column.

Direction detection uses CLK RISING edge + DT sample:
    DT=LOW  at CLK rising -> CW (+1)
    DT=HIGH at CLK rising -> CCW (-1)

Design goals:
- Lightweight, no external deps besides RPi.GPIO (preferred minimal install) or fallback to gpiozero.
- Debounced edge detection using bouncetime in event detection (coarse, but fine for menu toggle).
- Directionless mode supported (default): use only CLK and SW. Each detent on CLK triggers on_rotate(+1), regardless of direction.
- Directional mode (optional): if DT is wired and directionless=False, +1 for clockwise, -1 for counter-clockwise using DT sampled at CLK rising edge.
- Provide callback on button press (short press) – currently optional (not used yet by main script but available for future features).

Usage:
    from rotary_encoder import RotaryEncoder
    enc = RotaryEncoder(on_rotate=lambda delta: print('rot', delta))
    enc.start()
    ... (loop) ...
    enc.stop()

If RPi.GPIO is not available (e.g. running on dev machine), the class becomes a no-op stub.
"""
from __future__ import annotations

import time
from typing import Callable, Optional, Dict, Tuple
import threading
import os
import stat

try:  # Prefer RPi.GPIO
    import RPi.GPIO as GPIO  # type: ignore
    _HAVE_GPIO = True
except Exception:  # noqa: BLE001
    GPIO = None  # type: ignore
    _HAVE_GPIO = False

try:
    # Optional import: if gpiozero is present but RPi.GPIO missing, you could implement alt logic.
    # For now we just no-op if RPi.GPIO missing.
    import gpiozero  # type: ignore  # noqa: F401
except Exception:  # noqa: BLE001
    pass


class RotaryEncoder:
    def __init__(
        self,
        pin_clk: int = 10,  # GPIO10 = BOARD pin 19 (left column)
        pin_dt: Optional[int] = 9,   # GPIO9  = BOARD pin 21 (left column)
        pin_sw: int = 11,  # GPIO11 = BOARD pin 23 (left column)
        on_rotate: Optional[Callable[[int], None]] = None,
        on_button: Optional[Callable[[], None]] = None,
        debounce_ms: int = 4,
        button_debounce_ms: int = 120,
        force_polling: bool = False,
        debug: bool = False,
        steps_per_detent: Optional[int] = None,  # If None, auto: 1 when directionless, else 4
        directionless: bool = True,  # Default to directionless so CLK-only works out-of-the-box
        decoder: str = 'quadrature',  # 'quadrature' (state machine, robust) or 'edge' (legacy CLK-edge + DT sample)
    ) -> None:
        self.pin_clk = pin_clk
        self.pin_dt = pin_dt
        self.pin_sw = pin_sw
        self.on_rotate = on_rotate
        self.on_button = on_button
        self.debounce_ms = debounce_ms
        self.button_debounce_ms = button_debounce_ms
        self._running = False
        self._last_button_time = 0.0
        self._last_clk_state: Optional[int] = None
        self._poll_thread: Optional[threading.Thread] = None
        self._use_polling = False
        self._force_polling = force_polling
        self._debug = debug
        # Mode
        self._directionless = bool(directionless or self.pin_dt is None)
        # Decoder (directional polling mode only). 'quadrature' tracks the full 2-bit
        # CLK/DT state and emits one detent when the knob settles back into a rest
        # state, with the direction given by the sign of the transitions seen in that
        # cycle. Contact bounce and missed transitions cancel out instead of producing
        # steps in the wrong direction (the failure mode of the 'edge' decoder, which
        # samples DT at every CLK rising edge, including bounce edges).
        self._decoder = 'edge' if (self._directionless or decoder == 'edge') else 'quadrature'

        # Movement accumulation (for detent filtering)
        if steps_per_detent is None:
            # In directionless mode, we typically get one useful rising edge per detent.
            self._steps_per_detent = 1 if self._directionless else 4
        else:
            self._steps_per_detent = max(1, steps_per_detent)
        self._movement: int = 0
        # Quadrature decoder: which 2-bit states count as detent rest positions.
        # 4 steps/detent (KY-040 style): only the state read at startup (normally 11).
        # 2 steps/detent: both 00 and 11 are rest states.
        self._quad_acc: int = 0
        self._quad_rest_states = {0, 3} if (self._decoder == 'quadrature' and steps_per_detent == 2) else None
        if self._decoder == 'quadrature' and (steps_per_detent is None or steps_per_detent not in (2, 4)):
            self._steps_per_detent = 4

        # Quadrature decoding state (kept for potential future full-table usage)
        self._last_state: Optional[int] = None  # 2-bit state: (clk<<1)|dt
        # Transition table: (prev, new) -> incremental step (+/-1)
        # Valid CW sequence: 00->01->11->10->00  (each +1) => net +4
        # Valid CCW sequence: 00->10->11->01->00 (each -1) => net -4
        self._TRANSITIONS: Dict[Tuple[int,int], int] = {
            (0,1): +1, (1,3): +1, (3,2): +1, (2,0): +1,  # CW
            (0,2): -1, (2,3): -1, (3,1): -1, (1,0): -1,  # CCW
        }
        # Edge-based decoding state (prefer rising edge of CLK only)
        self._last_clk_level: Optional[int] = None
        self._last_clk_edge_time: float = 0.0
        # Button state for polling latch
        self._sw_last_level = None  # type: ignore[assignment]
        # Current button press state (True when held)
        self._button_down = False
        # Assume idle HIGH by default; corrected on start using actual read
        self._sw_idle_level = 1

    def start(self) -> None:
        if not _HAVE_GPIO:
            return
        if self._running:
            return
        # All GPIO attribute access guarded by _HAVE_GPIO, but static analyzers on non-Pi
        # systems see GPIO as None; add type: ignore to suppress false positives.
        try:
            GPIO.setmode(GPIO.BCM)  # type: ignore[attr-defined]
            GPIO.setup(self.pin_clk, GPIO.IN, pull_up_down=GPIO.PUD_UP)  # type: ignore[attr-defined]
            if not self._directionless and self.pin_dt is not None:
                GPIO.setup(self.pin_dt, GPIO.IN, pull_up_down=GPIO.PUD_UP)  # type: ignore[attr-defined]
            GPIO.setup(self.pin_sw, GPIO.IN, pull_up_down=GPIO.PUD_UP)  # type: ignore[attr-defined]
            clk0 = GPIO.input(self.pin_clk)  # type: ignore[attr-defined]
            dt0 = GPIO.input(self.pin_dt) if (not self._directionless and self.pin_dt is not None) else 1  # type: ignore[attr-defined]
            self._last_clk_state = clk0
            self._last_state = (clk0 << 1) | (dt0 & 1)
            self._last_clk_level = clk0
            if self._quad_rest_states is None:
                self._quad_rest_states = {self._last_state}
            if self._debug:
                uid = getattr(os, 'getuid', lambda: 'n/a')()
                gid = getattr(os, 'getgid', lambda: 'n/a')()
                print(f"[RotaryEncoder] UID={uid} GID={gid} polling={self._force_polling}")
                for dev in ("/dev/gpiomem","/dev/mem"):
                    try:
                        st = os.stat(dev)
                        mode = stat.filemode(st.st_mode)
                        print(f"[RotaryEncoder] {dev} exists mode={mode} owner={st.st_uid}:{st.st_gid}")
                        if os.access(dev, os.R_OK|os.W_OK):
                            print(f"[RotaryEncoder] Access RW OK for {dev}")
                        else:
                            print(f"[RotaryEncoder] Access RW DENIED for {dev}")
                    except FileNotFoundError:
                        print(f"[RotaryEncoder] {dev} missing")
            if self._debug:
                try:
                    sw0 = GPIO.input(self.pin_sw)  # type: ignore[attr-defined]
                    print(f"[RotaryEncoder] Initial CLK={clk0} DT={'n/a' if self._directionless else dt0} SW={sw0}")
                except Exception:
                    pass
            else:
                try:
                    sw0 = GPIO.input(self.pin_sw)  # type: ignore[attr-defined]
                    self._sw_idle_level = sw0
                    self._button_down = (sw0 != self._sw_idle_level)
                except Exception:
                    self._button_down = False
                    self._sw_idle_level = 1
            if not self._force_polling:
                try:
                    # Primary strategy: hardware event detection on CLK rising edge
                    GPIO.add_event_detect(self.pin_clk, GPIO.RISING, callback=self._clk_callback, bouncetime=self.debounce_ms)  # type: ignore[attr-defined]
                except RuntimeError:
                    # Fallback to polling if event detection not possible
                    self._force_polling = True
            if self._force_polling:
                self._use_polling = True
                def _poll():  # inner thread function
                    last_dbg = 0.0
                    # Debounce state for button (active low)
                    debounce_s = max(0.015, min(0.05, self.button_debounce_ms / 1000.0))
                    sw_raw_last = 1
                    sw_raw_change_t = time.time()
                    sw_debounced = 1
                    sw_last_debounced = 1
                    quad = (self._decoder == 'quadrature')
                    poll_sleep = 0.001 if quad else 0.002
                    while self._running:
                        try:
                            clk_state = GPIO.input(self.pin_clk)  # type: ignore[attr-defined]
                            if quad:
                                dt_state = GPIO.input(self.pin_dt)  # type: ignore[attr-defined]
                                delta = self._quad_feed((clk_state << 1) | (dt_state & 1))
                                if delta and self.on_rotate and not self._button_down:
                                    try:
                                        if self._debug:
                                            print(f"[RotaryEncoder] detent {delta}")
                                        self.on_rotate(delta)
                                    except Exception:  # noqa: BLE001
                                        pass
                            # Rising-edge-of-CLK decoding to suppress single-line noise
                            if self._last_clk_level is None:
                                self._last_clk_level = clk_state
                            if not quad and clk_state != self._last_clk_level:
                                # Edge detected
                                now_t = time.time()
                                rising = (self._last_clk_level == 0 and clk_state == 1)
                                self._last_clk_level = clk_state
                                # Only act on rising edges with simple debounce
                                if rising and (now_t - self._last_clk_edge_time) >= (self.debounce_ms / 1000.0):
                                    self._last_clk_edge_time = now_t
                                    # Directionless: every detent counts as +1; directional uses DT sample
                                    if self._directionless:
                                        step = +1
                                    else:
                                        dt_state = GPIO.input(self.pin_dt) if self.pin_dt is not None else 1  # type: ignore[attr-defined]
                                        step = +1 if dt_state == 0 else -1
                                    self._movement += step
                                    if abs(self._movement) >= self._steps_per_detent:
                                        delta = 1 if self._movement > 0 else -1
                                        self._movement = 0
                                        if self.on_rotate:
                                            try:
                                                if self._debug:
                                                    print(f"[RotaryEncoder] detent {delta}")
                                                self.on_rotate(delta)
                                            except Exception:  # noqa: BLE001
                                                pass
                            # periodic debug of raw pin states
                            if self._debug:
                                now = time.time()
                                if now - last_dbg >= 0.2:
                                    try:
                                        sw_state = GPIO.input(self.pin_sw)  # type: ignore[attr-defined]
                                        if self._directionless:
                                            print(f"[RotaryEncoder] CLK={clk_state} SW={sw_state}")
                                        else:
                                            dt_dbg = GPIO.input(self.pin_dt) if self.pin_dt is not None else 'n/a'  # type: ignore[attr-defined]
                                            print(f"[RotaryEncoder] CLK={clk_state} DT={dt_dbg} SW={sw_state}")
                                    except Exception:
                                        pass
                                    last_dbg = now
                            # Button polling with debounce-to-edge and latch (active low)
                            try:
                                sw_raw = GPIO.input(self.pin_sw)  # type: ignore[attr-defined]
                            except Exception:
                                sw_raw = 1
                            nowp = time.time()
                            if sw_raw != sw_raw_last:
                                sw_raw_last = sw_raw
                                sw_raw_change_t = nowp
                            else:
                                # If raw level stable for debounce window, accept it as debounced
                                if (nowp - sw_raw_change_t) >= debounce_s:
                                    sw_debounced = sw_raw
                            if sw_debounced != sw_last_debounced:
                                # Update button_down based on debounced level vs idle
                                self._button_down = (sw_debounced != self._sw_idle_level)
                                # Press detected on transition from idle -> active
                                if self.on_button and (sw_last_debounced == self._sw_idle_level) and (sw_debounced != self._sw_idle_level):
                                    # Falling edge -> press
                                    if (nowp - self._last_button_time) >= (self.button_debounce_ms / 1000.0):
                                        self._last_button_time = nowp
                                        try:
                                            if self._debug:
                                                print("[RotaryEncoder] button PRESS")
                                            self.on_button()
                                        except Exception:  # noqa: BLE001
                                            pass
                                sw_last_debounced = sw_debounced
                            time.sleep(poll_sleep)
                        except Exception:
                            time.sleep(0.01)
                self._running = True  # mark before starting thread
                self._poll_thread = threading.Thread(target=_poll, daemon=True)
                self._poll_thread.start()
                return
            # Event-detection mode for rotation: also run a lightweight button polling thread
            self._running = True
            def _btn_poll():
                debounce_s = max(0.015, min(0.05, self.button_debounce_ms / 1000.0))
                sw_raw_last = 1
                sw_raw_change_t = time.time()
                sw_debounced = 1
                sw_last_debounced = 1
                while self._running:
                    try:
                        sw_level = GPIO.input(self.pin_sw)  # type: ignore[attr-defined]
                    except Exception:
                        sw_level = 1
                    nowp = time.time()
                    if sw_level != sw_raw_last:
                        sw_raw_last = sw_level
                        sw_raw_change_t = nowp
                    else:
                        if (nowp - sw_raw_change_t) >= debounce_s:
                            sw_debounced = sw_level
                    if sw_debounced != sw_last_debounced:
                        self._button_down = (sw_debounced != self._sw_idle_level)
                        # Press edge: idle -> active
                        if self.on_button and (sw_last_debounced == self._sw_idle_level) and (sw_debounced != self._sw_idle_level):
                            if (nowp - self._last_button_time) >= (self.button_debounce_ms / 1000.0):
                                self._last_button_time = nowp
                                try:
                                    if self._debug:
                                        print("[RotaryEncoder] button PRESS (event mode)")
                                    self.on_button()
                                except Exception:  # noqa: BLE001
                                    pass
                        sw_last_debounced = sw_debounced
                    time.sleep(0.003)
            self._poll_thread = threading.Thread(target=_btn_poll, daemon=True)
            self._poll_thread.start()
        except RuntimeError as e:  # typical /dev/mem permission issues during basic setup
            raise RuntimeError(
                f"GPIO init failed early ({e}). Steps: ensure /dev/gpiomem accessible, no conflicting daemon, run with sudo or gpio group."  # noqa: E501
            ) from e
        except Exception:
            raise
        # _running is already set True in the branches above

    def _quad_feed(self, state: int) -> int:
        """Feed one sampled 2-bit state ((clk << 1) | dt) into the quadrature decoder.

        Returns +1/-1 when a detent completes, else 0. Pure function of the decoder
        state so it can be unit-tested without GPIO.
        """
        last = self._last_state
        self._last_state = state
        if last is None or state == last:
            return 0
        step = self._TRANSITIONS.get((last, state))
        if step is None:
            # Both lines changed between two polls (missed transition or noise):
            # no direction information, keep the accumulated sum.
            return 0
        self._quad_acc += step
        rest = self._quad_rest_states or {3}
        if state in rest:
            acc = self._quad_acc
            self._quad_acc = 0
            # A detent is a full cycle (4 transitions) or half cycle (2); require at
            # least 2 consistent transitions so a wiggle back to rest emits nothing.
            # Sign matches the legacy edge decoder (DT low at CLK rising edge = +1,
            # i.e. the 00 -> 10 transition, which is -1 in the table above), so the
            # app's clockwise/counter-clockwise mapping is unchanged.
            if acc >= 2:
                return -1
            if acc <= -2:
                return +1
        return 0

    def is_button_down(self) -> bool:
        """Return True while the button is physically held down (debounced)."""
        return bool(self._button_down)

    def stop(self) -> None:
        if not _HAVE_GPIO:
            return
        if not self._running:
            return
        try:
            if not self._use_polling:
                GPIO.remove_event_detect(self.pin_clk)  # type: ignore[attr-defined]
        except Exception:  # noqa: BLE001
            pass
        # Cleanup only configured pins
        pins = [self.pin_clk, self.pin_sw]
        if not self._directionless and self.pin_dt is not None:
            pins.append(self.pin_dt)
        try:
            GPIO.cleanup(pins)  # type: ignore[attr-defined]
        except Exception:
            pass
        self._running = False
        if self._poll_thread and self._poll_thread.is_alive():
            # Thread will exit naturally on next loop since _running False.
            self._poll_thread = None

    # Internal callbacks --------------------------------------------------
    def _clk_callback(self, channel: int) -> None:  # noqa: D401, ANN001
        if not _HAVE_GPIO:
            return
        if self.on_rotate is None:
            return
        # Suppress rotation while button is held
        if self._button_down:
            return
        # Edge-based: called on CLK rising due to event detector setup
        # Direction: DT=LOW at CLK rising → CW (+1), DT=HIGH → CCW (-1)
        now = time.time()
        if (now - self._last_clk_edge_time) < (self.debounce_ms / 1000.0):
            return
        self._last_clk_edge_time = now
        try:
            if self._directionless:
                step = +1
            else:
                dt_state = GPIO.input(self.pin_dt) if self.pin_dt is not None else 1  # type: ignore[attr-defined]
                step = +1 if dt_state == 0 else -1
        except Exception:  # noqa: BLE001
            return
        self._movement += step
        if abs(self._movement) >= self._steps_per_detent:
            delta = 1 if self._movement > 0 else -1
            self._movement = 0
            try:
                if self._debug:
                    print(f"[RotaryEncoder] detent {delta}")
                self.on_rotate(delta)
            except Exception:  # noqa: BLE001
                pass

    def _button_callback(self, channel: int) -> None:  # noqa: D401, ANN001
        if not _HAVE_GPIO:
            return
        now = time.time()
        if now - self._last_button_time < (self.button_debounce_ms / 1000.0):
            return
        self._last_button_time = now
        if self.on_button:
            try:
                self.on_button()
            except Exception:  # noqa: BLE001
                pass


__all__ = ["RotaryEncoder"]
