#
# History's position chunks (ATCHistoryCodec): format byte 1, then each point in time order.
#
from __future__ import annotations

import math
from dataclasses import dataclass

METRES_PER_DEGREE = 111_195.0
MASK64 = (1 << 64) - 1


@dataclass(frozen=True)
class Point:
    t: int
    lat: int
    lon: int
    alt: int | None = None
    speed: int | None = None
    heading: int | None = None
    relayed: bool = False
    adsc: bool = False


@dataclass(frozen=True)
class Chunk:
    t_start: int
    t_end: int
    count: int
    lat_min: int
    lat_max: int
    lon_min: int
    lon_max: int
    alt_min: int | None
    alt_max: int | None
    points: bytes


def iround(value: float) -> int:
    """Half away from zero, as Swift's FloatingPoint.rounded()."""
    if value >= 0:
        return int(math.floor(value + 0.5))
    return int(math.ceil(value - 0.5))


def int32(value: int) -> int:
    value &= 0xFFFFFFFF
    if value >= 0x80000000:
        value -= 0x100000000
    return value


def to_int64(value: int) -> int:
    value &= MASK64
    if value >= (1 << 63):
        value -= 1 << 64
    return value


def microdegrees(degrees: float) -> int:
    return int32(iround(degrees * 1e6))


def metres(lat0: int, lon0: int, lat1: int, lon1: int) -> float:
    y = (lat1 - lat0) * 1e-6 * METRES_PER_DEGREE
    x = (lon1 - lon0) * 1e-6 * METRES_PER_DEGREE * math.cos(lat0 * 1e-6 * math.pi / 180)
    return math.sqrt(x * x + y * y)


def put_varint(out: bytearray, value: int) -> None:
    value &= MASK64
    while value >= 0x80:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)


def put_zigzag(out: bytearray, value: int) -> None:
    # (n << 1) ^ (n >> 63) as an unsigned 64-bit value.
    n = to_int64(value)
    put_varint(out, ((n << 1) ^ (n >> 63)) & MASK64)


def get_varint(data: bytes, i: int) -> tuple[int, int] | None:
    result = 0
    shift = 0
    while i < len(data) and shift < 64:
        byte = data[i]
        i += 1
        result |= (byte & 0x7F) << shift
        result &= MASK64
        if byte < 0x80:
            return result, i
        shift += 7
    return None


def get_zigzag(data: bytes, i: int) -> tuple[int, int] | None:
    got = get_varint(data, i)
    if got is None:
        return None
    u, i = got
    v = u >> 1
    if u & 1:
        v ^= MASK64
    return to_int64(v), i


def encode(points: list[Point]) -> Chunk:
    """One chunk. Never sets 0x40 and never writes an extras blob."""
    if not points:
        raise ValueError("a chunk has at least one position")
    lat_min = min(p.lat for p in points)
    lat_max = max(p.lat for p in points)
    lon_min = min(p.lon for p in points)
    lon_max = max(p.lon for p in points)
    alts = [p.alt for p in points if p.alt is not None]
    alt_min = min(alts) if alts else None
    alt_max = max(alts) if alts else None
    out = bytearray([1])
    prev_t = points[0].t
    prev_lat = lat_min
    prev_lon = lon_min
    prev_alt: int | None = None
    prev_speed: int | None = None
    prev_heading: int | None = None
    for index, p in enumerate(points):
        put_varint(out, max(0, p.t - prev_t))
        put_zigzag(out, int(p.lat) - int(prev_lat))
        put_zigzag(out, int(p.lon) - int(prev_lon))
        flags = 0
        if p.alt is not None:
            if p.alt != prev_alt:
                flags |= 0x01
        elif prev_alt is not None or index == 0:
            flags |= 0x08
        resets = (p.speed is None and prev_speed is not None) or (p.heading is None and prev_heading is not None)
        if resets:
            flags |= 0x80
        if p.speed is not None and (resets or p.speed != prev_speed):
            flags |= 0x02
        if p.heading is not None and (resets or p.heading != prev_heading):
            flags |= 0x04
        if p.relayed:
            flags |= 0x10
        if p.adsc:
            flags |= 0x20
        out.append(flags)
        if flags & 0x01 and p.alt is not None:
            put_zigzag(out, int(p.alt) - int(prev_alt or 0))
            prev_alt = p.alt
        if flags & 0x08:
            prev_alt = None
        if flags & 0x80:
            prev_speed = None
            prev_heading = None
        if flags & 0x02 and p.speed is not None:
            put_varint(out, max(0, p.speed))
            prev_speed = p.speed
        if flags & 0x04 and p.heading is not None:
            put_varint(out, max(0, p.heading))
            prev_heading = p.heading
        prev_t = p.t
        prev_lat = p.lat
        prev_lon = p.lon
    return Chunk(
        t_start=points[0].t,
        t_end=points[-1].t,
        count=len(points),
        lat_min=lat_min,
        lat_max=lat_max,
        lon_min=lon_min,
        lon_max=lon_max,
        alt_min=alt_min,
        alt_max=alt_max,
        points=bytes(out),
    )


def decode(blob: bytes, t_start: int, lat_min: int, lon_min: int) -> list[Point]:
    """Positions before the first damaged byte. Extras are not stored by this writer."""
    if not blob or blob[0] != 1:
        return []
    out: list[Point] = []
    i = 1
    t = t_start
    lat = lat_min
    lon = lon_min
    alt: int | None = None
    speed: int | None = None
    heading: int | None = None
    while i < len(blob):
        got = get_varint(blob, i)
        if got is None:
            break
        dt, i = got
        got = get_zigzag(blob, i)
        if got is None:
            break
        dlat, i = got
        got = get_zigzag(blob, i)
        if got is None or i >= len(blob):
            break
        dlon, i = got
        t += dt
        lat += dlat
        lon += dlon
        flags = blob[i]
        i += 1
        if flags & 0x01:
            got = get_zigzag(blob, i)
            if got is None:
                break
            dalt, i = got
            alt = int32(int(alt or 0) + dalt)
        if flags & 0x08:
            alt = None
        if flags & 0x80:
            speed = None
            heading = None
        if flags & 0x02:
            got = get_varint(blob, i)
            if got is None:
                break
            speed, i = got
            speed = int32(speed)
        if flags & 0x04:
            got = get_varint(blob, i)
            if got is None:
                break
            heading, i = got
            heading = int32(heading)
        out.append(Point(
            t=t,
            lat=int32(lat),
            lon=int32(lon),
            alt=alt,
            speed=speed,
            heading=heading,
            relayed=bool(flags & 0x10),
            adsc=bool(flags & 0x20),
        ))
    return out
