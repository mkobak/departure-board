"""Pickup reminders: from 20:00 the evening before until 09:00 on the day."""
from datetime import date, datetime

import pytest

from departure_board import reminders
from departure_board.locations import _pickups

ANCHOR = date(2026, 9, 9)  # a Wednesday


@pytest.fixture(autouse=True)
def schedule():
    reminders.set_pickups(_pickups([
        {'label': 'Trash', 'weekdays': ['Tue', 'Fri']},
        {'label': 'Cardboard', 'every_days': 28, 'anchor': ANCHOR.isoformat()},
    ]))
    yield
    reminders.set_pickups([])


@pytest.mark.parametrize('now, expected', [
    (datetime(2026, 12, 21, 19, 59), None),                  # Monday evening, too early
    (datetime(2026, 12, 21, 20, 0), 'Reminder: Trash'),      # Monday 20:00, trash on Tuesday
    (datetime(2026, 12, 22, 8, 59), 'Reminder: Trash'),      # Tuesday morning
    (datetime(2026, 12, 22, 9, 0), None),                    # Tuesday 09:00, over
    (datetime(2026, 12, 23, 7, 0), None),                    # Wednesday: nothing
])
def test_weekday_window(now, expected):
    assert reminders.reminder_text(now) == expected


def test_every_days_counts_from_the_anchor_both_ways():
    assert reminders.pickups_on(date(2026, 10, 7)) == ['Cardboard']        # anchor + 28
    assert reminders.pickups_on(date(2026, 8, 12)) == ['Cardboard']        # anchor - 28
    assert reminders.pickups_on(date(2026, 9, 23)) == []                   # anchor + 14


def test_same_day_pickups_join_in_file_order():
    reminders.set_pickups(_pickups([
        {'label': 'Trash', 'weekdays': ['Wed']},
        {'label': 'Cardboard', 'every_days': 28, 'anchor': ANCHOR.isoformat()},
    ]))
    assert reminders.reminder_text(datetime(2026, 10, 6, 21, 0)) == 'Reminder: Trash + Cardboard'
