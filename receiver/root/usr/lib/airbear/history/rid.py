#
# Remote ID JSON lines (port 3411). Open Drone ID, as ATCRemoteIdDecoder and
# ATCRemoteIdAssembler read it. Altitude and operator altitude are metres
# (half-metres above -1000). The track key is the UAS id once a Basic ID arrives;
# until then messages wait, and after five seconds the transmitter's address is used.
# The operator position is an event, never the drone's position.
#
from __future__ import annotations

import json

from .codec import iround, metres, microdegrees
from .recorder import Report

FEET_PER_METRE = 3.28084
KNOTS_PER_MPS = 1.943844
OPERATOR_SEEN = 512
OPERATOR_DISTANCE = 10.0
OPERATOR_INTERVAL = 60_000
IDENTITY_WAIT = 5_000
DEDUPE_MS = 2_000
QUEUE_LIMIT = 10
MESSAGE = 25
BASIC, LOCATION, AUTH, SELF_ID, SYSTEM, OPERATOR, PACK = 0, 1, 2, 3, 4, 5, 0xF
SERIAL, CAA, UTM, SESSION = 1, 2, 3, 4


class RidFeed:
    def __init__(self):
        self._transmitters: dict[str, dict] = {}
        self._operators: dict[str, dict] = {}

    def __call__(self, line: str, arrival_ms: int) -> list[Report]:
        frame = _frame(line, arrival_ms)
        if frame is None:
            return []
        if frame == "hello":
            return []
        return self._add(frame)

    def tick(self, now_ms: int) -> list[Report]:
        reports = []
        for name in list(self._transmitters):
            transmitter = self._transmitters[name]
            reports += self._fallback(transmitter, now_ms)
            if now_ms - transmitter["last"] >= 60_000:
                del self._transmitters[name]
        return reports

    def _add(self, frame: dict) -> list[Report]:
        messages = _messages(frame["payload"])
        if not messages:
            return []
        name = frame["address_key"]
        transmitter = self._transmitters.get(name)
        if transmitter is None:
            transmitter = {"address_key": name, "first": frame["t"], "last": frame["t"], "ids": {}, "key": None,
                           "key_is_address": False, "waiting": [], "seen": {}, "operator_id": None}
            self._transmitters[name] = transmitter
        transmitter["last"] = max(transmitter["last"], frame["t"])
        is_pack = (frame["payload"][0] >> 4) == PACK
        dedupe_key = (PACK, None) if is_pack else (messages[0]["type"], messages[0].get("subtype"))
        blob = frame["payload"] if is_pack else messages[0]["bytes"]
        seen = transmitter["seen"].get(dedupe_key)
        if seen and seen["counter"] == frame["counter"] and seen["bytes"] == blob and 0 <= frame["t"] - seen["t"] < DEDUPE_MS:
            return []
        transmitter["seen"][dedupe_key] = {"counter": frame["counter"], "bytes": blob, "t": frame["t"]}
        reports = self._fallback(transmitter, frame["t"])
        for message in messages:
            if message["type"] == BASIC and message.get("id"):
                transmitter["ids"][message["id_type"]] = message["id"]
                best = _best(transmitter["ids"])
                if best and best != transmitter["key"]:
                    transmitter["key"] = best
                    transmitter["key_is_address"] = False
                    reports += self._flush(transmitter)
            if transmitter["key"] is None:
                transmitter["waiting"].append((message, frame))
                locations = sum(1 for item, _frame in transmitter["waiting"] if item["type"] == LOCATION)
                while locations > QUEUE_LIMIT or len(transmitter["waiting"]) > QUEUE_LIMIT * 3:
                    dropped = transmitter["waiting"].pop(0)
                    if dropped[0]["type"] == LOCATION:
                        locations -= 1
            else:
                reports += self._waypoint(message, frame, transmitter)
        return reports

    def _fallback(self, transmitter: dict, now_ms: int) -> list[Report]:
        if transmitter["key"] is not None or now_ms - transmitter["first"] < IDENTITY_WAIT:
            return []
        transmitter["key"] = transmitter["address_key"]
        transmitter["key_is_address"] = True
        return self._flush(transmitter)

    def _flush(self, transmitter: dict) -> list[Report]:
        waiting = transmitter["waiting"]
        transmitter["waiting"] = []
        reports = []
        for message, frame in waiting:
            reports += self._waypoint(message, frame, transmitter)
        return reports

    def _waypoint(self, message: dict, frame: dict, transmitter: dict) -> list[Report]:
        # operator id applies from this message on, so an earlier system message in the same flush does not see it
        if message["type"] == OPERATOR and message.get("operator_id"):
            transmitter["operator_id"] = message["operator_id"]
        sender = transmitter["key"] or transmitter["address_key"]
        uas = None if transmitter["key_is_address"] else sender
        if message["type"] != LOCATION or message.get("lat") is None:
            if message["type"] == SYSTEM and message.get("op_lat") is not None:
                return self._operator(sender, uas, transmitter.get("operator_id"), message, frame["t"])
            return []
        t = frame["t"]
        if message.get("seconds") is not None:
            stamp = _position_time(message["seconds"], frame["t"])
            if abs(stamp - frame["t"]) <= 30_000:
                t = stamp
        speed = None if message.get("speed") is None else iround(message["speed"] * KNOTS_PER_MPS)
        heading = None if message.get("direction") is None else iround(message["direction"]) % 360
        alt = None if message.get("alt") is None else iround(message["alt"] * FEET_PER_METRE)
        return [Report(
            sender=sender, kind=5, feed="rid", t=t,
            lat=microdegrees(message["lat"]), lon=microdegrees(message["lon"]),
            alt=alt, speed=speed, heading=heading, label=uas or sender,
        )]

    def _operator(self, sender: str, uas: str | None, operator_id: str | None, message: dict, now_ms: int) -> list[Report]:
        lat = microdegrees(message["op_lat"])
        lon = microdegrees(message["op_lon"])
        previous = self._operators.get(sender)
        if previous is not None:
            if now_ms - previous["t"] < OPERATOR_INTERVAL and metres(previous["lat"], previous["lon"], lat, lon) < OPERATOR_DISTANCE:
                return []
        self._operators[sender] = {"t": now_ms, "lat": lat, "lon": lon}
        kind = {0: "Take-off point", 2: "Operator (fixed)"}.get(message.get("op_type"), "Operator")
        summary = " · ".join(part for part in (kind, operator_id, uas) if part)
        return [Report(
            sender=sender, kind=5, feed="rid", t=now_ms, label=uas or sender, flags=OPERATOR_SEEN,
            event={
                "type": 40, "subject": uas or sender, "summary": summary,
                "lat": lat, "lon": lon, "format": 3,
                "payload": {
                    "latitude": message["op_lat"], "longitude": message["op_lon"],
                    "altitude": message.get("op_alt"), "locationType": message.get("op_type"),
                    "uasId": uas, "operatorId": operator_id,
                },
            },
        )]


