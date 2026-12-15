#!/usr/bin/env python3
#
# Checks airbear-history without a radio: the chunk codec, dead reckoning, sealing, the ADS-B lines, and the TCP API.
#
#   python3 -I test/test-airbear-history.py
#
# Feeds this process records: ADS-B (readsb JSON on 30047), GPS (RMC on 10110), radiosondes (auto_rx JSON on 4030;
# alt is metres), DMR positions/texts/calls/data (4410; altitude is metres) and DMR voice (4411, stored as
# IMA ADPCM, codec 2), and UAT only
# and UAT: readsb-shaped lines, and dump978's JSON (address, position.lat/lon; altitude and speed already feet
# and knots), APRS (KISS on 8001), AIS (AIVDM on 5010), ACARS (15550), VDL2 (15555) and Remote ID (3411).
# A line is kept without a position only when it is a message, status, weather, telemetry, safety text or operator fix.
#
import base64
import hashlib
import json
import math
import os
import random
import socket
import sqlite3
import sys
import tempfile
import threading
import time
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from receiver_testing import RECEIVER, check, equal, finish  # noqa: E402

sys.path.insert(0, os.path.join(RECEIVER, "root", "usr", "lib", "airbear"))
import history  # noqa: E402
from history.api import serve  # noqa: E402
from history.codec import Point, decode, encode  # noqa: E402
from history.recorder import Recorder, Report  # noqa: E402
from history.voice import LIVE_ON, VoiceSession, adpcm_ok, start_voice  # noqa: E402

FIXTURE = os.path.normpath(os.path.join(RECEIVER, "..", "..", "Tests", "ADSBDepth", "Fixtures", "readsb-atc-pi2.jsonl"))
METRES = 111_195.0


def test_golden():
    point = Point(t=5_000, lat=100, lon=200, alt=100, speed=250, heading=90)
    chunk = encode([point])
    equal(chunk.points.hex(), "0100000007c801fa015a", "the golden one-point chunk")
    equal(decode(chunk.points, chunk.t_start, chunk.lat_min, chunk.lon_min), [point], "the golden chunk decodes")


def test_round_trip():
    rng = random.Random(1)
    points = []
    t = 1_700_000_000_000
    lat = 10_000_000
    lon = -20_000_000
    alt: int | None = 1000
    speed: int | None = 200
    heading: int | None = 90
    for _ in range(40):
        t += rng.randint(0, 4000)
        lat += rng.randint(-5000, 5000)
        lon += rng.randint(-5000, 5000)
        mode = rng.randrange(6)
        if mode == 0:
            alt = None
        elif mode == 1:
            alt = (alt or 0) + rng.randint(-400, 400)
        if mode == 2:
            speed = None
        elif mode == 3:
            speed = rng.randint(0, 400)
        if mode == 4:
            heading = None
        elif mode == 5:
            heading = rng.randint(0, 359)
        points.append(Point(
            t=t, lat=lat, lon=lon, alt=alt, speed=speed, heading=heading,
            relayed=rng.random() < 0.3, adsc=rng.random() < 0.3,
        ))
    chunk = encode(points)
    equal(decode(chunk.points, chunk.t_start, chunk.lat_min, chunk.lon_min), points, "random points round-trip")
    check(all(points[i].t <= points[i + 1].t for i in range(len(points) - 1)), "the sample stays in time order")


def test_dead_reckoning():
    base = 1_700_000_100_000
    lat, lon = 34_000_000, -84_000_000
    with tempfile.TemporaryDirectory() as tmp:
        recorder = Recorder(os.path.join(tmp, "h.sqlite"), now_ms=base)
        try:
            def project(origin_lat, origin_lon, dt_ms):
                distance = 10 * 0.514444 * dt_ms / 1000
                course = 90 * math.pi / 180
                lat_radians = origin_lat * 1e-6 * math.pi / 180
                predicted_lat = origin_lat + math.cos(course) * distance / METRES * 1e6
                predicted_lon = origin_lon + math.sin(course) * distance / (METRES * max(0.01, math.cos(lat_radians))) * 1e6
                return int(round(predicted_lat)), int(round(predicted_lon))

            def at(t, latitude, longitude):
                recorder.report(Report(
                    sender="ABC123", kind=1, feed="adsb", t=t, lat=latitude, lon=longitude, alt=1000, speed=10, heading=90,
                ))

            at(base, lat, lon)
            at(base, lat + 50_000, lon)  # same time: dead reckoning keeps nothing with dt <= 0
            for second in range(1, 30):
                plat, plon = project(lat, lon, second * 1000)
                at(base + second * 1000, plat, plon)
            kept_lat, kept_lon = project(lat, lon, 30_000)
            at(base + 30_000, kept_lat, kept_lon)
            turn_lat, turn_lon = project(kept_lat, kept_lon, 1000)
            at(base + 31_000, turn_lat + 400, turn_lon)  # about 44 m off the predicted track
            recorder.flush(base + 31_000)
            times = _times(recorder.path, "ABC123")
        finally:
            recorder.close()
    equal(times, [base, base + 30_000, base + 31_000], "straight 1 s updates kept only at 30 s, and a turn kept")


