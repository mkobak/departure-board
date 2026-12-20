"""Command line, .env file and the entry point."""
from __future__ import annotations

import argparse
import os
from typing import Dict, List, Optional

import fetch_departures as fd

from .app import run_loop
from .constants import DEFAULT_COLS, DEFAULT_ROWS


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description='Show departures on RGB LED matrix')
    p.add_argument('--stop', default=None, help='Stop to start on (default: first stop in the locations file)')
    p.add_argument('--locations', default=None, help='Locations JSON file (default: locations.json in the repo, see locations.example.json)')
    p.add_argument('--dest', default='', help='Optional exact destination filter')
    p.add_argument('--limit', type=int, default=fd.LIMIT, help='Number of departures to display')
    p.add_argument('--refresh', type=int, default=30, help='Refresh interval seconds')
    p.add_argument('--brightness', type=int, default=40, help='Panel brightness (0-100)')
    p.add_argument('--rows', type=int, default=DEFAULT_ROWS, help='Panel rows (height)')
    p.add_argument('--cols', type=int, default=DEFAULT_COLS, help='Panel columns (width)')
    p.add_argument('--gpio-mapping', default='adafruit-hat', help='GPIO mapping (e.g. adafruit-hat)')
    p.add_argument('--chain', type=int, default=1, help='Number of daisy-chained panels')
    p.add_argument('--parallel', type=int, default=1, help='Parallel chains')
    p.add_argument('--all', action='store_true', help='Include all transport types (ignore default tram/train)')
    # Advanced tuning flags (optional)
    p.add_argument('--slowdown-gpio', type=int, choices=[0,1,2,3,4], default=None,
                   help='GPIO slowdown (increase if you see flicker/noise)')
    p.add_argument('--pwm-lsb-ns', type=int, default=None,
                   help='Override pwm_lsb_nanoseconds (timing of LSB pulse)')
    p.add_argument('--limit-refresh-hz', type=int, default=None,
                   help='Hard limit on refresh rate Hz (lower to reduce CPU/flicker)')
    p.add_argument('--show-refresh', action='store_true',
                   help='Debug: continuously print the achieved panel refresh rate (use in a manual run to pick --limit-refresh-hz)')
    p.add_argument('--dither-bits', type=int, default=None,
                   help='Override pwm dither bits (0 to disable, higher = smoother dims)')
    p.add_argument('--pwm-bits', type=int, default=None,
                   help='PWM bit depth (default panel-specific). Try 8-11 to reduce low-brightness flicker')
    p.add_argument('--multiplexing', type=int, default=None,
                   help='Forced multiplexing scheme (e.g., 0/8/16/32/64). Only set if you know your panel spec')
    p.add_argument('--scan-mode', type=int, choices=[0,1], default=None,
                   help='Scan mode: 0 = progressive, 1 = interlaced. Some panels flicker less with 1')
    p.add_argument('--row-addr-type', type=int, choices=[0,1,2,3,4], default=None,
                   help='Row address type (A/B/C/... lines). Matches panel controller generation')
    p.add_argument('--panel-type', default=None,
                   help='Panel type hint (e.g., FM6126A, ICN2038S). Enables panel-specific init sequences')
    p.add_argument('--led-rgb-sequence', default=None,
                   help='Override LED color sequence (e.g., RGB, RBG, GBR). Can affect ghosting/flicker')
    p.add_argument('--disable-hardware-pulsing', action='store_true',
                   help='Disable HAT hardware pulsing; may help on some clones at the cost of CPU')
    # Rotary encoder options
    p.add_argument('--no-encoder', action='store_true', help='Disable rotary encoder even if library present')
    p.add_argument('--enc-clk', type=int, default=10, help='Rotary encoder CLK (A) GPIO (BCM numbering)')
    p.add_argument('--enc-dt', type=int, default=9, help='Rotary encoder DT (B) GPIO (BCM numbering)')
    p.add_argument('--enc-sw', type=int, default=11, help='Rotary encoder switch GPIO (BCM numbering)')
    p.add_argument('--enc-poll', action='store_true', help='Force polling mode instead of interrupt events')
    p.add_argument('--enc-decoder', choices=['quadrature', 'edge'], default='quadrature',
                   help="Rotation decoder (polling mode): 'quadrature' = full CLK/DT state machine, immune to "
                        "contact bounce (default); 'edge' = legacy CLK-rising-edge + DT sample")
    p.add_argument('--encoder-early', action='store_true', help='Initialize rotary encoder before RGBMatrix (try if normal init fails)')
    p.add_argument('--encoder-delay', type=float, default=0.0, help='Delay seconds before encoder init (early or delayed)')
    p.add_argument('--encoder-debug', action='store_true', help='Verbose encoder debug messages')
    p.add_argument('--rotate-fetch-delay', type=float, default=0.5,
                   help='Delay seconds after rotation before fetching new departures (immediate header update)')
    p.add_argument('--rotate-min-interval', type=float, default=0.08,
                   help='Minimum seconds between accepted detents (debounce at app level)')
    p.add_argument('--enc-steps-per-detent', type=int, default=1,
                   help='Quadrature decoder: 4 = one detent per full CLK/DT cycle (KY-040 style, default), '
                        '2 = encoders with a detent every half cycle. Edge decoder: CLK rising edges per detent (usually 1).')
    p.add_argument('--ntp-wait-mode', choices=['auto','strict','skip'], default='auto',
                   help="Time sync strategy at boot: 'auto' (default) trusts RTC or plausible clock, 'strict' waits for NTP, 'skip' never waits")
    # Screensaver options
    p.add_argument('--screensaver-timeout', type=int, default=600,
                   help='Seconds of inactivity before screensaver activates (0 to disable, default 600 = 10min)')
    p.add_argument('--screensaver-brightness', type=int, default=15,
                   help='Screensaver brightness during the day (0-100 of full panel output, default 15). '
                        'With --pwm-bits 7 values below 13 lose the green channel and below 8 vanish.')
    p.add_argument('--screensaver-brightness-night', type=int, default=None,
                   help='Screensaver brightness during night hours (default: same as --screensaver-brightness)')
    p.add_argument('--force-reminder', default='',
                   help='Debug: always show this text as the screensaver reminder line, e.g. "Reminder: Compost"')
    # Dark screensaver options (on top of night dimming)
    p.add_argument('--dark-start', type=int, default=22,
                   help='Hour (0-23) when the dark screensaver mode begins (darkest colours, red reminders). Default 22.')
    p.add_argument('--dark-end', type=int, default=6,
                   help='Hour (0-23) when the dark screensaver mode ends. Default 6. Set start == end to disable.')
    p.add_argument('--dark-pwm-bits', type=int, default=9,
                   help='PWM bit depth used while the dark screensaver is shown (must exceed --pwm-bits to matter; '
                        'each extra bit halves the smallest brightness step and costs ~10 Hz refresh). Default 9, 0 = off.')
    # Night dimming options
    p.add_argument('--night-brightness', type=int, default=None,
                   help='Hardware panel brightness during night hours (0-100, default: same as --brightness)')
    p.add_argument('--night-start', type=int, default=21,
                   help='Hour (0-23) when night dimming begins. Default 21 (9pm).')
    p.add_argument('--night-end', type=int, default=6,
                   help='Hour (0-23) when night dimming ends. Default 6 (6am). Set start == end to disable.')
    # Telegram bot options
    p.add_argument('--telegram-token', default='',
                   help='Telegram Bot API token (enables message overlay feature)')
    p.add_argument('--telegram-chat-id', default='',
                   help='Comma-separated Telegram chat IDs to accept messages from (leave empty to allow all)')
    # Audio options (notification chime + game sounds). Uses ALSA aplay.
    p.add_argument('--no-audio', action='store_true',
                   help='Disable all sound output (notification chime and game sounds)')
    p.add_argument('--audio-device', default='',
                   help='ALSA device for audio output, e.g. "plughw:CARD=USB,DEV=0". '
                        'Run "aplay -l" on the Pi to list cards. Leave empty for system default.')
    p.add_argument('--telegram-sound', default='',
                   help='Path to a custom WAV file to play on incoming Telegram messages. '
                        'Leave empty to use the built-in chime.')
    p.add_argument('--audio-quiet-start', type=int, default=22,
                   help='Hour (0-23) when quiet hours begin and audio is silenced. Default 22 (10pm).')
    p.add_argument('--audio-quiet-end', type=int, default=8,
                   help='Hour (0-23) when quiet hours end. Default 8 (8am). '
                        'Set start == end to disable quiet hours entirely.')
    p.add_argument('--audio-bootup-delay', type=float, default=4.0,
                   help='Seconds to wait after startup before playing the bootup chime. '
                        'Gives USB audio time to enumerate on cold boot. Default 4.0.')
    return p.parse_args(argv)


