"""Vehicle positions from Digitransit's MQTT broker as map feed features.

Every message is a GTFS Realtime FeedMessage with one VehiclePosition. The
topic repeats the trip details, including the line number and destination
that the message itself doesn't carry:

  /gtfsrt/vp/<feed_id>/<agency_id>/<agency_name>/<mode>/<route_id>/<direction_id>/<trip_headsign>/<trip_id>/
  <next_stop>/<start_time>/<vehicle_id>/<geohash_head>/<geohash_firstdeg>/<geohash_seconddeg>/<geohash_thirddeg>/
  <short_name>/<color>/

See https://digitransit.fi/en/developers/apis/5-realtime-api/vehicle-positions/digitransit-mqtt/
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

from google.protobuf.message import DecodeError
from google.transit import gtfs_realtime_pb2
from homeassistant.util import dt as dt_util

from .const import (
    ATTR_SERVICE_DATE,
    ATTR_STOP,
    ATTR_TRIP,
    CONF_AREA,
    CONF_FEED,
    CONF_LINES,
    CONF_MAX_AGE_MINUTES,
    CONF_SHOW_ROUTE_AHEAD,
    CONF_TRAIL_MINUTES,
    DEFAULT_MAX_AGE_MINUTES,
    DEFAULT_TRAIL_MINUTES,
    DOMAIN,
    SERVICE_GET_NEXT_STOP,
)
from .feed import iso_from_epoch_ms, point_feature, row
from .geo import Area
from .routes import TripRoute, route_ahead_feature
from .texts import Texts
from .trails import TrailPoint, Trails

TOPIC_PREFIX = "/gtfsrt/vp"

# Feed kinds by the topic's transport mode. Everything else is "other".
MODE_KINDS: dict[str, str] = {
    "BUS": "bus",
    "TRAM": "tram",
    "SUBWAY": "metro",
    "RAIL": "train.commuter",
    "FERRY": "ferry",
}

# Below this speed a vehicle is drawn as a dot.
STATIONARY_SPEED_MPS = 0.5

# Reports older than this are dropped from memory, whatever the feeds' own age limits are.
STORE_RETENTION_SECONDS = 3600

# Faster than anything on the broker, trains included, so a position that would take this is a GPS error.
MAX_SPEED_KMH = 250
# Between positions further apart than this, as after a lost connection, a trail has a gap.
TRAIL_GAP_KM = 1

HEX_COLOR = re.compile(r"^[0-9a-fA-F]{6}$")
# A long-distance train's short name is letters and a number ("IC 29", "PYO 274"); a commuter train's is a letter.
LONG_DISTANCE_TRAIN = re.compile(r"^[A-Z]+ ?\d+$")


def feed_topic(feed_id: str) -> str:
    """The subscription for every vehicle in a feed."""
    return f"{TOPIC_PREFIX}/{feed_id}/#"


@dataclass(frozen=True)
class TopicInfo:
    feed_id: str
    mode: str
    route_id: str
    headsign: str
    trip_id: str
    next_stop: str
    start_time: str
    vehicle_id: str
    short_name: str
    color: str


def parse_topic(topic: str) -> TopicInfo | None:
    parts = topic.split("/")
    if len(parts) < 20 or parts[1:3] != ["gtfsrt", "vp"]:
        return None
    return TopicInfo(
        feed_id=parts[3],
        mode=parts[6],
        route_id=parts[7],
        headsign=parts[9],
        trip_id=parts[10],
        next_stop=parts[11],
        start_time=parts[12],
        vehicle_id=parts[13],
        short_name=parts[18],
        color=parts[19],
    )


@dataclass(frozen=True)
class VehicleReport:
    """The latest position of one vehicle."""

    feed_id: str
    vehicle_id: str
    latitude: float
    longitude: float
    mode: str
    # The line number, or the route id when the feed has no line numbers.
    line: str
    headsign: str
    start_time: str
    color: str | None
    bearing: float | None
    speed_mps: float | None
    # Seconds since the epoch, as reported by the vehicle.
    timestamp: int | None
    # time.monotonic() when the message arrived.
    received_at: float
    # The trip and its next stop by their ids in the routing API. Empty when the vehicle doesn't tell them.
    trip: str
    next_stop: str
    service_date: date | None

    @property
    def key(self) -> str:
        """The id of the vehicle's feature."""
        return f"vehicle:{self.feed_id}/{self.vehicle_id}"