def test_gap_and_seal_and_resume():
    base = 1_700_000_100_000
    interval = 600_000
    boundary = (base // interval + 1) * interval
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "h.sqlite")
        recorder = Recorder(path, now_ms=base)
        try:
            recorder.report(Report(sender="GAP1", kind=1, feed="adsb", t=base, lat=1_000_000, lon=2_000_000, alt=100, speed=10, heading=90))
            recorder.report(Report(
                sender="GAP1", kind=1, feed="adsb", t=base + 10 * 60_000 + 1, lat=1_000_100, lon=2_000_100, alt=100, speed=10, heading=90,
            ))
            recorder.flush(base + 10 * 60_000 + 1)
            gaps = _ids(recorder.path, "GAP1")
            equal(len(gaps), 2, "ten minutes of silence opens a new sighting")
            check(gaps[0] != gaps[1], "the new sighting has its own id")

            recorder.report(Report(sender="SEAL1", kind=5, feed="rid", t=base, lat=3_000_000, lon=4_000_000))
            recorder.report(Report(sender="SEAL1", kind=5, feed="rid", t=base + 1000, lat=3_000_010, lon=4_000_010))
            recorder.report(Report(sender="SEAL1", kind=5, feed="rid", t=boundary, lat=3_000_020, lon=4_000_020))
            recorder.flush(boundary)
            chunks = _chunks(recorder.path, "SEAL1")
            tail = _tail(recorder.path, "SEAL1")
            equal(len(chunks), 1, "one sealed chunk")
            equal(len(tail), 1, "the tail has only the open interval")
            equal(tail[0], boundary, "the point on the boundary is still open")
            blob, t_start, lat_min, lon_min = chunks[0]
            decoded = decode(blob, t_start, lat_min, lon_min)
            equal([point.t for point in decoded], [base, base + 1000], "the chunk is the points before the boundary")
            equal([(point.lat, point.lon) for point in decoded], [(3_000_000, 4_000_000), (3_000_010, 4_000_010)], "and they decode back")
            check(all(point.t < boundary for point in decoded), "the chunk does not cross the boundary")
        finally:
            recorder.close()


def test_resume():
    base = 1_700_000_100_000
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "h.sqlite")
        recorder = Recorder(path, now_ms=base)
        try:
            recorder.report(Report(
                sender="RESUME1", kind=1, feed="adsb", t=base, lat=5_000_000, lon=6_000_000, alt=50, speed=10, heading=0,
            ))
            recorder.flush(base)
            first = _ids(recorder.path, "RESUME1")
        finally:
            recorder.close()
        again = Recorder(path, now_ms=base + 5_000)
        try:
            again.report(Report(
                sender="RESUME1", kind=1, feed="adsb", t=base + 5_000, lat=5_000_200, lon=6_000_200, alt=60, speed=10, heading=0,
            ))
            again.flush(base + 5_000)
            second = _ids(again.path, "RESUME1")
        finally:
            again.close()
    equal(first, second, "a restart inside the gap extends the same sighting")
    equal(len(second), 1, "it does not open a second one")


def test_other_feeds():
    body = "GPRMC,123519,A,4807.038,N,01131.000,E,022.4,084.4,230394,003.1,W"
    checksum = 0
    for byte in body.encode("ascii"):
        checksum ^= byte
    gps = history.parse_nmea(f"${body}*{checksum:02X}", 1_700_000_000_000)
    check(gps is not None and gps.sender == "GPS" and gps.kind == 4, "an RMC fix")
    equal((gps.speed, gps.heading), (22, 84), "RMC speed and course")
    equal(history.parse_nmea(f"${body}*00", 1), None, "a bad checksum is not a position")
    sonde = history.parse_sonde(
        '{"id":"DFM-1","lat":33.04,"lon":-84.28,"alt":1000.0,"vel_h":10.0,"heading":90,"type":"DFM17"}', 5,
    )
    equal(sonde.alt, round(1000 * 3.28084), "auto_rx altitude is metres, stored as feet")
    equal(sonde.speed, round(10 * 1.943844), "horizontal speed is metres/second, stored as knots")
    equal(history.parse_sonde('{"id":"X","lat":1,"lon":2}', 5).alt, None, "no altitude field stays unknown")
    radio = history.parse_dmr(
        '{"type":"position","source":1234567,"latitude":34.47,"longitude":-84.32,"fix":true,"altitude":100,"speed":1.2,"course":10}',
        9,
    )
    equal((radio.sender, radio.kind, radio.alt), ("1234567", 9, round(100 * 3.28084)), "a DMR fix's altitude is metres")
    equal(history.parse_dmr('{"type":"position","fix":false,"source":1,"latitude":1,"longitude":2}', 9), None,
          "a void DMR fix is not stored")
    text = history.parse_dmr('{"type":"text","source":1234567,"text":"hello","target":1,"group":true}', 9)
    equal(text.event["type"], 71, "a DMR text")
    call = history.parse_dmr('{"type":"call","state":"end","source":9,"target":1,"group":true}', 9)
    equal((call.event["type"], call.event["peer"]), (70, "TG 1"), "a finished DMR call")
    equal(history.parse_adsb('{"address":"abc123","lat":1,"lon":2}', 1), None, "dump978's address key is not readsb")
    ground = history.parse_adsb(
        '{"hex":"abc123","lat":33.6,"lon":-84.4,"alt_baro":1000,"ground":true,"gs":20,"true_heading":90,"type":"adsb_icao","mlat":["altitude"]}',
        1,
    )
    equal((ground.alt, ground.heading, ground.relayed), (1000, 90, False),
          "a ground report keeps its altitude and true heading, and an MLAT field list is not a relay")
    equal(history.parse_adsb('{"hex":"abc123","lat":1,"lon":2,"alt_baro":"ground","type":"tisb_icao"}', 1).relayed,
          True, "TIS-B is relayed, and the word ground is not an altitude")
    uat = history.parse_uat(
        '{"address":"a1b2c3","address_qualifier":"adsb_icao","callsign":"N123AB","ground_speed":100,'
        '"true_track":323.1,"position":{"lat":33.87557,"lon":-84.30194},"pressure_altitude":2025,'
        '"metadata":{"received_at":1792634224.997}}',
        1,
    )
    equal((uat.sender, uat.feed, uat.alt, uat.speed, uat.heading, uat.label),
          ("A1B2C3", "uat", 2025, 100, 323, "N123AB"), "a dump978 position, feet and knots as sent")
    relayed = history.parse_uat(
        '{"address":"ab","address_qualifier":"tisb_trackfile","position":{"lat":1,"lon":2}}', 1,
    )
    equal((relayed.sender, relayed.relayed), ("~0000AB", True), "a relayed UAT address keeps readsb's ~")


