#
# History's tables (ATCHistorySchema), version 5. page_size and auto_vacuum are fixed before the first table.
#
from __future__ import annotations

import os
import sqlite3

VERSION = 5

# Names stored in `kind` and `event_type` are the app's, by the same ids.
KINDS = (
    (1, "aircraft"),
    (2, "station"),
    (3, "vessel"),
    (4, "gps"),
    (5, "drone"),
    (6, "balloon"),
    (7, "transit"),
    (8, "glider"),
    (9, "radio"),
)

EVENT_TYPES = (
    (1, "aprsMessage"),
    (2, "aprsStatus"),
    (3, "aprsWeather"),
    (4, "aprsTelemetry"),
    (10, "acars"),
    (11, "vdl2"),
    (20, "fisbProduct"),
    (30, "aisSafety"),
    (40, "droneOperator"),
    (50, "balloonBurst"),
    (51, "balloonLanding"),
    (60, "emergency"),
    (70, "dmrCall"),
    (71, "dmrText"),
    (72, "dmrData"),
)

TABLES = """
CREATE TABLE meta(
  key   TEXT PRIMARY KEY,
  value ANY
) STRICT, WITHOUT ROWID;

CREATE TABLE kind(
  id   INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE
) STRICT;

CREATE TABLE event_type(
  id   INTEGER PRIMARY KEY,
  name TEXT NOT NULL UNIQUE
) STRICT;

CREATE TABLE source(
  id        INTEGER PRIMARY KEY,
  config_id TEXT NOT NULL UNIQUE,
  type      TEXT NOT NULL,
  feed      TEXT,
  name      TEXT NOT NULL,
  host      TEXT,
  internet  INTEGER NOT NULL,
  added     INTEGER NOT NULL,
  removed   INTEGER
) STRICT;

CREATE TABLE vehicle(
  id         INTEGER PRIMARY KEY,
  kind       INTEGER NOT NULL,
  sender     TEXT NOT NULL,
  first_seen INTEGER NOT NULL,
  last_seen  INTEGER NOT NULL,
  name       TEXT
) STRICT;
CREATE UNIQUE INDEX vehicle_sender ON vehicle(sender, kind);
CREATE INDEX vehicle_last_seen ON vehicle(last_seen);

CREATE TABLE sighting(
  id         INTEGER PRIMARY KEY,
  vehicle_id INTEGER NOT NULL,
  kind       INTEGER NOT NULL,
  source_id  INTEGER NOT NULL,
  feed       TEXT NOT NULL,
  t_first    INTEGER NOT NULL,
  t_last     INTEGER NOT NULL,
  positions  INTEGER NOT NULL DEFAULT 0,
  reports    INTEGER NOT NULL DEFAULT 0,
  events     INTEGER NOT NULL DEFAULT 0,
  lat_min    INTEGER, lat_max INTEGER, lon_min INTEGER, lon_max INTEGER,
  alt_min    INTEGER, alt_max INTEGER,
  first_lat  INTEGER, first_lon INTEGER,
  last_lat   INTEGER, last_lon  INTEGER,
  name       TEXT,
  detail     TEXT,
  flags      INTEGER NOT NULL DEFAULT 0
) STRICT;
CREATE INDEX sighting_area ON sighting(t_first, lat_min, lat_max, lon_min, lon_max, kind);
CREATE INDEX sighting_kind ON sighting(kind, t_first);
CREATE INDEX sighting_vehicle ON sighting(vehicle_id, t_first);
CREATE INDEX IF NOT EXISTS sighting_reload ON sighting(t_first) WHERE flags & 2048 != 0;

CREATE TABLE sighting_record(
  sighting_id INTEGER PRIMARY KEY,
  format      INTEGER NOT NULL,
  record      BLOB NOT NULL
) STRICT;

CREATE TABLE track_chunk(
  id          INTEGER PRIMARY KEY,
  sighting_id INTEGER NOT NULL,
  t_start     INTEGER NOT NULL,
  t_end       INTEGER NOT NULL,
  n           INTEGER NOT NULL,
  lat_min     INTEGER NOT NULL, lat_max INTEGER NOT NULL,
  lon_min     INTEGER NOT NULL, lon_max INTEGER NOT NULL,
  alt_min     INTEGER, alt_max INTEGER,
  points      BLOB NOT NULL,
  extras      BLOB
) STRICT;
CREATE INDEX chunk_sighting ON track_chunk(sighting_id, t_start);
CREATE INDEX chunk_time ON track_chunk(t_start, t_end, lat_min, lat_max, lon_min, lon_max);

CREATE TABLE position_tail(
  id          INTEGER PRIMARY KEY,
  sighting_id INTEGER NOT NULL,
  seal        INTEGER NOT NULL,
  t           INTEGER NOT NULL,
  lat         INTEGER NOT NULL,
  lon         INTEGER NOT NULL,
  alt         INTEGER,
  speed       INTEGER,
  heading     INTEGER,
  flags       INTEGER NOT NULL,
  extra       BLOB
) STRICT;

CREATE TABLE event(
  id          INTEGER PRIMARY KEY,
  t           INTEGER NOT NULL,
  type        INTEGER NOT NULL,
  source_id   INTEGER NOT NULL,
  sighting_id INTEGER,
  subject     TEXT,
  peer        TEXT,
  lat         INTEGER,
  lon         INTEGER,
  summary     TEXT,
  format      INTEGER NOT NULL,
  payload     BLOB
) STRICT;
CREATE INDEX event_time ON event(t);
CREATE INDEX event_kind ON event(type, t);
CREATE INDEX event_sighting ON event(sighting_id, t) WHERE sighting_id IS NOT NULL;

CREATE TABLE activity(
  minute    INTEGER NOT NULL,
  source_id INTEGER NOT NULL,
  kind      INTEGER NOT NULL,
  type      INTEGER NOT NULL,
  active    INTEGER NOT NULL,
  started   INTEGER NOT NULL,
  count     INTEGER NOT NULL,
  PRIMARY KEY(minute, source_id, kind, type)
) STRICT, WITHOUT ROWID;

CREATE TABLE activity_hour(
  hour      INTEGER NOT NULL,
  source_id INTEGER NOT NULL,
  kind      INTEGER NOT NULL,
  type      INTEGER NOT NULL,
  active    INTEGER NOT NULL,
  started   INTEGER NOT NULL,
  count     INTEGER NOT NULL,
  PRIMARY KEY(hour, source_id, kind, type)
) STRICT, WITHOUT ROWID;

CREATE TABLE raw_block(
  id        INTEGER PRIMARY KEY,
  source_id INTEGER NOT NULL,
  t_start   INTEGER NOT NULL,
  t_end     INTEGER NOT NULL,
  lines     INTEGER NOT NULL,
  format    INTEGER NOT NULL,
  data      BLOB NOT NULL
) STRICT;
CREATE INDEX raw_block_time ON raw_block(source_id, t_start);

CREATE TABLE IF NOT EXISTS audio(
  event_id    INTEGER PRIMARY KEY,
  codec       INTEGER NOT NULL,
  duration_ms INTEGER NOT NULL,
  data        BLOB NOT NULL
) STRICT;
ALTER TABLE audio ADD COLUMN t INTEGER;
UPDATE audio SET t = (SELECT e.t FROM event e WHERE e.id = audio.event_id);
CREATE INDEX IF NOT EXISTS audio_time ON audio(t);
"""