def decode_report(topic: str, payload: bytes, received_at: float) -> VehicleReport | None:
    """A report from one MQTT message, or None when the message isn't a usable vehicle position."""
    info = parse_topic(topic)
    if info is None:
        return None
    message = gtfs_realtime_pb2.FeedMessage()
    try:
        message.ParseFromString(payload)
    except DecodeError:
        return None

    for entity in message.entity:
        if not entity.HasField("vehicle") or not entity.vehicle.HasField("position"):
            continue
        vehicle = entity.vehicle
        position = vehicle.position
        if not (math.isfinite(position.latitude) and math.isfinite(position.longitude)):
            continue
        if position.latitude == 0 and position.longitude == 0:
            continue
        return VehicleReport(
            feed_id=info.feed_id,
            vehicle_id=vehicle.vehicle.id or info.vehicle_id,
            latitude=position.latitude,
            longitude=position.longitude,
            mode=info.mode.upper(),
            line=info.short_name or info.route_id or vehicle.trip.route_id,
            headsign=info.headsign,
            start_time=wall_clock(info.start_time or vehicle.trip.start_time[:5]),
            color=f"#{info.color.lower()}" if HEX_COLOR.match(info.color) else None,
            bearing=position.bearing if position.HasField("bearing") and math.isfinite(position.bearing) else None,
            speed_mps=position.speed if position.HasField("speed") and math.isfinite(position.speed) else None,
            timestamp=vehicle.timestamp or None,
            received_at=received_at,
            trip=f"{info.feed_id}:{trip_id}" if (trip_id := vehicle.trip.trip_id or info.trip_id) else "",
            next_stop=f"{info.feed_id}:{info.next_stop}" if info.next_stop else "",
            service_date=service_date(vehicle.trip.start_date),
        )
    return None


def service_date(value: str) -> date | None:
    try:
        return datetime.strptime(value, "%Y%m%d").date()
    except ValueError:
        return None


def wall_clock(gtfs_time: str) -> str:
    """ "24:10" → "00:10": GTFS counts a service day's times after midnight on from 24.00."""
    hours, separator, minutes = gtfs_time.partition(":")
    if not separator or not hours.isdigit():
        return gtfs_time
    return f"{int(hours) % 24:02d}:{minutes}"


def report_point(report: VehicleReport) -> TrailPoint:
    return TrailPoint(report.received_at, report.longitude, report.latitude)


class VehicleStore:
    """The latest report of every vehicle in one feed. Used only from the event loop."""

    def __init__(self) -> None:
        self._reports: dict[str, VehicleReport] = {}
        self.last_received: float | None = None
        # Of the feeds that show trails, each with only the vehicles in its feed.
        self.trails: list[tuple[VehicleFeedConfig, Trails]] = []

    def update(self, report: VehicleReport) -> None:
        self._reports[report.vehicle_id] = report
        self.last_received = report.received_at
        for config, trails in self.trails:
            if config.includes(report):
                trails.add(report.key, [report_point(report)])

    def trips(self) -> set[str]:
        """The trip of every vehicle still in memory."""
        return {report.trip for report in self._reports.values()}

    def recent(self, max_age_seconds: float, now: float) -> list[VehicleReport]:
        """Reports received within `max_age_seconds`, by line and vehicle."""
        for vehicle_id in [
            vehicle_id for vehicle_id, report in self._reports.items() if now - report.received_at > STORE_RETENTION_SECONDS
        ]:
            del self._reports[vehicle_id]
        return sorted(
            (report for report in self._reports.values() if now - report.received_at <= max_age_seconds),
            key=lambda report: (report.line, report.vehicle_id),
        )


@dataclass(frozen=True)
class VehicleFeedConfig:
    feed_id: str
    lines: frozenset[str]  # upper case; empty = every line
    area: Area | None
    max_age_minutes: float
    trail_minutes: int = DEFAULT_TRAIL_MINUTES  # 0 = no trails
    show_route_ahead: bool = False

    @classmethod
    def from_data(cls, data: Mapping[str, Any]) -> VehicleFeedConfig:
        """From config subentry data."""
        return cls(
            feed_id=data[CONF_FEED],
            lines=frozenset(str(line).strip().upper() for line in data.get(CONF_LINES) or ()),
            area=Area.from_selector(data[CONF_AREA]) if data.get(CONF_AREA) else None,
            max_age_minutes=float(data.get(CONF_MAX_AGE_MINUTES, DEFAULT_MAX_AGE_MINUTES)),
            trail_minutes=int(data.get(CONF_TRAIL_MINUTES, DEFAULT_TRAIL_MINUTES)),
            show_route_ahead=bool(data.get(CONF_SHOW_ROUTE_AHEAD, False)),
        )

    def includes(self, report: VehicleReport) -> bool:
        if self.lines and report.line.upper() not in self.lines:
            return False
        return self.area is None or self.area.contains(report.latitude, report.longitude)