def parse_rid(line: str, arrival_ms: int, feed: RidFeed | None = None) -> list[Report]:
    return (feed or RidFeed())(line, arrival_ms)


def _frame(line: str, arrival_ms: int):
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return None
    if not isinstance(obj, dict) or obj.get("v") != 1:
        return None
    if isinstance(obj.get("hello"), dict):
        return "hello"
    data = obj.get("data")
    mac = obj.get("mac")
    if not isinstance(data, str) or not isinstance(mac, str) or not mac:
        return None
    payload = _hex(data)
    if not payload:
        return None
    src = obj.get("src")
    if src in ("bt4", "bt5"):
        transport = src
    elif src in ("beacon", "nan"):
        transport = src
    else:
        transport = "bt5" if (payload[0] >> 4) == PACK else "bt4"
    prefix = "wifi" if transport in ("beacon", "nan") else "bt"
    t = arrival_ms
    if isinstance(obj.get("t"), (int, float)) and not isinstance(obj.get("t"), bool):
        t = iround(float(obj["t"]) * 1000)
    counter = obj.get("ctr")
    if isinstance(counter, bool) or not isinstance(counter, int) or not 0 <= counter <= 255:
        counter = None
    return {"payload": payload, "address_key": f"{prefix}:{mac.upper()}", "t": t, "counter": counter}


def _messages(payload: bytes) -> list[dict]:
    if not payload:
        return []
    if payload[0] >> 4 == PACK:
        if len(payload) < 3 or payload[1] != MESSAGE or not 1 <= payload[2] <= 9:
            return []
        count = payload[2]
        if len(payload) < 3 + count * MESSAGE:
            return []
        per_type: dict[int, int] = {}
        messages = []
        for i in range(count):
            slice_ = payload[3 + i * MESSAGE:3 + (i + 1) * MESSAGE]
            kind = slice_[0] >> 4
            if kind > OPERATOR:
                return []
            per_type[kind] = per_type.get(kind, 0) + 1
            message = _message(slice_)
            if message is None:
                return []
            messages.append(message)
        limits = {BASIC: 2, AUTH: 16}
        if any(n > limits.get(kind, 1) for kind, n in per_type.items()):
            return []
        return messages
    if len(payload) < MESSAGE:
        return []
    message = _message(payload[:MESSAGE])
    return [message] if message else []


