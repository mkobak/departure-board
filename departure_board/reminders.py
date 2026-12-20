"""Pickup reminders shown on the screensaver (e.g. compost / trash / cardboard).

A reminder is active from REMINDER_START_HOUR on the evening before a pickup
until REMINDER_END_HOUR on the pickup day itself. The schedule itself is personal
and comes from the "pickups" section of locations.json (see locations.py), passed
in with set_pickups() at startup.

This module is stdlib-only so it can be unit-tested without the matrix library.
"""
from __future__ import annotations

import json
import os
import re
import sys
import threading
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

# Show reminders from this hour on the evening before a pickup ...
REMINDER_START_HOUR = 20
# ... until this hour on the pickup day (exclusive).
REMINDER_END_HOUR = 9

# Pickup rules, in display order. Each is either
#   {'label': 'Trash', 'weekdays': {1, 4}}                        (Mon=0 ... Sun=6), or
#   {'label': 'Cardboard', 'every_days': 28, 'anchor': date(...)}  (anchor = a known pickup day)
_pickups: List[Dict[str, object]] = []


def set_pickups(rules: List[Dict[str, object]]) -> None:
    """Install the pickup schedule (from locations.load_locations)."""
    global _pickups
    _pickups = list(rules)


def pickups_on(day: date) -> List[str]:
    """Return the pickup labels for the given calendar day (may be empty)."""
    labels: List[str] = []
    for rule in _pickups:
        if 'weekdays' in rule:
            hit = day.weekday() in rule['weekdays']  # type: ignore[operator]
        else:
            hit = (day - rule['anchor']).days % int(rule['every_days']) == 0  # type: ignore[operator]
        if hit:
            labels.append(str(rule['label']))
    return labels


def active_reminders(now: datetime) -> List[str]:
    """Pickups to remind about at the given moment (evening before / morning of)."""
    if now.hour >= REMINDER_START_HOUR:
        return pickups_on(now.date() + timedelta(days=1))
    if now.hour < REMINDER_END_HOUR:
        return pickups_on(now.date())
    return []


def reminder_text(now: Optional[datetime] = None) -> Optional[str]:
    """Full reminder line for the screensaver, or None when nothing is due."""
    labels = active_reminders(now or datetime.now())
    if not labels:
        return None
    return "Reminder: " + " + ".join(labels)


# ---------------------------------------------------------------------------
# Custom reminder set via the Telegram bot:
#   "!reminder 12 take breakfast"  -> "Reminder: Take breakfast" for the next 12 hours
#   "!reminder delete"             -> remove it
# One custom reminder at a time; a new one replaces the previous. Persisted to a
# small JSON file so it survives a service restart.
# ---------------------------------------------------------------------------
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CUSTOM_REMINDER_FILE = os.path.join(_REPO_ROOT, '.custom_reminder.json')
CUSTOM_REMINDER_MAX_HOURS = 24 * 14
CUSTOM_REMINDER_MAX_CHARS = 40

_custom_lock = threading.Lock()
_custom: Optional[Dict[str, object]] = None   # {'text': str, 'expires': float (epoch)}
_custom_loaded = False
_custom_version = 0                            # bumps on every change (lets the UI redraw at once)


def _custom_load_locked() -> None:
    global _custom, _custom_loaded
    if _custom_loaded:
        return
    _custom_loaded = True
    try:
        with open(CUSTOM_REMINDER_FILE) as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get('text') and data.get('expires'):
            _custom = {'text': str(data['text']), 'expires': float(data['expires'])}
    except (FileNotFoundError, ValueError, TypeError, OSError):
        _custom = None


def _custom_save_locked() -> None:
    try:
        if _custom is None:
            if os.path.exists(CUSTOM_REMINDER_FILE):
                os.remove(CUSTOM_REMINDER_FILE)
        else:
            with open(CUSTOM_REMINDER_FILE, 'w') as f:
                json.dump(_custom, f)
    except OSError as e:
        print(f"[reminders] save error: {e}", file=sys.stderr)


def set_custom_reminder(text: str, hours: float, now: Optional[datetime] = None) -> datetime:
    """Store a custom reminder for the next ``hours`` hours. Returns its expiry time."""
    global _custom, _custom_version
    now = now or datetime.now()
    text = ' '.join(text.split())[:CUSTOM_REMINDER_MAX_CHARS]
    text = text[:1].upper() + text[1:]
    expires = now + timedelta(hours=hours)
    with _custom_lock:
        _custom_load_locked()
        _custom = {'text': text, 'expires': expires.timestamp()}
        _custom_version += 1
        _custom_save_locked()
    return expires


def clear_custom_reminder() -> bool:
    """Remove the custom reminder. Returns True if one was set."""
    global _custom, _custom_version
    with _custom_lock:
        _custom_load_locked()
        had = _custom is not None
        _custom = None
        _custom_version += 1
        _custom_save_locked()
    return had


def custom_reminder_text(now: Optional[datetime] = None) -> Optional[str]:
    """Current custom reminder line, or None (expired reminders are dropped)."""
    global _custom, _custom_version
    now = now or datetime.now()
    with _custom_lock:
        _custom_load_locked()
        if _custom is None:
            return None
        if now.timestamp() >= float(_custom['expires']):
            _custom = None
            _custom_version += 1
            _custom_save_locked()
            return None
        return "Reminder: " + str(_custom['text'])


def reminders_version() -> int:
    """Changes whenever the custom reminder is set, cleared or expires."""
    with _custom_lock:
        return _custom_version


_CMD_RE = re.compile(r'^\s*!reminder\b\s*(.*)$', re.IGNORECASE | re.DOTALL)
_CMD_USAGE = ('Usage: "!reminder <hours> <text>" (e.g. "!reminder 12 take breakfast") '
              'or "!reminder delete"')


def handle_reminder_command(message: str, now: Optional[datetime] = None) -> Optional[str]:
    """If ``message`` is a !reminder command, apply it and return a reply for the
    sender. Returns None for ordinary messages (which the board shows as usual)."""
    m = _CMD_RE.match(message or '')
    if not m:
        return None
    args = m.group(1).strip()
    if args.lower() in ('delete', 'clear', 'remove', 'off'):
        return 'Reminder deleted.' if clear_custom_reminder() else 'No reminder was set.'
    parts = args.split(None, 1)
    if len(parts) < 2:
        return _CMD_USAGE
    try:
        hours = float(parts[0].replace(',', '.'))
    except ValueError:
        return _CMD_USAGE
    if not (0 < hours <= CUSTOM_REMINDER_MAX_HOURS):
        return f'Hours must be between 0 and {CUSTOM_REMINDER_MAX_HOURS}.'
    text = parts[1].strip()
    if not text:
        return _CMD_USAGE
    expires = set_custom_reminder(text, hours, now)
    shown = custom_reminder_text(now) or ''
    return f'{shown} - until {expires.strftime("%a %H:%M")}.'


def reminder_lines(now: Optional[datetime] = None, pickup_override: Optional[str] = None) -> List[str]:
    """Reminder lines for the screensaver, top to bottom.

    The pickup reminder (trash/compost/cardboard) always takes the bottom row; a
    custom reminder goes above it, or into the bottom row when there is no pickup
    reminder. ``pickup_override`` forces the pickup line (debug).
    """
    now = now or datetime.now()
    pickup = pickup_override or reminder_text(now)
    custom = custom_reminder_text(now)
    return [line for line in (custom, pickup) if line]
