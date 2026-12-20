"""Every screen draws inside the 1-pixel frame (only the header rule runs edge to edge),
plus the home screen's grouping of departures by direction."""
import pytest
from rgbmatrix import RGBMatrix  # the fake from tests/fakes

from departure_board import drawing as D
from departure_board.constants import RULE_Y
from departure_board.renderer import Renderer
from sample_data import dep_row, train_row, weather

R = Renderer(128, 64)
STOP = 'Basel, Aeschenplatz'
ROWS = [dep_row('T', '10', 'Rodersdorf', 4), dep_row('T', '11', 'Aesch BL, Dorf', 5),
        dep_row('T', '14', 'Pratteln, Bahnhof Süd und noch viel weiter', 6),   # long: truncated
        dep_row('B', '80', 'Basel, Bahnhof SBB', 12), dep_row('IR', '27', 'Luzern', 118)]
TRAINS = [train_row('IC3', '17:07'), train_row('IR36', '17:23', delay=12, plat='9', plat_changed=True),
          train_row('ICE', '17:37', plat='10'), train_row('IR37', '17:53')]
HOME = [dep_row('T', '15', 'Messeplatz', 5), dep_row('T', '15', 'Bruderholz', 8),
        dep_row('T', '15', 'Messeplatz', 15), dep_row('T', '15', 'Bruderholz', 16)]


def screens():
    w = weather()
    yield 'departures', lambda m: D.draw_frame(m.CreateFrameCanvas(), m, R, ROWS, STOP, STOP, page=1, pages=3)
    yield 'departures empty', lambda m: D.draw_frame(m.CreateFrameCanvas(), m, R, [], STOP, STOP, pages=3)
    yield 'departures loading', lambda m: D.draw_frame(m.CreateFrameCanvas(), m, R, [], STOP, STOP, loading_phase=3)
    yield 'trains', lambda m: D.draw_train_frame(m.CreateFrameCanvas(), m, R, TRAINS, 'Basel → Zürich', page=1, pages=2)
    yield 'trains empty', lambda m: D.draw_train_frame(m.CreateFrameCanvas(), m, R, [], 'Basel → Zürich', pages=2)
    yield 'home', lambda m: D.draw_home_frame(m.CreateFrameCanvas(), m, R, HOME, 'Basel, Denkmal', w, offline=True)
    yield 'home empty', lambda m: D.draw_home_frame(m.CreateFrameCanvas(), m, R, [], 'Basel, Denkmal', None)
    for page in range(D.WEATHER_PAGES):
        yield f'weather page {page + 1}', lambda m, page=page: D.draw_weather_frame(m.CreateFrameCanvas(), m, R, 'Basel', w, page=page)
        yield f'weather page {page + 1} no data', lambda m, page=page: D.draw_weather_frame(m.CreateFrameCanvas(), m, R, 'Basel', None, page=page)
    yield 'menu', lambda m: D.draw_board_menu_frame(m.CreateFrameCanvas(), m, R, 'Menu', ['Games', 'Brightness', 'Shut down', 'Back'], 2)
    yield 'brightness', lambda m: D.draw_level_frame(m.CreateFrameCanvas(), m, R, 'Brightness', 5, 5)


@pytest.mark.parametrize('name, draw', list(screens()), ids=[n for n, _ in screens()])
def test_screen_stays_inside_the_frame(name, draw):
    m = RGBMatrix()
    draw(m)
    px = m.shown.px
    assert px, 'nothing drawn'
    outside = sorted((x, y) for x, y in px if y != RULE_Y and not (1 <= x <= 126 and 1 <= y <= 62))
    assert not outside, f'pixels outside the frame: {outside[:10]}'


def test_offline_turns_the_clock_red():
    m = RGBMatrix()
    D.draw_frame(m.CreateFrameCanvas(), m, R, ROWS, STOP, STOP, now_text='17:46', offline=True)
    clock = {c for (x, y), c in m.shown.px.items() if y < RULE_Y and x > 96}
    assert clock == {D.W_OFFLINE}


def test_home_groups_departures_by_direction():
    rows = HOME + [dep_row('T', '2', 'Binningen', 17)]
    groups = D.home_directions(sorted(rows, key=lambda r: r['mins']))
    assert [[(r['dest'], r['mins']) for r in g] for g in groups] == [
        [('Messeplatz', 5), ('Messeplatz', 15)], [('Bruderholz', 8), ('Bruderholz', 16)]]


def test_screen_list_order_and_start():
    import argparse
    from departure_board.screens import build_screens, start_index
    opts = argparse.Namespace(all=False, limit=5, stop='Bern, Bahnhof')
    stops = [{'stop': 'Basel, Denkmal', 'header': 'Basel, Denkmal', 'dest': None, 'transport': None},
             {'stop': 'Basel SBB', 'header': 'Basel → Zürich', 'dest': 'Zürich HB', 'transport': ['train']}]
    weather = [{'name': 'Basel', 'lat': 47.6, 'lon': 7.6}]
    home = {'stop': 'Basel, Denkmal', 'weather': weather[0]}

    screens = build_screens(opts, stops, weather, home)
    # home, the --stop missing from the file, the stops, the weather cities
    assert [(s['type'], s['header']) for s in screens] == [
        ('home', 'Home'), ('stop', 'Bern, Bahnhof'), ('stop', 'Basel, Denkmal'),
        ('trains', 'Basel → Zürich'), ('weather', 'Basel')]
    assert screens[3]['transportations'] == ['train'] and screens[2]['transportations'] == ['tram', 'train']
    assert start_index(screens, opts) == 0                       # home first

    # Without a home screen the board starts on the --stop (here the third screen); --all
    # drops the transport filter
    opts = argparse.Namespace(all=True, limit=5, stop='Basel, Aeschenplatz')
    stops.append({'stop': 'Basel, Aeschenplatz', 'header': 'Basel, Aeschenplatz', 'dest': None, 'transport': None})
    screens = build_screens(opts, stops, weather, None)
    assert start_index(screens, opts) == 2 and screens[2]['transportations'] is None