def _message(data: bytes):
    kind = data[0] >> 4
    if kind == LOCATION:
        flags = data[1]
        direction = data[2] + (180 if flags & 0x02 else 0)
        speed = (data[3] * 0.75 + 255 * 0.25) if flags & 0x01 else data[3] * 0.25
        climb = _i8(data[4]) * 0.5
        lat, lon = _position(_i32(data, 5), _i32(data, 9))
        stamp = _u16(data, 21)
        return {
            "type": LOCATION, "bytes": data, "lat": None if lat is None else lat, "lon": lon,
            "alt": _altitude(_u16(data, 15)),
            "speed": None if speed == 255 else speed,
            "direction": None if direction >= 360 else direction,
            "climb": None if climb == 63 else climb,
            "seconds": None if stamp == 0xFFFF or stamp > 36_000 else stamp / 10,
        }
    if kind == BASIC:
        id_type = data[1] >> 4
        ident = _identifier(data[2:22], id_type)
        return {"type": BASIC, "bytes": data, "subtype": id_type, "id_type": id_type, "id": ident}
    if kind == SYSTEM:
        lat, lon = _position(_i32(data, 2), _i32(data, 6))
        return {
            "type": SYSTEM, "bytes": data, "op_type": data[1] & 0x03,
            "op_lat": lat, "op_lon": lon, "op_alt": _altitude(_u16(data, 18)),
        }
    if kind == OPERATOR:
        return {"type": OPERATOR, "bytes": data, "operator_id": _text(data[2:22])}
    if kind in (AUTH, SELF_ID):
        return {"type": kind, "bytes": data, "subtype": data[1] & 0x0F if kind == AUTH else None}
    return None


def _best(ids: dict) -> str | None:
    for kind in (SERIAL, CAA, UTM, SESSION):
        if kind in ids and ids[kind]:
            return ids[kind]
    if not ids:
        return None
    kind = min(ids)
    return ids[kind] or None


def _identifier(raw: bytes, id_type: int):
    trimmed = bytes(raw).rstrip(b"\x00 ")
    # trailing only; the app drops both ends' zeros and spaces but keeps interior ones
    trimmed = bytes(reversed(bytes(reversed(raw)).lstrip(b"\x00 ")))
    if not trimmed:
        return None
    if id_type in (SERIAL, CAA) or all(32 <= b <= 126 for b in trimmed):
        return _text(raw)
    if id_type == UTM and len(raw) >= 16 and all(b == 0 for b in raw[16:]):
        hex_id = raw[:16].hex().upper()
        parts = [hex_id[:8], hex_id[8:12], hex_id[12:16], hex_id[16:20], hex_id[20:]]
        return "-".join(parts)
    return trimmed.hex().upper()


def _text(raw: bytes):
    content = bytes(raw).split(b"\x00", 1)[0]
    chars = []
    for byte in content:
        chars.append(chr(byte) if 32 <= byte <= 126 else "?")
    text = "".join(chars).rstrip(" ")
    return text or None


def _altitude(raw: int):
    """Half-metres above -1000 m. Zero means the field was not sent."""
    return None if raw == 0 else raw * 0.5 - 1000


def _position(lat: int, lon: int):
    if lat == 0 and lon == 0:
        return None, None
    latitude = lat / 10_000_000
    longitude = lon / 10_000_000
    if not -90 <= latitude <= 90 or not -180 <= longitude <= 180:
        return None, None
    return latitude, longitude


def _position_time(seconds: float, received_ms: int) -> int:
    now = received_ms / 1000
    hour = (now // 3600) * 3600
    candidates = [hour - 3600 + seconds, hour + seconds, hour + 3600 + seconds]
    return iround(min(candidates, key=lambda c: abs(c - now)) * 1000)


def _hex(text: str) -> bytes | None:
    if len(text) % 2:
        return None
    try:
        return bytes.fromhex(text)
    except ValueError:
        return None


def _u16(data: bytes, offset: int) -> int:
    return data[offset] | (data[offset + 1] << 8)


def _i32(data: bytes, offset: int) -> int:
    value = data[offset] | (data[offset + 1] << 8) | (data[offset + 2] << 16) | (data[offset + 3] << 24)
    if value >= 0x80000000:
        value -= 0x100000000
    return value


def _i8(value: int) -> int:
    return value - 256 if value >= 128 else value
