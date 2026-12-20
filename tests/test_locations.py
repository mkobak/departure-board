"""locations.json: the example file loads, mistakes are reported clearly."""
import json

import pytest

from departure_board.locations import EXAMPLE_PATH, load_locations


def write(tmp_path, data):
    p = tmp_path / 'locations.json'
    p.write_text(json.dumps(data), encoding='utf-8')
    return str(p)


def test_example_file_loads():
    stops, weather, pickups, home, path = load_locations(str(EXAMPLE_PATH))
    assert stops and weather and path == EXAMPLE_PATH
    assert home['weather']['name'] == home_name(EXAMPLE_PATH)
    assert {'lat', 'lon'} <= set(home['weather'])
    trains = [s for s in stops if s['dest']]
    assert trains and trains[0]['header']
    assert pickups[0]['weekdays'] <= set(range(7))


def home_name(path):
    return json.loads(path.read_text(encoding='utf-8'))['home']['weather']


def test_home_is_optional(tmp_path):
    *_, home, _ = load_locations(write(tmp_path, {'stops': [{'stop': 'Bern'}]}))
    assert home is None


@pytest.mark.parametrize('data, message', [
    ({'stops': [{'header': 'no name'}]}, "no 'stop' name"),
    ({'weather': [{'name': 'Bern', 'lat': 'north', 'lon': 7.4}]}, "numeric 'lat'"),
    ({'stops': [{'stop': 'Bern'}], 'weather': [{'name': 'Bern', 'lat': 46.9, 'lon': 7.4}],
      'home': {'weather': 'Thun', 'stop': 'Bern'}}, 'not in the weather list'),
    ({'stops': [{'stop': 'Bern'}], 'pickups': [{'label': 'Trash', 'weekdays': ['Funday']}]}, 'unknown weekday'),
    ({'stops': [{'stop': 'Bern'}], 'pickups': [{'label': 'Paper', 'every_days': 14}]}, "'anchor'"),
    ({}, 'no stops and no weather'),
])
def test_mistakes_are_reported(tmp_path, data, message):
    with pytest.raises(ValueError, match=message):
        load_locations(write(tmp_path, data))


def test_missing_explicit_file(tmp_path):
    with pytest.raises(FileNotFoundError):
        load_locations(str(tmp_path / 'nope.json'))
