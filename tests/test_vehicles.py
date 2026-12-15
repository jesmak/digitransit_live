"""Topics, messages, the vehicle store and feed building."""

from __future__ import annotations

import logging
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.util import dt as dt_util

from custom_components.digitransit_live import mqtt
from custom_components.digitransit_live.geo import Area
from custom_components.digitransit_live.texts import load_texts
from custom_components.digitransit_live.trails import Trails
from custom_components.digitransit_live.vehicles import (
    VehicleExtras,
    VehicleFeedConfig,
    VehicleStore,
    build_vehicle_features,
    decode_report,
    feed_topic,
    next_stop_details,
    parse_topic,
)

from .conftest import LAPPEENRANTA_AREA, TRIP, TRIP_ID, vehicle_message

REAL_TOPIC = "/gtfsrt/vp/Lappeenranta///BUS/4/0/Mäntylä/Ma-Pe_talvi_2026-2027_4_0_090000_093500_0/205275/09:00/90220/61;28/01/47/74/4//"


def config(**overrides) -> VehicleFeedConfig:
    values = {"feed_id": "Lappeenranta", "lines": frozenset(), "area": None, "max_age_minutes": 2}
    return VehicleFeedConfig(**(values | overrides))


def test_feed_topic() -> None:
    assert feed_topic("Lappeenranta") == "/gtfsrt/vp/Lappeenranta/#"


def test_parse_a_real_topic() -> None:
    info = parse_topic(REAL_TOPIC)
    assert info is not None
    assert (info.feed_id, info.mode, info.route_id, info.headsign) == ("Lappeenranta", "BUS", "4", "Mäntylä")
    assert (info.start_time, info.vehicle_id, info.short_name, info.color) == ("09:00", "90220", "4", "")
    assert parse_topic("/gtfsrt/vp/Lappeenranta/too/short") is None
    assert parse_topic("/something/else" + "/x" * 20) is None


def test_decode_a_message() -> None:
    topic, payload = vehicle_message(line="8A", color="1A4A8F")
    report = decode_report(topic, payload, received_at=100.0)
    assert report is not None
    assert report.feed_id == "Lappeenranta"
    assert report.vehicle_id == "90220"
    assert report.line == "8A"
    assert report.headsign == "Mäntylä"
    assert report.color == "#1a4a8f"
    assert report.bearing == 235.0
    assert round(report.speed_mps, 2) == 6.61
    assert report.received_at == 100.0


def test_unusable_messages_are_ignored() -> None:
    topic, payload = vehicle_message()
    assert decode_report(topic, b"not protobuf \xff\xff", 0) is None
    assert decode_report("/wrong/topic", payload, 0) is None
    no_position_topic, no_position = vehicle_message(latitude=0, longitude=0)
    assert decode_report(no_position_topic, no_position, 0) is None


def test_store_keeps_the_latest_report_of_each_vehicle() -> None:
    store = VehicleStore()
    now = time.monotonic()
    for vehicle_id, line, received in [("1", "4", now - 10), ("1", "4", now - 1), ("2", "1", now - 300)]:
        topic, payload = vehicle_message(vehicle_id=vehicle_id, line=line)
        store.update(decode_report(topic, payload, received))

    assert [report.vehicle_id for report in store.recent(120, now)] == ["1"]
    assert [report.line for report in store.recent(600, now)] == ["1", "4"]
    assert store.last_received == now - 300


def test_features_follow_the_map_feed_format() -> None:
    topic, payload = vehicle_message()
    report = decode_report(topic, payload, time.monotonic())
    [feature] = build_vehicle_features([report], config(), load_texts("fi"))

    assert feature["id"] == "vehicle:Lappeenranta/90220"
    assert feature["geometry"]["coordinates"] == [28.17423, 61.04792]
    props = feature["properties"]
    assert props["name"] == "Linja 4 → Mäntylä"
    assert props["kind"] == "bus"
    assert props["badge"] == "4"
    assert props["label"] == "→ Mäntylä"
    assert "subtitle" not in props, "where it is going is in the name"
    assert props["heading"] == 235
    assert props["stationary"] is False
    assert props["speed_kmh"] == 23.8
    assert "color" not in props
    assert props["details"] == [
        {"label": "Lähtöaika", "value": "09:00"},
        {"label": "Ajoneuvo", "value": "90220"},
    ]
    assert props["updated"].endswith("+00:00")


def test_modes_and_stopped_vehicles() -> None:
    topic, payload = vehicle_message(mode="TRAM", speed=0.0, bearing=None)
    [feature] = build_vehicle_features([decode_report(topic, payload, 0)], config(), load_texts("en"))
    assert feature["properties"]["kind"] == "tram"
    assert feature["properties"]["stationary"] is True
    assert "heading" not in feature["properties"]


def test_line_and_area_filters() -> None:
    now = time.monotonic()
    reports = [
        decode_report(*vehicle_message(vehicle_id="1", line="4"), now),
        decode_report(*vehicle_message(vehicle_id="2", line="8a"), now),
        decode_report(*vehicle_message(vehicle_id="3", line="1", latitude=61.3, longitude=28.9), now),
    ]
    texts = load_texts("en")

    lines = build_vehicle_features(reports, config(lines=frozenset({"8A", "1"})), texts)
    assert [feature["properties"]["badge"] for feature in lines] == ["8a", "1"]

    nearby = build_vehicle_features(reports, config(area=Area.from_selector(LAPPEENRANTA_AREA)), texts)
    assert [feature["id"] for feature in nearby] == ["vehicle:Lappeenranta/1", "vehicle:Lappeenranta/2"]


