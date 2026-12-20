"""Game registry: name in the games menu -> class. Add new games here and in their own module."""
from .breakout import BreakoutGame
from .snake import SnakeGame

GAMES = {'Snake': SnakeGame, 'Breakout': BreakoutGame}
GAME_LIST = list(GAMES)
