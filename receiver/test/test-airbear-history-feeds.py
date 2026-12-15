#!/usr/bin/env python3
#
# APRS, AIS, ACARS, VDL2 and Remote ID, checked against the app's decoders and the repo fixtures.
# A position the app would not plot is absent. Nothing is written under /var/lib/airbear.
#
#   python3 -I test/test-airbear-history-feeds.py
#
import json
import os
import sys
import tempfile

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from receiver_testing import RECEIVER, check, equal, finish  # noqa: E402

sys.path.insert(0, os.path.join(RECEIVER, "root", "usr", "lib", "airbear"))
import history  # noqa: E402
from history.aprs import AprsFeed, take_kiss  # noqa: E402
from history.ais import AisFeed  # noqa: E402
from history.datalink import Datalink  # noqa: E402
from history.recorder import Recorder  # noqa: E402
from history.rid import RidFeed  # noqa: E402

ROOT = os.path.normpath(os.path.join(RECEIVER, "..", "..", "Tests"))
TNC2 = os.path.join(ROOT, "APRSDepth", "Fixtures", "direwolf-sent.tnc2")
KISS = os.path.join(ROOT, "APRSDepth", "Fixtures", "direwolf.kiss")
ACARS = os.path.join(ROOT, "ACARS", "Fixtures", "acarsdec.jsonl")
VDL2 = os.path.join(ROOT, "ACARS", "Fixtures", "dumpvdl2.jsonl")
RID = os.path.join(ROOT, "RemoteID", "Fixtures", "flight.jsonl")
WHEN = 1_700_000_000_000


def test_aprs_positions():
    lines = _lines(TNC2)
    weather = history.parse_aprs_tnc2(_find(lines, "N2VUZ-1>"), WHEN)[0]
    equal(weather.sender, "N2VUZ-1", "a weather station's sender is its callsign")
    _near(weather, 38 + 39.77 / 60, -(75 + 39.91 / 60), "the uncompressed weather position")
    equal(weather.speed, None, "wind is not the station's speed")
    equal(weather.event["type"], 3, "the weather is an event as well as a position")
    check("51 °F" in weather.event["summary"] and "Calm" in weather.event["summary"] and "1018 hPa" in weather.event["summary"],
          "the weather line")

    obj = history.parse_aprs_tnc2(_find(lines, ";W2150419"), WHEN)[0]
    equal(obj.sender, "W2150419", "an object's sender is its name, not the station that sent it")
    lat = 48 + 21.08 / 60 + (ord("i") - 33) * 1.1 / 600_000
    lon = 16 + 26.02 / 60 + (ord(",") - 33) * 1.1 / 600_000
    _near(obj, lat, lon, "DAO adds the extra digits")
    equal((obj.alt, obj.speed, obj.heading), (24831, 39, 354), "altitude is feet, course and speed from the extension")

    compressed = history.parse_aprs_tnc2(_find(lines, "NT8Z-1>"), WHEN)[0]
    equal(compressed.sender, "NT8Z-1", "the compressed position's callsign")
    _near(compressed, 40.452520962076626, -82.34644524133296, "the base-91 position")
    equal(compressed.alt, 1219, "/A= is feet")

    mice = history.parse_aprs_tnc2(_find(lines, "WC3R>"), WHEN)[0]
    equal(mice.sender, "WC3R", "a Mic-E sender is the source")
    _near(mice, 40 + 25.42 / 60, -(77 + 11.28 / 60), "the Mic-E position")
    equal((mice.alt, mice.speed, mice.heading), (686, 0, 145), "Mic-E altitude is converted from metres, course from the info field")

    status = history.parse_aprs_tnc2(_find(lines, "F4GCF-3>"), WHEN)[0]
    equal(status.lat, None, "a status beacon with no locator is not a position")
    equal((status.event["type"], status.event["subject"]), (2, "F4GCF-3"), "the status event's subject is the callsign")
    equal(status.event["summary"], "No stations have been heard except via a digipeater.", "the status text")

    message = history.parse_aprs_tnc2("N0CALL>APRS::KJ4ABC   :hello{01", WHEN)[0]
    equal((message.sender, message.event["type"], message.event["summary"], message.event["peer"]),
          ("N0CALL", 1, "hello", "KJ4ABC"), "a message")
    ack = history.parse_aprs_tnc2("N0CALL>APRS::KJ4ABC   :ack01", WHEN)[0]
    equal(ack.event["summary"], "ack 01", "an acknowledgement names its number")
    equal(history.parse_aprs_tnc2("N0CALL>APRS:T#not-telemetry", WHEN), [], "telemetry without a comma is not stored")

    gated = history.parse_aprs_tnc2("IGATE>APRS:}N0CALL>APRS,TCPIP*:!3357.50N/08422.80W-", WHEN)[0]
    equal(gated.sender, "N0CALL", "a third-party packet is the station inside the brace")
    _near(gated, 33 + 57.50 / 60, -(84 + 22.80 / 60), "and its position")

    feed = AprsFeed()
    first = feed(b"\x00" + _ax25("N0CALL>APRS:!3357.50N/08422.80W-"), WHEN)[0]
    later = feed(b"\x00" + _ax25("N0CALL>APRS:>EM73ab hello"), WHEN + 1000)
    check(later and later[0].lat is None, "a grid square does not replace a position")
    check(first.lat is not None, "the position before the grid was kept")