def test_adsb_fixture():
    with open(FIXTURE, encoding="utf-8") as handle:
        lines = [line for line in handle if line.strip()]
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "h.sqlite")
        recorder = Recorder(path, now_ms=1_792_623_478_000)
        try:
            for line in lines[:2]:
                item = history.parse_adsb(line, 1_792_623_478_000)
                check(item is not None, "the fixture line parses")
                if item is not None:
                    recorder.report(item)
            recorder.flush(1_792_623_479_000)
            none = _one(recorder.path, "A6BF40")
            heard = _one(recorder.path, "A093F7")
        finally:
            recorder.close()
    equal(none["positions"], 0, "the first line has no lat, so no position")
    equal(heard["positions"], 1, "the second line is a position")
    equal(heard["name"], "ABX7546", "the callsign")
    equal(heard["alt_min"], 35025, "the altitude")


def test_ingest_retention_clock():
    now = int(time.time() * 1000)
    day = 24 * 60 * 60 * 1000
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "h.sqlite")
        recorder = Recorder(path, now_ms=now)
        try:
            recorder.report(Report(sender="OLD", kind=1, feed="adsb", t=now - day, lat=1_000_000, lon=2_000_000))
            recorder.flush(now - day)
        finally:
            recorder.close()
        recorder = Recorder(path, now_ms=now)
        server = serve(recorder, 0)
        try:
            result = _call(server.port, {"id": 1, "op": "ingest", "items": [{
                "feed": "adsb", "kind": 1, "sender": "FUTURE", "t": now + 60 * day,
                "lat": 1_000_000, "lon": 2_000_000,
            }]})[1]
            equal(result.get("stored"), 1, "the future report is ingested")
            rows = recorder.query("SELECT sender FROM vehicle WHERE sender = ?1", ["OLD"])
            equal(rows, [["OLD"]], "a future report cannot purge history within retention")
        finally:
            server.close()
            recorder.close()


def test_privacy():
    now = int(time.time() * 1000)
    with tempfile.TemporaryDirectory() as tmp:
        recorder = Recorder(os.path.join(tmp, "h.sqlite"), now_ms=now)
        try:
            glider = {"sender": "OGNABC123", "glider": {"address": "ABC123", "registration": "SECRET", "pilotName": "PILOT"}}
            recorder.report(Report(sender="OGNABC123", kind=8, feed="ogn", t=now, lat=1, lon=2, label="SECRET", record=glider))
            recorder.flush(now)
            recorder.privacy("OGNABC123", 8, "strip")
            row = recorder.conn.execute("SELECT s.name, s.detail, s.flags, r.record FROM sighting s JOIN sighting_record r ON r.sighting_id = s.id").fetchone()
            check(row[0] is None and row[1] is None and row[2] & 256, "privacy strips the sighting name and marks it")
            record = json.loads(row[3])
            check("registration" not in record["glider"] and "pilotName" not in record["glider"] and record["glider"]["identified"] is False, "privacy strips stored glider names")
            recorder.flush(now)
            row = recorder.conn.execute("SELECT name, detail FROM sighting").fetchone()
            check(row[0] is None and row[1] is None, "a pending sighting cannot restore stripped names")
            recorder.privacy("OGNABC123", 8, "forget")
            recorder.flush(now)
            equal(recorder.conn.execute("SELECT count(*) FROM vehicle").fetchone()[0], 0, "privacy removes the vehicle")
            equal(recorder.conn.execute("SELECT count(*) FROM sighting").fetchone()[0], 0, "privacy removes sightings")
            equal(recorder.conn.execute("SELECT count(*) FROM position_tail").fetchone()[0], 0, "privacy removes positions")
            check(not recorder.live, "privacy removes pending live sightings")
            recorder.report(Report(sender="OGNPENDING", kind=8, feed="ogn", t=now, lat=1, lon=2))
            recorder.privacy("OGNPENDING", 8, "forget")
            recorder.flush(now)
            equal(recorder.conn.execute("SELECT count(*) FROM vehicle").fetchone()[0], 0, "privacy removes a sighting before its first flush")
        finally:
            recorder.close()


def test_idle_connection():
    with tempfile.TemporaryDirectory() as tmp:
        recorder = Recorder(os.path.join(tmp, "h.sqlite"))
        with patch("history.api.RESOURCE_IDLE_TIMEOUT", 0.1):
            server = serve(recorder, 0)
            try:
                with socket.create_connection(("127.0.0.1", server.port), timeout=5) as conn:
                    _read(conn)
                    time.sleep(0.25)
                    conn.sendall(b'{"id":1,"op":"settings"}\n')
                    equal(_read(conn).get("ok"), True, "an idle connection stays usable without open resources")
                    sql = "SELECT a.id, b.id, c.id FROM kind a, kind b, kind c"
                    conn.sendall(json.dumps({"id": 2, "op": "query", "sql": sql, "paged": True}).encode() + b"\n")
                    check(_read(conn).get("cursor") is not None, "a multi-page query holds a cursor")
                    time.sleep(0.25)
                    equal(conn.recv(1), b"", "an idle cursor is closed with its connection")
            finally:
                server.close()
                recorder.close()