@dataclass(frozen=True)
class VehicleExtras:
    """What a feed's vehicles can have besides their position."""

    trails: Trails | None = None
    # By trip.
    routes: Mapping[str, TripRoute | None] = field(default_factory=dict)
    # Whether the next stop's time can be looked up, which takes an API key.
    next_stops: bool = False


def build_vehicle_features(
    reports: Sequence[VehicleReport], config: VehicleFeedConfig, texts: Texts, extras: VehicleExtras | None = None
) -> list[dict[str, Any]]:
    """A point for each vehicle, followed by its trail and its route ahead when the feed has them."""
    extras = extras or VehicleExtras()
    features = []
    for report in reports:
        if not config.includes(report):
            continue

        destination = f"→ {report.headsign}" if report.headsign else None
        kind = MODE_KINDS.get(report.mode, "other")
        if report.mode == "RAIL" and LONG_DISTANCE_TRAIN.match(report.line):
            kind = "train.long_distance"
        # The line and where it is going, as one title: "Linja 4 → Mäntylä". A train is called by its own name, "IC 29".
        if report.mode == "RAIL" and report.line:
            name = f"{report.line} → {report.headsign}" if report.headsign else report.line
        elif report.line and report.headsign:
            name = texts("line_to", line=report.line, headsign=report.headsign)
        elif report.line:
            name = texts("line", line=report.line)
        else:
            name = report.vehicle_id
        details = []
        if report.start_time:
            details.append(row(texts("departure"), report.start_time))
        details.append(row(texts("vehicle"), report.vehicle_id))

        features.append(
            point_feature(
                report.key,
                report.latitude,
                report.longitude,
                {
                    "name": name,
                    "kind": kind,
                    "updated": iso_from_epoch_ms(report.timestamp * 1000) if report.timestamp else None,
                    "heading": round(report.bearing) if report.bearing is not None else None,
                    "stationary": report.speed_mps is not None and report.speed_mps < STATIONARY_SPEED_MPS,
                    "speed_kmh": round(report.speed_mps * 3.6, 1) if report.speed_mps is not None else None,
                    "badge": report.line,
                    "label": destination,
                    "color": report.color,
                    "details": details,
                    "detail_action": next_stop_action(report) if extras.next_stops else None,
                },
            )
        )
        if extras.trails is not None and (trail := extras.trails.feature(report.key, kind, report_point(report))):
            features.append(trail)
        if route := extras.routes.get(report.trip):
            ahead = route_ahead_feature(route, report.key, kind, report.longitude, report.latitude, report.next_stop)
            if ahead:
                features.append(ahead)
    return features


def next_stop_action(report: VehicleReport) -> dict[str, Any] | None:
    """Looks up the next stop's name and time. The card calls it again when the stop in it changes."""
    if not report.trip or not report.next_stop or report.service_date is None:
        return None
    return {
        "action": f"{DOMAIN}.{SERVICE_GET_NEXT_STOP}",
        "data": {ATTR_TRIP: report.trip, ATTR_SERVICE_DATE: report.service_date.isoformat(), ATTR_STOP: report.next_stop},
    }


def next_stop_details(stoptimes: Sequence[Mapping[str, Any]], stop_id: str, texts: Texts) -> list[dict[str, Any]]:
    """A row with the stop's name and the estimated time there, or no rows when the trip doesn't have the stop."""
    found = []
    for stoptime in stoptimes:
        stop = stoptime.get("stop") or {}
        seconds = stoptime.get("realtimeArrival")
        if seconds is None:
            seconds = stoptime.get("scheduledArrival")
        if stop.get("gtfsId") == stop_id and stoptime.get("serviceDay") is not None and seconds is not None:
            found.append((dt_util.utc_from_timestamp(stoptime["serviceDay"] + seconds), str(stop.get("name") or "")))
    if not found:
        return []
    # A circular line has the stop twice, and the vehicle is on its way to the one nearest to now.
    now = dt_util.utcnow()
    arrival, name = min(found, key=lambda item: abs(item[0] - now))
    return [row(texts("next_stop"), f"{name} {dt_util.as_local(arrival):%H:%M}".strip())]
