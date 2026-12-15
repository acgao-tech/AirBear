#
# ACARS (port 15550) and VDL2 (port 15555). ADS-C altitude is already feet.
# The aircraft is its ICAO address when the frame or an earlier frame of the same
# registration names one. Registration-to-address arithmetic is not applied: without
# an address the stable id is the registration, then the flight.
#
from __future__ import annotations

import json
import math

from .codec import iround, microdegrees
from .recorder import Report

_REPORTS = {"basic_report", "emerg_basic_report", "lat_dev_change_event", "vspd_chg_event", "alt_range_event", "wpt_change_event"}


class Datalink:
    """Shared registration memory, so a VDL2 address is used for a later ACARS line."""

    def __init__(self):
        self.learned: dict[str, str] = {}

    def acars(self, line: str, arrival_ms: int) -> list[Report]:
        return _acars(line, arrival_ms, self)

    def vdl2(self, line: str, arrival_ms: int) -> list[Report]:
        return _vdl2(line, arrival_ms, self)


def parse_acars(line: str, arrival_ms: int, memory: Datalink | None = None) -> list[Report]:
    return _acars(line, arrival_ms, memory or Datalink())


def parse_vdl2(line: str, arrival_ms: int, memory: Datalink | None = None) -> list[Report]:
    return _vdl2(line, arrival_ms, memory or Datalink())


def _acars(line: str, arrival_ms: int, memory: Datalink) -> list[Report]:
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return []
    if not isinstance(obj, dict) or not _is_acars(obj):
        return []
    received = _millis(obj.get("timestamp"), arrival_ms)
    registration = _registration(obj.get("tail"))
    flight = _clean(obj.get("flight"))
    text = obj.get("text") if isinstance(obj.get("text"), str) else None
    label = obj.get("label") if isinstance(obj.get("label"), str) else None
    sublabel = obj.get("sublabel") if isinstance(obj.get("sublabel"), str) else None
    adsc = _find(obj.get("libacars"), "adsc")
    report = _adsc(adsc) if isinstance(adsc, dict) else None
    if report and report.get("registration") and not registration:
        registration = report["registration"]
    _learn(memory, None, registration)
    sender = _match(None, report, registration, memory)
    return _reports(sender, registration, flight, None, received, text, label, sublabel, None, report, line, "acars", 10)


def _vdl2(line: str, arrival_ms: int, memory: Datalink) -> list[Report]:
    try:
        obj = json.loads(line)
    except json.JSONDecodeError:
        return []
    vdl2 = obj.get("vdl2") if isinstance(obj, dict) else None
    if not isinstance(vdl2, dict):
        return []
    received = arrival_ms
    clock = vdl2.get("t")
    if isinstance(clock, dict) and isinstance(clock.get("sec"), (int, float)) and not isinstance(clock.get("sec"), bool):
        usec = clock.get("usec") if isinstance(clock.get("usec"), (int, float)) and not isinstance(clock.get("usec"), bool) else 0
        received = iround((float(clock["sec"]) + float(usec) / 1_000_000) * 1000)
    avlc = vdl2.get("avlc") if isinstance(vdl2.get("avlc"), dict) else {}
    aircraft = _aircraft_address(avlc.get("src")) or _aircraft_address(avlc.get("dst"))
    ground = _address(avlc.get("src")) or _address(avlc.get("dst"))
    acars = avlc.get("acars") if isinstance(avlc.get("acars"), dict) else None
    text = label = sublabel = flight = registration = None
    report = None
    layers = []
    if acars is not None:
        registration = _registration(acars.get("reg"))
        flight = _clean(acars.get("flight"))
        text = acars.get("msg_text") if isinstance(acars.get("msg_text"), str) else None
        label = acars.get("label") if isinstance(acars.get("label"), str) else None
        sublabel = acars.get("sublabel") if isinstance(acars.get("sublabel"), str) else None
        adsc = _find(acars, "adsc")
        report = _adsc(adsc) if isinstance(adsc, dict) else None
        if report and report.get("registration") and not registration:
            registration = report["registration"]
    else:
        layers = [key for key in ("xid", "x25", "clnp", "cotp", "cpdlc", "context_mgmt") if key in avlc or _find(avlc, key) is not None]
    _learn(memory, aircraft, registration)
    sender = _match(aircraft, report, registration, memory)
    return _reports(sender, registration, flight, ground, received, text, label, sublabel, layers, report, line, "vdl2", 11)


