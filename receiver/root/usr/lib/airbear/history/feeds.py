#
# The receiver's own feeds. A bad line is skipped. Positions are stored only when the unit is known:
# readsb altitudes are feet, auto_rx altitudes are metres, a DMR fix's altitude is metres (a GGA sentence).
# APRS altitude is feet. AIS type 9 and Remote ID altitudes are metres. ADS-C altitude is feet.
#
from __future__ import annotations

import datetime
import json
import socket
import time

from .ais import AisFeed
from .aprs import AprsFeed, take_kiss
from .codec import iround, microdegrees
from .datalink import Datalink
from .recorder import Report
from .rid import RidFeed

# Metres to feet, and metres/second to knots: what the app stores (ATCSondeWaypointReader, ATCDmrReader).
FEET_PER_METRE = 3.28084
KNOTS_PER_MPS = 1.943844

PORTS = {
    "adsb": ("127.0.0.1", 30047),
    "nmea": ("127.0.0.1", 10110),
    "uat": ("127.0.0.1", 30979),
    "sonde": ("127.0.0.1", 4030),
    "dmr": ("127.0.0.1", 4410),
    "aprs": ("127.0.0.1", 8001),
    "ais": ("127.0.0.1", 5010),
    "acars": ("127.0.0.1", 15550),
    "vdl2": ("127.0.0.1", 15555),
    "rid": ("127.0.0.1", 3411),
}


def parse_adsb(line: str, arrival_ms: int, feed: str = "adsb") -> Report | None:
    """One readsb JSON line. No position unless lat and lon are both numbers."""
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    return adsb_object(obj, arrival_ms, feed)


def adsb_object(obj: dict, arrival_ms: int, feed: str = "adsb") -> Report | None:
    hex_id = obj.get("hex")
    if not isinstance(hex_id, str) or not hex_id.strip():
        return None
    sender = hex_id.strip().upper()
    lat = _number(obj.get("lat"))
    lon = _number(obj.get("lon"))
    position = lat is not None and lon is not None and abs(lat) <= 90 and abs(lon) <= 180
    now = _number(obj.get("now"))
    seen = _number(obj.get("seen_pos"))
    if now is not None and seen is not None:
        t = iround((now - seen) * 1000)
    elif now is not None:
        t = iround(now * 1000)
    else:
        t = arrival_ms
    # "ground" in place of the altitude is the old readsb shape. With --json-separate-alt-ground the
    # number stays in alt_baro and ground is its own flag, and the app keeps that number.
    alt = None
    if obj.get("alt_baro") != "ground" and _number(obj.get("alt_baro")) is not None:
        alt = iround(_number(obj.get("alt_baro")))
    speed = iround(_number(obj["gs"])) if _number(obj.get("gs")) is not None else None
    # The same order the app uses for the waypoint's heading.
    track = _number(obj.get("track"))
    course = track
    for key in ("true_heading", "mag_heading", "calc_track"):
        if course is not None:
            break
        course = _number(obj.get(key))
    heading = iround(course) % 360 if course is not None else None
    flight = obj.get("flight")
    callsign = flight.strip() if isinstance(flight, str) and flight.strip() else None
    registration = obj.get("r") if isinstance(obj.get("r"), str) and obj.get("r").strip() else None
    type_code = obj.get("t") if isinstance(obj.get("t"), str) and obj.get("t").strip() else None
    category = obj.get("category") if isinstance(obj.get("category"), str) and obj.get("category").strip() else None
    emergency = obj.get("emergency")
    is_emergency = isinstance(emergency, str) and emergency.strip() != "" and emergency.strip().lower() != "none"
    # Relayed means TIS-B or ADS-R, which readsb puts in type. A list of fields that were MLAT is not that.
    relayed = obj.get("type") in {"adsr_icao", "adsr_other", "tisb_icao", "tisb_other", "tisb_trackfile"}
    return Report(
        sender=sender, kind=1, feed=feed, t=t,
        lat=microdegrees(lat) if position else None, lon=microdegrees(lon) if position else None,
        alt=alt if position else None, speed=speed if position else None, heading=heading if position else None,
        relayed=bool(relayed) if position else False, label=callsign or registration, detail=type_code,
        callsign=callsign, registration=registration, type_code=type_code, category=category,
        ground_speed=_number(obj.get("gs")) if position else None, track=track if position else None,
        emergency=is_emergency,
    )