def test_api():
    base = int(time.time() * 1000)
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "h.sqlite")
        uploaded = os.path.join(tmp, "upload.sqlite")
        made = Recorder(uploaded, now_ms=base)
        try:
            made.report(Report(sender="UPLOAD1", kind=1, feed="adsb", t=base, lat=1_100_000, lon=2_200_000, alt=10, speed=5, heading=1))
            made.flush(base)
        finally:
            made.close()
        payload = open(uploaded, "rb").read()
        digest = hashlib.sha256(payload).hexdigest()
        recorder = Recorder(path, now_ms=base)
        server = serve(recorder, 0)
        try:
            hello, reply = _call(server.port, {"id": 1, "op": "query", "sql": "PRAGMA user_version"})
            equal(hello.get("event"), "hello", "the connection says hello first")
            equal(hello.get("protocol"), 1, "protocol 1")
            equal(hello.get("role"), "history", "role history")
            equal(reply.get("rows"), [[5]], "query reads user_version")
            equal(hello.get("schema"), reply["rows"][0][0], "hello advertises the database schema version")
            for value in ("00123", "123", "-42", "9223372036854775807"):
                request = {"id": 1, "op": "query", "sql": "SELECT typeof(?1), ?1", "args": [value], "typed": True}
                equal(_call(server.port, request)[1].get("rows"), [["text", value]], "numeric text stays text")
            for value in (-(1 << 63), -(1 << 53) - 1, (1 << 53) + 1, (1 << 63) - 1):
                request = {"id": 1, "op": "query", "sql": "SELECT typeof(?1), ?1", "args": [value], "typed": True}
                equal(_call(server.port, request)[1].get("rows"), [["integer", {"i": str(value)}]], "large integers keep their type and precision")
            legacy_large = _call(server.port, {"id": 1, "op": "query", "sql": "SELECT ?1", "args": [(1 << 63) - 1]})[1]
            equal(legacy_large.get("rows"), [[str((1 << 63) - 1)]], "legacy clients retain the original large integer format")
            sql = "SELECT a.id, b.id, c.id FROM kind a, kind b, kind c ORDER BY a.id, b.id, c.id"
            legacy = _call(server.port, {"id": 1, "op": "query", "sql": sql})[1]
            equal(legacy.get("ok"), False, "an unpaged query cannot return an unbounded response")
            all_rows = []
            with socket.create_connection(("127.0.0.1", server.port), timeout=5) as conn:
                _read(conn)
                message = {"id": 1, "op": "query", "sql": sql, "paged": True}
                while True:
                    conn.sendall(json.dumps(message).encode("utf-8") + b"\n")
                    page = _read(conn)
                    equal(page.get("ok"), True, "a query page succeeds")
                    rows = page.get("rows", [])
                    check(len(rows) <= 200, "a query page has at most 200 rows")
                    all_rows.extend(rows)
                    token = page.get("cursor")
                    if token is None:
                        break
                    if len(all_rows) == 200:
                        with sqlite3.connect(path) as db:
                            db.execute("INSERT INTO kind(id, name) VALUES(999, 'temporary')")
                    message = {"id": 1, "op": "query-next", "cursor": token}
            equal(len(all_rows), 729, "the pages contain every result")
            equal(len({tuple(row) for row in all_rows}), 729, "the pages do not duplicate results")
            with sqlite3.connect(path) as db:
                db.execute("DELETE FROM kind WHERE id = 999")
            with socket.create_connection(("127.0.0.1", server.port), timeout=5) as conn:
                _read(conn)
                tokens = []
                for _ in range(5):
                    conn.sendall(json.dumps({"id": 1, "op": "query", "sql": sql, "paged": True}).encode() + b"\n")
                    page = _read(conn)
                    if page.get("ok"):
                        tokens.append(page["cursor"])
                    else:
                        equal(page.get("message"), "too many open queries", "open cursors have a limit")
                equal(len(tokens), 4, "at most four cursors remain open")
                conn.sendall(json.dumps({"id": 1, "op": "query-close", "cursor": tokens[0]}).encode() + b"\n")
                equal(_read(conn).get("ok"), True, "a query can be closed before its final page")
                conn.sendall(json.dumps({"id": 1, "op": "query-next", "cursor": tokens[0]}).encode() + b"\n")
                equal(_read(conn).get("ok"), False, "a closed cursor cannot be reused")
            huge = _call(server.port, {"id": 1, "op": "query", "sql": "SELECT hex(zeroblob(4500000))", "paged": True})[1]
            equal(huge.get("ok"), False, "a single oversized row is rejected")
            rejected = _call(server.port, {"id": 2, "op": "query", "sql": "INSERT INTO meta(key, value) VALUES('x', 1)"})[1]
            equal(rejected.get("ok"), False, "an INSERT is refused")
            equal(rejected.get("error"), "invalid", "as invalid, not run")
            settings = _call(server.port, {"id": 3, "op": "settings"})[1]
            equal((settings.get("recording"), settings.get("keepDays"), settings.get("voiceDays")), (True, 30, 7), "the defaults")
            changed = _call(server.port, {"id": 3, "op": "settings", "keepDays": 7, "voiceDays": 1})[1]
            equal((changed.get("keepDays"), changed.get("voiceDays")), (7, 1), "settings are kept")
            bad = _call(server.port, {"id": 3, "op": "settings", "keepDays": 10})[1]
            equal(bad.get("ok"), False, "a keepDays outside the set is refused")
            ingested = _call(server.port, {"id": 5, "op": "ingest", "items": [{
                "feed": "adsb", "type": "adsbTcp", "name": "ADS-B", "kind": 1, "sender": "ABCDEF",
                "t": base, "lat": 34_000_000, "lon": -84_000_000, "alt": 1000, "label": "TEST1",
            }]})[1]
            equal(ingested.get("stored"), 1, "ingest stores the item")
            found = _call(server.port, {
                "id": 1, "op": "query",
                "sql": "SELECT v.sender, s.name FROM sighting s JOIN vehicle v ON v.id = s.vehicle_id WHERE v.sender = ?1",
                "args": ["ABCDEF"],
            })[1]
            equal(found.get("rows"), [["ABCDEF", "TEST1"]], "the ingested sighting is in the file")
            busy = _call(server.port, {
                "id": 6, "op": "upload", "seq": 0, "eof": True, "sha256": digest,
                "data": base64.standard_b64encode(payload).decode("ascii"),
            })[1]
            equal(busy.get("error"), "busy", "upload is refused while a sighting exists")
            deleted = _call(server.port, {"id": 4, "op": "delete"})[1]
            equal(deleted.get("ok"), True, "delete answers ok")
            empty = _call(server.port, {"id": 1, "op": "query", "sql": "SELECT count(*) FROM sighting"})[1]
            equal(empty.get("rows"), [[0]], "the sightings are gone")
            kinds = _call(server.port, {"id": 1, "op": "query", "sql": "SELECT count(*) FROM kind"})[1]
            equal(kinds.get("rows"), [[9]], "the kinds stay")
            version = _call(server.port, {"id": 1, "op": "query", "sql": "PRAGMA user_version"})[1]
            equal(version.get("rows"), [[5]], "the schema stays")
            bad_sum = _call(server.port, {
                "id": 6, "op": "upload", "seq": 0, "eof": True, "sha256": "0" * 64,
                "data": base64.standard_b64encode(payload).decode("ascii"),
            })[1]
            equal(bad_sum.get("ok"), False, "a bad checksum is refused")
            equal(bad_sum.get("error"), "invalid", "checksum errors are invalid")
            still = _call(server.port, {"id": 1, "op": "query", "sql": "SELECT count(*) FROM sighting"})[1]
            equal(still.get("rows"), [[0]], "a refused upload leaves the file")
            malformed = os.path.join(tmp, "malformed.sqlite")
            with sqlite3.connect(malformed) as db:
                db.execute("PRAGMA user_version = 5")
                db.execute("CREATE TABLE meta(key TEXT PRIMARY KEY, value ANY)")
            bad_payload = open(malformed, "rb").read()
            bad_schema = _call(server.port, {
                "id": 6, "op": "upload", "seq": 0, "eof": True,
                "sha256": hashlib.sha256(bad_payload).hexdigest(),
                "data": base64.standard_b64encode(bad_payload).decode("ascii"),
            })[1]
            equal(bad_schema.get("error"), "schema", "version 5 without the required tables is refused")
            still = _call(server.port, {"id": 1, "op": "query", "sql": "SELECT count(*) FROM kind"})[1]
            equal(still.get("rows"), [[9]], "a malformed upload leaves the original database usable")
            candidate = os.path.join(tmp, "candidate.sqlite")
            with open(candidate, "wb") as handle:
                handle.write(payload)
            original_open = recorder._open
            attempts = []
            def fail_once(now):
                attempts.append(now)
                if len(attempts) == 1:
                    raise sqlite3.OperationalError("open failed")
                return original_open(now)
            with patch.object(recorder, "_open", side_effect=fail_once):
                equal(recorder.adopt(candidate, now_ms=base), "invalid", "a failed replacement is refused")
            equal(recorder.query("SELECT count(*) FROM kind", []), [[9]], "a failed replacement restores the database")
            good = _call(server.port, {
                "id": 6, "op": "upload", "seq": 0, "eof": True, "sha256": digest,
                "data": base64.standard_b64encode(payload).decode("ascii"),
            })[1]
            equal(good.get("ok"), True, "a schema-5 file with no live sightings replaces the database")
            brought = _call(server.port, {
                "id": 1, "op": "query",
                "sql": "SELECT v.sender FROM sighting s JOIN vehicle v ON v.id = s.vehicle_id",
            })[1]
            equal(brought.get("rows"), [["UPLOAD1"]], "the uploaded sighting is the file")
        finally:
            server.close()
            recorder.close()


