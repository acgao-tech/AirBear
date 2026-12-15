#
# AIS from NMEA AIVDM/AIVDO (port 5010), decoded the way ATCAisDecoder does.
# A position is stored only for a message that carries one. Type 9 altitude is metres;
# speed is knots (tenths of a knot, except types 9 and 27). The waypoint's heading is
# course over ground, not true heading.
#
from __future__ import annotations

from .codec import iround, microdegrees
from .recorder import Report

FEET_PER_METRE = 3.28084
FRAGMENT_MS = 30_000


class AisFeed:
    """Assembles multi-sentence messages. A fragment older than 30 s is dropped."""

    def __init__(self):
        self._pending: dict[str, dict] = {}

    def __call__(self, line: str, arrival_ms: int) -> list[Report]:
        text = line.strip()
        if not text:
            return []
        if text.startswith("\\"):
            close = text.find("\\", 1)
            if close >= 0:
                text = text[close + 1:]
        if text.startswith("$"):
            return []
        if not text.startswith("!"):
            return []
        sentence = _sentence(text)
        if sentence is None:
            return []
        payload, fill, channel, own = self._assemble(sentence, line.strip(), arrival_ms)
        if payload is None:
            return []
        bits = _bits(payload, fill)
        if bits is None:
            return []
        return _message(bits, channel, own, arrival_ms, sentence["lines"])

    def _assemble(self, sentence: dict, original: str, now: int):
        if sentence["count"] <= 1:
            return sentence["payload"], sentence["fill"], sentence["channel"], sentence["own"],
        stale = [key for key, item in self._pending.items() if now - item["started"] > FRAGMENT_MS]
        for key in stale:
            del self._pending[key]
        key = sentence["seq"] or ""
        item = self._pending.get(key)
        if item is None or item["total"] != sentence["count"] or sentence["number"] == 1:
            item = {"total": sentence["count"], "parts": {}, "lines": {}, "fill": 0, "channel": None, "started": now}
        item["parts"][sentence["number"]] = sentence["payload"]
        item["lines"][sentence["number"]] = original
        if sentence["number"] == sentence["count"]:
            item["fill"] = sentence["fill"]
        if item["channel"] is None:
            item["channel"] = sentence["channel"]
        if len(item["parts"]) != item["total"]:
            self._pending[key] = item
            return None, 0, None, False
        self._pending.pop(key, None)
        payload = "".join(item["parts"][i] for i in range(1, item["total"] + 1))
        lines = [item["lines"][i] for i in range(1, item["total"] + 1)]
        sentence["lines"] = lines
        return payload, item["fill"], item["channel"], sentence["own"]


def parse_ais(line: str, arrival_ms: int, feed: AisFeed | None = None) -> list[Report]:
    return (feed or AisFeed())(line, arrival_ms)


def _sentence(line: str):
    star = line.rfind("*")
    if star >= 0:
        body = line[1:star]
        given = line[star + 1:star + 3]
        if len(given) != 2:
            return None
        value = 0
        for byte in body.encode("utf-8"):
            value ^= byte
        try:
            if int(given, 16) != value:
                return None
        except ValueError:
            return None
    else:
        body = line[1:]
    fields = body.split(",")
    if len(fields) < 6 or len(fields[0]) != 5 or fields[0][2:] not in ("VDM", "VDO"):
        return None
    try:
        count = int(fields[1])
        number = int(fields[2])
    except ValueError:
        return None
    if not (1 <= count <= 9 and 1 <= number <= count) or not fields[5]:
        return None
    try:
        fill = int(fields[6]) if len(fields) > 6 and fields[6] else 0
    except ValueError:
        fill = 0
    return {
        "count": count, "number": number, "seq": fields[3] or None, "channel": fields[4] or None,
        "payload": fields[5], "fill": fill, "own": fields[0][2:] == "VDO", "lines": [line],
    }


def _bits(payload: str, fill: int):
    if not 0 <= fill <= 5:
        return None
    bits = []
    for char in payload.encode("utf-8"):
        value = char - 48
        if value > 40:
            value -= 8
        if not 0 <= value <= 63:
            return None
        for shift in range(5, -1, -1):
            bits.append((value >> shift) & 1)
    if len(bits) < fill:
        return None
    if fill:
        bits = bits[:-fill]
    return bits


