#
# APRS from KISS (port 8001), decoded the way ATCAprsDecoder and ATCAx25Frame do.
# A position is stored only when that decode would plot one. Altitude is feet
# (Mic-E's three base-91 digits are metres above -10,000; GGA in raw NMEA is metres).
#
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .codec import iround
from .recorder import Report

KILLED = 32
FEET_PER_METRE = 3.28084


@dataclass
class _Address:
    call: str
    ssid: str = ""
    used: bool = False

    @property
    def display(self) -> str:
        return self.call if not self.ssid else f"{self.call}-{self.ssid}"


@dataclass
class _Frame:
    source: _Address
    destination: _Address
    digipeaters: list[_Address]
    info: bytes


@dataclass
class _Packet:
    sender: str
    lat: float | None = None
    lon: float | None = None
    alt: int | None = None
    speed: int | None = None
    heading: int | None = None
    form: str | None = None
    killed: bool = False
    events: list = field(default_factory=list)
    items: list = field(default_factory=list)


def take_kiss(buffer: bytes) -> tuple[list[bytes], bytes]:
    """Complete KISS frames, unescaped, and the unclosed tail. The closing FEND stays: it may open the next."""
    frames = []
    data = buffer
    while data:
        start = data.find(b"\xc0")
        if start < 0:
            return frames, b""
        data = data[start + 1:]
        end = data.find(b"\xc0")
        if end < 0:
            return frames, b"\xc0" + data
        body = data[:end]
        data = data[end:]
        if body:
            frames.append(_unescape(body))
    return frames, data


def _unescape(data: bytes) -> bytes:
    out = bytearray()
    i = 0
    while i < len(data):
        byte = data[i]
        if byte == 0xDB and i + 1 < len(data):
            nxt = data[i + 1]
            if nxt == 0xDC:
                out.append(0xC0)
            elif nxt == 0xDD:
                out.append(0xDB)
            else:
                out.append(byte)
                out.append(nxt)
            i += 2
        else:
            out.append(byte)
            i += 1
    return bytes(out)


def parse_aprs_kiss(frame: bytes, arrival_ms: int) -> list[Report]:
    """One unescaped KISS frame, command byte included. Not a data frame: nothing."""
    if not frame or frame[0] & 0x0F != 0:
        return []
    ax = _ax25(frame[1:])
    if ax is None:
        return []
    return _reports(_decode(ax, 0), arrival_ms, _tnc2(ax))


def parse_aprs_tnc2(line, arrival_ms: int) -> list[Report]:
    """One TNC2 line, "SRC>DST,PATH:info". The same decoder a KISS frame uses."""
    raw = line.encode("utf-8") if isinstance(line, str) else bytes(line)
    raw = raw.strip(b"\r\n")
    ax = _tnc2_frame(raw)
    if ax is None:
        return []
    return _reports(_decode(ax, 0), arrival_ms, raw)


class AprsFeed:
    """The live feed: KISS frames, with the app's repeat and grid-square rules."""

    framing = "kiss"

    def __init__(self):
        self._precise: set[str] = set()
        self._status: dict[str, str] = {}
        self._messages: dict[tuple, int] = {}

    def __call__(self, frame: bytes, arrival_ms: int) -> list[Report]:
        reports = parse_aprs_kiss(frame, arrival_ms)
        kept = []
        for report in reports:
            if report.lat is not None and not getattr(report, "_grid", False):
                self._precise.add(report.sender)
            elif getattr(report, "_grid", False) and report.sender in self._precise:
                # a locator does not replace a position already plotted
                report.lat = None
                report.lon = None
                report.alt = None
            event = report.event
            if event and event.get("type") == 2:
                if self._status.get(report.sender) == event.get("summary"):
                    event = None
                else:
                    self._status[report.sender] = event.get("summary") or ""
            elif event and event.get("type") == 1:
                number = event.get("number")
                key = (event.get("subject"), event.get("peer"), event.get("summary"), number, event.get("kind"))
                window = 30_000 if not number else 30 * 60_000
                previous = self._messages.get(key)
                if previous is not None and 0 <= arrival_ms - previous < window:
                    event = None
                else:
                    self._messages[key] = arrival_ms
            if event is not None:
                event.pop("number", None)
                event.pop("kind", None)
            report.event = event
            if report.lat is None and event is None:
                continue
            kept.append(report)
        return kept


