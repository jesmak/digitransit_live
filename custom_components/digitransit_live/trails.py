"""Where a feed's moving items have been in the last minutes, as map feed lines that end at them."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from .feed import shape_feature
from .geo import haversine_km, round_position, simplified_indexes

# A trail keeps one position this often.
TRAIL_STEP_SECONDS = 5
TRAIL_TOLERANCE_KM = 0.02
# The trail fades out over the oldest part of its minutes, this share of them.
TRAIL_FADE_SHARE = 0.2


@dataclass(frozen=True)
class TrailPoint:
    time: float
    longitude: float
    latitude: float


def distance_km(a: TrailPoint, b: TrailPoint) -> float:
    return haversine_km(a.latitude, a.longitude, b.latitude, b.longitude)


@dataclass
class Trails:
    """The trails of one feed's items, by feature id."""

    minutes: int
    # A position that would take more than this is kept only once the next one agrees with it.
    max_speed_kmh: float
    # Between positions further apart than this the trail has a gap instead of a straight line.
    gap_km: float
    points: dict[str, list[TrailPoint]] = field(default_factory=dict)
    _unsure: dict[str, TrailPoint] = field(default_factory=dict)
    updated: float | None = None

    def add(self, key: str, positions: Sequence[TrailPoint]) -> None:
        """Adds an item's positions, the oldest first.

        A jump is either an error, after which the item is back where it was, or a tracker that repeated an old position
        with new times and then caught up. The next position tells which, by the one it is nearer to.
        """
        trail = self.points.setdefault(key, [])
        for point in positions:
            unsure = self._unsure.get(key)
            if unsure and point.time <= unsure.time:
                continue
            if unsure and trail and distance_km(unsure, point) < distance_km(trail[-1], point):
                trail.append(unsure)
            self._unsure.pop(key, None)
            if trail:
                elapsed = point.time - trail[-1].time
                if elapsed < TRAIL_STEP_SECONDS:
                    continue
                if distance_km(trail[-1], point) / elapsed * 3600 > self.max_speed_kmh:
                    self._unsure[key] = point
                    continue
            trail.append(point)

    def forget_old(self, now: float) -> None:
        cutoff = now - self.minutes * 60
        kept = {key: [point for point in trail if point.time >= cutoff] for key, trail in self.points.items()}
        self.points = {key: trail for key, trail in kept.items() if trail}
        self._unsure = {key: point for key, point in self._unsure.items() if key in self.points}
        self.updated = now

    def feature(self, key: str, kind: str, current: TrailPoint) -> dict[str, Any] | None:
        """The item's trail as a line that ends at its current position, or None when it hasn't moved."""
        points = list(self.points.get(key, ()))
        if not points or current.time > points[-1].time:
            points.append(current)
        parts = [[points[0]]]
        for point in points[1:]:
            if distance_km(parts[-1][-1], point) > self.gap_km:
                parts.append([])
            parts[-1].append(point)

        cutoff = (self.updated or 0) - self.minutes * 60
        fade_seconds = self.minutes * 60 * TRAIL_FADE_SHARE
        paths = []
        opacities = []
        for part in parts:
            path = [(point.longitude, point.latitude) for point in part]
            indexes = simplified_indexes(path, TRAIL_TOLERANCE_KM)
            if len(indexes) < 2:
                continue
            paths.append([round_position(path[index]) for index in indexes])
            opacities.append([round(min(1.0, max(0.0, (part[index].time - cutoff) / fade_seconds)), 2) for index in indexes])
        if not paths:
            return None
        fades = any(opacity < 1 for part in opacities for opacity in part)
        single = len(paths) == 1
        return shape_feature(
            f"{key}/trail",
            {"type": "LineString", "coordinates": paths[0]} if single else {"type": "MultiLineString", "coordinates": paths},
            {"kind": kind, "point": key, "selected_only": True, "opacities": (opacities[0] if single else opacities) if fades else None},
        )
