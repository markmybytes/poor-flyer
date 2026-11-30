import base64
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fli.models import Airline
from fli.models.google_flights.base import earliest_searchable_date
from fli.search._tfs import build_tfs

from src.services import fli_search
from src.services.fli_search import FlightQuery, ScrapeResult, resolve_filters, scrape_prices
from src.utils.filters import CabinClass, MaxStops, SearchFilters

DEPARTURE = datetime(2025, 12, 1, 9, 0, tzinfo=UTC)
ARRIVAL = datetime(2025, 12, 1, 12, 0, tzinfo=UTC)

# Google Flights metro codes, listed here independently of the service module.
METRO_CODES = (
    'BJS BUE CHI JKT LON MIL MOW NYC OSA PAR REK RIO ROM SAO SEL SPK STO TCI TYO '
    'WAS YMQ YTO'.split()
)


def _decoded_tfs(filters):
    encoded = build_tfs(filters)
    return base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4))


def _result(fare, number='123', airline=None):
    return SimpleNamespace(
        price=fare,
        currency='HKD',
        legs=[
            SimpleNamespace(
                flight_number=number,
                airline=airline,
                departure_datetime=DEPARTURE,
                arrival_datetime=ARRIVAL,
            )
        ],
    )


class _FakeSearchFlights:
    calls: list[dict] = []

    def __init__(self):
        pass

    def search(self, filters, currency=None):
        self.calls.append({'filters': filters, 'currency': currency})
        return self.results


@pytest.fixture
def fake_search(monkeypatch):
    _FakeSearchFlights.calls = []
    _FakeSearchFlights.results = []
    monkeypatch.setattr(fli_search, 'SearchFlights', _FakeSearchFlights)
    return _FakeSearchFlights


@pytest.fixture
def query():
    return FlightQuery('HKG', 'NRT', date.today() + timedelta(days=30))


def test_returns_all_fares_and_drops_null_prices(app, fake_search, query):
    fake_search.results = [
        _result(500, 'A'),
        _result(None, 'NULL'),
        _result(100, 'B'),
        _result(300, 'C'),
        _result(200, 'D'),
    ]
    with app.app_context():
        result = scrape_prices([query], currency_code='HKD')

    assert len(result) == 1
    assert result[0].success is True
    assert [f.flight_number for f in result[0].results] == ['B', 'D', 'C', 'A']
    assert fake_search.calls[0]['currency'] == 'HKD'


def test_empty_search_returns_empty_results(app, fake_search, query):
    fake_search.results = None
    with app.app_context():
        result = scrape_prices([query])

    assert result[0] == ScrapeResult(success=True, results=[])


@pytest.mark.parametrize(
    ('origin', 'expected_message'),
    [('ZZZ', 'Unknown airport code: ZZZ'), ('zzz', 'Unknown airport code: ZZZ')],
)
def test_unknown_airport_returns_typed_error(app, fake_search, origin, expected_message):
    unknown = FlightQuery(origin, 'NRT', date(2025, 12, 1))
    with app.app_context():
        result = scrape_prices([unknown])

    assert result[0].success is False
    assert result[0].error_message == expected_message
    assert fake_search.calls == []


def test_concrete_airports_keep_single_airport_segments(app, fake_search, query):
    with app.app_context():
        result = scrape_prices([query])

    assert result[0].success is True
    sent = fake_search.calls[0]['filters']
    segment = sent.flight_segments[0]
    assert segment.departure_airport == [['HKG', 0]]
    assert segment.arrival_airport == [['NRT', 0]]
    decoded = _decoded_tfs(sent)
    assert b'HKG' in decoded and b'NRT' in decoded


@pytest.mark.parametrize('code', METRO_CODES)
@pytest.mark.parametrize('metro_is_origin', [True, False])
def test_metro_code_passes_through_as_single_raw_location(app, fake_search, code, metro_is_origin):
    leg = FlightQuery(
        code if metro_is_origin else 'HKG',
        'HKG' if metro_is_origin else code,
        date.today() + timedelta(days=30),
    )
    with app.app_context():
        result = scrape_prices([leg])

    assert result[0].success is True
    sent = fake_search.calls[0]['filters']
    segment = sent.flight_segments[0]
    metro = segment.departure_airport if metro_is_origin else segment.arrival_airport
    concrete = segment.arrival_airport if metro_is_origin else segment.departure_airport
    assert concrete == [['HKG', 0]]
    assert len(metro) == 1
    assert metro[0][1] == 0
    assert metro[0][0] == code
    assert code.encode() in _decoded_tfs(sent)


def test_lowercase_metro_code_normalizes(app, fake_search):
    leg = FlightQuery('hkg', 'tyo', date.today() + timedelta(days=30))
    with app.app_context():
        result = scrape_prices([leg])

    assert result[0].success is True
    segment = fake_search.calls[0]['filters'].flight_segments[0]
    assert segment.departure_airport == [['HKG', 0]]
    assert segment.arrival_airport == [['TYO', 0]]


@pytest.mark.parametrize('code', ['HKG', 'TYO'])
def test_same_code_rejected_without_search(app, fake_search, code):
    leg = FlightQuery(code, code, date.today() + timedelta(days=30))
    with app.app_context():
        result = scrape_prices([leg])

    assert result[0].success is False
    assert result[0].error_message and 'must differ' in result[0].error_message
    assert fake_search.calls == []


def test_past_date_metro_rejected_without_search(app, fake_search):
    # fli's floor is UTC-today minus one day, so go one day below it.
    leg = FlightQuery('TYO', 'HKG', earliest_searchable_date() - timedelta(days=1))
    with app.app_context():
        result = scrape_prices([leg])

    assert result[0].success is False
    assert (
        result[0].error_message and 'Travel date cannot be in the past' in result[0].error_message
    )
    assert fake_search.calls == []


@pytest.mark.parametrize(
    ('airline', 'number', 'expected'),
    [
        (Airline.UO, '652', 'UO652'),
        (Airline._7C, '901', '7C901'),
        (None, '652', '652'),
    ],
)
def test_flight_number_prefixed_with_airline(app, fake_search, query, airline, number, expected):
    fake_search.results = [_result(100, number, airline)]
    with app.app_context():
        result = scrape_prices([query])

    assert result[0].results[0].flight_number == expected


def test_unknown_airline_returns_typed_error(app, fake_search, query):
    filters = SearchFilters(CabinClass.ECONOMY, MaxStops.ANY, ('ZZZZ',))
    with app.app_context():
        result = scrape_prices([query], filters=filters)

    assert result[0].success is False
    assert 'Unknown airline code' in result[0].error_message
    assert fake_search.calls == []


def test_filters_are_mapped_to_fli_models(app, fake_search, query):
    filters = resolve_filters('BUSINESS', 'ONE_STOP', ['CX'])
    with app.app_context():
        scrape_prices([query], filters=filters)

    sent = fake_search.calls[0]['filters']
    assert sent.seat_type.name == 'BUSINESS'
    assert sent.stops.name == 'ONE_STOP_OR_FEWER'
    assert [airline.name for airline in sent.airlines] == ['CX']


def test_digit_leading_airline_code_resolves(app, fake_search, query):
    # fli stores digit-leading IATA codes underscore-prefixed (e.g. 7C Jeju Air as "_7C")
    filters = resolve_filters(None, None, ['7C'])
    with app.app_context():
        scrape_prices([query], filters=filters)

    sent = fake_search.calls[0]['filters']
    assert [airline.name for airline in sent.airlines] == ['_7C']
