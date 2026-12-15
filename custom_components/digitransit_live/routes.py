"""The route a vehicle has ahead of it: its trip's line on the map from the vehicle on, with the stops still to come."""

from __future__ import annotations

import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import accumulate, pairwise
from typing import Any

from .feed import shape_feature
from .geo import LocalProjection, Position, round_position, simplified_indexes

_LOGGER = logging.getLogger(__name__)

ROUTE_TOLERANCE_KM = 0.01
# A vehicle this close to its route is on it.
ON_ROUTE_KM = 0.05
# One this far from the way to its next stop isn't driving it, whatever it reports. Turku has several at any time, such
# as a parked bus on a trip that starts kilometres away.
OFF_ROUTE_KM = 0.5


@dataclass(frozen=True)
class TripStop:
    stop_id: str
    # Kilometres from the start of the route.
    measure: float


@dataclass(frozen=True)
class TripRoute:
    path: list[Position]
    projection: LocalProjection
    points: list[tuple[float, float]]
    # Each point's distance from the start of the route.
    measures: list[float]
    stops: list[TripStop]

    def position_at(self, measure: float) -> list[float]:
        for index, (start, end) in enumerate(pairwise(self.measures)):
            if measure <= end:
                share = (measure - start) / (end - start)
                (lon1, lat1), (lon2, lat2) = self.path[index], self.path[index + 1]
                return round_position((lon1 + share * (lon2 - lon1), lat1 + share * (lat2 - lat1)))
        return round_position(self.path[-1])

    def nearest(self, point: tuple[float, float], low: float, high: float) -> tuple[float, float]:
        """The distance from a point to the stretch of the route between two measures, and where on it that is."""
        best = (math.inf, low)
        for index, (start, end) in enumerate(pairwise(self.measures)):
            if end < low or start > high:
                continue
            length = end - start
            share, _ = nearest_on_segment(point, self.points[index], self.points[index + 1])
            measure = min(high, max(low, start + share * length))
            share = (measure - start) / length
            (ax, ay), (bx, by) = self.points[index], self.points[index + 1]
            distance = math.hypot(point[0] - ax - share * (bx - ax), point[1] - ay - share * (by - ay))
            if distance < best[0]:
                best = (distance, measure)
        return best

    def progress(self, longitude: float, latitude: float, next_stop: str) -> float | None:
        """How far along the route a vehicle is, or None when it isn't on it.

        A route can use the same street twice, so a vehicle is looked for on the way to its next stop. One that isn't
        there may have just passed that stop, and then the way to the stop after it counts too.
        """
        point = self.projection.project((longitude, latitude))
        stops = [0.0, *(stop.measure for stop in self.stops), self.measures[-1]]
        # The stop can be on the route twice, as on a circular line.
        legs = [(stops[index], stops[index + 1 : index + 3]) for index, stop in enumerate(self.stops) if stop.stop_id == next_stop]
        if not legs:
            legs = [(0.0, [self.measures[-1]] * 2)]
        distance, measure = min(self.nearest(point, start, ends[0]) for start, ends in legs)
        if distance > ON_ROUTE_KM:
            distance, measure = min((distance, measure), *(self.nearest(point, start, ends[1]) for start, ends in legs))
        return measure if distance <= OFF_ROUTE_KM else None


def nearest_on_segment(point: tuple[float, float], start: tuple[float, float], end: tuple[float, float]) -> tuple[float, float]:
    """Where on a segment its nearest place to a point is, 0–1, and the distance to it."""
    dx, dy = end[0] - start[0], end[1] - start[1]
    length_squared = dx * dx + dy * dy
    share = 0.0
    if length_squared:
        share = max(0.0, min(1.0, ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / length_squared))
    return share, math.hypot(point[0] - start[0] - share * dx, point[1] - start[1] - share * dy)


def parse_route(trip: Mapping[str, Any] | None) -> TripRoute | None:
    """A trip's route from the routing API, or None without one that can be drawn."""
    stops = [
        stop
        for stoptime in (trip or {}).get("stoptimesForDate") or []
        if (stop := stoptime.get("stop")) and stop.get("lat") is not None and stop.get("lon") is not None
    ]
    # Without a line of its own the route is drawn straight from stop to stop.
    raw = (trip or {}).get("geometry") or [(stop["lon"], stop["lat"]) for stop in stops]
    path = [(float(longitude), float(latitude)) for longitude, latitude in raw]
    if not stops or not path:
        return None
    path = [path[index] for index in simplified_indexes(path, ROUTE_TOLERANCE_KM)]
    if len(path) < 2:
        return None
    projection = LocalProjection(path[0][1], path[0][0])
    points = [projection.project(position) for position in path]
    measures = [0.0, *accumulate(math.dist(a, b) for a, b in pairwise(points))]
    placed = place_stops(points, measures, [projection.project((stop["lon"], stop["lat"])) for stop in stops])
    trip_stops = [TripStop(str(stop.get("gtfsId") or ""), measure) for stop, measure in zip(stops, placed, strict=True)]
    return TripRoute(path, projection, points, measures, trip_stops)


def parse_routes(trips: Mapping[str, Mapping[str, Any] | None]) -> dict[str, TripRoute | None]:
    """None for a trip without a route, and for one that can't be read, so that it isn't asked for again."""
    routes: dict[str, TripRoute | None] = {}
    for trip, raw in trips.items():
        try:
            routes[trip] = parse_route(raw)
        except (KeyError, TypeError, ValueError) as err:
            _LOGGER.warning("The route of trip %s can't be read: %r", trip, err)
            routes[trip] = None
    return routes


def place_stops(points: Sequence[tuple[float, float]], measures: Sequence[float], stops: Sequence[tuple[float, float]]) -> list[float]:
    """Each stop's distance along the route, none before the one preceding it.

    A street can be on the route twice, so a stop isn't simply put at the nearest place. Of all the ways to put the
    stops in order on the route's segments, this is the one with the smallest sum of distances to the stops.
    """
    segments = list(pairwise(points))
    totals = [0.0] * len(segments)
    previous: list[list[int]] = []
    for stop in stops:
        best_before = 0
        row = []
        choice = []
        for index, (start, end) in enumerate(segments):
            if totals[index] < totals[best_before]:
                best_before = index
            row.append(totals[best_before] + nearest_on_segment(stop, start, end)[1])
            choice.append(best_before)
        totals = row
        previous.append(choice)

    index = min(range(len(segments)), key=totals.__getitem__)
    placed = []
    for stop, choice in zip(reversed(stops), reversed(previous), strict=True):
        share, _ = nearest_on_segment(stop, *segments[index])
        placed.append(measures[index] + share * (measures[index + 1] - measures[index]))
        index = choice[index]
    return list(accumulate(reversed(placed), max))


def route_ahead_feature(route: TripRoute, key: str, kind: str, longitude: float, latitude: float, next_stop: str) -> dict[str, Any] | None:
    """The route from the vehicle to its last stop, or None when no stop is left or the vehicle isn't on it."""
    progress = route.progress(longitude, latitude, next_stop)
    if progress is None:
        return None
    ahead = [stop for stop in route.stops if stop.measure > progress]
    if not ahead:
        return None
    end = ahead[-1].measure
    between = [round_position(route.path[index]) for index, measure in enumerate(route.measures) if progress < measure < end]
    start = [round_position((longitude, latitude)), route.position_at(progress)]
    return shape_feature(
        f"{key}/ahead",
        {"type": "LineString", "coordinates": [*start, *between, route.position_at(end)]},
        {"kind": kind, "point": key, "ahead": True, "stops": [route.position_at(stop.measure) for stop in ahead]},
    )
