"""Both games end to end through the board menu: Snake starts and is left by holding the
button; Breakout is played to game over (straight launches, paddle moved away), the score
is saved and 'Exit' returns to the board."""
import json
import random
import time

import departure_board.app as A
from board_harness import PAUSE


def open_game(b, index):
    """Hold for the menu, Games, first player, game number `index`, Play."""
    b.wait_frame('draw_home_frame')
    b.hold()
    b.wait_frame('draw_board_menu_frame')
    b.click()                                    # Games
    b.wait_frame('players')
    b.click()                                    # Ann
    b.wait_frame('games')
    for _ in range(index):
        b.turn(1)
    b.click()


def test_snake_runs_and_hold_leaves(start_board):
    b = start_board('--screensaver-timeout', '0')
    open_game(b, 0)
    b.wait_frame('snake_pregame')
    b.click()
    b.wait_frame('snake', username='Ann')
    first = list(b.last_args[3])                 # snake body (updated in place)
    time.sleep(0.5)
    assert list(b.last_args[3]) != first, 'snake does not move'
    b.encoder.turn(1)                            # steer: no effect on the board screens
    time.sleep(PAUSE)
    b.wait_frame('snake')
    b.hold()                                     # leave the game
    b.wait_frame('draw_home_frame')


def test_breakout_to_game_over_and_exit(start_board, monkeypatch, tmp_path):
    monkeypatch.setattr(random, 'uniform', lambda lo, hi: 0.0)   # launch straight up
    b = start_board('--screensaver-timeout', '0')
    open_game(b, 1)
    b.wait_frame('breakout_pregame')
    b.click()
    b.wait_frame('breakout', username='Ann')
    for life in range(3):
        b.click()                                # launch from the paddle ...
        time.sleep(0.3)                          # (turns right after a press are ignored)
        for _ in range(10):                      # ... and move the paddle out of the way
            b.encoder.turn(1 if life % 2 == 0 else -1)
            time.sleep(0.01)
        if life < 2:
            b._wait(lambda: b.frames[-1][1].get('lives') == 2 - life, f'life {life + 1} lost', timeout=10)
    b.wait_frame('breakout_over', timeout=10)
    score = b.last_args[3]
    assert score > 0
    assert json.loads((tmp_path / 'highscores.json').read_text())['breakout'] == [{'name': 'Ann', 'score': score}]
    b.turn(1)                                    # Exit
    assert b.frames[-1][0] == 'breakout_over' and b.last_args[4] == 1
    b.click()
    b.wait_frame('draw_home_frame')


def test_snake_eats_dies_and_offers_play_again():
    from departure_board.games import SnakeGame
    sounds = []
    g = SnakeGame(now=0.0, sound=sounds.append)
    hx, hy = g.body[0]
    g.food = (hx + 1, hy)                         # right in front (it moves right)
    assert g.advance(0.2) is True and g.score == 1 and sounds == ['snake_eat']
    g.body, g.dir = [(5, 5), (4, 5), (4, 6), (5, 6), (6, 6)], (0, 1)   # head turns down into its body
    assert g.update(1.0) == (True, True) and g.over and sounds[-1] == 'snake_die'
    assert g.update(1.2) == (False, False) and not g.over_screen      # red flash
    assert g.update(1.6) == (True, False) and g.over_screen          # then Play again / Exit
    assert g.choose(1) and g.over_sel == 1


def test_snake_two_quick_turns_cannot_reverse_into_its_neck():
    from departure_board.games import SnakeGame
    g = SnakeGame(now=0.0)                        # moving right
    g.turn(1, 0.0)                                # down
    g.turn(1, 0.0)                                # left = back into the neck before a step: dropped
    assert g.dir == (0, 1)