def test_times_after_midnight_and_values_that_are_not_numbers() -> None:
    report = decode_report(*vehicle_message(start_time="24:10", bearing=float("nan"), speed=float("inf")), 0)
    assert report.start_time == "00:10", "GTFS counts on from 24.00 after midnight"
    assert report.bearing is None and report.speed_mps is None
    assert decode_report(*vehicle_message(latitude=float("nan")), 0) is None


def test_trains_are_called_by_their_own_names() -> None:
    texts = load_texts("fi")
    intercity = decode_report(*vehicle_message(mode="RAIL", line="IC 29", headsign="Oulu"), 0)
    commuter = decode_report(*vehicle_message(mode="RAIL", line="R", headsign="Riihimäki"), 0)
    [long_distance, local] = build_vehicle_features([intercity, commuter], config(), texts)
    assert (long_distance["properties"]["name"], long_distance["properties"]["kind"]) == ("IC 29 → Oulu", "train.long_distance")
    assert (local["properties"]["name"], local["properties"]["kind"]) == ("R → Riihimäki", "train.commuter")


def test_a_message_that_cannot_be_read_does_not_stop_the_connection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(*args: object) -> None:
        raise ValueError("unexpected")

    client = mqtt.DigitransitMqtt(MagicMock(), ["Lappeenranta"], lambda report: None)
    monkeypatch.setattr(mqtt, "decode_report", broken)
    message = SimpleNamespace(topic="/gtfsrt/vp/Lappeenranta/x", payload=b"")
    with caplog.at_level(logging.DEBUG):
        client._handle_message(None, None, message)
        client._handle_message(None, None, message)
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert len(warnings) == 1, "once, not for every message"


def test_a_trail_is_kept_of_every_report_and_drawn_behind_the_vehicle() -> None:
    store = VehicleStore()
    trails = Trails(10, 250, 1)
    store.trails.append((config(), trails))
    for seconds, longitude in [(0, 28.17), (1, 28.1701), (30, 28.175), (60, 28.18)]:
        store.update(decode_report(*vehicle_message(longitude=longitude, latitude=61.05), 1000.0 + seconds))
    trails.forget_old(1060.0)
    point, trail = build_vehicle_features(store.recent(120, 1060.0), config(), load_texts("en"), VehicleExtras(trails))
    assert trail["id"] == f"{point['id']}/trail"
    assert trail["geometry"]["coordinates"] == [[28.17, 61.05], [28.18, 61.05]]
    assert trail["properties"] == {"kind": "bus", "point": point["id"], "selected_only": True}


def test_a_trail_is_kept_only_of_the_feeds_own_vehicles() -> None:
    store = VehicleStore()
    by_line, by_area = Trails(10, 250, 1), Trails(10, 250, 1)
    store.trails += [(config(lines=frozenset({"5"})), by_line), (config(area=Area(61.058, 28.186, 5)), by_area)]
    store.update(decode_report(*vehicle_message(latitude=61.058, longitude=28.186), 1000.0))
    assert not by_line.points
    assert len(by_area.points) == 1


def test_the_next_stop_is_looked_up_only_with_everything_it_takes() -> None:
    def action(extras: VehicleExtras, **message) -> dict | None:
        report = decode_report(*vehicle_message(**message), 0)
        return build_vehicle_features([report], config(), load_texts("en"), extras)[0]["properties"].get("detail_action")

    assert action(VehicleExtras(next_stops=True)) == {
        "action": "digitransit_live.get_next_stop",
        "data": {"trip": TRIP_ID, "service_date": "2026-09-15", "stop": "Lappeenranta:205275"},
    }
    assert action(VehicleExtras(next_stops=True), next_stop="") is None
    assert action(VehicleExtras()) is None, "no API key"


def test_the_next_stops_row_has_the_estimated_time(freezer: FrozenDateTimeFactory) -> None:
    stoptimes = TRIP["stoptimesForDate"]
    texts = load_texts("fi")
    freezer.move_to(datetime(2026, 9, 15, 9, 4, tzinfo=UTC))
    [details] = next_stop_details(stoptimes, "Lappeenranta:205275", texts)
    assert details["label"] == "Seuraava pysäkki"
    # 12.06 in Finland. Tests run in Home Assistant's default time zone.
    assert details["value"] == f"Kirjasto {dt_util.as_local(datetime(2026, 9, 15, 9, 6, tzinfo=UTC)):%H:%M}"
    assert next_stop_details(stoptimes, "Lappeenranta:unknown", texts) == []

    again = [stoptimes[0], *stoptimes[1:], stoptimes[0] | {"realtimeArrival": stoptimes[0]["realtimeArrival"] + 3600}]
    freezer.move_to(datetime(2026, 9, 15, 9, 55, tzinfo=UTC))
    assert next_stop_details(again, "Lappeenranta:1", texts)[0]["value"].endswith(
        f"{dt_util.as_local(datetime(2026, 9, 15, 10, 0, tzinfo=UTC)):%H:%M}"
    ), "a circular line is on its way to the stop's second time"