def _reports(sender, registration, flight, ground, received, text, label, sublabel, layers, report, line, feed, event_type):
    stable = sender or registration or flight or ground
    if not stable:
        return []
    kind = 1 if (sender or registration or flight) else 2
    who = sender or registration or flight or ground
    # the subject is the registration or flight when the message names one, else the address
    subject = registration or flight or who
    summary = _summary(text, label, sublabel, layers, report)
    event = {"type": event_type, "subject": subject, "peer": flight, "summary": summary, "payload": line, "format": 3}
    position = _position_report(report, who if sender or registration else None, received)
    if position is None:
        return [Report(sender=who, kind=kind, feed=feed, t=received, label=flight or registration or who, event=event)]
    pos_sender, pos_t, lat, lon, alt, speed, heading, callsign = position
    if pos_t == received:
        return [Report(
            sender=pos_sender, kind=1, feed=feed, t=received, lat=lat, lon=lon, alt=alt, speed=speed, heading=heading,
            adsc=True, label=callsign or registration or pos_sender, callsign=callsign, event=event,
        )]
    return [
        Report(
            sender=pos_sender, kind=1, feed=feed, t=pos_t, lat=lat, lon=lon, alt=alt, speed=speed, heading=heading,
            adsc=True, label=callsign or registration or pos_sender, callsign=callsign,
        ),
        Report(sender=who, kind=kind, feed=feed, t=received, label=flight or registration or who, event=event),
    ]


def _position_report(report, sender, received):
    """ADS-C position. sender is the hex or the registration; a flight number alone is not one."""
    if not report or not sender or not report.get("usable"):
        return None
    lat, lon = report["lat"], report["lon"]
    pos_t = received if report.get("seconds") is None else _report_time(report["seconds"], received)
    speed = None if report.get("speed") is None else iround(report["speed"])
    heading = report.get("heading")
    return sender, pos_t, microdegrees(lat), microdegrees(lon), report.get("alt"), speed, heading, report.get("callsign")


def _match(aircraft, report, registration, memory: Datalink):
    if aircraft:
        return aircraft
    if report and report.get("icao"):
        return report["icao"]
    if registration:
        learned = memory.learned.get(_key(registration))
        if learned:
            return learned
    return None


def _learn(memory: Datalink, aircraft, registration) -> None:
    if aircraft and registration:
        memory.learned[_key(registration)] = aircraft


def _adsc(node: dict):
    tags = node.get("tags")
    if not isinstance(tags, list):
        return None
    report = {"usable": False}
    found = False
    for tag in tags:
        if not isinstance(tag, dict) or len(tag) != 1:
            continue
        name, value = next(iter(tag.items()))
        if not isinstance(value, dict):
            value = {}
        if name in _REPORTS and not found:
            found = True
            report["kind"] = name
            lat, lon = _number(value.get("lat")), _number(value.get("lon"))
            report["lat"], report["lon"] = lat, lon
            alt = value.get("alt")
            if isinstance(alt, bool):
                alt = None
            elif isinstance(alt, float):
                alt = iround(alt)
            elif not isinstance(alt, int):
                alt = None
            report["alt"] = alt
            report["seconds"] = _number(value.get("ts_sec"))
            accuracy = _number(value.get("pos_accuracy_nm"))
            report["usable"] = lat is not None and lon is not None and abs(lat) <= 90 and abs(lon) <= 180 and (accuracy is None or accuracy >= 0)
        elif name == "earth_ref_data":
            report["speed"] = _number(value.get("gnd_spd_kts"))
            valid = value.get("true_trk_valid")
            track = _number(value.get("true_trk_deg"))
            if valid is not False and track is not None:
                report["heading"] = iround(track) % 360
        elif name == "flight_id":
            report["callsign"] = _clean(value.get("flight_id"))
        elif name == "airframe_id":
            report["icao"] = _icao_int(value.get("icao_id"))
    air = _registration(node.get("air_addr")) if isinstance(node.get("air_addr"), str) else None
    if air:
        report["registration"] = air
    return report