def load_dotenv(path: str = '.env') -> Dict[str, str]:
    """Parse a simple KEY=VALUE .env file, ignoring comments and blank lines."""
    env: Dict[str, str] = {}
    try:
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith('#'):
                    continue
                if '=' not in line:
                    continue
                key, _, value = line.partition('=')
                env[key.strip()] = value.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return env


def main(argv: Optional[List[str]] = None) -> int:  # pragma: no cover
    opts = parse_args(argv)
    # Fall back to .env for Telegram credentials if not supplied via CLI
    env = load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), '.env'))
    if not opts.telegram_token and env.get('TELEGRAM_TOKEN'):
        opts.telegram_token = env['TELEGRAM_TOKEN']
    if not opts.telegram_chat_id and env.get('TELEGRAM_CHAT_ID'):
        opts.telegram_chat_id = env['TELEGRAM_CHAT_ID']
    if not getattr(opts, 'audio_device', '') and env.get('AUDIO_DEVICE'):
        opts.audio_device = env['AUDIO_DEVICE']
    if not getattr(opts, 'telegram_sound', '') and env.get('TELEGRAM_SOUND'):
        opts.telegram_sound = env['TELEGRAM_SOUND']
    if env.get('NO_AUDIO', '').strip().lower() in ('1', 'true', 'yes'):
        opts.no_audio = True
    if env.get('AUDIO_QUIET_START', '').strip():
        try:
            opts.audio_quiet_start = int(env['AUDIO_QUIET_START'])
        except ValueError:
            pass
    if env.get('AUDIO_QUIET_END', '').strip():
        try:
            opts.audio_quiet_end = int(env['AUDIO_QUIET_END'])
        except ValueError:
            pass
    if env.get('AUDIO_BOOTUP_DELAY', '').strip():
        try:
            opts.audio_bootup_delay = float(env['AUDIO_BOOTUP_DELAY'])
        except ValueError:
            pass
    run_loop(opts)
    return 0