def _reports(packets: list[_Packet], arrival_ms: int, payload: bytes) -> list[Report]:
    out = []
    for packet in packets:
        events = list(packet.events)
        if not events:
            events = [None]
        for index, event in enumerate(events):
            if event is not None:
                event = dict(event)
                event["payload"] = payload
                event["format"] = 1
            lat = lon = alt = speed = heading = None
            grid = False
            if index == 0 and packet.lat is not None and packet.lon is not None:
                lat = _micro(packet.lat)
                lon = _micro(packet.lon)
                alt = packet.alt
                speed = packet.speed
                heading = packet.heading
                grid = packet.form == "grid"
            if lat is None and event is None:
                continue
            report = Report(
                sender=packet.sender, kind=2, feed="aprs", t=arrival_ms,
                lat=lat, lon=lon, alt=alt, speed=speed, heading=heading,
                label=packet.sender, flags=KILLED if packet.killed else 0, event=event,
            )
            report._grid = grid
            out.append(report)
        for item in packet.items:
            if item.lat is None or item.lon is None:
                continue
            report = Report(
                sender=item.sender, kind=2, feed="aprs", t=arrival_ms,
                lat=_micro(item.lat), lon=_micro(item.lon), alt=item.alt, speed=item.speed, heading=item.heading,
                label=item.sender, flags=KILLED if item.killed else 0,
            )
            report._grid = item.form == "grid"
            out.append(report)
    return out


def _micro(degrees: float) -> int:
    from .codec import microdegrees
    return microdegrees(degrees)


def _decode(frame: _Frame, depth: int) -> list[_Packet]:
    info = bytearray(frame.info)
    if not info:
        return []
    if info[0] == ord("}") and depth == 0:
        inner = _tnc2_frame(bytes(info[1:]))
        if inner is not None:
            return _decode(inner, 1)
    while info and info[-1] in (0x0D, 0x0A):
        info.pop()
    if not info:
        return []
    packet = _Packet(sender=frame.source.display)
    kind = _body(info, frame, packet)
    if kind == "invalid":
        packet.lat = packet.lon = None
    if packet.lat is None and not packet.events and not packet.items:
        return []
    return [packet]


def _body(info: bytearray, frame: _Frame, packet: _Packet) -> str:
    first = info[0]
    if first in (ord("!"), ord("=")):
        if len(info) > 1 and info[1] == ord("!"):
            _ultimeter(info, packet)
            return "weather"
        _position_report(info, 1, packet)
        return "position"
    if first in (ord("/"), ord("@")):
        _position_report(info, 8, packet)
        return "position"
    if first in (ord("`"), ord("'"), 0x1C, 0x1D):
        _mic_e(info, frame, packet)
        return "mic-e"
    if first == ord(";"):
        return _object(info, frame, packet)
    if first == ord(")"):
        return _item(info, 0, frame, packet, adopt=True)
    if first == ord("_"):
        _positionless_weather(info, packet)
        return "weather"
    if first in (ord("#"), ord("*")):
        packet.events.append({"type": 3, "subject": packet.sender, "summary": "Weather"})
        return "weather"
    if first == ord("$"):
        if info.startswith(b"$ULTW"):
            _ultimeter(info, packet)
        else:
            _raw_nmea(bytes(info), frame, packet)
        return "nmea"
    if first == ord(":"):
        _message(info, frame, packet)
        return "message"
    if first == ord("T") and len(info) > 1 and info[1] == ord("#"):
        # no comma and not the MIC form: the app marks it invalid and records no telemetry
        if bytes(info[2:]).startswith(b"MIC") or b"," in info[2:]:
            packet.events.append({"type": 4, "subject": packet.sender, "summary": _text(info)})
            return "telemetry"
        return "invalid"
    if first == ord(">"):
        _status(info, packet)
        return "status"
    if first == ord("["):
        _maidenhead(info, packet)
        return "position"
    bang = bytes(info[:40]).find(b"!")
    if bang >= 0 and _position(info, bang + 1) is not None:
        _position_report(info, bang + 1, packet)
        return "position"
    return "other"


def _ax25(data: bytes) -> _Frame | None:
    addresses = []
    index = 0
    last = False
    while not last:
        if index + 7 > len(data) or len(addresses) >= 10:
            return None
        call = []
        padded = False
        for byte in data[index:index + 6]:
            if byte & 0x01:
                return None
            char = byte >> 1
            if char == 0x20:
                padded = True
                continue
            if padded or not (0x30 <= char <= 0x39 or 0x41 <= char <= 0x5A):
                return None
            call.append(chr(char))
        if not call:
            return None
        ssid_byte = data[index + 6]
        last = ssid_byte & 0x01 == 1
        ssid = (ssid_byte >> 1) & 0x0F
        used = len(addresses) >= 2 and ssid_byte & 0x80 != 0
        addresses.append(_Address("".join(call), "" if ssid == 0 else str(ssid), used))
        index += 7
    if len(addresses) < 2 or index + 2 > len(data) or data[index] != 0x03 or data[index + 1] != 0xF0:
        return None
    return _Frame(addresses[1], addresses[0], addresses[2:], data[index + 2:])