def test_aprs_kiss_fixture():
    frames, rest = take_kiss(open(KISS, "rb").read())
    check(frames, "the Direwolf capture has KISS frames")
    check(not rest or rest == b"\xc0", "the capture ends on a frame boundary")
    positions = []
    for frame in frames:
        for report in history.parse_aprs_kiss(frame, WHEN):
            check(report.sender, "every stored packet has a sender")
            if report.lat is not None:
                check(abs(report.lat) <= 90_000_000 and abs(report.lon) <= 180_000_000, "the position is on earth")
                positions.append(report)
    check(positions, "the capture plots at least one station")
    mice = _find(_lines(TNC2), "WC3R>")
    wrapped = _kiss(_ax25(mice))
    again, _rest = take_kiss(wrapped)
    equal(history.parse_aprs_kiss(again[0], WHEN)[0].sender, history.parse_aprs_tnc2(mice, WHEN)[0].sender,
          "the same packet from KISS and from TNC2")
    _near(history.parse_aprs_kiss(again[0], WHEN)[0], 40 + 25.42 / 60, -(77 + 11.28 / 60), "KISS Mic-E")


def test_ais():
    sentence = _aivdm("177KQJ5000G?tO`K>RA1wUbN0TKH")
    report = history.parse_ais(sentence, WHEN)[0]
    equal(report.sender, "477553000", "the MMSI")
    equal(report.kind, 3, "a ship")
    _near(report, 28549700 / 600_000, -73407500 / 600_000, "the AIS position")
    equal(history.parse_ais(sentence[:-1] + "0", WHEN), [], "a bad checksum is not a position")
    equal(history.parse_ais("$GPGGA,ignored*00", WHEN), [], "a GPS sentence on the AIS port is ignored")

    payload = "177KQJ5000G?tO`K>RA1wUbN0TKH"
    feed = AisFeed()
    equal(feed(_aivdm(payload[:10], count=2, number=1, seq="1", fill=0), WHEN), [], "the first fragment waits")
    second = feed(_aivdm(payload[10:], count=2, number=2, seq="1", fill=0), WHEN + 1000)[0]
    equal((second.sender, second.lat, second.lon), (report.sender, report.lat, report.lon), "the two fragments are the one position")

    safety = "!AIVDM,1,1,,A,>5?Per18=HB1U:1@E=B0m<L,2*51"
    safe = history.parse_ais(safety, WHEN)
    check(safe and safe[0].event and safe[0].event["type"] == 30, "a safety broadcast is an event")
    equal(safe[0].lat, None, "and it is not given a position it doesn't carry")
    equal(safe[0].event["subject"], safe[0].sender, "the subject is the MMSI")