# dump978's address qualifiers that are an ICAO address (no "~") and that a ground station relayed.
_UAT_ICAO = {"adsb_icao", "tisb_icao"}
_UAT_RELAYED = {"tisb_icao", "tisb_trackfile", "adsr_other"}


def parse_uat(line: str, arrival_ms: int) -> Report | None:
    """dump978's JSON, or a readsb-shaped line on the same port. Altitude and ground speed are feet and knots."""
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    if isinstance(obj.get("hex"), str):
        return adsb_object(obj, arrival_ms, feed="uat")
    address = obj.get("address")
    if not isinstance(address, str):
        return None
    hex_id = address.strip()
    if not hex_id or len(hex_id) > 6 or any(c not in "0123456789abcdefABCDEF" for c in hex_id):
        return None
    qualifier = obj.get("address_qualifier")
    qualifier = qualifier if isinstance(qualifier, str) else None
    sender = hex_id.upper().zfill(6)
    if qualifier is not None and qualifier not in _UAT_ICAO:
        sender = "~" + sender
    position = obj.get("position") if isinstance(obj.get("position"), dict) else {}
    lat = _number(position.get("lat"))
    lon = _number(position.get("lon"))
    has_position = lat is not None and lon is not None and abs(lat) <= 90 and abs(lon) <= 180
    received = None
    metadata = obj.get("metadata")
    if isinstance(metadata, dict):
        received = _number(metadata.get("received_at"))
    t = iround(received * 1000) if received is not None else arrival_ms
    alt = None
    for key in ("pressure_altitude", "geometric_altitude"):
        raw = _number(obj.get(key))
        if raw is not None:
            alt = iround(raw)
            break
    speed = iround(_number(obj["ground_speed"])) if _number(obj.get("ground_speed")) is not None else None
    track = None
    for key in ("true_track", "true_heading", "magnetic_heading"):
        track = _number(obj.get(key))
        if track is not None:
            break
    heading = iround(track) % 360 if track is not None else None
    callsign = obj.get("callsign")
    callsign = callsign.strip() if isinstance(callsign, str) and callsign.strip() else None
    if not has_position:
        return None
    return Report(
        sender=sender, kind=1, feed="uat", t=t,
        lat=microdegrees(lat), lon=microdegrees(lon), alt=alt, speed=speed, heading=heading,
        relayed=qualifier in _UAT_RELAYED, label=callsign, callsign=callsign,
        ground_speed=_number(obj.get("ground_speed")), track=track,
        emergency=isinstance(obj.get("emergency"), str) and obj.get("emergency") not in ("", "none", "invalid"),
    )


def parse_nmea(line: str, arrival_ms: int) -> Report | None:
    """A valid RMC ($..RMC, status A) with a checksum. The time is when it arrived."""
    line = line.strip()
    if not line.startswith("$") or "*" not in line:
        return None
    body, _, checksum = line[1:].partition("*")
    value = 0
    for byte in body.encode("ascii", "replace"):
        value ^= byte
    try:
        if int(checksum[:2], 16) != value:
            return None
    except ValueError:
        return None
    fields = body.split(",")
    if not fields or not fields[0].endswith("RMC") or len(fields) < 7 or fields[2] != "A":
        return None
    lat = _nmea_degrees(fields[3], fields[4], 2)
    lon = _nmea_degrees(fields[5], fields[6], 3)
    if lat is None or lon is None or abs(lat) > 90 or abs(lon) > 180:
        return None
    speed = heading = None
    if len(fields) > 7 and fields[7]:
        knots = _number(fields[7])
        if knots is not None and 0 <= knots <= 2000:
            speed = iround(knots)
    if len(fields) > 8 and fields[8]:
        course = _number(fields[8])
        if course is not None:
            heading = iround(course) % 360
    return Report(
        sender="GPS", kind=4, feed="nmea", t=arrival_ms, lat=microdegrees(lat), lon=microdegrees(lon),
        speed=speed, heading=heading, label="GPS",
    )