def _tnc2_frame(data: bytes) -> _Frame | None:
    colon = data.find(b":")
    if colon < 0:
        return None
    header = data[:colon]
    if not header or any(b <= 0x20 or b >= 0x7F for b in header):
        return None
    text = header.decode("ascii")
    arrow = text.find(">")
    if arrow < 0:
        return None
    source = _address_text(text[:arrow])
    if source is None or source.used:
        return None
    fields = text[arrow + 1:].split(",")
    if not fields:
        return None
    destination = _address_text(fields[0])
    if destination is None or destination.used:
        return None
    hops = []
    for field_text in fields[1:]:
        hop = _address_text(field_text)
        if hop is None:
            return None
        hops.append(hop)
    last_used = None
    for i, hop in enumerate(hops):
        if hop.used:
            last_used = i
    if last_used is not None:
        for i in range(last_used):
            if not hops[i].used:
                hops[i] = _Address(hops[i].call, hops[i].ssid, True)
    return _Frame(source, destination, hops, data[colon + 1:])


def _address_text(text: str) -> _Address | None:
    used = text.endswith("*")
    if used:
        text = text[:-1]
    if not text or any(ord(c) <= 32 or c in ":>, " for c in text):
        return None
    if "-" in text[1:]:
        call, _, ssid = text.partition("-")
        if ssid.isdigit():
            ssid = "" if int(ssid) == 0 else str(int(ssid))
    else:
        call, ssid = text, ""
    if not call:
        return None
    return _Address(call, ssid, used)


def _tnc2(frame: _Frame) -> bytes:
    last = None
    for i, hop in enumerate(frame.digipeaters):
        if hop.used:
            last = i
    text = f"{frame.source.display}>{frame.destination.display}"
    for i, hop in enumerate(frame.digipeaters):
        text += "," + hop.display + ("*" if i == last else "")
    return text.encode("ascii") + b":" + frame.info


def _position_report(info: bytearray, start: int, packet: _Packet, object_name: str | None = None) -> None:
    fix = _position(info, start)
    if fix is None:
        packet.lat = packet.lon = None
        packet.form = "invalid"
        return
    lat, lon = fix["lat"], fix["lon"]
    alt = fix.get("alt")
    speed = heading = None
    rest = start + fix["length"]
    weather = None
    if fix["code"] == ord("_"):
        wind = (fix.get("raw_course"), fix.get("speed")) if fix["form"] == "compressed" else None
        weather, lat, lon = _weather(info, rest, wind, lat, lon)
    else:
        if fix["form"] == "compressed":
            speed = _knots(fix.get("speed"))
            heading = fix.get("course")
        else:
            rest = _data_extension(info, rest, fix["table"], fix["code"], packet)
            speed = packet.speed
            heading = packet.heading
            packet.speed = packet.heading = None
        if rest < len(info):
            lat, lon, comment_alt = _comment(info[rest:], lat, lon)
            if comment_alt is not None:
                alt = comment_alt
        elif object_name:
            lat, lon, comment_alt = _comment(b"", lat, lon)
            if comment_alt is not None:
                alt = comment_alt
    if weather is not None and weather.get("alt") is not None:
        alt = weather["alt"]
    if not _on_earth(lat, lon):
        packet.form = "invalid"
        return
    packet.lat, packet.lon, packet.alt = lat, lon, alt
    packet.speed, packet.heading = speed, heading
    packet.form = fix["form"]
    if weather is not None:
        packet.events.append({
            "type": 3, "subject": packet.sender, "summary": _weather_summary(weather),
            "lat": _micro(lat), "lon": _micro(lon),
        })


def _position(info: bytearray, start: int):
    if start >= len(info):
        return None
    if 48 <= info[start] <= 57:
        return _uncompressed(info, start)
    return _compressed(info, start)


def _uncompressed(info: bytearray, start: int):
    if len(info) < start + 19:
        return None
    lat = info[start:start + 8]
    lon = info[start + 9:start + 18]
    lat_digits = [6, 5, 3, 2]
    ambiguity = 0
    for i in lat_digits:
        if lat[i] == ord(" "):
            if ambiguity != lat_digits.index(i):
                return None
            ambiguity += 1
        elif ambiguity:
            break
    if not (_digit(lat[0]) and _digit(lat[1]) and lat[4] == ord(".")):
        return None
    for i in lat_digits[ambiguity:]:
        if not _digit(lat[i]):
            return None
    if lat[2] != ord(" ") and lat[2] > ord("5"):
        return None
    lon_digits = [7, 6, 4, 3]
    if not (_digit(lon[0]) and _digit(lon[1]) and _digit(lon[2]) and lon[5] == ord(".")):
        return None
    for i in lon_digits[ambiguity:]:
        if not _digit(lon[i]):
            return None
    for i in lon_digits[:ambiguity]:
        if not _digit(lon[i]) and lon[i] != ord(" "):
            return None
    if ambiguity != 4 and lon[3] > ord("5"):
        return None
    lat_sign = _hemisphere(lat[7], "N", "S")
    lon_sign = _hemisphere(lon[8], "E", "W")
    if lat_sign is None or lon_sign is None:
        return None
    half = [0.0, 0.05, 0.5, 5, 30][ambiguity] / 60
    latitude = (_deg_min(lat, 2, lat_digits[:ambiguity]) + half) * lat_sign
    longitude = (_deg_min(lon, 3, lon_digits[:ambiguity]) + half) * lon_sign
    if not _on_earth(latitude, longitude):
        return None
    return {"lat": latitude, "lon": longitude, "table": info[start + 8], "code": info[start + 18],
            "form": "uncompressed", "length": 19}