def test_datalink():
    acars = _jsonl(ACARS)
    reports = history.parse_acars(_find(acars, '"tail":"VT-ANB"'), WHEN)
    positioned = next(item for item in reports if item.lat is not None)
    event = next(item.event for item in reports if item.event)
    equal(positioned.sender, "VT-ANB", "ADS-C with no airframe id is stored under the registration")
    equal(positioned.adsc, True, "it is an ADS-C position")
    _near(positioned, 52.040176, 19.803886, "the ADS-C position")
    equal((positioned.alt, positioned.speed, positioned.heading), (36004, 516, 264), "ADS-C altitude is already feet")
    equal(event["type"], 10, "the ACARS message is an event too")
    check("Position 52.04, 19.80" in event["summary"], "the summary is the decoded position, not the raw block")

    named = next(item for item in history.parse_acars(_find(acars, '"icao_id":11255290'), WHEN) if item.lat is not None)
    equal(named.sender, "ABBDFA", "an airframe id is the ICAO address")
    _near(named, 33.951187, -84.120255, "that report's position")

    vdl2 = _jsonl(VDL2)
    uplink = history.parse_vdl2(vdl2[0], WHEN)[0]
    equal((uplink.sender, uplink.event["type"], uplink.lat), ("A23721", 11, None), "a VDL2 uplink is the aircraft, with no invented position")
    check(uplink.event["payload"] == vdl2[0], "the payload is the JSON line")

    down = next(item for item in history.parse_vdl2(_find(vdl2, "34.211769"), WHEN) if item.lat is not None)
    equal(down.sender, "ABBDFA", "a VDL2 ADS-C report uses the aircraft address")
    _near(down, 34.211769, -84.046097, "the VDL2 position")
    equal(down.alt, 36000, "and its altitude is feet")

    memory = Datalink()
    memory.vdl2(_find(vdl2, '"reg":".N856DN"'), WHEN)
    later = memory.acars(
        '{"timestamp":1,"label":"H1","mode":"2","tail":"N856DN","text":"hello","app":{"name":"acarsdec"}}',
        WHEN + 1000,
    )[0]
    equal(later.sender, "ABBDFA", "a registration learned from VDL2 is used for the next ACARS line")
    equal(later.event["summary"].endswith("hello") or "hello" in later.event["summary"], True, "the readable text")


def test_remote_id():
    feed = RidFeed()
    lines = _jsonl(RID)
    reports = []
    for line in lines:
        reports += feed(line, WHEN)
    positions = [item for item in reports if item.lat is not None and (item.event is None or item.event.get("type") != 40)]
    check(positions, "the flight has a drone position")
    equal(positions[0].sender, "AB12ATEST000001", "the sender is the UAS id, not the Bluetooth address")
    _near(positions[0], 33.7756, -84.3963, "the location message")
    equal(positions[0].alt, 886, "geodetic altitude is metres, stored as feet")
    operators = [item for item in reports if item.event and item.event["type"] == 40]
    check(operators, "the system message's operator position is an event")
    equal(operators[0].lat, None, "the operator is not plotted as the drone")
    _near_event(operators[0], 33.7754203, -84.3965161, "the operator position")
    equal(operators[0].event["summary"].split(" · ")[0], "Operator", "a live GNSS operator")
    check(len(operators) < len([line for line in lines if '"data":"42' in line]), "a repeated operator fix is not stored every second")

    quiet = RidFeed()
    alone = '{"v":1,"t":1000.0,"src":"bt4","mac":"aa:bb:cc:dd:ee:ff","ctr":1,"data":"1212b5000060bf21148825b2cd280aec09d0074a531c890100"}'
    equal(quiet(alone, 1_000_000), [], "a location waits for a Basic ID")
    fallen = quiet.tick(1_000_000 + 5_000)
    equal(fallen[0].sender, "bt:AA:BB:CC:DD:EE:FF", "after five seconds the address is the sender")
    _near(fallen[0], 33.7756, -84.3963, "and the position is the one that was waiting")
    equal(quiet('{"v":1,"hello":{"receiver":"1"}}', WHEN), [], "a hello is not a drone")


