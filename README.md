# Departure Board (Raspberry Pi RGB LED Matrix)

Displays next Swiss public transport departures on a 128x64 RGB LED matrix
using the [transport.opendata.ch](https://transport.opendata.ch/) API and the
[hzeller/rpi-rgb-led-matrix](https://github.com/hzeller/rpi-rgb-led-matrix) library.

Features: real-time departures, weather screens, screensaver, Telegram message overlay,
rotary encoder navigation, and a Snake game.

## Hardware

- Raspberry Pi Zero 2 W
- 128x64 RGB LED panel + Adafruit RGB Matrix HAT
- (Optional) Rotary encoder with push button

## Project Structure

```
departure-board/
├── matrix_departure_board.py    # Entry point (thin wrapper)
├── fetch_departures.py          # Transport API client
├── rotary_encoder.py            # Rotary encoder driver
├── locations.example.json       # Template for locations.json (your stops + weather cities, git-ignored)
│
├── departure_board/             # Main application package
│   ├── app.py                   # Main loop: input, screensaver, brightness, Telegram
│   ├── cli.py                   # Command-line options, .env, main()
│   ├── hardware.py              # Panel (rgbmatrix) and rotary encoder setup
│   ├── fetcher.py               # Background fetching: caches, retries, offline marker
│   ├── screens.py               # Screen list from locations.json; draws the current screen
│   ├── menus.py                 # Board menu, settings, shut down, game selection
│   ├── drawing.py               # Frame rendering (departures, weather, screensaver, etc.)
│   ├── renderer.py              # Text measurement, layout, draw helpers
│   ├── font.py                  # Shared 5x7 bitmap font
│   ├── constants.py             # Layout constants
│   ├── reminders.py             # Pickup + custom reminders on the screensaver
│   ├── brightness.py            # Night dimming schedule + LED visibility check
│   ├── weather.py               # Open-Meteo weather integration
│   ├── locations.py             # Loads stops / weather cities from locations.json
│   ├── scores.py                # High score persistence
│   ├── settings.py              # Settings changed on the board (brightness level)
│   └── games/
│       ├── __init__.py          # Game registry (menu name -> class)
│       ├── base.py              # Shared game flow: play, lost, Play again / Exit
│       ├── snake.py             # Snake (logic + drawing)
│       └── breakout.py          # Breakout (logic + drawing)
│
├── tools/                       # Hardware debug/test utilities
│   ├── encoder_debug.py         # Rotary encoder GPIO debugger
│   ├── gpio_scan.py             # Auto-discover encoder GPIO pins
│   └── panel_test_fill.py       # Panel color fill test
│
├── departure-board.service      # systemd unit file
├── install_on_pi.sh             # Automated Pi setup script
├── update_on_pi.sh              # Pull + restart on the Pi (refreshes the installed unit)
├── deploy.sh                    # From your computer: copy locations.json, run update_on_pi.sh
├── tests/                       # pytest suite (fake panel + encoder, canned data, no network)
├── requirements-dev.txt         # requests + pytest, for running the tests on your computer
├── requirements.txt             # Python dependencies
└── .env.example                 # Telegram bot credentials template
```

## Setup

### Prerequisites

```bash
ssh <user>@<hostname>.local
sudo apt update
sudo apt install -y git python3 python3-venv python3-dev build-essential
```

### Install (Manual)

```bash
cd /home/<user>
git clone https://github.com/<youruser>/departure-board.git
cd departure-board
python3 -m venv .venv
source .venv/bin/activate
pip install --upgrade pip
pip install -r requirements.txt
```

Build the hzeller RGB matrix library against the venv Python:

```bash
cd /home/<user>
git clone https://github.com/hzeller/rpi-rgb-led-matrix.git
cd rpi-rgb-led-matrix
make build-python PYTHON=/home/<user>/departure-board/.venv/bin/python
cd bindings/python
/home/<user>/departure-board/.venv/bin/python setup.py install
```

Test run:

```bash
cd /home/<user>/departure-board
sudo .venv/bin/python matrix_departure_board.py \
    --brightness 40 --gpio-mapping adafruit-hat
```

Stop with Ctrl+C.

### Install (Automated)

```bash
ssh <user>@<hostname>.local
curl -fsSL https://raw.githubusercontent.com/<youruser>/departure-board/main/install_on_pi.sh | sudo bash
```

Then optionally edit the service and start it:

```bash
sudo systemctl edit --full departure-board.service
sudo systemctl start departure-board.service
```

## Running as a Service

Enable and start:

```bash
sudo ln -sf /home/<user>/departure-board/departure-board.service /etc/systemd/system/departure-board.service
sudo systemctl daemon-reload
sudo systemctl enable --now departure-board.service
```

Check logs:

```bash
journalctl -u departure-board.service -f
```

Disable:

```bash
sudo systemctl disable --now departure-board.service
```

## Updating

From your computer (commits pushed to GitHub first; the Pi pulls from there):

```bash
./deploy.sh
```

It copies the git-ignored `locations.json` to the Pi and runs `update_on_pi.sh` there over
ssh. The Pi's address is `PI_HOST`, from the environment or a `PI_HOST=user@host.local` line
in a local `.env` (git-ignored). It warns about uncommitted or unpushed work, which the Pi
would not get.

On the Pi itself:

```bash
~/departure-board/update_on_pi.sh
```

It pulls, updates the venv when `requirements.txt` changed, and refreshes the installed
systemd unit when `departure-board.service` changed (`install_on_pi.sh` copies it to
`/etc/systemd/system`, so a pull alone would not; it shows the difference and asks first).
Then it restarts the service and prints the log since the restart, or the last
lines if the service did not come up.

## Command Line Options

```
--stop <name>          Stop to start on (default: first stop in locations.json)
--locations <file>     Locations file (default: locations.json in the repo)
--dest <name>          Optional exact destination filter
--limit N              Departures per page (default 5)
--refresh SEC          Refresh interval in seconds (default 30)
--brightness 0-100     Panel brightness during the day (default 40)
--night-brightness N   Panel brightness during night hours (default: same as --brightness)
--night-start H        Hour night dimming begins (default 21)
--night-end H          Hour night dimming ends (default 6; start == end disables)
--screensaver-brightness N        Screensaver brightness, day (default 15)
--screensaver-brightness-night N  Screensaver brightness, night (default: same as day)
--force-reminder TEXT  Debug: always show TEXT as the screensaver reminder line
--rows H               Panel rows (default 64)
--cols W               Panel columns (default 128)
--gpio-mapping MAP     Hardware mapping (default adafruit-hat)
--chain N              Daisy-chained panel count
--parallel N           Parallel chains
--all                  Include all transport types
```

Advanced tuning, encoder, screensaver, and Telegram options are available.
Run `python matrix_departure_board.py --help` for the full list.

## Locations (Home Screen, Stops, Weather Cities and Pickups)

The home screen, stops, weather cities and pickup reminders are personal, so they live in
`locations.json` in the repo root, which git ignores. Start from the template:

```bash
cp locations.example.json locations.json
```

```json
{
  "home": {"weather": "Zürich", "stop": "Zürich, Central"},
  "stops": [
    {"stop": "Zürich, Central"},
    {"stop": "Basel SBB", "header": "Basel → Zürich", "dest": "Zürich HB", "transport": ["train"]}
  ],
  "weather": [
    {"name": "Zürich", "lat": 47.3769, "lon": 8.5417}
  ],
  "pickups": [
    {"label": "Trash", "weekdays": ["Mon", "Thu"]},
    {"label": "Paper", "every_days": 14, "anchor": "2026-01-07"}
  ]
}
```

- `home` (optional): the overview screen, first in the rotation. It shows the date and
  clock, the current weather of the `weather` city (a `name` from the weather list: icon,
  temperature, rain in the next 6 hours with the hourly chance as small bars, or `dry`) and,
  for `stop`, one row per direction with the line, destination and the next two departures
  (the second dimmer). The board starts on it and returns to it when waking from the
  screensaver.
- `stop`: station name as transport.opendata.ch knows it.
- `header` (optional): header text, default is the stop name.
- `dest` (optional): turns the screen into a table of the next direct trains to this station,
  two pages of 4
  (train such as `IC3`, scheduled departure with any delay in brackets, platform; a changed
  platform shows in red). Trains with stops count, as do trains continuing beyond it; no
  changes of train. `transport` is ignored for these screens.
- `transport` (optional): e.g. `["train"]`; default tram + train (everything with `--all`).
- `name`, `lat`, `lon`: weather city label and coordinates (decimal degrees).
- `pickups` (optional): screensaver reminders, shown as `Reminder: Trash` (several on one
  day are joined with ` + `, in file order). Each has a `label` and either `weekdays`
  (`Mon` … `Sun`) or `every_days` plus `anchor`, a known pickup date (`YYYY-MM-DD`).

Turning the encoder goes through the home screen, all stops, then all weather cities, in
file order. The board starts on the home screen (without one: the first stop, or `--stop`). Without `locations.json` it falls back to
the example file and logs a warning; `--locations <file>` points to another file.
Changes take effect after restarting the service.

## Rotary Encoder (Optional)

A rotary encoder with a push button controls everything:

| Input | On the board | In a menu |
|-------|--------------|-----------|
| Turn | next / previous screen (home, stops, train table, weather cities) | move the selection / change the value |
| Press | next page: 3 departure pages of 5, 2 train pages of 4, or the next of 5 weather pages (dots in the header show which) | open / confirm |
| Hold ~1 s | open the menu | back to the board (also leaves a game; the score is saved) |

Presses act when the button is released, so paging can be as fast as you like (there is
no double click). Any input wakes the screensaver and dismisses a Telegram message.

The menu has **Games** (player, then game), **Brightness** (5 levels, applied live; 3 is the
configured `--brightness` / `--night-brightness` / screensaver brightness, the others scale all
of them by 70 / 85 / 120 / 140 %; saved in `.settings.json`, kept across restarts), **Shut
down** (asks for confirmation) and **Back**. Menus return to the board after 30 s without
input. Lower levels never take the panel below hardware brightness 37, under which the dim
label colours drop to the lowest PWM step and flicker; at night (40) that leaves little room
to dim, so levels 1-2 mostly dim the day.

### Decoding

Rotation is decoded from both CLK and DT with a quadrature state machine (`--enc-decoder
quadrature`, the default): every valid single-bit transition adds +1 or -1, and one detent is
emitted when the knob settles back into a rest state, with the direction taken from the sign
of that sum. Contact bounce (transitions that go back and forth) and missed transitions during
a fast spin therefore cancel out instead of producing a step in the wrong direction, which is
what the older `edge` decoder did: it counted every CLK rising edge and sampled DT at that
instant, so a bounce on the falling side of CLK registered as a reversed step. Use
`--enc-steps-per-detent 4` (default) for encoders with one detent per full cycle (KY-040 style)
or `2` for a detent every half cycle. The polling loop runs at 1 ms; if a very fast flick drops
a detent that is a missed count, never a wrong direction.

## Safe Shutdown

Hold the button to open the menu, choose **Shut down**, then **Yes** to cleanly power off
the Pi. "Goodbye" shows briefly; once the panel goes dark you can safely unplug. This avoids
the SD-card corruption that hard power-cuts can cause.

### One-time setup (already done by `install_on_pi.sh`)

The service user needs passwordless access to `/sbin/poweroff`:

```bash
sudo install -m 440 -o root -g root \
    ~/departure-board/departure-board-shutdown.sudoers \
    /etc/sudoers.d/departure-board-shutdown
sudo visudo -c   # should print "parsed OK" for the new file
```

If you run the service as a user other than `mk`, edit the username in
[departure-board-shutdown.sudoers](departure-board-shutdown.sudoers) before installing.

### Default GPIOs (BCM numbering)

| Function | GPIO | Header Pin | Notes |
|----------|------|------------|-------|
| VCC (+)  | 3V3  | 17         | Use 3.3V only |
| CLK (A)  | 10   | 19         | Rotation phase A |
| DT (B)   | 9    | 21         | Rotation phase B |
| SW (btn) | 11   | 23         | Push button |
| GND      | GND  | 25         | Ground |

### Changing pins

```bash
sudo .venv/bin/python matrix_departure_board.py \
    --enc-clk 10 --enc-dt 9 --enc-sw 11
```

### Polling vs interrupts

Pass `--enc-poll` if interrupts fail or you need deterministic polling.

### Quick test

```bash
python tools/encoder_debug.py --clk 10 --dt 9 --sw 11
```

## Loading, Offline & Fetch Size

While the board waits for data (after a stop change, on wake from the screensaver, at boot,
or on a weather screen with nothing cached) it shows a small rotating circle in the middle
of the content area. Each stop's last list is remembered for 10 minutes, so switching back
to a recently viewed stop shows it immediately (minutes recomputed from the stored departure
times) while a fresh fetch runs in the background; only stops not seen recently get the spinner. It disappears as soon as the fetch lands; if a stop legitimately has no
departures (late night) the screen says `No departures` (`No direct trains` on a train
table) and is re-checked once per `--refresh`, without the spinner.

**Offline.** When fetches have failed for 2 minutes with no success in between, the clock
in the header turns red. The departures on screen keep counting down from their scheduled
times and the weather shows the last data, so the red clock means "possibly outdated", not
"wrong". Failed departure fetches are retried with a growing pause (up to 60 s), weather
once a minute; the clock turns amber again with the first successful fetch.

Each stationboard row from transport.opendata.ch is ~7-8 KB of JSON (it carries the full
pass list), so the board asks for only `3 * --limit + 4` rows per tram stop (~110-210 KB) and
64 train rows (~300 KB) for a direct-trains screen, whose pass lists are checked client-side
for the destination.
Both API clients keep one HTTPS connection alive across fetches to skip the TLS handshake.
Server time is ~1.1 s per request regardless of size, so that is the floor.

## Weather Screens

The weather screens (one per city in `locations.json`) use Open-Meteo (no API key). Each has five pages;
a button press moves to the next one (the dots in the header show which). Turning the
encoder, the screensaver, or a minute without input returns to page 1.

| Page | Content |
|---|---|
| 1 Now | icon, current temperature, today's high/low, feels-like, wind (km/h + direction), gusts; `Rain 6h 0.5mm 100%` = total rain over the next 6 hours and the highest hourly chance of rain; the strip below has one cell per hour of those 6, height = chance |
| 2 Details | sunrise → sunset, humidity, dew point, pressure (hPa), today's max UV, hours of sunshine today, air quality (European AQI: good / fair / mid / poor / bad), moon phase (picture + % lit), pollen (the worst plant now and none / low / mid / high) |
| 3 Rain 12h | hourly rain bars (the number on the left is the mm in one hour at the dotted line through it; a whole number, at least 1 mm so drizzle stays small) and the chance of rain as grey bars below |
| 4 Temp 12h | hourly temperature curve; dotted vertical line at sunset (dark) / sunrise (yellow) |
| 5 Next days | 5 days: icon, high, low, rain total in whole mm (`<1mm` = a trace, dim `0` = dry) |

Colours: amber text, darker red-orange labels, blue rain amounts (cyan bars = under 0.5 mm/h), grey chance of rain, red/blue
high/low, yellow sun times. The icons distinguish day and night (moon), drizzle,
showers, sleet / freezing rain, snow and thunder.

Data: one forecast request per city (current, hourly, 6 days daily), refreshed when the
cached copy is older than 10 minutes, plus the air-quality API at most once an hour.
Open-Meteo stamps hourly rain with the end of the hour (the 15:00 value is the rain
from 14:00 to 15:00); [departure_board/weather.py](departure_board/weather.py) shifts it so
each bar belongs to the hour it starts at. The 12-hour windows are recomputed from the
cached forecast on every redraw.

## Screensaver, Reminders & Night Dimming

After `--screensaver-timeout` seconds without encoder input the panel shows only the
clock, jumping to a new random spot every minute.

**Pickup reminders.** From 20:00 on the evening before a pickup until 09:00 on the pickup
day, the screensaver adds a `Reminder: …` line on the bottom text row. It shifts left/right
each minute and the clock stays clear of it. The schedule is personal, so it lives in the
`pickups` section of the git-ignored `locations.json` (see [Locations](#locations-home-screen-stops-weather-cities-and-pickups)).
The hours are `REMINDER_START_HOUR` / `REMINDER_END_HOUR` in
[departure_board/reminders.py](departure_board/reminders.py). To check the layout at any
time of day run with `--force-reminder "Reminder: Trash" --screensaver-timeout 6`.

**Custom reminders via Telegram.** Text the bot `!reminder <hours> <text>`, e.g.
`!reminder 12 take breakfast`, and the screensaver shows `Reminder: Take breakfast` for the
next 12 hours. A new command replaces the previous reminder; `!reminder delete` removes it.
The bot replies with what was set and until when. When a pickup reminder is also active the
custom line goes on the row above it, otherwise it takes the bottom row. Lines too wide for
the panel drop the `Reminder:` prefix. The reminder is stored in `.custom_reminder.json` so
it survives a service restart. These commands are not shown as messages on the board.

**Night dimming.** Between `--night-start` and `--night-end` (default 21:00-06:00) the panel
switches to `--night-brightness` and the screensaver to `--screensaver-brightness-night`.
The switch is logged as `[brightness] night mode on/off` in the journal.

**Dark screensaver mode (default 22:00-06:00).** On top of night dimming, the screensaver
switches to the darkest colours the panel can physically show: the clock in the dimmest amber
(red at 2 PWM steps, green at 1) and reminders in the dimmest pure red (1 step). During this
window the PWM bit depth is raised at runtime to `--dark-pwm-bits` (default 9 vs the service's
7), which makes the smallest step 4x smaller; the depth returns to normal on wake or when a
Telegram message is shown. Each extra bit halves the step and costs roughly 10 Hz of refresh;
the panel must still respond to the shorter pulses (200 ns at 9 bits with `--pwm-lsb-ns 50`),
so if the dark clock is invisible lower `--dark-pwm-bits`. At 9 bits (200 ns steps) this
panel showed ghosting one row above dim red pixels, so the service uses 8 (400 ns steps:
reminders at level 8, clock at 16/8, still 6x darker reminders than the 7-bit floor). The startup line
`[brightness] dark screensaver ...` prints the resulting colours and levels. Flags:
`--dark-start`, `--dark-end` (start == end disables), `--dark-pwm-bits` (0 = keep depth).

**Why very low values show nothing.** The LED library maps each colour channel through a
CIE1931 curve to an 11-bit PWM level, and `--pwm-bits N` discards the lowest `11-N` bits.
With `--pwm-bits 7` any level below 16/2047 renders as OFF: at amber the green channel dies
below hardware brightness 13 (or screensaver value 13) and red below 7 (screensaver 8). At startup the
service prints the resulting PWM levels for every configured value and a
`[brightness] WARNING` if one would be invisible:

```bash
journalctl -u departure-board.service -b | grep brightness
```

Safe values with `--pwm-bits 7`: hardware brightness >= 20, screensaver brightness >= 15.
Visible is not the same as stable, though: on this panel screensaver values below 30
(tested 20, 25, 26) flicker because the LEDs run on only the shortest PWM pulses, so 30 is
the practical screensaver floor day and night. Night dimming therefore mainly affects the
main screens (hardware brightness 60 -> 40).

## Telegram Integration

1. Copy `.env.example` to `.env` and fill in your bot token and chat ID.
2. Or pass `--telegram-token` and `--telegram-chat-id` via CLI / service file.
3. Incoming messages display as a 30-second overlay on the board.
4. When in the game menu, messages set the player name (first 6 characters).

## Audio (Notification + Game Sounds)

A USB speaker plugged into the Pi plays:

- A **bootup** arpeggio when the service starts.
- A **two-tone chime** on incoming Telegram messages.
- **Snake**: eat-food blip, descending death sweep.
- **Breakout**: ball launch whoosh, paddle thunk, pitched brick ticks
  (higher tones for top rows), lose-life warble, game-over descent, level-up
  fanfare.

All sounds are square/sine waves generated in-process — no audio files to
ship or install. Override the Telegram chime with `--telegram-sound PATH`.

### Find your USB device

```bash
aplay -l
```

Look for the USB speaker's card name, then pass it as an ALSA device string,
for example `plughw:CARD=USB,DEV=0`. If you only have one output device, you
can omit this and the system default will be used.

### CLI flags

```
--no-audio                   Disable all sound output
--audio-device DEV           ALSA device (e.g. plughw:CARD=USB,DEV=0)
--telegram-sound PATH        Custom WAV for the notification chime
--audio-quiet-start HOUR     Quiet hours start (24h, default 22)
--audio-quiet-end HOUR       Quiet hours end (24h, default 8)
```

Audio is silenced during quiet hours (default 22:00–08:00). Set start == end to
disable. These can also be set via `.env` as `AUDIO_DEVICE`, `TELEGRAM_SOUND`,
`NO_AUDIO=1`, `AUDIO_QUIET_START`, `AUDIO_QUIET_END`.

### Known bad speaker (Berrybase / Jieli UAC)

The original micro-USB speaker (Jieli chipset) does not survive a USB host reset while it
stays powered: after a cold boot *and* after `sudo reboot` it is completely absent from
`lsusb` (not even a failed enumeration in `dmesg`), and only a physical replug sometimes
revives it. On a Pi Zero the USB port's 5V cannot be switched in software, so the dwc2
rebind in `usb-rescan.sh` cannot help. Verified 2026-09-04. Fixes are hardware only: a
different speaker (C-Media CM108/CM119 or TI PCM2704 based devices enumerate reliably), or a
GPIO-switched 5V line on the speaker cable so the board can power-cycle it at boot.

### Requirements

`aplay` (from `alsa-utils`) must be on the Pi. It's preinstalled on Raspberry
Pi OS. If `aplay` is missing, audio is silently disabled.

## Developer Mode (No Hardware)

If `rgbmatrix` is not available, the script prints departures to stdout every cycle.

## Tests

On your computer (no Pi, no network; under a minute):

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest
```

- `test_locations.py`: the example file loads; mistakes in `locations.json` give a clear error.
- `test_reminders.py`: pickup days and the 20:00-09:00 reminder window.
- `test_trains.py`: the direct-trains filter, train labels, delays and platform changes.
- `test_screens.py`: every screen (also empty, loading, offline, without weather) stays inside
  the 1-pixel frame; the home screen groups departures by direction.
- `test_fetcher.py`: failed weather is retried once a minute (not in a loop), and the
  offline marker comes and goes with failures.
- `test_menus.py`: the menu screens with a fake board: brightness range and saving, shut
  down only after Yes, a Telegram message adding a player.
- `test_games.py`: both games through the board menu (Breakout played to game over, score
  saved, Exit), plus Snake's rules.
- `test_board.py`: the real main loop with a fake panel and encoder (`tests/fakes/`):
  turning and pages, the hold menu and brightness, shut down, menus closing after 30 s,
  waking from the screensaver to the home screen, the red offline clock.

## Debug Tools

Located in `tools/`:

```bash
python tools/encoder_debug.py --help    # Debug rotary encoder wiring
python tools/gpio_scan.py               # Auto-discover encoder GPIO pins
python tools/panel_test_fill.py --help   # Test panel with solid color fill
```

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| No output / all dark | Service not running or crash | `journalctl -u departure-board.service -f` |
| Flicker | Refresh rate too low (measure with `--show-refresh`) | Lower `--pwm-lsb-ns` (50 is the library minimum); see the note below |
| Dark panel at night / dim screensaver invisible | Value below the PWM floor for `--pwm-bits` | Check `journalctl` for `[brightness] WARNING`; raise `--night-brightness` / `--screensaver-brightness-night` |
| Wrong colors / mapping | Mapping flag mismatch | Try `--gpio-mapping adafruit-hat` |
| Text truncated too much | Panel size or chain mismatch | Adjust `--cols`/`--rows`/`--chain`/`--parallel` |
| ImportError rgbmatrix | Binding not installed in venv | Rebuild with venv python & reinstall |
| API errors / 429 | Too many requests | Increase `--refresh` interval (>=30s) |

**Software vs hardware OE pulsing (random bright rows).** With `--gpio-mapping adafruit-hat`
the output-enable line is GPIO 4, which the library cannot drive from the PWM hardware, so every
OE pulse is a software busy-wait. Any interrupt landing inside that wait leaves the row lit
longer: a random row flashes brighter for an instant (most visible in the dark screensaver) and
very short pulses are imprecise. The library's fix is the Adafruit HAT PWM mod: solder a jumper
from GPIO 4 to GPIO 18 on the HAT and run with `--gpio-mapping adafruit-hat-pwm`, after which
pulses are hardware-timed and immune to interrupts. This is the only real cure for the flashes
and for the residual periodic dips.

**Refresh rate and flicker (Pi Zero 2 W, 128x64 panel).** The library doubles the OE pulse
across all 11 internal bit planes starting from `--pwm-lsb-ns`, and `--pwm-bits N` only drops
the *shortest* planes. With 7 bits the displayed pulses are lsb x 16 ... lsb x 1024, so the
frame time is dominated by the long pulses, not by shifting data: at lsb 100 ns the panel ran
at 130 Hz and each dropped bit plane gained only ~6 Hz. Halving the LSB to 50 ns (the library
minimum) gave 220 Hz and removed the visible flicker; `--slowdown-gpio 0` smears the image on
this panel. A shorter LSB lowers the duty cycle, so `--brightness` was raised 60 -> 65 (night
40 -> 43, screensaver 30 -> 33) to keep the same light output. `--limit-refresh-hz 200` pins
the rate below the maximum so it stays constant and short stalls are absorbed. On the Pi,
`cmdline.txt` carries the library's recommended core isolation
`isolcpus=domain,managed_irq,3 nohz_full=3 rcu_nocbs=3 irqaffinity=0,1,2` (plain `isolcpus=3`
leaves interrupts and the timer tick on the refresh core, which shows as a brief dip every
few seconds), the CPU governor is `performance`, and WiFi power saving is off. Do not run the
service with `--encoder-debug`: it logs five lines per second to the journal and the periodic
journal flush to the SD card stalls the refresh thread. Measured 2026-09-04.

## Uninstall

```bash
sudo systemctl disable --now departure-board.service
sudo rm /etc/systemd/system/departure-board.service
sudo systemctl daemon-reload
rm -rf /home/<user>/departure-board /home/<user>/rpi-rgb-led-matrix
```

## API Courtesy

Avoid very short refresh intervals (<15s). Default 30s balances timeliness and API load.