def _summary(text, label, sublabel, layers, report) -> str:
    # the decoded position, then the text: the raw ADS-C block is not the line a list shows
    snippet = None
    if report and report.get("lat") is not None and report.get("lon") is not None:
        altitude = f" at {report['alt']} ft" if report.get("alt") is not None else ""
        lost = "" if report.get("usable") else " (navigation lost)"
        snippet = f"Position {report['lat']:.2f}, {report['lon']:.2f}{altitude}{lost}"
    elif isinstance(text, str):
        for part in text.splitlines():
            part = part.strip()
            if part:
                snippet = part
                break
    if snippet is None and layers:
        names = {"xid": "XID", "x25": "X.25", "clnp": "CLNP", "cotp": "COTP", "cpdlc": "CPDLC", "context_mgmt": "CM"}
        snippet = " · ".join(names.get(layer, layer) for layer in layers)
    badge = " · ".join(part for part in (label, sublabel) if part)
    if badge and snippet:
        return f"{badge} · {snippet}"
    return snippet or badge or "No text"


def _is_acars(obj: dict) -> bool:
    app = obj.get("app")
    name = app.get("name") if isinstance(app, dict) else None
    if isinstance(name, str) and name.lower() == "acarsdec":
        return True
    return "label" in obj and "mode" in obj


def _aircraft_address(node) -> str | None:
    if not isinstance(node, dict):
        return None
    kind = node.get("type")
    if not isinstance(kind, str) or not kind.lower().startswith("aircraft"):
        return None
    return _icao_text(node.get("addr"))


def _address(node) -> str | None:
    if not isinstance(node, dict):
        return None
    addr = node.get("addr")
    return addr.strip().upper() if isinstance(addr, str) and addr.strip() else None


def _icao_text(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) == 6 and all(c in "0123456789abcdefABCDEF" for c in text):
        return text.upper()
    return None


def _icao_int(value) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    number = int(value)
    if 0 <= number <= 0xFFFFFF:
        return f"{number:06X}"
    return None


def _registration(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip(". ").replace(" ", "")
    return text or None


def _clean(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text or None


def _key(registration: str) -> str:
    return "".join(c for c in registration.upper() if c.isalnum())


def _number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _millis(value, fallback: int) -> int:
    number = _number(value)
    return iround(number * 1000) if number is not None else fallback


def _report_time(seconds_past_hour: float, received_ms: int) -> int:
    """The report's seconds past the hour, in the hour nearest it was heard, never more than a minute after."""
    received = received_ms / 1000
    hour = math.floor(received / 3600) * 3600
    candidates = [hour - 3600 + seconds_past_hour, hour + seconds_past_hour, hour + 3600 + seconds_past_hour]
    eligible = [c for c in candidates if c - received <= 60]
    if not eligible:
        return received_ms
    return iround(min(eligible, key=lambda c: abs(c - received)) * 1000)


def _find(node, key):
    if isinstance(node, dict):
        if key in node:
            return node[key]
        for value in node.values():
            found = _find(value, key)
            if found is not None:
                return found
    elif isinstance(node, list):
        for value in node:
            found = _find(value, key)
            if found is not None:
                return found
    return None