def parse_sonde(line: str, arrival_ms: int) -> Report | None:
    """auto_rx's JSON. alt is metres; a missing or sentinel altitude is stored as unknown rather than guessed."""
    try:
        frame = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(frame, dict):
        return None
    sender = frame.get("id")
    if not isinstance(sender, str) or not sender.strip():
        return None
    sender = sender.strip()
    received = _iso_ms(frame.get("received"))
    t = received if received is not None else arrival_ms
    lat = _number(frame.get("lat"))
    lon = _number(frame.get("lon"))
    encrypted = frame.get("encrypted") is True
    position = (
        not encrypted and lat is not None and lon is not None and abs(lat) <= 90 and abs(lon) <= 180
        and (lat != 0 or lon != 0)
    )
    alt = speed = heading = None
    if position:
        raw_alt = _number(frame.get("alt"))
        if raw_alt is not None and raw_alt > -9999:
            alt = iround(raw_alt * FEET_PER_METRE)
        raw_speed = _number(frame.get("vel_h"))
        if raw_speed is not None and raw_speed > -9999:
            speed = iround(raw_speed * KNOTS_PER_MPS)
        raw_heading = _number(frame.get("heading"))
        if raw_heading is not None and raw_heading > -9999:
            heading = iround(raw_heading) % 360
    detail = frame.get("type") if isinstance(frame.get("type"), str) else None
    return Report(
        sender=sender, kind=6, feed="sonde", t=t,
        lat=microdegrees(lat) if position else None, lon=microdegrees(lon) if position else None,
        alt=alt, speed=speed, heading=heading, label=sender, detail=detail,
    )


def parse_dmr(line: str, arrival_ms: int) -> Report | None:
    """A position, text, call or data line from port 4410. Voice (port 4411) is stored by history.voice."""
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict):
        return None
    kind = obj.get("type")
    if kind not in ("position", "text", "call", "data"):
        return None
    if kind == "data" and obj.get("crc") == "bad":
        return None
    source = _radio_id(obj.get("source"))
    if source is None:
        return None
    received = _iso_ms(obj.get("received"))
    t = received if received is not None else arrival_ms
    lat = lon = alt = speed = heading = None
    position = False
    if kind == "position" and obj.get("fix") is not False:
        lat_d = _number(obj.get("latitude"))
        lon_d = _number(obj.get("longitude"))
        if lat_d is not None and lon_d is not None and abs(lat_d) <= 90 and abs(lon_d) <= 180 and (lat_d != 0 or lon_d != 0):
            position = True
            lat = microdegrees(lat_d)
            lon = microdegrees(lon_d)
            raw_alt = _number(obj.get("altitude"))
            if raw_alt is not None and -1000 <= raw_alt <= 100_000:
                alt = iround(raw_alt * FEET_PER_METRE)
            raw_speed = _number(obj.get("speed"))
            if raw_speed is not None and 0 <= raw_speed <= 2000:
                speed = iround(raw_speed)
            course = _number(obj.get("course"))
            if course is not None and 0 <= course <= 360:
                heading = iround(course) % 360
    event = None
    target = _radio_id(obj.get("target"))
    group = obj.get("group") is True
    peer = None
    if target is not None:
        peer = f"TG {target}" if group else f"ID {target}"
    if kind == "text" and isinstance(obj.get("text"), str):
        event = {"type": 71, "subject": source, "peer": peer, "summary": obj["text"], "payload": line, "format": 3}
    elif kind == "call" and obj.get("state") == "end":
        summary = obj.get("talkerAlias") if isinstance(obj.get("talkerAlias"), str) and obj.get("talkerAlias") else "call"
        event = {"type": 70, "subject": source, "peer": peer, "summary": summary, "payload": line, "format": 3}
    elif kind == "data":
        summary = obj.get("summary") if isinstance(obj.get("summary"), str) and obj.get("summary") else "data"
        event = {"type": 72, "subject": source, "peer": peer, "summary": summary, "payload": line, "format": 3}
    if not position and event is None:
        return None
    return Report(
        sender=source, kind=9, feed="dmr", t=t, lat=lat, lon=lon, alt=alt, speed=speed, heading=heading,
        label=source, event=event,
    )


