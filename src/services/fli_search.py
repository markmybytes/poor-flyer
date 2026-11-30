"""Google Flights adapter (via fli) behind the existing ScrapeResult contract."""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime

from fli.models import (
    Airline,
    Airport,
    FlightSearchFilters,
    FlightSegment,
    PassengerInfo,
    SeatType,
    TripType,
)
from fli.models import MaxStops as FliMaxStops
from fli.search import SearchClientError, SearchFlights

from src.extensions.database import Itinerary
from src.utils.filters import CabinClass, MaxStops, SearchFilters, parse_airlines

logger = logging.getLogger(__name__)

_SEAT_TYPES = {
    'ECONOMY': SeatType.ECONOMY,
    'PREMIUM_ECONOMY': SeatType.PREMIUM_ECONOMY,
    'BUSINESS': SeatType.BUSINESS,
    'FIRST': SeatType.FIRST,
}
_STOPS = {
    MaxStops.ANY: FliMaxStops.ANY,
    MaxStops.NON_STOP: FliMaxStops.NON_STOP,
    MaxStops.ONE_STOP: FliMaxStops.ONE_STOP_OR_FEWER,
    MaxStops.TWO_PLUS_STOPS: FliMaxStops.TWO_OR_FEWER_STOPS,
}
# Google Flights metro (city) codes verified against Google's airport picker on
# 2026-11-29; passed to Google verbatim, never expanded. Not exhaustive.
_METRO_CODES = frozenset(
    'BJS BUE CHI JKT LON MIL MOW NYC OSA PAR REK RIO ROM SAO SEL SPK STO TCI TYO '
    'WAS YMQ YTO'.split()
)


@dataclass
class Flight:
    flight_number: str
    departure_at: datetime | None
    arrival_at: datetime | None
    fare: float
    currency: str


@dataclass
class FlightQuery:
    origin: str
    destination: str
    flight_date: date


@dataclass
class ScrapeResult:
    success: bool
    error_message: str | None = None
    results: list[Flight] = field(default_factory=list)


def resolve_filters(
    cabin_class: str | None = None,
    max_stops: str | None = None,
    airlines: Sequence[str] | str | None = None,
) -> SearchFilters:
    """Apply per-itinerary values over hard-coded fallbacks.

    Omitted values (None) fall back to the constants below — there are no
    user-facing global defaults (they were removed as UX cruft). An empty
    airlines list is an explicit no-include-list restriction. Invalid
    non-empty enum values raise ValueError.
    """
    return SearchFilters(
        cabin_class=CabinClass((cabin_class or CabinClass.ECONOMY).upper()),
        max_stops=MaxStops((max_stops or MaxStops.ANY).upper()),
        airlines=parse_airlines(airlines),
    )


def filters_for_itinerary(itinerary: Itinerary) -> SearchFilters:
    """Merge per-itinerary filters over the hard-coded fallbacks."""
    return resolve_filters(itinerary.cabin_class, itinerary.max_stops, itinerary.airlines)


def _lookup_airline(code: str) -> Airline:
    members = Airline.__members__
    # digit-leading IATA codes (e.g. 7C Jeju Air) are stored underscore-prefixed, like "_7C"
    member = members.get(code) or members.get('_' + code)
    if member is None:
        raise ValueError(f'Unknown airline code: {code}') from None
    return member


def _search_leg(query: FlightQuery, currency_code: str, filters: SearchFilters) -> list[Flight]:
    origin = query.origin.upper()
    destination = query.destination.upper()

    for code in (origin, destination):
        if code not in Airport.__members__ and code not in _METRO_CODES:
            raise ValueError(f'Unknown airport code: {code}')
    # Raw strings are invisible to FlightSegment.validate_airports, so reject the pair here.
    if origin == destination:
        raise ValueError(f'Origin and destination must differ: {origin}')
    airlines = [_lookup_airline(code) for code in filters.airlines]

    travel_date = query.flight_date.isoformat()
    FlightSegment.validate_travel_date(travel_date)
    # model_construct skips validation; the codes were checked above and the date replayed.
    segment = FlightSegment.model_construct(
        departure_airport=[[origin, 0]],
        arrival_airport=[[destination, 0]],
        travel_date=travel_date,
    )

    search_filters = FlightSearchFilters(
        trip_type=TripType.ONE_WAY,
        passenger_info=PassengerInfo(adults=1),
        flight_segments=[segment],
        seat_type=_SEAT_TYPES[filters.cabin_class],
        stops=_STOPS[filters.max_stops],
        airlines=airlines or None,
    )

    raw = SearchFlights().search(search_filters, currency=currency_code)
    flights: list[Flight] = []
    for result in raw or []:
        if result.price is None:
            continue
        leg = result.legs[0]
        airline_code = leg.airline.name.removeprefix('_') if leg.airline else ''
        flights.append(
            Flight(
                flight_number=f'{airline_code}{leg.flight_number}',
                departure_at=leg.departure_datetime,
                arrival_at=leg.arrival_datetime,
                fare=float(result.price),
                currency=result.currency or currency_code,
            )
        )
    return sorted(flights, key=lambda f: f.fare)


def _scrape_leg(query: FlightQuery, currency_code: str, filters: SearchFilters) -> ScrapeResult:
    try:
        flights = _search_leg(query, currency_code, filters)
    except (SearchClientError, ValueError) as exc:
        logger.warning(
            'scrape leg failed: origin=%s dest=%s error=%s',
            query.origin,
            query.destination,
            exc,
        )
        return ScrapeResult(success=False, error_message=str(exc))

    logger.debug(
        'scrape leg completed: origin=%s dest=%s rows=%d',
        query.origin,
        query.destination,
        len(flights),
    )
    return ScrapeResult(success=True, results=flights)


def scrape_prices(
    queries: list[FlightQuery],
    currency_code: str = 'HKD',
    filters: SearchFilters | None = None,
) -> list[ScrapeResult]:
    """Price each leg independently via fli; one live fetch per leg (no disk cache)."""
    filters = filters or resolve_filters()
    logger.info(
        'start scrape: legs=%d currency=%s cabin=%s stops=%s airlines=%s',
        len(queries),
        currency_code,
        filters.cabin_class,
        filters.max_stops,
        ','.join(filters.airlines) or 'all',
    )
    return [_scrape_leg(q, currency_code, filters) for q in queries]