def _call(port: int, message: dict) -> tuple[dict, dict]:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
        hello = _read(conn)
        conn.sendall(json.dumps(message).encode("utf-8") + b"\n")
        reply = _read(conn)
    return hello, reply


def _read(conn: socket.socket) -> dict:
    data = b""
    while b"\n" not in data:
        chunk = conn.recv(65536)
        if not chunk:
            break
        data += chunk
    return json.loads(data.split(b"\n", 1)[0])


def _connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def _ids(path: str, sender: str) -> list:
    conn = _connect(path)
    try:
        return [row[0] for row in conn.execute(
            "SELECT s.id FROM sighting s JOIN vehicle v ON v.id = s.vehicle_id WHERE v.sender = ? ORDER BY s.t_first",
            (sender,),
        )]
    finally:
        conn.close()


def _times(path: str, sender: str) -> list:
    conn = _connect(path)
    try:
        return [row[0] for row in conn.execute(
            """SELECT p.t FROM position_tail p JOIN sighting s ON s.id = p.sighting_id
               JOIN vehicle v ON v.id = s.vehicle_id WHERE v.sender = ? ORDER BY p.t""",
            (sender,),
        )]
    finally:
        conn.close()


def _chunks(path: str, sender: str) -> list:
    conn = _connect(path)
    try:
        return [(row["points"], row["t_start"], row["lat_min"], row["lon_min"]) for row in conn.execute(
            """SELECT c.points, c.t_start, c.lat_min, c.lon_min FROM track_chunk c
               JOIN sighting s ON s.id = c.sighting_id JOIN vehicle v ON v.id = s.vehicle_id
               WHERE v.sender = ? ORDER BY c.t_start""",
            (sender,),
        )]
    finally:
        conn.close()