def follow(name: str, parse, recorder, stop) -> None:
    """Read one feed forever. Its errors stay in this thread. APRS is KISS, not lines."""
    host, port = PORTS[name]
    kiss = getattr(parse, "framing", "line") == "kiss"
    tick = getattr(parse, "tick", None)
    while not stop.is_set():
        try:
            sock = socket.create_connection((host, port), timeout=5)
        except OSError:
            recorder.feed_state[name] = "down"
            stop.wait(2)
            continue
        recorder.feed_state[name] = "connected"
        try:
            sock.settimeout(1 if tick else 30)
            pending = b""
            while not stop.is_set():
                try:
                    chunk = sock.recv(65536)
                except socket.timeout:
                    if tick:
                        try:
                            _deliver(tick(iround(time.time() * 1000)), recorder)
                        except Exception:
                            pass
                    continue
                if not chunk:
                    break
                pending += chunk
                if len(pending) > 1_048_576:
                    pending = b""
                    continue
                if kiss:
                    frames, pending = take_kiss(pending)
                    now = iround(time.time() * 1000)
                    for frame in frames:
                        try:
                            _deliver(parse(frame, now), recorder)
                        except Exception:
                            continue
                else:
                    while b"\n" in pending:
                        raw, pending = pending.split(b"\n", 1)
                        line = raw.decode("utf-8", "replace").strip()
                        if not line:
                            continue
                        try:
                            _deliver(parse(line, iround(time.time() * 1000)), recorder)
                        except Exception:
                            continue
        except Exception:
            pass
        finally:
            recorder.feed_state[name] = "down"
            try:
                sock.close()
            except OSError:
                pass
        stop.wait(2)


def _deliver(result, recorder) -> None:
    if result is None:
        return
    items = result if isinstance(result, list) else [result]
    for item in items:
        if item is None:
            continue
        try:
            recorder.report(item)
        except Exception:
            continue


def start_feeds(recorder, stop) -> list:
    import threading
    threads = []
    link = Datalink()
    parsers = {
        "adsb": parse_adsb,
        "nmea": parse_nmea,
        "uat": parse_uat,
        "sonde": parse_sonde,
        "dmr": parse_dmr,
        "aprs": AprsFeed(),
        "ais": AisFeed(),
        "acars": link.acars,
        "vdl2": link.vdl2,
        "rid": RidFeed(),
    }
    for name, parse in parsers.items():
        recorder.feed_state[name] = "down"
        thread = threading.Thread(target=follow, args=(name, parse, recorder, stop), name=f"history-{name}", daemon=True)
        thread.start()
        threads.append(thread)
    return threads


def _number(value):
    """A JSON number, or a numeric NMEA field. Bool is not a number."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return None
    return None


def _nmea_degrees(value: str, hemisphere: str, width: int):
    if not value or not hemisphere:
        return None
    try:
        raw = float(value)
    except ValueError:
        return None
    degrees = int(raw // 100)
    minutes = raw - degrees * 100
    if minutes >= 60:
        return None
    result = degrees + minutes / 60
    if hemisphere.upper() in ("S", "W"):
        result = -result
    return result


def _iso_ms(value) -> int | None:
    if not isinstance(value, str) or len(value) < 19:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=datetime.timezone.utc)
    return iround(moment.timestamp() * 1000)


def _radio_id(value) -> str | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, str) and value.strip().isdigit():
        return str(int(value.strip()))
    return None