def test_stored():
    with tempfile.TemporaryDirectory() as tmp:
        recorder = Recorder(os.path.join(tmp, "h.sqlite"), now_ms=WHEN)
        try:
            for item in history.parse_aprs_tnc2(_find(_lines(TNC2), "N2VUZ-1>"), WHEN):
                recorder.report(item)
            recorder.report(history.parse_ais(_aivdm("177KQJ5000G?tO`K>RA1wUbN0TKH"), WHEN)[0])
            for item in history.parse_acars(_find(_jsonl(ACARS), '"tail":"VT-ANB"'), WHEN):
                recorder.report(item)
            recorder.flush(WHEN)
            aprs = _row(recorder.path, "N2VUZ-1")
            ship = _row(recorder.path, "477553000")
            plane = _row(recorder.path, "VT-ANB")
            event = _event(recorder.path, 3)
        finally:
            recorder.close()
    equal((aprs["kind"], aprs["feed"], aprs["positions"]), (2, "aprs", 1), "the station is stored")
    equal((ship["kind"], ship["feed"]), (3, "ais"), "the ship is stored")
    equal((plane["kind"], plane["feed"], plane["positions"]), (1, "acars", 1), "the ADS-C position is stored on the aircraft")
    check(event and event["summary"] and "Weather" in event["summary"], "the weather event is in the file")


def _aivdm(payload, count=1, number=1, seq="", fill=0, channel="B"):
    body = f"AIVDM,{count},{number},{seq},{channel},{payload},{fill}"
    value = 0
    for byte in body.encode("ascii"):
        value ^= byte
    return f"!{body}*{value:02X}"


def _ax25(line: str) -> bytes:
    frame = history.aprs._tnc2_frame(line.encode("utf-8"))
    addresses = [frame.destination, frame.source, *frame.digipeaters]
    out = bytearray()
    for i, address in enumerate(addresses):
        call = address.call.encode("ascii")
        for j in range(6):
            out.append((call[j] if j < len(call) else 0x20) << 1)
        ssid = int(address.ssid) if address.ssid else 0
        last = 0x60 | (ssid << 1)
        if i >= 2 and address.used:
            last |= 0x80
        if i == len(addresses) - 1:
            last |= 0x01
        out.append(last)
    return bytes(out) + b"\x03\xf0" + frame.info


def _kiss(ax25: bytes) -> bytes:
    out = bytearray(b"\xc0\x00")
    for byte in ax25:
        if byte == 0xC0:
            out += b"\xdb\xdc"
        elif byte == 0xDB:
            out += b"\xdb\xdd"
        else:
            out.append(byte)
    out.append(0xC0)
    return bytes(out)


def _near(report, lat, lon, what):
    equal(report.lat, history.microdegrees(lat), what + " latitude")
    equal(report.lon, history.microdegrees(lon), what + " longitude")


def _near_event(report, lat, lon, what):
    equal(report.event["lat"], history.microdegrees(lat), what + " latitude")
    equal(report.event["lon"], history.microdegrees(lon), what + " longitude")


def _lines(path):
    return [line.decode("utf-8", "replace").rstrip("\r\n") for line in open(path, "rb") if line.strip()]


def _jsonl(path):
    return [line.decode("utf-8").rstrip("\r\n") for line in open(path, "rb") if line.strip()]


def _find(lines, text):
    return next(line for line in lines if text in line)


def _row(path, sender):
    import sqlite3
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT s.kind, s.feed, s.positions FROM sighting s JOIN vehicle v ON v.id = s.vehicle_id WHERE v.sender = ?",
            (sender,),
        ).fetchone()
    finally:
        conn.close()


def _event(path, kind):
    import sqlite3
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT summary FROM event WHERE type = ?", (kind,)).fetchone()
    finally:
        conn.close()


def main() -> int:
    test_aprs_positions()
    test_aprs_kiss_fixture()
    test_ais()
    test_datalink()
    test_remote_id()
    test_stored()
    return finish()


if __name__ == "__main__":
    sys.exit(main())
