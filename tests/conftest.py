"""Shared test setup: the repo on sys.path, fake panel and encoder modules in front of the
real ones, and no network access (tests use the canned data in sample_data.py)."""
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent))
sys.path.insert(0, str(TESTS / 'fakes'))   # rgbmatrix, rotary_encoder


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    import requests

    def refuse(*args, **kwargs):
        raise RuntimeError('tests must not use the network')
    monkeypatch.setattr(requests.Session, 'request', refuse)


@pytest.fixture
def start_board(monkeypatch, tmp_path):
    """start_board(*cli_args) runs the real board (see board_harness.py); stopped afterwards."""
    from board_harness import Board
    boards = []

    def start(*args):
        boards.append(Board(monkeypatch, tmp_path, *args))
        return boards[-1]
    yield start
    for b in boards:
        b.stop()