# contentless_delete needs SQLite 3.43. atc-pi2's is 3.40.1, which stores the text instead, the same
# fallback the app uses below 3.43 (ATCHistorySchema.fullTextTables). Deletes work either way.
def full_text_sql(contentless: bool) -> str:
    content = "content = '', contentless_delete = 1," if contentless else ""
    return f"""
CREATE VIRTUAL TABLE sighting_text USING fts5(
  ids, name, text,
  {content}
  tokenize = 'unicode61 remove_diacritics 2', prefix = '2 3'
);
CREATE VIRTUAL TABLE event_text USING fts5(
  subject, text,
  {content}
  tokenize = 'unicode61 remove_diacritics 2', prefix = '2 3'
);
"""


def supports_contentless_delete() -> bool:
    return sqlite3.sqlite_version_info >= (3, 43, 0)


def statements(script: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    quote = False
    i = 0
    while i < len(script):
        c = script[i]
        if quote:
            buf.append(c)
            if c == "'":
                if i + 1 < len(script) and script[i + 1] == "'":
                    buf.append(script[i + 1])
                    i += 2
                    continue
                quote = False
            i += 1
            continue
        if c == "'":
            quote = True
            buf.append(c)
        elif c == ";":
            stmt = "".join(buf).strip()
            if stmt:
                parts.append(stmt)
            buf = []
        else:
            buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def writer_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA foreign_keys = OFF")
    conn.execute("PRAGMA temp_store = MEMORY")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA journal_mode = WAL")


def configure_full_text(conn: sqlite3.Connection) -> None:
    # deletemerge is the 3.43 option the app turns off so a purge doesn't merge a whole segment at once.
    if not supports_contentless_delete():
        return
    for table in ("sighting_text", "event_text"):
        try:
            conn.execute(f"INSERT INTO {table}({table}, rank) VALUES('deletemerge', 0)")
        except sqlite3.Error:
            pass


def create(conn: sqlite3.Connection, now_ms: int) -> None:
    """An empty file: page size and auto_vacuum first, then one transaction for the tables."""
    conn.execute("PRAGMA page_size = 4096")
    conn.execute("PRAGMA auto_vacuum = INCREMENTAL")
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("BEGIN")
    try:
        for stmt in statements(TABLES):
            conn.execute(stmt)
        try:
            for stmt in statements(full_text_sql(supports_contentless_delete())):
                conn.execute(stmt)
        except sqlite3.Error as error:
            raise RuntimeError("history needs FTS5: " + str(error)) from None
        conn.executemany("INSERT INTO kind(id, name) VALUES(?1, ?2)", KINDS)
        conn.executemany("INSERT INTO event_type(id, name) VALUES(?1, ?2)", EVENT_TYPES)
        conn.executemany(
            "INSERT INTO meta(key, value) VALUES(?1, ?2)",
            (
                ("created", now_ms),
                ("app_version", "airbear-history"),
                ("history_recording", 1),
                ("history_keep_days", 30),
                ("history_voice_days", 7),
            ),
        )
        conn.execute(f"PRAGMA user_version = {VERSION}")
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    configure_full_text(conn)


def connect(path: str) -> sqlite3.Connection:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def open_database(path: str, now_ms: int) -> sqlite3.Connection:
    """Create the file or open one at version 5. Anything else is refused.

    page_size has to be the first statement on a new file, before user_version is even read.
    """
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    conn = connect(path)
    if new:
        create(conn, now_ms)
        writer_pragmas(conn)
        return conn
    writer_pragmas(conn)
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != VERSION:
        conn.close()
        raise RuntimeError(f"history database is schema version {version}, not {VERSION}")
    configure_full_text(conn)
    return conn