def _compressed(info: bytearray, start: int):
    has_cs = len(info) >= start + 13
    if not has_cs and len(info) != start + 10:
        return None
    table = info[start]
    if table == ord("/") or table == ord("\\") or 65 <= table <= 90:
        pass
    elif 97 <= table <= 106:
        table = table - 97 + 48
    else:
        return None
    y = _base91(info[start + 1:start + 5])
    x = _base91(info[start + 5:start + 9])
    if y is None or x is None:
        return None
    latitude = 90.0 - y / 380926.0
    longitude = -180.0 + x / 190463.0
    if not _on_earth(latitude, longitude):
        return None
    fix = {"lat": latitude, "lon": longitude, "table": table, "code": info[start + 9],
           "form": "compressed", "length": 13 if has_cs else 10}
    if not has_cs:
        return fix
    c_byte = info[start + 10]
    c = c_byte - 33
    s = info[start + 11] - 33
    t = info[start + 12] - 33
    if c_byte != ord(" ") and 0 <= c <= 90 and 0 <= s <= 90 and 0 <= t <= 93:
        if (t >> 3) & 0x03 == 0x02:
            # a GGA altitude, already in feet
            fix["alt"] = iround(math.pow(1.002, c * 91 + s))
        elif c <= 89 and c_byte != ord("{"):
            fix["raw_course"] = c * 4
            fix["course"] = None if c == 0 else (c * 4) % 360
            fix["speed"] = math.pow(1.08, s) - 1
    return fix


def _data_extension(info: bytearray, start: int, table: int, code: int, packet: _Packet) -> int:
    if len(info) < start + 7:
        return start
    e = info[start:start + 7]
    if e[3] == ord("/"):
        course = _course_field(e[0:3])
        speed = _course_field(e[4:7])
        if course is not None and speed is not None:
            packet.heading = course % 360 if course is not False and 1 <= course <= 360 else None
            packet.speed = None if speed is False else int(speed)
            return start + 7
    if e[0:3] in (b"PHG", b"RNG", b"DFS"):
        return start + 7
    return start


def _course_field(data: bytes):
    """An int, False when the field is deliberately blank, None when it isn't course/speed."""
    if all(b in (ord("."), ord(" "), ord("-")) for b in data):
        return False
    if not _digit(data[0]):
        return None
    n = 0
    for b in data:
        if not _digit(b):
            break
        n = n * 10 + b - 48
    return n


def _weather(info: bytearray, start: int, wind, lat, lon):
    w = {}
    i = start
    if wind is not None:
        w["dir"] = wind[0]
        w["speed"] = wind[1]
    if len(info) >= i + 7 and info[i + 3] == ord("/") and _weather_value(info, i, 3)[0] and _weather_value(info, i + 4, 3)[0]:
        direction, speed = _weather_value(info, i, 3)[1], _weather_value(info, i + 4, 3)[1]
        if direction is not None or "dir" not in w:
            w["dir"] = None if direction is None else int(direction)
        if speed is not None or "speed" not in w:
            w["speed"] = speed
        i += 7
    elif wind is None and i < len(info) and info[i] == ord("c"):
        present, direction = _weather_value(info, i + 1, 3)
        if present:
            w["dir"] = None if direction is None else int(direction)
            i += 4
            if i < len(info) and info[i] == ord("s"):
                present, speed = _weather_value(info, i + 1, 3)
                if present:
                    w["speed"] = speed
                    i += 4
    widths = {b"g": 3, b"t": 3, b"r": 3, b"p": 3, b"P": 3, b"h": 2, b"b": 5, b"s": 3, b"L": 3, b"l": 3}
    while i < len(info):
        letter = bytes([info[i]])
        width = widths.get(letter)
        if width is None:
            break
        present, value = _weather_value(info, i + 1, width)
        consumed = width
        if letter == b"h" and present and len(info) >= i + 4 and _digit(info[i + 3]):
            three = _digits(info[i + 1:i + 4])
            if three is not None and three <= 100 and (i + 4 == len(info) or bytes([info[i + 4]]) in widths):
                value = float(three)
                consumed = 3
        if not present:
            break
        if letter == b"g":
            w["gust"] = value
        elif letter == b"t":
            w["temp"] = value
        elif letter == b"r":
            w["rain"] = None if value is None else value / 100
        elif letter == b"p":
            w["rain24"] = None if value is None else value / 100
        elif letter == b"P":
            w["rain_day"] = None if value is None else value / 100
        elif letter == b"h":
            w["humidity"] = None if value is None else (100 if value == 0 else int(value))
        elif letter == b"b":
            w["pressure"] = None if value is None else value / 10
        i += 1 + consumed
    if i < len(info):
        lat, lon, alt = _comment(info[i:], lat, lon)
        if alt is not None:
            w["alt"] = alt
    return w, lat, lon