def _tail(path: str, sender: str) -> list:
    conn = _connect(path)
    try:
        return [row[0] for row in conn.execute(
            """SELECT p.t FROM position_tail p JOIN sighting s ON s.id = p.sighting_id
               JOIN vehicle v ON v.id = s.vehicle_id WHERE v.sender = ? ORDER BY p.t""",
            (sender,),
        )]
    finally:
        conn.close()


def _one(path: str, sender: str) -> sqlite3.Row:
    conn = _connect(path)
    try:
        return conn.execute(
            """SELECT s.positions, s.name, s.alt_min FROM sighting s
               JOIN vehicle v ON v.id = s.vehicle_id WHERE v.sender = ?""",
            (sender,),
        ).fetchone()
    finally:
        conn.close()


def _block() -> bytes:
    """One IMA ADPCM block: 4-byte header (predictor 0, step index 0) and 160 samples. 84 bytes, which is
    ATCImaAdpcm.blockBytes, and what decode(blocks:) accepts (whole blocks, step index at most 88)."""
    return b"\x00\x00\x00\x00" + b"\x00" * 80


def test_recording_exclusions():
    """Paused and excluded sources retain reload sightings but never record their events or voices."""
    now = int(time.time() * 1000)
    block = bytes([0, 0, 0, 0]) + bytes(80)
    event = {"type": 70, "subject": "9", "summary": "call", "payload": b'{"call":"paused"}'}
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "history.sqlite")
        recorder = Recorder(path, now_ms=now)
        server = serve(recorder)
        try:
            result = _call(server.port, {"id": 1, "op": "settings", "excludedFeeds": ["dmr"],
                                        "excludedConfigs": ["external"]})[1]
            check(result.get("ok"), "source exclusions are accepted")
            recorder.report(Report(sender="9", kind=9, feed="dmr", t=now, lat=1, lon=2, label="private", event=event))
            recorder.report(Report(sender="other", kind=1, feed="adsb", t=now, lat=1, lon=2, config_id="external", event=event))
            recorder.report(Report(sender="kept", kind=1, feed="adsb", t=now, event=event))
            equal(recorder.store_dmr_voice("paused", block, source="9", t=now), False, "excluded DMR voice is refused")
            recorder.flush(now)
            equal(recorder.query("SELECT count(*) FROM event", []), [[1]], "excluded feeds and configs do not record events")
            equal(recorder.query("SELECT count(*) FROM sighting WHERE flags & 2048 != 0", []), [[2]], "excluded sightings are reload-only")
            equal(recorder.query("SELECT count(*) FROM sighting WHERE name = 'private'", []), [[0]], "excluded event details do not enter reload sightings")
            recorder.close()
            recorder = Recorder(path, now_ms=now + 1)
            check("dmr" in recorder.excluded_feeds and "external" in recorder.excluded_configs, "exclusions survive restart")
            recorder.update_settings(recording=False)
            recorder.report(Report(sender="paused", kind=9, feed="dmr", t=now + 1, event=event))
            equal(recorder.store_dmr_voice("paused", block, source="9", t=now + 1), False, "paused voice is refused")
            recorder.flush(now + 1)
            equal(recorder.query("SELECT count(*) FROM event", []), [[1]], "paused recording does not add events")
            recorder.update_settings(recording=True, excluded_feeds=[], excluded_configs=[])
            recorder.report(Report(sender="9", kind=9, feed="dmr", t=now + 2, event=event))
            recorder.flush(now + 2)
            equal(recorder.query("SELECT count(*) FROM event", []), [[2]], "reenabled source records new events")
            recorder.flush(now + 7 * 60 * 60 * 1000)
            equal(recorder.query("SELECT count(*) FROM sighting WHERE flags & 2048 != 0", []), [[0]], "reload-only sightings expire after six hours")
        finally:
            server.close()
            recorder.close()


