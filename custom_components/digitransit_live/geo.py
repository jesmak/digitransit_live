"""The area a feed covers. Coordinates are WGS84 decimal degrees."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# Mean Earth radius (IUGG).
EARTH_RADIUS_KM = 6371.0088
KM_PER_DEGREE_LATITUDE = math.pi * EARTH_RADIUS_KM / 180

# 5 decimals is about 1 m: enough for a map, and it stops GPS noise from changing the state.
COORDINATE_DECIMALS = 5

# GeoJSON order: longitude first.
type Position = Sequence[float]


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two points in kilometres."""
    d_lat = math.radians(lat2 - lat1)
    d_lon = math.radians(lon2 - lon1)
    a = math.sin(d_lat / 2) ** 2 + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(d_lon / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


class LocalProjection:
    """Kilometres east and north of an origin."""

    def __init__(self, latitude: float, longitude: float) -> None:
        self._latitude = latitude
        self._longitude = longitude
        self._km_per_degree_longitude = KM_PER_DEGREE_LATITUDE * math.cos(math.radians(latitude))

    def project(self, position: Position) -> tuple[float, float]:
        """A GeoJSON position ([longitude, latitude]) as (east, north) kilometres."""
        return (
            (float(position[0]) - self._longitude) * self._km_per_degree_longitude,
            (float(position[1]) - self._latitude) * KM_PER_DEGREE_LATITUDE,
        )


def segment_distance(point: tuple[float, float], start: tuple[float, float], end: tuple[float, float]) -> float:
    """Distance from a point to a line segment, in the units of the coordinates."""
    (px, py), (ax, ay), (bx, by) = point, start, end
    dx, dy = bx - ax, by - ay
    length_squared = dx * dx + dy * dy
    t = 0.0 if length_squared == 0 else max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / length_squared))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def round_position(position: Position) -> list[float]:
    """[longitude, latitude] rounded, without an altitude."""
    return [round(float(position[0]), COORDINATE_DECIMALS), round(float(position[1]), COORDINATE_DECIMALS)]


def simplified_indexes(path: Sequence[Position], tolerance_km: float) -> list[int]:
    """Douglas–Peucker: the indexes of the positions to keep, without those closer than the tolerance to the simplified
    line and those that round to the same place as the one kept before."""
    keep = [True] * len(path)
    if len(path) > 2:
        projection = LocalProjection(float(path[0][1]), float(path[0][0]))
        points = [projection.project(position) for position in path]
        keep = [False] * len(path)
        keep[0] = keep[-1] = True
        stack = [(0, len(path) - 1)]
        while stack:
            start, end = stack.pop()
            farthest, distance = -1, tolerance_km
            for index in range(start + 1, end):
                offset = segment_distance(points[index], points[start], points[end])
                if offset > distance:
                    farthest, distance = index, offset
            if farthest >= 0:
                keep[farthest] = True
                stack.extend(((start, farthest), (farthest, end)))

    result: list[int] = []
    for index, kept in enumerate(keep):
        if kept and (not result or round_position(path[index]) != round_position(path[result[-1]])):
            result.append(index)
    return result


@dataclass(frozen=True)
class Area:
    """A circle around a point."""

    latitude: float
    longitude: float
    radius_km: float

    @classmethod
    def from_selector(cls, value: Mapping[str, Any]) -> Area:
        """From a location selector value: latitude, longitude and radius in metres."""
        return cls(float(value["latitude"]), float(value["longitude"]), float(value["radius"]) / 1000)

    def contains(self, latitude: Any, longitude: Any) -> bool:
        try:
            lat, lon = float(latitude), float(longitude)
        except (TypeError, ValueError):
            return False
        if not (math.isfinite(lat) and math.isfinite(lon)):
            return False
        return haversine_km(self.latitude, self.longitude, lat, lon) <= self.radius_km

    def as_attribute(self) -> dict[str, Any]:
        """The `area` attribute of the Map Feed format (latitude first)."""
        return {
            "center": [round(self.latitude, 5), round(self.longitude, 5)],
            "radius_km": round(self.radius_km, 3),
        }