def _weather_value(info: bytearray, i: int, width: int):
    if len(info) < i + width:
        return False, None
    slice_ = info[i:i + width]
    if all(b == ord(".") for b in slice_) or all(b == ord(" ") for b in slice_) or all(b == ord("-") for b in slice_):
        return True, None
    if not all(_digit(b) or b in (ord("."), ord("-")) for b in slice_):
        return False, None
    try:
        return True, float(bytes(slice_))
    except ValueError:
        return False, None


def _positionless_weather(info: bytearray, packet: _Packet) -> None:
    if len(info) < 9:
        packet.form = "invalid"
        return
    weather, _lat, _lon = _weather(info, 9, None, None, None)
    packet.events.append({"type": 3, "subject": packet.sender, "summary": _weather_summary(weather)})


def _weather_summary(w: dict) -> str:
    parts = ["Weather"]
    if w.get("temp") is not None:
        parts.append(f"{iround(w['temp'])} °F")
    if w.get("speed") is not None:
        parts.append(_wind_text(w.get("speed"), w.get("dir")))
    if w.get("pressure") is not None:
        parts.append(f"{iround(w['pressure'])} hPa")
    if w.get("humidity") is not None:
        parts.append(f"{int(w['humidity'])} %")
    rain = w.get("rain")
    if rain is not None and rain > 0:
        parts.append(f"rain {rain:.2f} in")
    return " · ".join(parts)


def _wind_text(speed, direction) -> str:
    if speed < 0.5:
        return "Calm"
    text = f"{iround(speed)} mph"
    if direction is None:
        return text
    points = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"]
    point = points[iround((int(direction) % 360) / 45) % 8]
    return f"{text} {point}"


def _ultimeter(info: bytearray, packet: _Packet) -> None:
    packet.events.append({"type": 3, "subject": packet.sender, "summary": "Weather"})


def _comment(data, lat, lon):
    c = bytearray(data)
    i = 0
    while i + 4 < len(c):
        if c[i] == ord("!") and c[i + 4] == ord("!"):
            d, a, o = c[i + 1], c[i + 2], c[i + 3]
            upper = _upper(d) and d != ord("T") and _digit_or_space(a) and _digit_or_space(o)
            lower = _lower(d) and _base91_or_space(a) and _base91_or_space(o)
            if (upper or lower) and lat is not None and lon is not None:
                if upper:
                    if _digit(a):
                        lat += (a - 48) / 60_000 * (1 if lat >= 0 else -1)
                    if _digit(o):
                        lon += (o - 48) / 60_000 * (1 if lon >= 0 else -1)
                else:
                    if a != ord(" "):
                        lat += (a - 33) * 1.1 / 600_000 * (1 if lat >= 0 else -1)
                    if o != ord(" "):
                        lon += (o - 33) * 1.1 / 600_000 * (1 if lon >= 0 else -1)
                del c[i:i + 5]
                break
        i += 1
    alt = None
    i = 0
    while i + 8 < len(c):
        if c[i] == ord("/") and c[i + 1] == ord("A") and c[i + 2] == ord("="):
            feet = _digits(c[i + 3:i + 9])
            if feet is not None:
                alt = feet
                break
            if c[i + 3] == ord("-"):
                feet = _digits(c[i + 4:i + 9])
                if feet is not None:
                    alt = -feet
                    break
        i += 1
    return lat, lon, alt