def test_voice_session():
    block = _block() * 2
    text = base64.b64encode(block).decode("ascii")
    hello = '{"type":"hello","feed":"dmrvoice","codec":"ima-adpcm","rate":8000,"blockSamples":160,"lineBlocks":5,"voice":true}'
    session = VoiceSession()
    opened = session.take(hello, 1_000)
    equal(len(opened), 1, "a playable hello")
    equal(opened[0].send, LIVE_ON, "asks for live voice, as the app does")
    equal(VoiceSession().take('{"type":"hello","codec":"opus","rate":48000}', 1), [], "another codec is not stored")
    equal(VoiceSession().take('{"type":"hello","feed":"dmrvoice","codec":"ima-adpcm","rate":8000,"blockSamples":320,"voice":true}', 1),
          [], "blocks of 320 samples are not ATCImaAdpcm's")
    equal(VoiceSession().take('{"type":"hello","feed":"dmrvoice","codec":"ima-adpcm","rate":8000,"voice":false}', 1),
          [], "voice switched off sends nothing")
    session.take(json.dumps({"type": "audio", "call": "c", "slot": 1, "seq": 0, "data": text}), 1_000)
    gap = json.dumps({"type": "audio", "call": "c", "slot": 1, "seq": 2, "data": text})
    session.take(gap, 1_000)
    asked = session.take(json.dumps({"type": "audio-end", "call": "c", "slot": 1, "duration": 0.06}), 1_000)
    check(len(asked) == 1 and asked[0].send and b'"op":"get"' in asked[0].send, "a gap in the live copy asks for the recording")

    whole = VoiceSession()
    whole.take(hello, 2_000)
    whole.take(json.dumps({"type": "audio", "call": "c2", "slot": 1, "seq": 0, "data": text}), 2_000)
    ended = whole.take(json.dumps({"type": "audio-end", "call": "c2", "slot": 1, "duration": 0.04}), 2_000)
    check(len(ended) == 1 and ended[0].capture is not None, "a whole live copy is ready to store")
    equal(ended[0].capture.audio, block, "its blocks, in order")
    equal(ended[0].capture.live, True, "from the live lines")
    check(adpcm_ok(ended[0].capture.audio), "bytes ATCImaAdpcm.decode(blocks:) accepts")


def test_dmr_voice():
    """A fake port 4411: its recording becomes one audio row, codec 2, on the call's event."""
    fixture = os.path.join(RECEIVER, "test", "dmr-fixtures", "dmr-voice-feed.jsonl")
    audio = None
    with open(fixture, encoding="utf-8") as handle:
        for line in handle:
            obj = json.loads(line)
            if obj.get("type") == "audio" and obj.get("seq") == 0:
                audio = base64.b64decode(obj["data"])
                break
    check(audio is not None and adpcm_ok(audio), "the fixture's first voice line is whole ADPCM blocks")
    blocks = len(audio) // 84
    duration = round(blocks * 0.02, 2)
    call = "1793390913-1"
    lines = [
        {"type": "hello", "feed": "dmrvoice", "codec": "ima-adpcm", "rate": 8000,
         "blockSamples": 160, "lineBlocks": 5, "voice": True},
        {"type": "recording", "call": call, "seq": 0, "data": base64.b64encode(audio).decode("ascii")},
        {"type": "recording-end", "call": call, "slot": 1, "source": 1234567, "target": 1, "group": True,
         "start": "2026-10-30T20:08:33Z", "duration": duration},
    ]
    hold = threading.Event()
    port = _voice_port(lines, hold)
    stop = threading.Event()
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "h.sqlite")
        recorder = Recorder(path, now_ms=1_700_000_100_000)
        server = None
        thread = start_voice(recorder, stop, port=port)
        try:
            found = None
            deadline = time.time() + 5
            while time.time() < deadline:
                recorder.flush()
                rows = recorder.query("SELECT codec, duration_ms, data FROM audio", [])
                if rows:
                    found = rows[0]
                    break
                time.sleep(0.05)
            check(found is not None, "a 4411 recording became an audio row")
            if found is not None:
                equal(found[0], 2, "codec 2, IMA ADPCM, not AAC")
                equal(found[1], blocks * 20, "duration_ms is the blocks, 20 ms each")
                check(isinstance(found[2], dict) and set(found[2]) == {"b"}, "the TCP API returns the blob as {b: base64}")
                equal(base64.standard_b64decode(found[2]["b"]), audio, "the stored bytes are the recording's blocks")
                check(adpcm_ok(base64.standard_b64decode(found[2]["b"])), "and ATCImaAdpcm would accept them")
            equal(recorder.query("SELECT count(*) FROM event WHERE type = 70", []), [[1]], "the call's event was written with its voice")
            # The 4410 line arrives after the voice: it updates that event, it does not add a second one.
            later = json.dumps({"type": "call", "state": "end", "call": call, "source": 1234567, "target": 1,
                                "group": True, "talkerAlias": "N0CALL"})
            check(recorder.report(history.parse_dmr(later, int(time.time() * 1000))) is True, "the 4410 end line is recorded")
            recorder.flush()
            equal(recorder.query("SELECT count(*) FROM event WHERE type = 70", []), [[1]], "still one event for the call")
            equal(recorder.query("SELECT summary FROM event WHERE type = 70", []), [["N0CALL"]], "the 4410 line's talker alias")
            equal(recorder.query("SELECT count(*) FROM audio", []), [[1]], "the voice stays on that event")
            server = serve(recorder, 0)
            remote = _call(server.port, {"id": 1, "op": "query", "sql": "SELECT codec, duration_ms, data FROM audio"})[1]
            equal(remote.get("rows"), [found], "a history query round-trips the blob")
        finally:
            hold.set()
            stop.set()
            thread.join(timeout=3)
            if server is not None:
                server.close()
            recorder.close()


