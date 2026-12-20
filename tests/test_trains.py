"""Direct trains: only trains that stop at the destination, labelled as on station boards."""
import fetch_departures as fd
from sample_data import FakeSession, journey


def test_direct_trains(monkeypatch):
    session = FakeSession({'stationboard': [
        journey('IC', '3', 'Chur', 20, stops=['Zürich HB', 'Sargans', 'Chur'], platform='7'),
        journey('IR', '36', 'Zürich HB', 10, stops=['Brugg AG', 'Baden', 'Zürich HB'],
                platform='8', new_platform='9', delay=3),
        journey('S', '1', 'Frick', 5, stops=['Rheinfelden', 'Frick']),                # not to Zürich
        journey('ICE', '000373', 'Chur', 40, stops=['Zürich HB', 'Chur'], platform='4'),
        journey('IR', '37', 'Zürich HB', 1, stops=['Zürich HB']),                    # leaves too soon
        journey('IC', '6', 'Zürich HB', 30, origin='Zürich HB', stops=['Olten']),    # Zürich only as origin
    ]})
    monkeypatch.setattr(fd, '_session', lambda: session)
    rows = fd.fetch_direct_trains('Basel SBB', 'Zürich HB', limit=64)

    assert [r['line'] for r in rows] == ['IR36', 'IC3', 'ICE']                       # by departure time
    ir = rows[0]
    assert (ir['delay'], ir['plat'], ir['plat_changed']) == (3, '9', True)
    assert rows[1]['plat_changed'] is False and rows[1]['plat'] == '7'
    assert session.params[0]['limit'] == 64 and session.params[0]['transportations[]'] == ['train']