def _mic_e(info: bytearray, frame: _Frame, packet: _Packet) -> None:
    dest = frame.destination.call.encode("ascii", "replace")
    if len(dest) != 6 or len(info) < 9:
        packet.form = "invalid"
        return
    digits = []
    ambiguous = []
    for i, c in enumerate(dest):
        if 48 <= c <= 57:
            digits.append(c - 48)
            ambiguous.append(False)
        elif 65 <= c <= 74:
            digits.append(c - 65)
            ambiguous.append(False)
        elif 80 <= c <= 89:
            digits.append(c - 80)
            ambiguous.append(False)
        elif c in (ord("K"), ord("L"), ord("Z")):
            digits.append(0)
            ambiguous.append(True)
        else:
            packet.form = "invalid"
            return
    ambiguity = 0
    for i in range(5, 1, -1):
        if not ambiguous[i]:
            break
        if ambiguity != 5 - i:
            break
        ambiguity += 1
    north = dest[3] >= ord("P")
    offset = dest[4] >= ord("P")
    west = dest[5] >= ord("P")
    half = [0.0, 0.05, 0.5, 5, 30][ambiguity]
    lat_deg = digits[0] * 10 + digits[1]
    lat_min = digits[2] * 10 + digits[3] + (digits[4] * 10 + digits[5]) / 100 + half
    if lat_deg > 90 or lat_min >= 60:
        packet.form = "invalid"
        return
    lat = (lat_deg + lat_min / 60) * (1 if north else -1)
    if any(b < 28 for b in info[1:7]):
        packet.form = "invalid"
        return
    lon_deg = info[1] - 28 + (100 if offset else 0)
    if 180 <= lon_deg <= 189:
        lon_deg -= 80
    elif 190 <= lon_deg <= 199:
        lon_deg -= 190
    lon_min = info[2] - 28
    if lon_min >= 60:
        lon_min -= 60
    lon_hun = info[3] - 28
    if lon_deg > 180 or lon_min >= 60 or lon_hun >= 100:
        packet.form = "invalid"
        return
    minutes = lon_min + lon_hun / 100
    if ambiguity == 1:
        minutes = math.floor(minutes * 10) / 10
    elif ambiguity == 2:
        minutes = math.floor(minutes)
    elif ambiguity == 3:
        minutes = math.floor(minutes / 10) * 10
    elif ambiguity == 4:
        minutes = 0
    lon = (lon_deg + (minutes + half) / 60) * (-1 if west else 1)
    if not _on_earth(lat, lon):
        packet.form = "invalid"
        return
    sp, dc, se = info[4] - 28, info[5] - 28, info[6] - 28
    speed = sp * 10 + dc // 10
    if speed >= 800:
        speed -= 800
    course = (dc % 10) * 100 + se
    if course >= 400:
        course -= 400
    status = bytearray(info[9:])
    if status and status[0] in (ord(" "), ord(">"), ord("]"), ord("`"), ord("'")):
        del status[0]
    alt = None
    if len(status) >= 4 and status[3] == ord("}") and _base91(status[0:3]) is not None:
        # three base-91 digits, metres above -10,000
        alt = iround((_base91(status[0:3]) - 10_000) * FEET_PER_METRE)
        del status[:4]
    lat, lon, comment_alt = _comment(status, lat, lon)
    if comment_alt is not None:
        alt = comment_alt
    packet.lat, packet.lon = lat, lon
    packet.alt = alt
    packet.speed = int(speed)
    packet.heading = course % 360 if 1 <= course <= 360 else None
    packet.form = "mic-e"


def _object(info: bytearray, frame: _Frame, packet: _Packet) -> str:
    if len(info) < 18:
        packet.form = "invalid"
        return "invalid"
    name = bytearray(info[1:10])
    while name and name[-1] == ord(" "):
        name.pop()
    if not name:
        packet.form = "invalid"
        return "invalid"
    packet.sender = _text(name)
    if info[10] == ord("_"):
        packet.killed = True
    _position_report(info, 18, packet, packet.sender)
    return "object"


def _item(info: bytearray, start: int, frame: _Frame, packet: _Packet, adopt: bool) -> str:
    name_start = start + 1
    marks = [i for i in range(name_start, min(len(info), name_start + 10)) if info[i] in (ord("!"), ord("_"))]
    end = next((i for i in marks if i - name_start >= 3 and _position(info, i + 1) is not None), None)
    if end is None and marks:
        end = marks[0]
    if end is None or end <= name_start:
        if adopt:
            packet.form = "invalid"
        return "invalid"
    name = _text(info[name_start:end])
    killed = info[end] == ord("_")
    if adopt:
        packet.sender = name
        packet.killed = killed
        _position_report(info, end + 1, packet, name)
        return "item"
    item = _Packet(sender=name, killed=killed)
    _position_report(info, end + 1, item, name)
    if item.lat is not None and item.form != "invalid":
        packet.items.append(item)
    return "item"