def test_voice_attaches_and_expires():
    block = _block()
    base = 1_700_000_100_000
    day = 86_400_000
    with tempfile.TemporaryDirectory() as tmp:
        recorder = Recorder(os.path.join(tmp, "h.sqlite"), now_ms=base)
        try:
            equal(recorder.store_dmr_voice("nope", block, source=None, t=base), False, "no event and no radio: nothing is stored")
            bad = bytearray(block)
            bad[2] = 89
            equal(recorder.store_dmr_voice("nope", bytes(bad), source="9", t=base), False, "a step index over 88 is refused")
            equal(recorder.store_dmr_voice("nope", b"\x00" * 10, source="9", t=base), False, "a short block is refused")
            recorder.flush(base)
            equal(recorder.query("SELECT count(*) FROM event", []), [[0]], "a refused voice writes no call")

            # The 4410 parser's event, still pending: the voice attaches to it.
            pending_line = '{"type":"call","state":"end","call":"pend","source":9,"target":1,"group":true}'
            check(recorder.report(history.parse_dmr(pending_line, base)), "the call is pending")
            check(recorder.store_dmr_voice("pend", block * 2, source=None, t=base + 100), "the voice attaches before the batch")
            recorder.flush(base)
            row = recorder.query(
                "SELECT e.subject, e.peer, a.codec, a.duration_ms, a.t, a.data FROM event e JOIN audio a ON a.event_id = e.id", [],
            )
            equal(len(row), 1, "one call, with its voice")
            equal((row[0][0], row[0][1], row[0][2], row[0][3], row[0][4]), ("9", "TG 1", 2, 40, base),
                  "on that event, codec 2, at the call's time")
            equal(base64.standard_b64decode(row[0][5]["b"]), block * 2, "the pending call's blocks")

            # Already written: found by call id, and the voice does not add an event.
            written = '{"type":"call","state":"end","call":"wrote","source":11,"target":5,"group":false,"talkerAlias":"MOBILE"}'
            check(recorder.report(history.parse_dmr(written, base + 1_000)), "a second call")
            recorder.flush(base + 1_000)
            check(recorder.store_dmr_voice("wrote", block, source=None, t=base + 1_500), "the voice finds the written call")
            equal(recorder.query("SELECT count(*) FROM event WHERE type = 70", []), [[2]], "no second event")
            equal(recorder.query("SELECT a.t, e.summary FROM audio a JOIN event e ON e.id = a.event_id WHERE e.subject = '11'", []),
                  [[base + 1_000, "MOBILE"]], "the voice's time is the call's, and the alias stays")

            # Voice first, then the 4410 line updates the event the voice wrote.
            payload = json.dumps({"type": "call", "state": "end", "call": "early", "source": 15, "target": 1, "group": True}).encode()
            check(recorder.store_dmr_voice("early", block, source="15", t=base + 2_000, peer="TG 1", summary="call", payload=payload),
                  "a voice with no call yet writes the event too")
            recorder.flush(base + 2_000)
            alias = '{"type":"call","state":"end","call":"early","source":15,"target":1,"group":true,"talkerAlias":"EARLY"}'
            check(recorder.report(history.parse_dmr(alias, base + 2_500)), "the end line catches up")
            recorder.flush(base + 2_500)
            equal(recorder.query("SELECT count(*) FROM event WHERE subject = '15'", []), [[1]], "still one event")
            equal(recorder.query("SELECT summary FROM event WHERE subject = '15'", []), [["EARLY"]], "updated from the end line")
            equal(recorder.query("SELECT count(*) FROM audio a JOIN event e ON e.id = a.event_id WHERE e.subject = '15'", []),
                  [[1]], "its voice is still there")
        finally:
            recorder.close()

    def kept(voice_days: int, keep_days: int, age_days: int) -> tuple:
        with tempfile.TemporaryDirectory() as tmp:
            recorder = Recorder(os.path.join(tmp, "h.sqlite"), now_ms=base)
            try:
                recorder.update_settings(voice_days=voice_days, keep_days=keep_days)
                payload = json.dumps({"type": "call", "state": "end", "call": "old", "source": 7}).encode()
                check(recorder.store_dmr_voice("old", block, source="7", t=base, payload=payload), "the call is kept")
                recorder.flush(base)
                recorder.flush(base + age_days * day)
                audio = recorder.query("SELECT count(*) FROM audio", [])[0][0]
                events = recorder.query("SELECT count(*) FROM event WHERE type = 70", [])[0][0]
                return audio, events
            finally:
                recorder.close()

    equal(kept(0, 30, 3), (1, 1), "voice days 0 keeps the voice while the call is inside Keep History For")
    equal(kept(1, 30, 3), (0, 1), "a voice past Keep Voice Recordings goes and its call stays")
    equal(kept(7, 7, 3), (1, 1), "a voice kept as long as history is not deleted early")
    equal(kept(7, 7, 8), (0, 0), "past Keep History For the call goes, and its voice with it")


def _voice_port(lines: list, hold: threading.Event) -> int:
    """A one-connection stand-in for port 4411. It sends `lines` and stays up until `hold`."""
    started = threading.Event()
    port: list[int] = []

    def serve() -> None:
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        server.settimeout(5)
        port.append(server.getsockname()[1])
        started.set()
        try:
            conn, _addr = server.accept()
        except socket.timeout:
            server.close()
            return
        try:
            payload = b"".join((json.dumps(line, separators=(",", ":")) + "\n").encode("ascii") for line in lines)
            conn.sendall(payload)
            hold.wait(5)
        finally:
            try:
                conn.close()
            except OSError:
                pass
            server.close()

    threading.Thread(target=serve, daemon=True).start()
    check(started.wait(2), "the voice port opened")
    return port[0]


def main() -> int:
    test_golden()
    test_round_trip()
    test_dead_reckoning()
    test_gap_and_seal_and_resume()
    test_resume()
    test_other_feeds()
    test_adsb_fixture()
    test_ingest_retention_clock()
    test_privacy()
    test_idle_connection()
    test_api()
    test_recording_exclusions()
    test_voice_session()
    test_dmr_voice()
    test_voice_attaches_and_expires()
    return finish()


if __name__ == "__main__":
    sys.exit(main())
