#
# Records what a feed hears into history's schema: the same gap, dead-reckoning and seal rules as ATCHistoryRecorder.
#
from __future__ import annotations

import base64
import json
import math
import os
import sqlite3
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field, replace

from .codec import METRES_PER_DEGREE, Point, encode, iround, metres
from .schema import VERSION, create, open_database

TEN_MINUTES = 600_000
HOUR = 3_600_000
DAY = 86_400_000
SIX_HOURS = 6 * HOUR
REFERENCE_OFFSET = 978_307_200  # Unix seconds of 2001-01-01, so updated = unix_seconds - this
PURGE_BATCH = 2_000
KEEP_DAYS = (0, 7, 30, 90, 365)
VOICE_DAYS = (0, 1, 7, 30)
# Codec 2 is IMA ADPCM blocks, the bytes ATCImaAdpcm.decode(blocks:) accepts: 84 bytes, 160 samples.
ADPCM_CODEC = 2
ADPCM_BLOCK = 84
DMR_CALL = 70
DMR_CALL_WINDOW = 5 * 60_000
RELAYED_ONLY = 8
ADSC_ONLY = 16
INTERNET = 64
RELOAD_ONLY = 2048

# feed -> (source type, display name). config_id is uuid5(DNS, "airbear.history." + feed).
FEEDS = {
    "adsb": ("adsbTcp", "ADS-B"),
    "nmea": ("nmeaTcp", "GPS"),
    "ais": ("aisTcp", "AIS"),
    "aprs": ("aprsTcp", "APRS"),
    "uat": ("uatTcp", "UAT"),
    "acars": ("acarsTcp", "ACARS"),
    "vdl2": ("vdl2Tcp", "VDL2"),
    "sonde": ("sondeTcp", "Radiosonde"),
    "dmr": ("dmrTcp", "DMR"),
    "rid": ("ridTcp", "Remote ID"),
}

# kind -> gap ms, whether a sighting ends at the next local midnight, seal interval.
RULES = {
    1: (10 * 60_000, False, TEN_MINUTES),
    2: (HOUR, True, HOUR),
    3: (HOUR, True, HOUR),
    4: (HOUR, True, HOUR),
    5: (5 * 60_000, False, TEN_MINUTES),
    6: (HOUR, False, TEN_MINUTES),
    7: (HOUR, True, HOUR),
    8: (15 * 60_000, False, TEN_MINUTES),
    9: (HOUR, True, HOUR),
}


def feed_config_id(feed: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, "airbear.history." + feed))


