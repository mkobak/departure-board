"""Panel and rotary encoder setup. Both libraries are optional: without rgbmatrix the
board runs in text mode (developer machine), without the encoder it just shows screens."""
from __future__ import annotations

import argparse
import sys
import time
from typing import Any, Callable, Optional

try:
    from rgbmatrix import RGBMatrix, RGBMatrixOptions  # type: ignore
    MATRIX_AVAILABLE = True
except Exception:  # noqa: BLE001
    MATRIX_AVAILABLE = False

try:
    from rotary_encoder import RotaryEncoder  # type: ignore
    ENCODER_AVAILABLE = True
except Exception:  # noqa: BLE001
    RotaryEncoder = None  # type: ignore
    ENCODER_AVAILABLE = False

# GPIOs the RGB matrix HAT uses, and the UART pins (noisy while the serial console is on)
HAT_PINS = {4, 5, 6, 12, 13, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27}
UART_PINS = {14, 15}


def make_matrix(opts: argparse.Namespace, brightness: int) -> Any:
    """Create the RGBMatrix from the command-line options, starting at `brightness`."""
    options = RGBMatrixOptions()
    options.rows = opts.rows
    options.cols = opts.cols
    # The rgbmatrix library uses 'hardware_mapping' (older docs sometimes refer to gpio-mapping)
    # Accept --gpio-mapping CLI for user familiarity but map to hardware_mapping attribute.
    try:
        options.hardware_mapping = opts.gpio_mapping  # type: ignore[attr-defined]
    except AttributeError:  # Fallback if attribute name differs in older lib
        # Some very old versions used 'gpio_mapping'; if present, set it dynamically.
        if hasattr(options, 'gpio_mapping'):
            setattr(options, 'gpio_mapping', opts.gpio_mapping)
    options.brightness = brightness
    # Allow user override of PWM / refresh tuning.
    if opts.pwm_lsb_ns is not None:
        # The library rejects values outside 50..3000 and the Python binding then
        # segfaults on the unusable matrix object, so fail with a clear message.
        if not (50 <= int(opts.pwm_lsb_ns) <= 3000):
            print(f"[matrix] --pwm-lsb-ns {opts.pwm_lsb_ns} out of range (50..3000)", file=sys.stderr)
            sys.exit(2)
        options.pwm_lsb_nanoseconds = opts.pwm_lsb_ns
    else:
        options.pwm_lsb_nanoseconds = 130
    if opts.dither_bits is not None:
        options.pwm_dither_bits = opts.dither_bits
    else:
        options.pwm_dither_bits = 1
    # Only set explicit refresh limit if the user asked; letting the library pick often yields less flicker
    if opts.limit_refresh_hz is not None:
        options.limit_refresh_rate_hz = opts.limit_refresh_hz
    # Optional: PWM bit depth (lower can reduce LSB flicker at very low brightness)
    if getattr(opts, 'pwm_bits', None) is not None:
        options.pwm_bits = int(opts.pwm_bits)
    if opts.slowdown_gpio is not None:
        options.gpio_slowdown = opts.slowdown_gpio
    # Debug: print the achieved refresh rate to stdout (manual runs only; spams the journal)
    if getattr(opts, 'show_refresh', False):
        options.show_refresh_rate = True
    # Only set multiplexing/scan parameters if provided; defaults vary by panel generation
    if getattr(opts, 'multiplexing', None) is not None:
        options.multiplexing = int(opts.multiplexing)
    if getattr(opts, 'scan_mode', None) is not None:
        options.scan_mode = int(opts.scan_mode)
    if getattr(opts, 'row_addr_type', None) is not None:
        options.row_address_type = int(opts.row_addr_type)
    # Panel/controller specific tweaks
    if getattr(opts, 'panel_type', None):
        options.panel_type = opts.panel_type
    if getattr(opts, 'led_rgb_sequence', None):
        options.led_rgb_sequence = opts.led_rgb_sequence
    if getattr(opts, 'disable_hardware_pulsing', False):
        options.disable_hardware_pulsing = True
    options.pixel_mapper_config = ""
    if opts.chain > 1:
        options.chain_length = opts.chain
    if opts.parallel > 1:
        options.parallel = opts.parallel

    return RGBMatrix(options=options)


def encoder_wanted(opts: argparse.Namespace) -> bool:
    return ENCODER_AVAILABLE and not getattr(opts, 'no_encoder', False)


def start_encoder(opts: argparse.Namespace, on_rotate: Callable[[int], None],
                  on_button: Callable[[], None], label: str = '') -> Optional[Any]:
    """Start the rotary encoder after opts.encoder_delay seconds; None if that fails
    (the board then runs without input)."""
    if opts.encoder_debug:
        print(f"[encoder] init{label}", file=sys.stderr)
    if opts.encoder_delay:
        time.sleep(opts.encoder_delay)
    user_pins = {opts.enc_clk, opts.enc_dt, opts.enc_sw}
    if HAT_PINS & user_pins:
        print(f"[encoder] Warning: chosen pins {user_pins & HAT_PINS} likely conflict with the RGB matrix HAT. "
              "Try different GPIOs (e.g., 7, 14, 15) and reboot.", file=sys.stderr)
    if UART_PINS & user_pins:
        print("[encoder] Warning: using UART pins (GPIO14/15). They can show activity/noise unless serial "
              "console/UART is disabled. Prefer other GPIOs for CLK/DT or disable serial.", file=sys.stderr)
    try:
        encoder = RotaryEncoder(
            pin_clk=opts.enc_clk,
            pin_dt=opts.enc_dt,
            pin_sw=opts.enc_sw,
            on_rotate=on_rotate,
            on_button=on_button,
            force_polling=opts.enc_poll,
            debug=opts.encoder_debug,
            steps_per_detent=max(1, int(getattr(opts, 'enc_steps_per_detent', 2))),
            directionless=False,
            decoder=getattr(opts, 'enc_decoder', 'quadrature'),
        )
        encoder.start()
    except Exception as e:  # noqa: BLE001
        print(f"[encoder] init failed ({e}); continuing without encoder.", file=sys.stderr)
        return None
    print(f"Rotary encoder active{label}", file=sys.stderr)
    return encoder