def _message(bits: list[int], channel, own: bool, arrival_ms: int, lines: list[str]) -> list[Report]:
    kind = _uint(bits, 0, 6)
    mmsi = _uint(bits, 8, 30)
    if kind is None or mmsi is None or not 1 <= kind <= 27:
        return []
    sender = f"{mmsi:09d}"
    lat = lon = None
    alt = speed = heading = None
    if kind in (1, 2, 3):
        lat, lon = _position(bits, 61)
        speed = _speed(_uint(bits, 50, 10))
        heading = _course(_uint(bits, 116, 12))
    elif kind in (4, 11):
        lat, lon = _position(bits, 79)
    elif kind == 9:
        raw_alt = _uint(bits, 38, 12)
        if raw_alt is not None and raw_alt != 4095:
            alt = iround(raw_alt * FEET_PER_METRE)
        raw_speed = _uint(bits, 50, 10)
        speed = None if raw_speed is None or raw_speed == 1023 else iround(raw_speed)
        lat, lon = _position(bits, 61)
        heading = _course(_uint(bits, 116, 12))
    elif kind in (18, 19):
        lat, lon = _position(bits, 57)
        speed = _speed(_uint(bits, 46, 10))
        heading = _course(_uint(bits, 112, 12))
    elif kind == 21:
        lat, lon = _position(bits, 164)
    elif kind == 27:
        raw_lon = _sint(bits, 44, 18)
        raw_lat = _sint(bits, 62, 17)
        if raw_lon is not None and raw_lat is not None and raw_lon != 181 * 600 and raw_lat != 91 * 600:
            lon_d = raw_lon / 600
            lat_d = raw_lat / 600
            if abs(lat_d) <= 90 and abs(lon_d) <= 180:
                lat, lon = lat_d, lon_d
        raw_speed = _uint(bits, 79, 6)
        speed = None if raw_speed is None or raw_speed == 63 else iround(raw_speed)
        raw_course = _uint(bits, 85, 9)
        heading = None if raw_course is None or raw_course == 511 else iround(raw_course) % 360
    event = None
    if kind in (12, 14):
        if kind == 12:
            text = _string(bits, 72, 936)
            dest = _uint(bits, 40, 30)
            peer = f"{dest:09d}" if dest is not None else None
        else:
            text = _string(bits, 40, 968)
            peer = None
        event = {
            "type": 30, "subject": sender, "peer": peer, "summary": text,
            "payload": "\n".join(lines), "format": 1,
        }
    if lat is None and event is None:
        return []
    return [Report(
        sender=sender, kind=3, feed="ais", t=arrival_ms,
        lat=microdegrees(lat) if lat is not None else None,
        lon=microdegrees(lon) if lon is not None else None,
        alt=alt if lat is not None else None,
        speed=speed if lat is not None else None,
        heading=heading if lat is not None else None,
        label=sender, event=event,
    )]


def _position(bits, start):
    lon = _sint(bits, start, 28)
    lat = _sint(bits, start + 28, 27)
    if lon is None or lat is None or lon == 181 * 600_000 or lat == 91 * 600_000:
        return None, None
    longitude = lon / 600_000
    latitude = lat / 600_000
    if abs(latitude) > 90 or abs(longitude) > 180:
        return None, None
    return latitude, longitude


def _speed(tenths):
    if tenths is None or tenths == 1023:
        return None
    return iround(tenths / 10)


def _course(tenths):
    if tenths is None or tenths >= 3600:
        return None
    return iround(tenths / 10) % 360


def _uint(bits, start, length):
    if length <= 0 or start < 0 or start + length > len(bits):
        return None
    value = 0
    for bit in bits[start:start + length]:
        value = (value << 1) | bit
    return value


def _sint(bits, start, length):
    raw = _uint(bits, start, length)
    if raw is None:
        return None
    if raw >= (1 << (length - 1)):
        raw -= 1 << length
    return raw


def _string(bits, start, length):
    if start < 0 or start >= len(bits):
        return None
    count = min(length, len(bits) - start) // 6
    chars = []
    for i in range(count):
        value = _uint(bits, start + i * 6, 6)
        if value is None or value == 0:
            break
        chars.append(value + 64 if value < 32 else value)
    while chars and chars[-1] == 32:
        chars.pop()
    text = bytes(chars).decode("ascii", "replace").strip()
    return text or None