def seal_boundary(t: int, interval: int) -> int:
    """The chunk that owns a position at t ends at the next interval boundary, so none crosses one."""
    return (t // interval + 1) * interval


def next_local_midnight_ms(t_ms: int) -> int:
    sec = t_ms / 1000.0
    local = time.localtime(sec)
    start = time.mktime((local.tm_year, local.tm_mon, local.tm_mday, 0, 0, 0, 0, 0, -1))
    later = time.localtime(start + 26 * 3600)
    nxt = time.mktime((later.tm_year, later.tm_mon, later.tm_mday, 0, 0, 0, 0, 0, -1))
    return iround(nxt * 1000)


def position_rule(kind: int, internet: bool, adsc: bool) -> tuple:
    """('every',) or ('moved', metres, ms) or ('dr', metres, feet or None, ms)."""
    if kind == 1:
        return ("every",) if internet or adsc else ("dr", 25.0, 100, 30_000)
    if kind == 8:
        return ("dr", 25.0, 100, 30_000)
    if kind in (5, 6):
        return ("every",)
    if kind in (2, 9):
        return ("moved", 5.0, 30 * 60_000)
    if kind == 3:
        return ("dr", 25.0, None, 10 * 60_000)
    if kind == 7:
        return ("moved", 10.0, 5 * 60_000)
    if kind == 4:
        return ("moved", 10.0, 10 * 60_000)
    return ("every",)


def keeps(point: Point, last: Point | None, rule: tuple) -> bool:
    if last is None:
        return True
    dt = point.t - last.t
    kind = rule[0]
    if kind == "every":
        return dt != 0 or point.lat != last.lat or point.lon != last.lon
    if kind == "moved":
        _, limit, milliseconds = rule
        if dt >= milliseconds:
            return True
        return metres(last.lat, last.lon, point.lat, point.lon) >= limit
    _, limit, feet, milliseconds = rule
    if dt <= 0:
        return False
    if dt >= milliseconds:
        return True
    if feet is not None:
        if point.alt is not None and last.alt is not None and abs(int(point.alt) - int(last.alt)) >= feet:
            return True
        if (point.alt is None) != (last.alt is None):
            return True
    if last.speed is None or last.heading is None:
        return True
    distance = last.speed * 0.514444 * dt / 1000
    course = last.heading * math.pi / 180
    lat_radians = last.lat * 1e-6 * math.pi / 180
    predicted_lat = last.lat + math.cos(course) * distance / METRES_PER_DEGREE * 1e6
    predicted_lon = last.lon + math.sin(course) * distance / (METRES_PER_DEGREE * max(0.01, math.cos(lat_radians))) * 1e6
    y = (point.lat - predicted_lat) * 1e-6 * METRES_PER_DEGREE
    x = (point.lon - predicted_lon) * 1e-6 * METRES_PER_DEGREE * math.cos(point.lat * 1e-6 * math.pi / 180)
    return math.sqrt(x * x + y * y) > limit


@dataclass
class Report:
    sender: str
    kind: int
    feed: str
    t: int
    lat: int | None = None
    lon: int | None = None
    alt: int | None = None
    speed: int | None = None
    heading: int | None = None
    relayed: bool = False
    adsc: bool = False
    label: str | None = None
    detail: str | None = None
    callsign: str | None = None
    registration: str | None = None
    type_code: str | None = None
    category: str | None = None
    ground_speed: float | None = None
    track: float | None = None
    emergency: bool = False
    internet: bool = False
    flags: int = 0
    record: dict | None = None
    event: dict | None = None
    config_id: str | None = None
    source_type: str | None = None
    source_name: str | None = None
    host: str | None = None


@dataclass
class _Sighting:
    key: tuple
    kind: int
    feed: str
    config_id: str
    t_first: int
    t_last: int
    gap: int
    splits_daily: bool
    seal_interval: int
    day_end: int | None
    internet: bool = False
    positions: int = 0
    sealed_positions: int = 0
    reports: int = 0
    events: int = 0
    relayed_positions: int = 0
    adsc_positions: int = 0
    lat_min: int = 2**31 - 1
    lat_max: int = -2**31
    lon_min: int = 2**31 - 1
    lon_max: int = -2**31
    alt_min: int | None = None
    alt_max: int | None = None
    first_lat: int | None = None
    first_lon: int | None = None
    last_lat: int | None = None
    last_lon: int | None = None
    name: str | None = None
    detail: str | None = None
    callsign: str | None = None
    flags: int = 0
    db_id: int | None = None
    vehicle_id: int | None = None
    written: bool = False
    row_dirty: bool = True
    text_dirty: bool = True
    record_obj: dict | None = None
    record_dirty: bool = True
    record_signature: tuple | None = None
    last_kept: Point | None = None
    last_offered: Point | None = None
    waiting: Point | None = None
    unjournaled: list = field(default_factory=list)
    journaled: list = field(default_factory=list)
    last_minute: int = -1
    closed: bool = False
    reload_only: bool = False

    def ends(self, t: int) -> bool:
        if t - self.t_last > self.gap:
            return True
        if self.day_end is not None:
            return t >= self.day_end
        return t - self.t_first > DAY

    def row_flags(self) -> int:
        value = self.flags & ~(RELAYED_ONLY | ADSC_ONLY)
        if self.reload_only:
            value |= RELOAD_ONLY
        if self.positions > 0 and self.relayed_positions == self.positions:
            value |= RELAYED_ONLY
        if self.positions > 0 and self.adsc_positions == self.positions:
            value |= ADSC_ONLY
        return value


class Recorder:
    """The writer. report() takes one report with no socket; flush(now_ms) writes it."""

    def __init__(self, path: str, now_ms: int | None = None):
        self.path = path
        self.lock = threading.Lock()
        self.conn: sqlite3.Connection | None = None
        self.live: dict[tuple, _Sighting] = {}
        self.closing: list[_Sighting] = []
        self.vehicles: dict[tuple, int] = {}
        self.sources: dict[str, dict] = {}
        self.activity: dict[tuple, dict] = {}
        self.last_rolled = 0
        self.recording = True
        self.keep_days = 30
        self.voice_days = 7
        self.excluded_feeds: set[str] = set()
        self.excluded_configs: set[str] = set()
        self.feed_state: dict[str, str] = {}
        self._dirty_at: float | None = None
        self._open(now_ms if now_ms is not None else iround(time.time() * 1000))

    def close(self) -> None:
        with self.lock:
            if self.conn is not None:
                try:
                    self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:
                    pass
                self.conn.close()
                self.conn = None

    def due(self, mono: float | None = None) -> bool:
        """True about a second after the first report since the last flush."""
        with self.lock:
            if self._dirty_at is None:
                return False
            return (mono if mono is not None else time.monotonic()) - self._dirty_at >= 1.0

    def report(self, item: Report) -> bool:
        """Take one report into memory. False if it isn't usable."""
        with self.lock:
            if not self._take(item):
                return False
            if self._dirty_at is None:
                self._dirty_at = time.monotonic()
            return True

    def flush(self, now_ms: int | None = None) -> None:
        now = now_ms if now_ms is not None else iround(time.time() * 1000)
        with self.lock:
            try:
                self._flush(now)
            except sqlite3.Error as error:
                _log(f"history batch failed: {error}")
                return
            self._dirty_at = None

    def query(self, sql: str, args: list) -> list[list]:
        query = self.open_query(sql, args)
        try:
            rows, more = query.page()
            if more:
                raise ValueError("query requires pagination")
            return rows
        finally:
            query.close()

    def open_query(self, sql: str, args: list, *, typed: bool = False):
        from .api import encode_value, guard_sql

        reason = guard_sql(sql)
        if reason:
            raise ValueError(reason)
        with self.lock:
            assert self.conn is not None
            ro = sqlite3.connect(_ro_uri(self.path), uri=True, timeout=5, isolation_level=None)
        try:
            ro.execute("PRAGMA busy_timeout = 5000")
            ro.execute("PRAGMA query_only = ON")
            ro.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 8 * 1024 * 1024)
            return _Query(ro, sql, args, lambda value: encode_value(value, typed=typed))
        except Exception:
            ro.close()
            raise

    def settings(self) -> dict:
        with self.lock:
            return self._settings()

    def update_settings(self, recording=None, keep_days=None, voice_days=None, excluded_feeds=None, excluded_configs=None) -> str | None:
        """None on success, otherwise an error message. Invalid values change nothing."""
        if keep_days is not None and keep_days not in KEEP_DAYS:
            return "keepDays must be 0, 7, 30, 90 or 365"
        if voice_days is not None and voice_days not in VOICE_DAYS:
            return "voiceDays must be 0, 1, 7 or 30"
        if recording is not None and not isinstance(recording, bool):
            return "recording must be true or false"
        for values in (excluded_feeds, excluded_configs):
            if values is not None and (not isinstance(values, list) or
                                       any(not isinstance(value, str) for value in values)):
                return "invalid exclusions"
        with self.lock:
            changed = ((recording is not None and recording != self.recording) or
                       (excluded_feeds is not None and set(excluded_feeds) != self.excluded_feeds) or
                       (excluded_configs is not None and set(excluded_configs) != self.excluded_configs))
            if changed:
                for sighting in list(self.live.values()):
                    self._close(sighting)
            if recording is not None:
                self.recording = recording
                self._meta("history_recording", 1 if recording else 0)
            if keep_days is not None:
                self.keep_days = keep_days
                self._meta("history_keep_days", keep_days)
            if voice_days is not None:
                self.voice_days = voice_days
                self._meta("history_voice_days", voice_days)
            if excluded_feeds is not None:
                self.excluded_feeds = set(excluded_feeds)
                self._meta("history_excluded_feeds", json.dumps(sorted(self.excluded_feeds)))
            if excluded_configs is not None:
                self.excluded_configs = set(excluded_configs)
                self._meta("history_excluded_configs", json.dumps(sorted(self.excluded_configs)))
            return None

    def delete_all(self) -> None:
        """Data rows go; the schema, kinds, event types and meta stay."""
        with self.lock:
            self._clear_memory()
            assert self.conn is not None
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                for sql in (
                    "DELETE FROM track_chunk",
                    "DELETE FROM position_tail",
                    "DELETE FROM sighting_record",
                    "DELETE FROM audio",
                    "DELETE FROM event",
                    "DELETE FROM sighting",
                    "DELETE FROM vehicle",
                    "DELETE FROM source",
                    "DELETE FROM activity",
                    "DELETE FROM activity_hour",
                    "DELETE FROM raw_block",
                ):
                    self.conn.execute(sql)
                self._delete_all_text()
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
            self._load_sources()

    def store_dmr_voice(
        self, call: str, audio: bytes, *, source: str | None, t: int | None,
        peer: str | None = None, summary: str | None = None, payload: bytes | None = None,
    ) -> bool:
        """Keep `audio` (codec 2) with the call's event. The event port 4410 already recorded takes it;
        otherwise the event and the audio are written together. False when the blocks aren't a voice
        this build plays, or the call can't be identified (no event, and no radio to record one for)."""
        with self.lock:
            if not self._store_dmr_voice(call, audio, source, t, peer, summary, payload):
                return False
            if self._dirty_at is None:
                self._dirty_at = time.monotonic()
            return True

    def has_sighting(self) -> bool:
        with self.lock:
            return self._has_sighting()

    def privacy(self, sender: str, kind: int, action: str) -> None:
        """Apply an OGN privacy decision to stored and pending sightings."""
        if not sender or kind != 8 or action not in ("forget", "strip"):
            raise ValueError("privacy decision")
        key = (kind, sender)
        with self.lock:
            assert self.conn is not None
            sightings = [s for s in self._all_sightings() if s.key == key]
            vehicle = self.conn.execute("SELECT id FROM vehicle WHERE kind = ? AND sender = ?", key).fetchone()
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                if action == "forget" and vehicle is not None:
                    ids = "SELECT id FROM sighting WHERE vehicle_id = ?"
                    for table in ("track_chunk", "position_tail", "sighting_record"):
                        self.conn.execute(f"DELETE FROM {table} WHERE sighting_id IN ({ids})", vehicle)
                    self.conn.execute(f"DELETE FROM sighting_text WHERE rowid IN ({ids})", vehicle)
                    events = f"SELECT id FROM event WHERE sighting_id IN ({ids})"
                    self.conn.execute(f"DELETE FROM event_text WHERE rowid IN ({events})", vehicle)
                    self.conn.execute(f"DELETE FROM audio WHERE event_id IN ({events})", vehicle)
                    self.conn.execute(f"DELETE FROM event WHERE sighting_id IN ({ids})", vehicle)
                    self.conn.execute("DELETE FROM sighting WHERE vehicle_id = ?", vehicle)
                    self.conn.execute("DELETE FROM vehicle WHERE id = ?", vehicle)
                elif action == "strip" and vehicle is not None:
                    rows = self.conn.execute("SELECT s.id, r.record FROM sighting s LEFT JOIN sighting_record r ON r.sighting_id = s.id WHERE s.vehicle_id = ?", vehicle).fetchall()
                    for sighting_id, record in rows:
                        if record is not None:
                            try:
                                obj = json.loads(record)
                                _strip_glider(obj)
                                self.conn.execute("UPDATE sighting_record SET record = ? WHERE sighting_id = ?", (json.dumps(obj, separators=(",", ":")).encode(), sighting_id))
                            except (ValueError, TypeError):
                                self.conn.execute("DELETE FROM sighting_record WHERE sighting_id = ?", (sighting_id,))
                        self.conn.execute("UPDATE sighting SET name = NULL, detail = NULL, flags = flags | 256 WHERE id = ?", (sighting_id,))
                        self.conn.execute("DELETE FROM sighting_text WHERE rowid = ?", (sighting_id,))
                    self.conn.execute("UPDATE vehicle SET name = NULL WHERE id = ?", vehicle)
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise
            if action == "forget":
                self.live.pop(key, None)
                self.closing = [s for s in self.closing if s.key != key]
                self.vehicles.pop(key, None)
            else:
                for sighting in sightings:
                    sighting.name = sighting.detail = sighting.callsign = None
                    sighting.flags |= 256
                    if sighting.record_obj is not None:
                        _strip_glider(sighting.record_obj)
                        sighting.record_dirty = True
                    sighting.row_dirty = True
                    sighting.text_dirty = False

    def adopt(self, src: str, now_ms: int | None = None) -> str | None:
        """Replace the file with src. 'busy' if anything is recorded, 'schema' if it isn't version 5."""
        now = now_ms if now_ms is not None else iround(time.time() * 1000)
        with self.lock:
            if self._has_sighting():
                return "busy"
            check = _inspect(src)
            if check:
                return check
            assert self.conn is not None
            try:
                if self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]:
                    return "busy"
                fd, backup = tempfile.mkstemp(prefix="history-backup-", dir=os.path.dirname(self.path) or ".")
                os.close(fd)
                os.unlink(backup)
                os.link(self.path, backup)
            except (OSError, sqlite3.Error):
                return "invalid"
            self.conn.close()
            self.conn = None
            self._clear_memory()
            recovered = False
            try:
                _remove_sidecars(self.path)
                os.replace(src, self.path)
                self._open(now)
                recovered = True
            except Exception:
                if self.conn is not None:
                    self.conn.close()
                    self.conn = None
                self._clear_memory()
                _remove_sidecars(self.path)
                os.replace(backup, self.path)
                recovered = True
                self._open(now)
                return "invalid"
            finally:
                if recovered and os.path.exists(backup):
                    os.unlink(backup)
            return None

    def bytes_used(self) -> int:
        total = 0
        for suffix in ("", "-wal", "-shm"):
            try:
                total += os.path.getsize(self.path + suffix)
            except OSError:
                pass
        return total

    # MARK: open

    def _open(self, now: int) -> None:
        self.conn = open_database(self.path, now)
        self._load_settings()
        self._load_sources()
        self._load_rollup(now)
        self._resume(now)

    def _load_settings(self) -> None:
        self.recording = self._meta_int("history_recording", 1) != 0
        self.keep_days = self._meta_int("history_keep_days", 30)
        self.voice_days = self._meta_int("history_voice_days", 7)
        self.excluded_feeds = self._meta_strings("history_excluded_feeds")
        self.excluded_configs = self._meta_strings("history_excluded_configs")

    def _meta_strings(self, key: str) -> set[str]:
        assert self.conn is not None
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?1", (key,)).fetchone()
        try:
            values = json.loads(row[0]) if row else []
            return {value for value in values if isinstance(value, str)} if isinstance(values, list) else set()
        except (TypeError, ValueError):
            return set()

    def _meta_int(self, key: str, default: int) -> int:
        assert self.conn is not None
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?1", (key,)).fetchone()
        if row is None:
            self.conn.execute("INSERT INTO meta(key, value) VALUES(?1, ?2)", (key, default))
            return default
        try:
            return int(row[0])
        except (TypeError, ValueError):
            return default

    def _meta(self, key: str, value) -> None:
        assert self.conn is not None
        self.conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?1, ?2)", (key, value))

    def _load_sources(self) -> None:
        assert self.conn is not None
        self.sources.clear()
        for row in self.conn.execute("SELECT id, config_id, type, feed, name, host, internet, added FROM source"):
            self.sources[row["config_id"]] = {
                "id": row["id"],
                "type": row["type"],
                "feed": row["feed"],
                "name": row["name"],
                "host": row["host"],
                "internet": row["internet"],
                "added": row["added"],
                "written": True,
            }

    def _load_rollup(self, now: int) -> None:
        assert self.conn is not None
        rolled = self.conn.execute("SELECT max(hour) FROM activity_hour").fetchone()[0]
        if rolled is not None:
            self.last_rolled = rolled
            return
        first = self.conn.execute("SELECT min(minute) FROM activity").fetchone()[0]
        if first is not None:
            self.last_rolled = first // 60 - 1
        else:
            self.last_rolled = now // HOUR - 1

    def _resume(self, now: int) -> None:
        """Continue a pass that is still inside its gap, with its tail as the journal so a restart doesn't split it."""
        assert self.conn is not None
        rows = self.conn.execute("""
            SELECT s.*, v.sender FROM sighting s JOIN vehicle v ON v.id = s.vehicle_id
            WHERE s.id = (SELECT id FROM sighting WHERE vehicle_id = s.vehicle_id ORDER BY t_first DESC LIMIT 1)
        """)
        for row in rows:
            if row["flags"] & RELOAD_ONLY:
                continue
            rule = RULES.get(row["kind"])
            if rule is None:
                continue
            gap, splits, interval = rule
            if row["t_last"] < now - gap:
                continue
            day_end = next_local_midnight_ms(row["t_first"]) if splits else None
            probe = _Sighting(
                key=(row["kind"], row["sender"]), kind=row["kind"], feed=row["feed"],
                config_id=self._config_for_source(row["source_id"]), t_first=row["t_first"], t_last=row["t_last"],
                gap=gap, splits_daily=splits, seal_interval=interval, day_end=day_end,
            )
            if probe.ends(now):
                continue
            sighting = probe
            sighting.internet = bool(row["flags"] & INTERNET)
            sighting.positions = row["positions"]
            sighting.reports = row["reports"]
            sighting.events = row["events"]
            sighting.db_id = row["id"]
            sighting.vehicle_id = row["vehicle_id"]
            sighting.written = True
            sighting.row_dirty = False
            sighting.text_dirty = False
            sighting.record_dirty = False
            sighting.name = row["name"]
            sighting.detail = row["detail"]
            sighting.flags = row["flags"] & ~(RELAYED_ONLY | ADSC_ONLY | RELOAD_ONLY)
            sighting.reload_only = False
            if row["lat_min"] is not None:
                sighting.lat_min = row["lat_min"]
                sighting.lat_max = row["lat_max"]
                sighting.lon_min = row["lon_min"]
                sighting.lon_max = row["lon_max"]
            sighting.alt_min = row["alt_min"]
            sighting.alt_max = row["alt_max"]
            sighting.first_lat = row["first_lat"]
            sighting.first_lon = row["first_lon"]
            sighting.last_lat = row["last_lat"]
            sighting.last_lon = row["last_lon"]
            sighting.last_minute = row["t_last"] // 60_000
            tail = list(self.conn.execute(
                "SELECT t, lat, lon, alt, speed, heading, flags FROM position_tail WHERE sighting_id = ?1 ORDER BY t, id",
                (row["id"],),
            ))
            for item in tail:
                point = Point(
                    t=item["t"], lat=item["lat"], lon=item["lon"], alt=item["alt"], speed=item["speed"],
                    heading=item["heading"], relayed=bool(item["flags"] & 1), adsc=bool(item["flags"] & 2),
                )
                sighting.journaled.append(point)
            sighting.sealed_positions = sighting.positions - len(sighting.journaled)
            if sighting.journaled:
                sighting.last_kept = sighting.journaled[-1]
            elif sighting.last_lat is not None and sighting.last_lon is not None:
                sighting.last_kept = Point(t=sighting.t_last, lat=sighting.last_lat, lon=sighting.last_lon)
            if row["flags"] & RELAYED_ONLY:
                sighting.relayed_positions = sighting.positions
            else:
                sighting.relayed_positions = sum(1 for p in sighting.journaled if p.relayed)
            if row["flags"] & ADSC_ONLY:
                sighting.adsc_positions = sighting.positions
            else:
                sighting.adsc_positions = sum(1 for p in sighting.journaled if p.adsc)
            record = self.conn.execute(
                "SELECT record FROM sighting_record WHERE sighting_id = ?1", (row["id"],)
            ).fetchone()
            if record is not None:
                try:
                    sighting.record_obj = json.loads(record[0])
                except (json.JSONDecodeError, TypeError):
                    sighting.record_obj = None
            self.vehicles[sighting.key] = row["vehicle_id"]
            self.live[sighting.key] = sighting

    def _config_for_source(self, source_id: int) -> str:
        for config_id, source in self.sources.items():
            if source["id"] == source_id:
                return config_id
        return ""

    def _clear_memory(self) -> None:
        self.live.clear()
        self.closing.clear()
        self.vehicles.clear()
        self.sources.clear()
        self.activity.clear()

    def _has_sighting(self) -> bool:
        if self.live or self.closing:
            return True
        assert self.conn is not None
        return self.conn.execute("SELECT count(*) FROM sighting").fetchone()[0] > 0

    # MARK: reports

    def _take(self, item: Report) -> bool:
        if not item.sender or item.kind not in RULES or not item.feed:
            return False
        if (item.lat is None) != (item.lon is None):
            return False
        config_id = item.config_id or feed_config_id(item.feed)
        records = self.recording and config_id not in self.excluded_configs and (item.config_id is not None or item.feed not in self.excluded_feeds)
        # Event-only reports have no launch position to retain. Do not copy their text into a reload record.
        if item.event and not records:
            if item.lat is None:
                return False
            item = replace(item, event=None, label=None, detail=None, record=None)
        self._touch_source(item, config_id)
        key = (item.kind, item.sender)
        sighting = self.live.get(key)
        if sighting is not None and (sighting.ends(item.t) or sighting.reload_only == records):
            self._close(sighting)
            sighting = None
        fresh = sighting is None
        if fresh:
            gap, splits, interval = RULES[item.kind]
            sighting = _Sighting(
                key=key, kind=item.kind, feed=item.feed, config_id=config_id, t_first=item.t, t_last=item.t,
                gap=gap, splits_daily=splits, seal_interval=interval,
                day_end=next_local_midnight_ms(item.t) if splits else None,
                internet=item.internet, vehicle_id=self.vehicles.get(key),
                reload_only=not records,
            )
            if sighting.reload_only:
                sighting.flags |= RELOAD_ONLY
                sighting.text_dirty = False
            self.live[key] = sighting
        assert sighting is not None
        sighting.t_last = max(sighting.t_last, item.t)
        sighting.reports += 1
        sighting.row_dirty = True
        if item.internet:
            sighting.internet = True
            sighting.flags |= INTERNET
        if item.emergency:
            sighting.flags |= 1
        if item.flags:
            extra = item.flags & ~RELOAD_ONLY if records else item.flags
            sighting.flags |= extra & ~(RELAYED_ONLY | ADSC_ONLY)
        if item.label:
            if item.label != sighting.name:
                sighting.name = item.label
                sighting.text_dirty = not sighting.reload_only
        if item.detail is not None and item.detail != sighting.detail:
            sighting.detail = item.detail
            sighting.text_dirty = not sighting.reload_only
        if item.callsign and item.callsign != sighting.callsign:
            sighting.callsign = item.callsign
            sighting.text_dirty = not sighting.reload_only
        self._note_activity(sighting, item.t, fresh)
        self._note_record(sighting, item)
        if item.event and records:
            self._note_event(sighting, item)
        if item.lat is not None and item.lon is not None:
            point = Point(
                t=item.t, lat=item.lat, lon=item.lon, alt=item.alt, speed=item.speed, heading=item.heading,
                relayed=item.relayed, adsc=item.adsc,
            )
            self._offer(point, sighting)
        return True

    def _touch_source(self, item: Report, config_id: str) -> None:
        if config_id in self.sources:
            return
        kind = FEEDS.get(item.feed, (item.feed + "Tcp", item.feed))
        self.sources[config_id] = {
            "id": None,
            "type": item.source_type or kind[0],
            "feed": item.feed,
            "name": item.source_name or kind[1],
            "host": item.host or _hostname(),
            "internet": 1 if item.internet else 0,
            "added": item.t,
            "written": False,
        }

    def _note_activity(self, sighting: _Sighting, t: int, fresh: bool) -> None:
        if sighting.reload_only:
            return
        minute = t // 60_000
        bucket = self.activity.setdefault(
            (minute, sighting.config_id, sighting.kind, 0),
            {"seen": set(), "started": 0, "count": 0, "base": None},
        )
        if minute != sighting.last_minute:
            sighting.last_minute = minute
            bucket["seen"].add(id(sighting))
        if fresh:
            bucket["started"] += 1
        bucket["count"] += 1

    def _note_record(self, sighting: _Sighting, item: Report) -> None:
        if item.record is not None:
            sighting.record_obj = item.record
            sighting.record_dirty = True
            sighting.record_signature = None
            return
        signature = (
            item.callsign, item.registration, item.type_code, item.category, item.label, item.detail,
            item.alt, item.speed, item.heading, item.ground_speed, item.track,
        )
        if sighting.record_obj is not None and signature == sighting.record_signature:
            return
        obj = dict(sighting.record_obj or {})
        obj["id"] = item.sender
        obj["sender"] = item.sender
        obj["source"] = item.feed
        obj.setdefault("created", sighting.t_first)
        obj["updated"] = item.t / 1000.0 - REFERENCE_OFFSET
        obj["expired"] = False
        obj["waypoints"] = []
        obj["revision"] = obj.get("revision", 0) if sighting.record_obj else 0
        if item.callsign:
            obj["callsign"] = item.callsign
        if item.alt is not None:
            obj["altitude"] = item.alt
        if item.speed is not None:
            obj["speed"] = item.speed
        if item.heading is not None:
            obj["heading"] = item.heading
        obj["configId"] = sighting.config_id
        if item.kind == 1:
            aircraft = {}
            if item.callsign:
                aircraft["callsign"] = item.callsign
            if item.alt is not None:
                aircraft["baroAltitude"] = item.alt
            if item.ground_speed is not None:
                aircraft["groundSpeed"] = item.ground_speed
            elif item.speed is not None:
                aircraft["groundSpeed"] = item.speed
            if item.track is not None:
                aircraft["track"] = item.track
            elif item.heading is not None:
                aircraft["track"] = item.heading
            if item.registration:
                aircraft["registration"] = item.registration
            if item.type_code:
                aircraft["typeCode"] = item.type_code
            if item.category:
                aircraft["category"] = item.category
            # sbsCounts has no default the decoder can skip: an aircraft record without it won't decode.
            if aircraft:
                aircraft["sbsCounts"] = {}
                obj["aircraft"] = aircraft
        sighting.record_obj = obj
        sighting.record_signature = signature
        sighting.record_dirty = True

    def _note_event(self, sighting: _Sighting, item: Report) -> None:
        event = item.event or {}
        if "type" not in event:
            return
        payload, fmt = _event_payload(event)
        kind = int(event["type"])
        # A call port 4411 already recorded (its voice arrived first) takes the 4410 line in place,
        # so the call isn't kept twice. Its voice stays on the row.
        call = call_id_of(payload) if kind == DMR_CALL else None
        if call and self._merge_dmr_call(call, item, event, payload, fmt):
            return
        sighting.events += 1
        sighting.row_dirty = True
        pending = getattr(sighting, "pending_events", None)
        if pending is None:
            pending = []
            sighting.pending_events = pending  # type: ignore[attr-defined]
        pending.append({
            "t": item.t,
            "type": kind,
            "subject": event.get("subject"),
            "peer": event.get("peer"),
            "summary": event.get("summary"),
            "format": fmt,
            "payload": payload,
            # Operator, status and weather positions live on the event, not the track.
            "lat": event.get("lat"),
            "lon": event.get("lon"),
        })

    def _offer(self, point: Point, sighting: _Sighting) -> None:
        rule = position_rule(sighting.kind, sighting.internet, point.adsc)
        if rule[0] == "dr" and sighting.last_offered is not None and sighting.last_offered.lat == point.lat and sighting.last_offered.lon == point.lon:
            anchor = sighting.last_kept.t if sighting.last_kept is not None else point.t
            if point.t - anchor < rule[3]:
                return
        sighting.last_offered = point
        if keeps(point, sighting.last_kept, rule):
            sighting.waiting = None
            self._keep(point, sighting)
        else:
            sighting.waiting = point

    def _keep(self, point: Point, sighting: _Sighting) -> None:
        sighting.last_kept = point
        sighting.positions += 1
        if point.relayed:
            sighting.relayed_positions += 1
        if point.adsc:
            sighting.adsc_positions += 1
        sighting.lat_min = min(sighting.lat_min, point.lat)
        sighting.lat_max = max(sighting.lat_max, point.lat)
        sighting.lon_min = min(sighting.lon_min, point.lon)
        sighting.lon_max = max(sighting.lon_max, point.lon)
        if point.alt is not None:
            sighting.alt_min = point.alt if sighting.alt_min is None else min(sighting.alt_min, point.alt)
            sighting.alt_max = point.alt if sighting.alt_max is None else max(sighting.alt_max, point.alt)
        if sighting.first_lat is None:
            sighting.first_lat = point.lat
            sighting.first_lon = point.lon
        if not sighting.unjournaled or point.t >= sighting.unjournaled[-1].t:
            sighting.last_lat = point.lat
            sighting.last_lon = point.lon
            sighting.unjournaled.append(point)
        else:
            index = next((i for i, kept in enumerate(sighting.unjournaled) if kept.t > point.t), len(sighting.unjournaled))
            sighting.unjournaled.insert(index, point)
        sighting.row_dirty = True

    def _close(self, sighting: _Sighting) -> None:
        if sighting.waiting is not None and sighting.waiting.t > (sighting.last_kept.t if sighting.last_kept else -1 << 62):
            waiting = sighting.waiting
            sighting.waiting = None
            self._keep(waiting, sighting)
        sighting.closed = True
        sighting.row_dirty = True
        if self.live.get(sighting.key) is sighting:
            del self.live[sighting.key]
        self.closing.append(sighting)

    def _sweep(self, now: int) -> None:
        for sighting in list(self.live.values()):
            if sighting.ends(now):
                self._close(sighting)

    # MARK: flush

    def _flush(self, now: int) -> None:
        assert self.conn is not None
        saved = self._snapshot()
        self._sweep(now)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self._write_sources(now)
            self._write_sightings()
            self._write_events()
            self._write_tails_and_seal(now)
            self._write_activity()
            self._roll_activity(now)
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            self._restore(saved)
            raise
        try:
            self.conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
        except sqlite3.Error:
            pass
        self._retain(now)

    def _write_sources(self, now: int) -> None:
        assert self.conn is not None
        for config_id, source in self.sources.items():
            if source["written"]:
                continue
            self.conn.execute(
                """INSERT INTO source(config_id, type, feed, name, host, internet, added)
                   VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7)
                   ON CONFLICT(config_id) DO NOTHING""",
                (config_id, source["type"], source["feed"], source["name"], source["host"], source["internet"], source["added"] or now),
            )
            row = self.conn.execute("SELECT id FROM source WHERE config_id = ?1", (config_id,)).fetchone()
            source["id"] = row[0]
            source["written"] = True

    def _write_sightings(self) -> None:
        assert self.conn is not None
        for sighting in self._all_sightings():
            if sighting.vehicle_id is None:
                self.conn.execute(
                    """INSERT INTO vehicle(kind, sender, first_seen, last_seen, name) VALUES(?1, ?2, ?3, ?3, ?4)
                       ON CONFLICT(sender, kind) DO UPDATE SET last_seen = max(last_seen, excluded.last_seen),
                       name = ifnull(excluded.name, vehicle.name)""",
                    (sighting.kind, sighting.key[1], sighting.t_first, sighting.name),
                )
                row = self.conn.execute(
                    "SELECT id FROM vehicle WHERE sender = ?1 AND kind = ?2", (sighting.key[1], sighting.kind)
                ).fetchone()
                sighting.vehicle_id = row[0]
                self.vehicles[sighting.key] = sighting.vehicle_id
            source_id = self.sources[sighting.config_id]["id"]
            box = sighting.lat_min <= sighting.lat_max
            values = (
                sighting.t_last, sighting.positions, sighting.reports, sighting.events,
                sighting.lat_min if box else None, sighting.lat_max if box else None,
                sighting.lon_min if box else None, sighting.lon_max if box else None,
                sighting.alt_min, sighting.alt_max, sighting.first_lat, sighting.first_lon,
                sighting.last_lat, sighting.last_lon, sighting.name, sighting.detail, sighting.row_flags(),
            )
            if not sighting.written:
                self.conn.execute(
                    """INSERT INTO sighting(vehicle_id, kind, source_id, feed, t_first, t_last, positions, reports, events,
                       lat_min, lat_max, lon_min, lon_max, alt_min, alt_max, first_lat, first_lon, last_lat, last_lon, name, detail, flags)
                       VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, ?12, ?13, ?14, ?15, ?16, ?17, ?18, ?19, ?20, ?21, ?22)""",
                    (sighting.vehicle_id, sighting.kind, source_id, sighting.feed, sighting.t_first, *values),
                )
                sighting.db_id = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                sighting.written = True
            elif sighting.row_dirty:
                self.conn.execute(
                    """UPDATE sighting SET t_last = ?2, positions = ?3, reports = ?4, events = ?5,
                       lat_min = ?6, lat_max = ?7, lon_min = ?8, lon_max = ?9, alt_min = ?10, alt_max = ?11,
                       first_lat = ?12, first_lon = ?13, last_lat = ?14, last_lon = ?15, name = ?16, detail = ?17, flags = ?18
                       WHERE id = ?1""",
                    (sighting.db_id, *values),
                )
            self.conn.execute(
                "UPDATE vehicle SET last_seen = max(last_seen, ?2), name = ifnull(?3, name) WHERE id = ?1",
                (sighting.vehicle_id, sighting.t_last, sighting.name),
            )
            if sighting.record_dirty and sighting.record_obj is not None and sighting.db_id is not None:
                blob = json.dumps(sighting.record_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
                self.conn.execute(
                    "INSERT OR REPLACE INTO sighting_record(sighting_id, format, record) VALUES(?1, 1, ?2)",
                    (sighting.db_id, blob),
                )
            if sighting.text_dirty and not sighting.reload_only and sighting.db_id is not None:
                ids = sighting.key[1]
                if sighting.callsign and sighting.callsign != sighting.key[1]:
                    ids = sighting.key[1] + " " + sighting.callsign
                self.conn.execute("DELETE FROM sighting_text WHERE rowid = ?1", (sighting.db_id,))
                self.conn.execute(
                    "INSERT INTO sighting_text(rowid, ids, name, text) VALUES(?1, ?2, ?3, ?4)",
                    (sighting.db_id, ids, sighting.name, sighting.detail or ""),
                )
            sighting.row_dirty = False
            sighting.record_dirty = False
            sighting.text_dirty = False

    def _write_events(self) -> None:
        assert self.conn is not None
        for sighting in self._all_sightings():
            pending = getattr(sighting, "pending_events", None)
            if not pending or sighting.db_id is None:
                continue
            source_id = self.sources[sighting.config_id]["id"]
            for event in pending:
                self.conn.execute(
                    """INSERT INTO event(t, type, source_id, sighting_id, subject, peer, lat, lon, summary, format, payload)
                       VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11)""",
                    (event["t"], event["type"], source_id, sighting.db_id, event["subject"], event["peer"],
                     event.get("lat"), event.get("lon"), event["summary"], event["format"], event["payload"]),
                )
                rowid = self.conn.execute("SELECT last_insert_rowid()").fetchone()[0]
                if event["subject"] or event["summary"]:
                    self.conn.execute(
                        "INSERT INTO event_text(rowid, subject, text) VALUES(?1, ?2, ?3)",
                        (rowid, event["subject"], event["summary"] or ""),
                    )
                audio = event.get("audio")
                if audio is not None:
                    self.conn.execute(
                        "INSERT OR REPLACE INTO audio(event_id, codec, duration_ms, data, t) VALUES(?1, ?2, ?3, ?4, ?5)",
                        (rowid, audio["codec"], audio["duration_ms"], audio["data"], event["t"]),
                    )
            sighting.pending_events = []

    def _write_tails_and_seal(self, now: int) -> None:
        assert self.conn is not None
        memory_ids = set()
        for sighting in self._all_sightings():
            if sighting.db_id is None:
                continue
            memory_ids.add(sighting.db_id)
            for point in sighting.unjournaled:
                flags = (1 if point.relayed else 0) | (2 if point.adsc else 0)
                self.conn.execute(
                    """INSERT INTO position_tail(sighting_id, seal, t, lat, lon, alt, speed, heading, flags, extra)
                       VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, NULL)""",
                    (sighting.db_id, seal_boundary(point.t, sighting.seal_interval), point.t, point.lat, point.lon,
                     point.alt, point.speed, point.heading, flags),
                )
            combined = sighting.journaled + sighting.unjournaled
            boundary = (now // sighting.seal_interval) * sighting.seal_interval
            index = 0
            while index < len(combined):
                seal = seal_boundary(combined[index].t, sighting.seal_interval)
                if seal > boundary:
                    break
                end = index + 1
                while end < len(combined) and seal_boundary(combined[end].t, sighting.seal_interval) == seal:
                    end += 1
                self._insert_chunk(sighting.db_id, combined[index:end])
                index = end
            if index:
                self.conn.execute(
                    "DELETE FROM position_tail WHERE sighting_id = ?1 AND seal <= ?2",
                    (sighting.db_id, boundary),
                )
            sighting.journaled = combined[index:]
            sighting.unjournaled = []
            sighting.sealed_positions += index
        self._seal_orphans(now, memory_ids)
        still = []
        for sighting in self.closing:
            if sighting.journaled or sighting.unjournaled:
                still.append(sighting)
        self.closing = still

    def _insert_chunk(self, sighting_id: int, points: list[Point]) -> None:
        assert self.conn is not None
        chunk = encode(points)
        self.conn.execute(
            """INSERT INTO track_chunk(sighting_id, t_start, t_end, n, lat_min, lat_max, lon_min, lon_max, alt_min, alt_max, points, extras)
               VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7, ?8, ?9, ?10, ?11, NULL)""",
            (sighting_id, chunk.t_start, chunk.t_end, chunk.count, chunk.lat_min, chunk.lat_max, chunk.lon_min,
             chunk.lon_max, chunk.alt_min, chunk.alt_max, chunk.points),
        )

    def _seal_orphans(self, now: int, skip: set[int]) -> None:
        """Tail rows left by a sighting this process is not continuing: seal those whose interval has closed."""
        assert self.conn is not None
        rows = self.conn.execute(
            """SELECT p.sighting_id, p.seal, p.t, p.lat, p.lon, p.alt, p.speed, p.heading, p.flags, s.kind
               FROM position_tail p JOIN sighting s ON s.id = p.sighting_id
               ORDER BY p.sighting_id, p.seal, p.t, p.id"""
        )
        group: list[sqlite3.Row] = []
        current = None

        def flush_group() -> None:
            if not group:
                return
            kind = group[0]["kind"]
            interval = RULES.get(kind, (HOUR, False, TEN_MINUTES))[2]
            boundary = (now // interval) * interval
            if group[0]["seal"] <= boundary and group[0]["sighting_id"] not in skip:
                points = [
                    Point(t=item["t"], lat=item["lat"], lon=item["lon"], alt=item["alt"], speed=item["speed"],
                          heading=item["heading"], relayed=bool(item["flags"] & 1), adsc=bool(item["flags"] & 2))
                    for item in group
                ]
                self._insert_chunk(group[0]["sighting_id"], points)
                self.conn.execute(
                    "DELETE FROM position_tail WHERE sighting_id = ?1 AND seal = ?2",
                    (group[0]["sighting_id"], group[0]["seal"]),
                )

        for row in rows:
            key = (row["sighting_id"], row["seal"])
            if current != key:
                flush_group()
                group = []
                current = key
            group.append(row)
        flush_group()

    def _write_activity(self) -> None:
        assert self.conn is not None
        done = []
        for key, bucket in self.activity.items():
            minute, config_id, kind, type_ = key
            source = self.sources.get(config_id)
            if source is None or source["id"] is None:
                continue
            if bucket["base"] is None:
                row = self.conn.execute(
                    "SELECT active FROM activity WHERE minute = ?1 AND source_id = ?2 AND kind = ?3 AND type = ?4",
                    (minute, source["id"], kind, type_),
                ).fetchone()
                bucket["base"] = row[0] if row else 0
            if not bucket["seen"] and bucket["started"] == 0 and bucket["count"] == 0:
                continue
            level = bucket["base"] + len(bucket["seen"])
            self.conn.execute(
                """INSERT INTO activity(minute, source_id, kind, type, active, started, count) VALUES(?1, ?2, ?3, ?4, ?5, ?6, ?7)
                   ON CONFLICT(minute, source_id, kind, type) DO UPDATE SET
                   active = max(active, excluded.active), started = started + excluded.started, count = count + excluded.count""",
                (minute, source["id"], kind, type_, level, bucket["started"], bucket["count"]),
            )
            bucket["base"] = level
            bucket["seen"].clear()
            bucket["started"] = 0
            bucket["count"] = 0
            done.append(key)
        if self.activity:
            newest = max(key[0] for key in self.activity)
            for key in list(self.activity):
                if key[0] < newest - 180:
                    del self.activity[key]

    def _roll_activity(self, now: int) -> None:
        assert self.conn is not None
        hour = now // HOUR
        if hour <= self.last_rolled + 1:
            return
        start = (self.last_rolled + 1) * 60
        end = hour * 60
        self.conn.execute(
            """INSERT OR REPLACE INTO activity_hour(hour, source_id, kind, type, active, started, count)
               SELECT minute / 60, source_id, kind, type, max(active), sum(started), sum(count)
               FROM activity WHERE minute >= ?1 AND minute < ?2
               GROUP BY minute / 60, source_id, kind, type""",
            (start, end),
        )
        self.last_rolled = hour - 1

    def _all_sightings(self) -> list[_Sighting]:
        return list(self.live.values()) + list(self.closing)

    def _snapshot(self) -> dict:
        sightings = []
        for sighting in self._all_sightings():
            sightings.append((sighting, {
                "written": sighting.written, "db_id": sighting.db_id, "vehicle_id": sighting.vehicle_id,
                "journaled": list(sighting.journaled), "unjournaled": list(sighting.unjournaled),
                "sealed": sighting.sealed_positions, "events": list(getattr(sighting, "pending_events", [])),
                "row_dirty": sighting.row_dirty, "record_dirty": sighting.record_dirty, "text_dirty": sighting.text_dirty,
                "positions": sighting.positions, "relayed": sighting.relayed_positions, "adsc": sighting.adsc_positions,
                "last_kept": sighting.last_kept, "waiting": sighting.waiting, "closed": sighting.closed,
                "last_lat": sighting.last_lat, "last_lon": sighting.last_lon,
                "lat_min": sighting.lat_min, "lat_max": sighting.lat_max, "lon_min": sighting.lon_min, "lon_max": sighting.lon_max,
                "alt_min": sighting.alt_min, "alt_max": sighting.alt_max,
                "first_lat": sighting.first_lat, "first_lon": sighting.first_lon,
            }))
        return {
            "sightings": sightings,
            "live": dict(self.live),
            "closing": list(self.closing),
            "vehicles": dict(self.vehicles),
            "activity": {
                key: {"seen": set(bucket["seen"]), "started": bucket["started"], "count": bucket["count"], "base": bucket["base"]}
                for key, bucket in self.activity.items()
            },
            "sources": {key: (source["id"], source["written"]) for key, source in self.sources.items()},
            "rolled": self.last_rolled,
        }

    def _restore(self, saved: dict) -> None:
        self.live = saved["live"]
        self.closing = saved["closing"]
        self.vehicles = saved["vehicles"]
        self.activity = saved["activity"]
        self.last_rolled = saved["rolled"]
        for config_id, (source_id, written) in saved["sources"].items():
            if config_id in self.sources:
                self.sources[config_id]["id"] = source_id
                self.sources[config_id]["written"] = written
        for sighting, state in saved["sightings"]:
            sighting.written = state["written"]
            sighting.db_id = state["db_id"]
            sighting.vehicle_id = state["vehicle_id"]
            sighting.journaled = state["journaled"]
            sighting.unjournaled = state["unjournaled"]
            sighting.sealed_positions = state["sealed"]
            sighting.pending_events = state["events"]
            sighting.row_dirty = state["row_dirty"]
            sighting.record_dirty = state["record_dirty"]
            sighting.text_dirty = state["text_dirty"]
            sighting.positions = state["positions"]
            sighting.relayed_positions = state["relayed"]
            sighting.adsc_positions = state["adsc"]
            sighting.last_kept = state["last_kept"]
            sighting.waiting = state["waiting"]
            sighting.closed = state["closed"]
            sighting.last_lat = state["last_lat"]
            sighting.last_lon = state["last_lon"]
            sighting.lat_min = state["lat_min"]
            sighting.lat_max = state["lat_max"]
            sighting.lon_min = state["lon_min"]
            sighting.lon_max = state["lon_max"]
            sighting.alt_min = state["alt_min"]
            sighting.alt_max = state["alt_max"]
            sighting.first_lat = state["first_lat"]
            sighting.first_lon = state["first_lon"]

    def _retain(self, now: int) -> None:
        assert self.conn is not None
        if not self.recording:
            cutoff = now - SIX_HOURS
        elif self.keep_days > 0:
            cutoff = now - self.keep_days * DAY
        else:
            cutoff = None
        reload = now - SIX_HOURS
        held = {s.db_id for s in self._all_sightings() if s.db_id is not None}
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute("CREATE TEMP TABLE IF NOT EXISTS purge_ids(id INTEGER PRIMARY KEY)")
            if cutoff is not None:
                ids = [
                    row[0] for row in self.conn.execute(
                        "SELECT id FROM sighting WHERE t_last < ?1 ORDER BY t_last LIMIT ?2", (cutoff, PURGE_BATCH)
                    ) if row[0] not in held
                ]
                self._drop_sightings(ids)
                self._drop_events_before(cutoff)
                minute = cutoff // 60_000
                self.conn.execute("DELETE FROM activity WHERE minute < ?1", (minute,))
                self.conn.execute("DELETE FROM activity_hour WHERE hour < ?1", (minute // 60,))
            reload_ids = [
                row[0] for row in self.conn.execute(
                    "SELECT id FROM sighting WHERE flags & 2048 != 0 AND t_last < ?1 ORDER BY t_last LIMIT ?2",
                    (reload, PURGE_BATCH),
                ) if row[0] not in held
            ]
            self._drop_sightings(reload_ids)
            # Voices past Keep Voice Recordings, and not their calls. None when a voice lasts as long as
            # its event (voice days 0, recording off, or voice kept at least as long as history).
            voice_cutoff = self._voice_cutoff(now)
            if voice_cutoff is not None:
                self.conn.execute(
                    """DELETE FROM audio WHERE event_id IN (
                         SELECT event_id FROM audio WHERE t < ?1 ORDER BY t LIMIT ?2
                       )""",
                    (voice_cutoff, PURGE_BATCH),
                )
            self.conn.execute(
                """DELETE FROM vehicle WHERE id IN (
                     SELECT v.id FROM vehicle v WHERE NOT EXISTS (SELECT 1 FROM sighting s WHERE s.vehicle_id = v.id) LIMIT ?1
                   )""",
                (PURGE_BATCH,),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def _drop_sightings(self, ids: list[int]) -> None:
        if not ids:
            return
        assert self.conn is not None
        self.conn.execute("DELETE FROM purge_ids")
        self.conn.executemany("INSERT INTO purge_ids(id) VALUES(?1)", [(i,) for i in ids])
        for sql in (
            "DELETE FROM track_chunk WHERE sighting_id IN (SELECT id FROM purge_ids)",
            "DELETE FROM position_tail WHERE sighting_id IN (SELECT id FROM purge_ids)",
            "DELETE FROM sighting_text WHERE rowid IN (SELECT id FROM purge_ids)",
            "DELETE FROM sighting_record WHERE sighting_id IN (SELECT id FROM purge_ids)",
            "DELETE FROM audio WHERE event_id IN (SELECT e.id FROM event e WHERE e.sighting_id IN (SELECT id FROM purge_ids))",
            "DELETE FROM event_text WHERE rowid IN (SELECT e.id FROM event e WHERE e.sighting_id IN (SELECT id FROM purge_ids))",
            "DELETE FROM event WHERE sighting_id IN (SELECT id FROM purge_ids)",
            "DELETE FROM sighting WHERE id IN (SELECT id FROM purge_ids)",
        ):
            self.conn.execute(sql)

    def _voice_cutoff(self, now: int) -> int | None:
        """When a voice expires ahead of its call (ATCHistoryRetention.voiceCutoff). None keeps it with the call:
        Record History off, Keep Voice Recordings 0, or a voice cutoff that isn't earlier than Keep History For."""
        if not self.recording or self.voice_days <= 0:
            return None
        voice = now - self.voice_days * DAY
        if self.keep_days <= 0:
            return voice
        history = now - self.keep_days * DAY
        if history >= voice:
            return None
        return voice

    def _store_dmr_voice(self, call, audio, source, t, peer, summary, payload) -> bool:
        if not self.recording or "dmr" in self.excluded_feeds or feed_config_id("dmr") in self.excluded_configs:
            return False
        blocks = _adpcm_blocks(audio)
        if not call or blocks is None:
            return False
        duration_ms = blocks * 20
        voice = {"codec": ADPCM_CODEC, "duration_ms": duration_ms, "data": audio}
        pending = self._pending_call(call)
        if pending is not None:
            pending["audio"] = voice
            return True
        near = t if t is not None else iround(time.time() * 1000)
        written = self._written_call(call, source, near)
        if written is not None:
            self._insert_audio(written[0], written[1], voice)
            return True
        if not source:
            return False
        if not payload:
            body = {"type": "call", "state": "end", "call": call, "source": int(source) if str(source).isdigit() else source}
            payload = json.dumps(body, separators=(",", ":")).encode("ascii")
        item = Report(
            sender=source, kind=9, feed="dmr", t=near, label=source,
            event={
                "type": DMR_CALL, "subject": source, "peer": peer, "summary": summary or "call",
                "payload": payload, "format": 3 if payload else 0,
            },
        )
        if not self._take(item):
            return False
        pending = self._pending_call(call)
        if pending is None:
            return False
        pending["audio"] = voice
        return True

    def _pending_call(self, call: str) -> dict | None:
        found = None
        for sighting in self._all_sightings():
            for event in getattr(sighting, "pending_events", None) or []:
                if event.get("type") == DMR_CALL and call_id_of(event.get("payload")) == call:
                    found = event
        return found

    def _dmr_source_id(self) -> int | None:
        assert self.conn is not None
        config = feed_config_id("dmr")
        source = self.sources.get(config)
        if source and source.get("id"):
            return source["id"]
        row = self.conn.execute("SELECT id FROM source WHERE config_id = ?1", (config,)).fetchone()
        return None if row is None else row[0]

    def _written_call(self, call: str, source: str | None, near: int) -> tuple[int, int] | None:
        """The call's event already in the file, the way the app finds it: type 70, this feed, the radio
        (or a row that never named one), within five minutes, the line's own call id."""
        assert self.conn is not None
        source_id = self._dmr_source_id()
        if source_id is None:
            return None
        sql = """SELECT id, t, payload FROM event
                 WHERE type = ?1 AND t BETWEEN ?2 AND ?3 AND source_id = ?4"""
        args: list = [DMR_CALL, near - DMR_CALL_WINDOW, near + DMR_CALL_WINDOW, source_id]
        if source:
            sql += " AND (subject IS ?5 OR subject IS NULL)"
            args.append(source)
        sql += f" ORDER BY abs(t - ?{len(args) + 1})"
        args.append(near)
        for row in self.conn.execute(sql, args):
            if call_id_of(row["payload"]) == call:
                return row["id"], row["t"]
        return None

    def _merge_dmr_call(self, call: str, item: Report, event: dict, payload, fmt: int) -> bool:
        prior = self._pending_call(call)
        if prior is not None:
            if event.get("subject"):
                prior["subject"] = event.get("subject")
            if event.get("peer"):
                prior["peer"] = event.get("peer")
            if event.get("summary"):
                prior["summary"] = event.get("summary")
            if payload:
                prior["payload"] = payload
                prior["format"] = fmt
            return True
        written = self._written_call(call, event.get("subject"), item.t)
        if written is None:
            return False
        self._revise_call(written[0], event.get("subject"), event.get("peer"), event.get("summary"), fmt, payload)
        return True

    def _revise_call(self, row_id: int, subject, peer, summary, fmt: int, payload) -> None:
        assert self.conn is not None
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "UPDATE event SET subject = ?2, peer = ?3, summary = ?4, format = ?5, payload = ?6 WHERE id = ?1",
                (row_id, subject, peer, summary, fmt, payload),
            )
            self.conn.execute("DELETE FROM event_text WHERE rowid = ?1", (row_id,))
            if subject or summary:
                self.conn.execute(
                    "INSERT INTO event_text(rowid, subject, text) VALUES(?1, ?2, ?3)",
                    (row_id, subject, summary or ""),
                )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def _insert_audio(self, event_id: int, t: int, voice: dict) -> None:
        assert self.conn is not None
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                "INSERT OR REPLACE INTO audio(event_id, codec, duration_ms, data, t) VALUES(?1, ?2, ?3, ?4, ?5)",
                (event_id, voice["codec"], voice["duration_ms"], voice["data"], t),
            )
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def _drop_events_before(self, cutoff: int) -> None:
        assert self.conn is not None
        self.conn.execute("DELETE FROM purge_ids")
        self.conn.execute(
            "INSERT INTO purge_ids(id) SELECT id FROM event WHERE t < ?1 ORDER BY t LIMIT ?2", (cutoff, PURGE_BATCH)
        )
        self.conn.execute("DELETE FROM audio WHERE event_id IN (SELECT id FROM purge_ids)")
        self.conn.execute("DELETE FROM event_text WHERE rowid IN (SELECT id FROM purge_ids)")
        self.conn.execute("DELETE FROM event WHERE id IN (SELECT id FROM purge_ids)")

    def _delete_all_text(self) -> None:
        assert self.conn is not None
        for table in ("sighting_text", "event_text"):
            try:
                self.conn.execute(f"DELETE FROM {table}")
            except sqlite3.Error:
                self.conn.execute(f"INSERT INTO {table}({table}) VALUES('delete-all')")

    def _settings(self) -> dict:
        assert self.conn is not None
        sightings = self.conn.execute("SELECT count(*) FROM sighting").fetchone()[0]
        reports = self.conn.execute("SELECT coalesce(sum(reports), 0) FROM sighting").fetchone()[0]
        oldest = self.conn.execute("SELECT min(t_first) FROM sighting").fetchone()[0]
        return {
            "recording": self.recording,
            "keepDays": self.keep_days,
            "voiceDays": self.voice_days,
            "bytes": self.bytes_used(),
            "reports": reports,
            "sightings": sightings,
            "oldest": oldest,
        }

class _Query:
    """A bounded, connection-scoped read of one SQLite snapshot."""

    def __init__(self, connection, sql, args, encode):
        self.connection = connection
        self.encode = encode
        self.pending = None
        self.deadline = time.monotonic() + 5
        connection.set_progress_handler(lambda: int(time.monotonic() > self.deadline), 10_000)
        self.cursor = connection.execute(sql, args)

    def page(self):
        self.deadline = time.monotonic() + 5
        rows = []
        size = 0
        while True:
            row = self.pending
            self.pending = None
            if row is None:
                row = self.cursor.fetchone()
            if row is None:
                return rows, False
            encoded = [self.encode(value) for value in row]
            row_size = len(json.dumps(encoded, ensure_ascii=True).encode("utf-8")) + 1
            if row_size > 8 * 1024 * 1024:
                raise ValueError("query row exceeds size limit")
            if len(rows) >= 200 or size + row_size > 8 * 1024 * 1024:
                self.pending = row
                return rows, True
            rows.append(encoded)
            size += row_size

    def close(self):
        self.connection.close()


def _strip_glider(record) -> None:
    if not isinstance(record, dict):
        raise ValueError("invalid track record")
    glider = record.get("glider")
    if not isinstance(glider, dict):
        return
    for name in ("registration", "competitionNumber", "aircraftModel", "fanetName", "adsbCallsign", "pilotName", "trackerRegistration"):
        glider.pop(name, None)
    glider["identified"] = False


def call_id_of(payload) -> str | None:
    """The receiver's call id in a stored call line, the field the app matches (`fields["call"]`)."""
    if not payload:
        return None
    try:
        obj = json.loads(payload)
    except (json.JSONDecodeError, UnicodeDecodeError, TypeError):
        return None
    if not isinstance(obj, dict):
        return None
    call = obj.get("call")
    if isinstance(call, str) and call.strip():
        return call.strip()
    if isinstance(call, int) and not isinstance(call, bool):
        return str(call)
    return None


def _adpcm_blocks(audio: bytes) -> int | None:
    if not isinstance(audio, (bytes, bytearray)) or not audio or len(audio) % ADPCM_BLOCK:
        return None
    for offset in range(2, len(audio), ADPCM_BLOCK):
        if audio[offset] > 88:
            return None
    return len(audio) // ADPCM_BLOCK


def _event_payload(event: dict) -> tuple[bytes | None, int]:
    payload = event.get("payload")
    fmt = int(event.get("format") or 0)
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
        fmt = fmt or 1
    elif isinstance(payload, dict) and isinstance(payload.get("b"), str):
        try:
            payload = base64.b64decode(payload["b"], validate=True)
        except ValueError:
            payload = None
        fmt = fmt or 1
    elif isinstance(payload, (dict, list)):
        payload = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        fmt = 3
    elif payload is None:
        fmt = 0
    else:
        payload = bytes(payload)
        fmt = fmt or 1
    return payload, fmt


def _ro_uri(path: str) -> str:
    return __import__("pathlib").Path(path).resolve().as_uri() + "?mode=ro"


def _hostname() -> str:
    return __import__("socket").gethostname()


def _log(message: str) -> None:
    print(message, file=__import__("sys").stderr, flush=True)


def _remove_sidecars(path: str) -> None:
    for suffix in ("-wal", "-shm"):
        try:
            os.remove(path + suffix)
        except OSError:
            pass


def _inspect(path: str) -> str | None:
    """Reject corrupt files and files that lack the columns and tables of the current schema."""
    try:
        conn = sqlite3.connect(_ro_uri(path), uri=True, isolation_level=None)
    except sqlite3.Error:
        return "invalid"
    try:
        rows = conn.execute("PRAGMA integrity_check").fetchall()
        if len(rows) != 1 or rows[0][0] != "ok":
            return "invalid"
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version != VERSION:
            return "schema"
        expected = sqlite3.connect(":memory:", isolation_level=None)
        try:
            create(expected, 0)
            tables = expected.execute("SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE '%_text%'").fetchall()
            for (name,) in tables:
                row = conn.execute("SELECT type FROM sqlite_schema WHERE name = ?", (name,)).fetchone()
                if row != ("table",):
                    return "schema"
                # table_info includes the type, nullability and primary key, as well as the name.
                expected_columns = expected.execute(f'PRAGMA table_info("{name}")').fetchall()
                actual_columns = conn.execute(f'PRAGMA table_info("{name}")').fetchall()
                if expected_columns != actual_columns:
                    return "schema"
            for name in ("sighting_text", "event_text"):
                row = conn.execute("SELECT sql FROM sqlite_schema WHERE type = 'table' AND name = ?", (name,)).fetchone()
                if row is None or "using fts5" not in " ".join(row[0].lower().split()):
                    return "schema"
                # Opening the virtual table also rejects FTS options unsupported by this SQLite build.
                conn.execute(f'SELECT * FROM "{name}" LIMIT 0')
                if expected.execute(f'PRAGMA table_info("{name}")').fetchall() != conn.execute(f'PRAGMA table_info("{name}")').fetchall():
                    return "schema"
        finally:
            expected.close()
        return None
    except (sqlite3.Error, RuntimeError):
        return "invalid"
    finally:
        conn.close()