def _message(info: bytearray, frame: _Frame, packet: _Packet) -> None:
    if len(info) < 11 or info[10] != ord(":"):
        packet.form = "invalid"
        return
    addressee = _text(info[1:10]).strip()
    if not addressee:
        packet.form = "invalid"
        return
    body = _text(info[11:])
    for prefix in ("PARM.", "UNIT.", "EQNS.", "BITS."):
        if body.startswith(prefix):
            packet.sender = addressee
            peer = None if frame.source.display == addressee else frame.source.display
            packet.events.append({"type": 4, "subject": addressee, "peer": peer, "summary": body})
            return
    for prefix, label in (("ack", "ack"), ("rej", "reject")):
        if body.startswith(prefix):
            rest = body[3:].strip()
            number = rest.split("}", 1)[0]
            if 1 <= len(number) <= 5 and number.isascii() and number.isalnum():
                packet.events.append({
                    "type": 1, "subject": frame.source.display, "peer": addressee,
                    "summary": f"{label} {number}", "number": number, "kind": label,
                })
                return
    number = None
    text = body
    if "{" in body:
        brace = body.rfind("{")
        tail = body[brace + 1:]
        parts = tail.split("}", 1)
        n = parts[0]
        ack = parts[1] if len(parts) > 1 else None
        def is_number(s):
            return len(s) <= 5 and s.isascii() and s.isalnum()
        if 1 <= len(n) <= 5 and is_number(n) and (ack is None or is_number(ack)):
            number = n
            text = body[:brace]
    if info[11:12] == b")":
        item_info = bytearray(info[11:])
        cut = item_info.find(ord("{"))
        if cut >= 0:
            item_info = item_info[:cut]
        _item(item_info, 0, frame, packet, adopt=False)
    packet.events.append({
        "type": 1, "subject": frame.source.display, "peer": addressee, "summary": text,
        "number": number, "kind": "message",
    })


def _status(info: bytearray, packet: _Packet) -> None:
    body = bytearray(info[1:])
    if len(body) >= 7 and all(_digit(b) for b in body[:6]) and body[6] == ord("z"):
        del body[:7]
    else:
        grid = _grid(body)
        # a six-character locator with no symbol between it and the text; four characters need the symbol
        if grid and grid[1] == 6 and (len(body) == 6 or body[6] == ord(" ")):
            loc = _grid_location(grid[0])
            if loc:
                packet.lat, packet.lon = loc
                packet.form = "grid"
            del body[:6]
        elif grid and len(body) >= grid[1] + 2 and _symbol_table(body[grid[1]]):
            loc = _grid_location(grid[0])
            if loc:
                packet.lat, packet.lon = loc
                packet.form = "grid"
            del body[:grid[1] + 2]
            if body[:1] == b" ":
                del body[:1]
    if len(body) >= 3 and body[-3] == ord("^"):
        h, p = body[-2], body[-1]
        beam = (h - 48) * 10 if _digit(h) else ((h - 65) * 10 + 100 if _upper(h) else None)
        if beam is not None and ord("1") <= p <= ord("K"):
            del body[-3:]
    status = _text(body).strip(" \t")
    if status:
        event = {"type": 2, "subject": packet.sender, "summary": status}
        if packet.lat is not None and packet.lon is not None:
            event["lat"] = _micro(packet.lat)
            event["lon"] = _micro(packet.lon)
        packet.events.append(event)


def _maidenhead(info: bytearray, packet: _Packet) -> None:
    body = info[1:]
    grid = _grid(body)
    if not grid or len(body) <= grid[1] or body[grid[1]] != ord("]"):
        packet.form = "invalid"
        return
    loc = _grid_location(grid[0])
    if loc is None:
        packet.form = "invalid"
        return
    packet.lat, packet.lon = loc
    packet.form = "grid"


def _raw_nmea(info: bytes, frame: _Frame, packet: _Packet) -> None:
    line = _text(info)
    if not line.startswith("$"):
        return
    star = line.rfind("*")
    if star < 0:
        body, checksum = line[1:], None
    else:
        body, checksum = line[1:star], line[star + 1:star + 3]
    value = 0
    for byte in body.encode("utf-8"):
        value ^= byte
    if checksum is not None:
        try:
            if int(checksum, 16) != value:
                return
        except ValueError:
            return
    fields = body.split(",")
    if not fields:
        return
    suffix = fields[0][-3:]
    f = fields[1:]

    def field(i):
        return f[i] if i < len(f) else ""

    if suffix == "RMC":
        loc = _nmea_location(field(2), field(3), field(4), field(5))
        if field(1) == "A" and loc:
            packet.lat, packet.lon = loc
            packet.form = "nmea"
            packet.speed = _optional_int(field(6))
            course = _optional_float(field(7))
            packet.heading = None if course is None or course <= 0 else iround(course) % 360
    elif suffix == "GGA":
        loc = _nmea_location(field(1), field(2), field(3), field(4))
        if (int(field(5)) if field(5).isdigit() else 0) > 0 and loc:
            packet.lat, packet.lon = loc
            packet.form = "nmea"
            alt = _optional_float(field(8))
            if alt is not None:
                packet.alt = iround(alt * FEET_PER_METRE)
    elif suffix == "GLL":
        loc = _nmea_location(field(0), field(1), field(2), field(3))
        if (not field(5) or field(5) == "A") and loc:
            packet.lat, packet.lon = loc
            packet.form = "nmea"
    elif suffix == "WPL":
        loc = _nmea_location(field(0), field(1), field(2), field(3))
        if loc and field(4):
            packet.items.append(_Packet(sender=field(4), lat=loc[0], lon=loc[1], form="nmea"))


