"""Routes ahead: where on its route a vehicle is, and what is left of it."""

from __future__ import annotations

import pytest

from custom_components.digitransit_live.routes import parse_route, parse_routes, route_ahead_feature

from .conftest import TRIP


def trip(geometry: list[tuple[float, float]], *stops: tuple[str, float, float]) -> dict:
    stoptimes = [{"stop": {"gtfsId": stop_id, "lon": longitude, "lat": latitude}} for stop_id, longitude, latitude in stops]
    return {"geometry": [list(position) for position in geometry], "stoptimesForDate": stoptimes}


def ahead(raw: dict, longitude: float, latitude: float, next_stop: str) -> tuple[list, list] | None:
    """The line and the stops left for a vehicle."""
    feature = route_ahead_feature(parse_route(raw), "vehicle:x", "bus", longitude, latitude, next_stop)
    return feature and (feature["geometry"]["coordinates"], feature["properties"]["stops"])


def test_the_route_follows_the_street_from_the_vehicle_on() -> None:
    feature = route_ahead_feature(parse_route(TRIP), "vehicle:Lappeenranta/1", "bus", 28.17, 61.0501, "Lappeenranta:205275")
    assert feature["id"] == "vehicle:Lappeenranta/1/ahead"
    assert feature["geometry"]["coordinates"] == [[28.17, 61.0501], [28.17, 61.05], [28.18, 61.05], [28.18, 61.06]]
    assert feature["properties"] == {
        "kind": "bus",
        "point": "vehicle:Lappeenranta/1",
        "ahead": True,
        "stops": [[28.175, 61.05], [28.18, 61.06]],
    }


def test_a_stop_just_passed_is_left_out_before_the_vehicle_tells_its_next() -> None:
    line, stops = ahead(TRIP, 28.18, 61.053, "Lappeenranta:205275")
    assert line == [[28.18, 61.053], [28.18, 61.053], [28.18, 61.06]]
    assert stops == [[28.18, 61.06]]


# Out along a street, around a block and back along the same street, with a stop on each side of it.
OUT_AND_BACK = trip(
    [(28.0, 61.0), (28.1, 61.0), (28.1, 61.01), (28.09, 61.0), (28.0, 61.0)],
    ("start", 28.0, 61.0),
    ("out", 28.05, 60.9999),
    ("turn", 28.1, 61.01),
    ("back", 28.05, 61.0001),
    ("end", 28.0, 61.0),
)


@pytest.mark.parametrize(
    ("next_stop", "left"),
    [
        ("out", [[28.05, 61.0], [28.1, 61.01], [28.05, 61.0], [28.0, 61.0]]),
        ("turn", [[28.1, 61.01], [28.05, 61.0], [28.0, 61.0]]),
        ("back", [[28.05, 61.0], [28.0, 61.0]]),
        ("end", [[28.0, 61.0]]),
    ],
)
def test_a_street_used_both_ways_is_told_apart_by_the_next_stop(next_stop: str, left: list[list[float]]) -> None:
    # At the stops themselves the vehicle is a little before them on its way.
    longitude = {"out": 28.04, "turn": 28.06, "back": 28.06, "end": 28.04}[next_stop]
    _, stops = ahead(OUT_AND_BACK, longitude, 61.0, next_stop)
    assert stops == left


def test_a_circular_line_ends_at_its_first_stop() -> None:
    circle = trip(
        [(28.0, 61.0), (28.1, 61.0), (28.1, 61.05), (28.0, 61.05), (28.0, 61.0)],
        ("station", 28.0, 61.0),
        ("far", 28.1, 61.05),
        ("station", 28.0, 61.0),
    )
    line, stops = ahead(circle, 28.0, 61.03, "station")
    assert stops == [[28.0, 61.0]]
    assert line[0] == [28.0, 61.03]
    assert ahead(circle, 28.0, 61.0, "station")[1] == [[28.1, 61.05], [28.0, 61.0]], "waiting to start"


def test_a_vehicle_that_tells_no_next_stop_is_put_at_the_nearest_place() -> None:
    _, stops = ahead(TRIP, 28.178, 61.05, "")
    assert stops == [[28.18, 61.06]]


@pytest.mark.parametrize("next_stop", ["Lappeenranta:1", ""])
def test_a_vehicle_far_from_its_route_has_none(next_stop: str) -> None:
    assert ahead(TRIP, 28.16, 61.054, next_stop), "a detour of a street or two"
    assert ahead(TRIP, 28.16, 61.056, next_stop) is None


def test_a_vehicle_far_from_its_next_stop_has_no_route_even_when_on_the_line() -> None:
    assert ahead(TRIP, 28.18, 61.0599, "Lappeenranta:1") is None


def test_nothing_is_ahead_at_the_last_stop() -> None:
    assert ahead(TRIP, 28.18, 61.06, "Lappeenranta:3") is None


def test_a_trip_without_a_line_goes_straight_from_stop_to_stop() -> None:
    line, stops = ahead(TRIP | {"geometry": None}, 28.16, 61.0501, "Lappeenranta:1")
    assert line[-2:] == [[28.175, 61.0501], [28.1801, 61.06]]
    assert len(stops) == 2


@pytest.mark.parametrize(
    "raw", [None, {}, {"geometry": [], "stoptimesForDate": []}, {"geometry": TRIP["geometry"], "stoptimesForDate": None}]
)
def test_a_trip_without_stops_has_no_route(raw: dict | None) -> None:
    assert parse_route(raw) is None


def test_a_route_that_cannot_be_read_leaves_the_others() -> None:
    routes = parse_routes({"bad": TRIP | {"geometry": [[28.16]]}, "good": TRIP})
    assert routes["bad"] is None
    assert routes["good"] is not None


def test_a_trip_that_stays_in_one_place_has_no_route() -> None:
    assert parse_route(trip([(28.0, 61.0), (28.0, 61.0)], ("only", 28.0, 61.0))) is None