def _nmea_location(lat, lat_hem, lon, lon_hem):
    try:
        lat_v = float(lat)
        lon_v = float(lon)
    except ValueError:
        return None
    latitude = math.floor(lat_v / 100) + (lat_v % 100) / 60
    longitude = math.floor(lon_v / 100) + (lon_v % 100) / 60
    if lat_hem.upper() == "S":
        latitude = -latitude
    if lon_hem.upper() == "W":
        longitude = -longitude
    if not _on_earth(latitude, longitude):
        return None
    return latitude, longitude


def _grid(data) -> tuple[str, int] | None:
    b = bytes(data[:6])
    def field(c):
        return (65 <= c <= 82) or (97 <= c <= 114)
    def sub(c):
        return (65 <= c <= 88) or (97 <= c <= 120)
    if len(b) < 4 or not (field(b[0]) and field(b[1]) and _digit(b[2]) and _digit(b[3])):
        return None
    square = (chr(b[0]) + chr(b[1])).upper() + chr(b[2]) + chr(b[3])
    if len(b) >= 6 and sub(b[4]) and sub(b[5]):
        return square + (chr(b[4]) + chr(b[5])).lower(), 6
    return square, 4


def _grid_location(grid: str):
    b = grid.upper().encode("ascii")
    if len(b) not in (4, 6):
        return None
    lon = (b[0] - 65) * 20 - 180 + (b[2] - 48) * 2
    lat = (b[1] - 65) * 10 - 90 + (b[3] - 48)
    if len(b) == 6:
        lon += (b[4] - 65) * 2 / 24 + 1 / 24
        lat += (b[5] - 65) / 24 + 1 / 48
    else:
        lon += 1
        lat += 0.5
    return lat, lon


def _deg_min(data: bytes, degree_digits: int, ambiguous: list[int]) -> float:
    degrees = 0.0
    for i in range(degree_digits):
        degrees = degrees * 10 + (data[i] - 48)
    def digit(i):
        return 0 if i in ambiguous or not _digit(data[i]) else data[i] - 48
    m = degree_digits
    minutes = digit(m) * 10 + digit(m + 1) + digit(m + 3) / 10 + digit(m + 4) / 100
    return degrees + minutes / 60


def _hemisphere(byte: int, pos: str, neg: str):
    if byte in (ord(pos), ord(pos.lower())):
        return 1
    if byte in (ord(neg), ord(neg.lower())):
        return -1
    return None


def _base91(data) -> int | None:
    value = 0
    for b in data:
        if not 33 <= b <= 123:
            return None
        value = value * 91 + b - 33
    return value


def _digits(data) -> int | None:
    if not data:
        return None
    value = 0
    for b in data:
        if not _digit(b):
            return None
        value = value * 10 + b - 48
    return value


def _text(data) -> str:
    raw = bytes(data)
    try:
        string = raw.decode("utf-8")
    except UnicodeDecodeError:
        string = raw.decode("latin-1")
    out = []
    for char in string:
        n = ord(char)
        out.append(f"<0x{n:02x}>" if n < 32 or n == 127 else char)
    return "".join(out)


def _digit(b: int) -> bool:
    return 48 <= b <= 57


def _upper(b: int) -> bool:
    return 65 <= b <= 90


def _lower(b: int) -> bool:
    return 97 <= b <= 122


def _digit_or_space(b: int) -> bool:
    return _digit(b) or b == ord(" ")


def _base91_or_space(b: int) -> bool:
    return 33 <= b <= 123 or b == ord(" ")


def _symbol_table(b: int) -> bool:
    return b in (ord("/"), ord("\\")) or _upper(b) or _digit(b)


def _on_earth(lat, lon) -> bool:
    return lat is not None and lon is not None and abs(lat) <= 90 and abs(lon) <= 180


def _knots(speed):
    return None if speed is None else iround(speed)


def _optional_int(text: str):
    try:
        return iround(float(text))
    except ValueError:
        return None


def _optional_float(text: str):
    try:
        return float(text)
    except ValueError:
        return None
