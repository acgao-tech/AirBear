#
# History's TCP API, one JSON object per line, on port 30200 (AIRBEAR_HISTORY_PORT).
# The first line a connection reads is the hello, before it sends anything.
#
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import sqlite3
import tempfile
import threading

from .codec import iround
from .recorder import RULES, Report
from .schema import VERSION

HELLO = json.dumps({"event": "hello", "protocol": 1, "role": "history", "schema": VERSION}) + "\n"
MAX_LINE = 512 * 1024
MAX_CHUNK = 256 * 1024
MAX_UPLOAD = 2 * 1024 * 1024 * 1024
RESOURCE_IDLE_TIMEOUT = 60
SAFE_INT = 1 << 53
INT64_MAX = (1 << 63) - 1
INT64_MIN = -(1 << 63)

def guard_sql(sql: str) -> str | None:
    """Why `sql` is not a single read, or None when it is. A semicolon outside a string is rejected."""
    if not isinstance(sql, str) or not sql.strip():
        return "empty"
    if _has_semicolon(sql):
        return "one statement"
    word = _statement_word(sql)
    if word == "PRAGMA":
        compact = " ".join(sql.split()).lower()
        if compact.startswith(("pragma user_version", "pragma table_info", "pragma table_list", "pragma page_count", "pragma page_size")):
            return None
        return "pragma"
    if word != "SELECT":
        return "not a read"
    return None


def bind_arg(value):
    """Convert a JSON argument without changing text into an integer."""
    if value is None or isinstance(value, bool):
        return None if value is None else (1 if value else 0)
    if isinstance(value, int):
        if INT64_MIN <= value <= INT64_MAX:
            return value
        return str(value)
    if isinstance(value, float):
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and set(value) == {"b"} and isinstance(value["b"], str):
        try:
            return base64.standard_b64decode(value["b"])
        except (ValueError, TypeError):
            raise ValueError("bad blob") from None
    raise ValueError("bad arg")


def encode_value(value, typed=False):
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, int):
        if abs(value) <= SAFE_INT:
            return value
        return {"i": str(value)} if typed else str(value)
    if isinstance(value, float):
        return value
    if isinstance(value, bytes):
        return {"b": base64.standard_b64encode(value).decode("ascii")}
    return value


class Server:
    def __init__(self, recorder, port: int = 0):
        self.recorder = recorder
        self.sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        self.sock.bind(("::", port))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(16)
        self._closed = False
        self.thread = threading.Thread(target=self._accept, name="history-api", daemon=True)
        self.thread.start()

    def close(self) -> None:
        self._closed = True
        try:
            self.sock.close()
        except OSError:
            pass

    def _accept(self) -> None:
        while not self._closed:
            try:
                conn, _addr = self.sock.accept()
            except OSError:
                return
            threading.Thread(target=self._client, args=(conn,), daemon=True).start()

    def _client(self, conn: socket.socket) -> None:
        upload = _Upload()
        pages = _QueryPages()
        try:
            conn.settimeout(RESOURCE_IDLE_TIMEOUT)
            conn.sendall(HELLO.encode("ascii"))
            pending = b""
            while not self._closed:
                try:
                    data = conn.recv(65536)
                except socket.timeout:
                    # Keep ordinary idle connections usable. Release snapshots and partial uploads promptly.
                    if pending or pages.queries or upload.file is not None:
                        return
                    continue
                if not data:
                    return
                pending += data
                if len(pending) > MAX_LINE and b"\n" not in pending:
                    return
                while b"\n" in pending:
                    raw, pending = pending.split(b"\n", 1)
                    if len(raw) > MAX_LINE:
                        return
                    if not raw.strip():
                        continue
                    reply = handle(self.recorder, raw.decode("utf-8", "replace").rstrip("\r"), upload, pages)
                    conn.sendall(json.dumps(reply).encode("utf-8") + b"\n")
        except (OSError, ValueError):
            return
        finally:
            pages.close()
            upload.abort()
            try:
                conn.close()
            except OSError:
                pass


def serve(recorder, port: int = 0) -> Server:
    return Server(recorder, port)


def handle(recorder, line: str, upload: _Upload, pages) -> dict:
    try:
        message = json.loads(line)
    except json.JSONDecodeError:
        return {"id": None, "ok": False, "error": "invalid", "message": "not json"}
    if not isinstance(message, dict):
        return {"id": None, "ok": False, "error": "invalid", "message": "not an object"}
    ident = message.get("id")
    op = message.get("op")
    try:
        if op == "query":
            return _query(recorder, ident, message, pages)
        if op == "query-next":
            return pages.next(ident, message.get("cursor"))
        if op == "query-close":
            pages.drop(message.get("cursor"))
            return {"id": ident, "ok": True}
        if op == "settings":
            return _settings(recorder, ident, message)
        if op == "delete":
            recorder.delete_all()
            return {"id": ident, "ok": True}
        if op == "privacy":
            sender, kind, action = message.get("sender"), message.get("kind"), message.get("action")
            if not isinstance(sender, str) or len(sender) > 256 or isinstance(kind, bool) or not isinstance(kind, int) or not isinstance(action, str):
                raise ValueError("privacy decision")
            recorder.privacy(sender, kind, action)
            return {"id": ident, "ok": True}
        if op == "ingest":
            return _ingest(recorder, ident, message)
        if op == "upload":
            return _upload(recorder, ident, message, upload)
    except sqlite3.Error as error:
        text = str(error).replace(recorder.path, "database")
        return {"id": ident, "ok": False, "error": "sql", "message": text}
    except ValueError as error:
        return {"id": ident, "ok": False, "error": "invalid", "message": str(error)}
    return {"id": ident, "ok": False, "error": "invalid", "message": "unknown op"}


def _query(recorder, ident, message: dict, pages) -> dict:
    sql = message.get("sql")
    if not isinstance(sql, str):
        return {"id": ident, "ok": False, "error": "invalid", "message": "sql"}
    reason = guard_sql(sql)
    if reason:
        return {"id": ident, "ok": False, "error": "invalid", "message": reason}
    raw_args = message.get("args") or []
    if not isinstance(raw_args, list):
        return {"id": ident, "ok": False, "error": "invalid", "message": "args"}
    args = [bind_arg(value) for value in raw_args]
    return pages.start(recorder, ident, sql, args, message.get("paged") is True, message.get("typed") is True)


class _QueryPages:
    """Open reads belong to one client and close on completion, cancellation, or disconnect."""

    def __init__(self):
        self.queries = {}
        self.counter = 0

    def start(self, recorder, ident, sql, args, paged, typed):
        if len(self.queries) >= 4:
            raise ValueError("too many open queries")
        query = recorder.open_query(sql, args, typed=typed)
        self.counter += 1
        token = self.counter
        self.queries[token] = query
        try:
            reply = self.next(ident, token)
            if not paged and "cursor" in reply:
                self.drop(token)
                raise ValueError("query requires pagination")
            return reply
        except Exception:
            self.drop(token)
            raise

    def next(self, ident, token):
        if isinstance(token, bool) or not isinstance(token, int) or token not in self.queries:
            raise ValueError("unknown query cursor")
        query = self.queries[token]
        try:
            rows, more = query.page()
        except Exception:
            self.drop(token)
            raise
        reply = {"id": ident, "ok": True, "rows": rows}
        if more:
            reply["cursor"] = token
        else:
            self.drop(token)
        return reply

    def drop(self, token):
        query = self.queries.pop(token, None) if isinstance(token, int) and not isinstance(token, bool) else None
        if query is not None:
            query.close()

    def close(self):
        for token in list(self.queries):
            self.drop(token)


def _settings(recorder, ident, message: dict) -> dict:
    recording = message.get("recording", None) if "recording" in message else None
    keep = message.get("keepDays", None) if "keepDays" in message else None
    voice = message.get("voiceDays", None) if "voiceDays" in message else None
    feeds = message.get("excludedFeeds")
    configs = message.get("excludedConfigs")
    for key, values in (("excludedFeeds", feeds), ("excludedConfigs", configs)):
        if values is not None and (not isinstance(values, list) or len(values) > 1000 or
                                   any(not isinstance(value, str) or len(value) > 256 for value in values)):
            return {"id": ident, "ok": False, "error": "invalid", "message": key}
    if keep is not None and (isinstance(keep, bool) or not isinstance(keep, int)):
        return {"id": ident, "ok": False, "error": "invalid", "message": "keepDays"}
    if voice is not None and (isinstance(voice, bool) or not isinstance(voice, int)):
        return {"id": ident, "ok": False, "error": "invalid", "message": "voiceDays"}
    # a get has none of the three; a set has any subset
    if any(key in message for key in ("recording", "keepDays", "voiceDays", "excludedFeeds", "excludedConfigs")):
        problem = recorder.update_settings(recording=recording, keep_days=keep, voice_days=voice,
                                           excluded_feeds=feeds, excluded_configs=configs)
        if problem:
            return {"id": ident, "ok": False, "error": "invalid", "message": problem}
    body = recorder.settings()
    body["id"] = ident
    body["ok"] = True
    return body


def _ingest(recorder, ident, message: dict) -> dict:
    items = message.get("items")
    if not isinstance(items, list):
        return {"id": ident, "ok": False, "error": "invalid", "message": "items"}
    if len(items) > 500:
        return {"id": ident, "ok": False, "error": "invalid", "message": "too many"}
    stored = 0
    for item in items:
        report = _item(item)
        if report is None:
            continue
        if recorder.report(report):
            stored += 1
    if stored:
        recorder.flush()
    return {"id": ident, "ok": True, "stored": stored}


def _item(item) -> Report | None:
    if not isinstance(item, dict):
        return None
    sender = item.get("sender")
    kind = item.get("kind")
    feed = item.get("feed")
    t = item.get("t")
    if not isinstance(sender, str) or not sender or isinstance(kind, bool) or not isinstance(kind, int) or kind not in RULES:
        return None
    if not isinstance(feed, str) or not feed:
        return None
    if isinstance(t, bool) or not isinstance(t, (int, float)) or isinstance(t, float) and not t.is_integer():
        return None
    t = int(t)
    lat = item.get("lat", None)
    lon = item.get("lon", None)
    if lat is not None or lon is not None:
        if isinstance(lat, bool) or isinstance(lon, bool) or not isinstance(lat, int) or not isinstance(lon, int):
            return None
        if abs(lat) > 90_000_000 or abs(lon) > 180_000_000:
            return None
    event = item.get("event")
    if event is not None:
        if not isinstance(event, dict) or isinstance(event.get("type"), bool) or not isinstance(event.get("type"), int):
            return None
    if lat is None and lon is None and event is None and "lat" in item:
        pass
    internet = item.get("internet", True)
    if not isinstance(internet, bool):
        return None
    record = item.get("record", None)
    if record is not None and not isinstance(record, dict):
        return None
    flags = item.get("flags", 0)
    if flags is None:
        flags = 0
    if isinstance(flags, bool) or not isinstance(flags, int):
        return None

    def optional_int(key):
        value = item.get(key)
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            return False
        return value

    alt = optional_int("alt")
    speed = optional_int("speed")
    heading = optional_int("heading")
    if alt is False or speed is False or heading is False:
        return None
    label = item.get("label")
    detail = item.get("detail")
    if label is not None and not isinstance(label, str):
        return None
    if detail is not None and not isinstance(detail, str):
        return None
    config_id = item.get("configId")
    if config_id is not None and not isinstance(config_id, str):
        return None
    source_type = item.get("type") if isinstance(item.get("type"), str) else None
    source_name = item.get("name") if isinstance(item.get("name"), str) else None
    host = item.get("host") if isinstance(item.get("host"), str) else None
    relayed = bool(item.get("relayed", False))
    adsc = bool(item.get("adsc", False))
    return Report(
        sender=sender, kind=kind, feed=feed, t=t, lat=lat, lon=lon, alt=alt, speed=speed, heading=heading,
        relayed=relayed, adsc=adsc, label=label, detail=detail, emergency=bool(flags & 1), internet=internet,
        flags=flags, record=record, event=event, config_id=config_id, source_type=source_type,
        source_name=source_name, host=host, callsign=label,
    )


def _upload(recorder, ident, message: dict, upload: _Upload) -> dict:
    seq = message.get("seq")
    if isinstance(seq, bool) or not isinstance(seq, int):
        upload.abort()
        return {"id": ident, "ok": False, "error": "invalid", "message": "seq"}
    if seq != upload.seq:
        upload.abort()
        return {"id": ident, "ok": False, "error": "invalid", "message": "seq"}
    if seq == 0:
        digest = message.get("sha256")
        if not isinstance(digest, str) or len(digest) != 64 or any(c not in "0123456789abcdefABCDEF" for c in digest):
            upload.abort()
            return {"id": ident, "ok": False, "error": "invalid", "message": "sha256"}
        upload.digest = digest.lower()
        directory = os.path.dirname(recorder.path) or "."
        handle_fd, upload.path = tempfile.mkstemp(prefix="history-upload-", dir=directory)
        upload.file = os.fdopen(handle_fd, "wb")
    data = message.get("data", "")
    if data:
        if not isinstance(data, str):
            upload.abort()
            return {"id": ident, "ok": False, "error": "invalid", "message": "data"}
        try:
            blob = base64.standard_b64decode(data)
        except (ValueError, TypeError):
            upload.abort()
            return {"id": ident, "ok": False, "error": "invalid", "message": "data"}
        if len(blob) > MAX_CHUNK:
            upload.abort()
            return {"id": ident, "ok": False, "error": "invalid", "message": "chunk"}
        upload.size += len(blob)
        if upload.size > MAX_UPLOAD:
            upload.abort()
            return {"id": ident, "ok": False, "error": "invalid", "message": "too large"}
        assert upload.file is not None
        upload.file.write(blob)
    upload.seq += 1
    if not message.get("eof"):
        return {"id": ident, "ok": True}
    if upload.file is None or upload.digest is None:
        upload.abort()
        return {"id": ident, "ok": False, "error": "invalid", "message": "sha256"}
    upload.file.close()
    upload.file = None
    digest = hashlib.sha256()
    with open(upload.path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != upload.digest:
        upload.abort()
        return {"id": ident, "ok": False, "error": "invalid", "message": "checksum"}
    result = recorder.adopt(upload.path)
    if result == "busy":
        upload.abort()
        return {"id": ident, "ok": False, "error": "busy", "message": "sightings"}
    if result == "schema":
        upload.abort()
        return {"id": ident, "ok": False, "error": "schema", "message": "user_version"}
    if result:
        upload.abort()
        return {"id": ident, "ok": False, "error": "invalid", "message": result}
    # adopt renamed the temp file onto the database; don't delete it
    upload.path = None
    upload.seq = 0
    upload.digest = None
    upload.size = 0
    return {"id": ident, "ok": True}


class _Upload:
    def __init__(self):
        self.seq = 0
        self.file = None
        self.path: str | None = None
        self.digest: str | None = None
        self.size = 0

    def abort(self) -> None:
        if self.file is not None:
            try:
                self.file.close()
            except OSError:
                pass
            self.file = None
        _drop(self.path)
        self.path = None
        self.seq = 0
        self.digest = None
        self.size = 0


def _drop(path: str | None) -> None:
    if not path:
        return
    try:
        os.remove(path)
    except OSError:
        pass


def _has_semicolon(sql: str) -> bool:
    quote = False
    i = 0
    while i < len(sql):
        char = sql[i]
        if quote:
            if char == "'":
                if i + 1 < len(sql) and sql[i + 1] == "'":
                    i += 2
                    continue
                quote = False
            i += 1
            continue
        if char == "'":
            quote = True
        elif char == ";":
            return True
        i += 1
    return False


def _statement_word(sql: str) -> str:
    word, index = _word(sql, 0)
    if word != "WITH":
        return word
    word, index = _word(sql, index)
    if word == "RECURSIVE":
        word, index = _word(sql, index)
    while word:
        index = _skip_ws(sql, index)
        if index < len(sql) and sql[index] == "(":
            end = _skip_parens(sql, index)
            if end is None:
                return ""
            nxt, after = _word(sql, end)
            if nxt != "AS":
                return ""
            index = after
        else:
            nxt, index = _word(sql, index)
            if nxt != "AS":
                return ""
        index = _skip_ws(sql, index)
        if index >= len(sql) or sql[index] != "(":
            return ""
        index = _skip_parens(sql, index)
        if index is None:
            return ""
        word, index = _word(sql, index)
        if word != ",":
            return word
        word, index = _word(sql, index)
    return ""


def _word(sql: str, index: int) -> tuple[str, int]:
    index = _skip_ws(sql, index)
    start = index
    while index < len(sql) and (sql[index].isalnum() or sql[index] == "_"):
        index += 1
    return sql[start:index].upper(), index


def _skip_ws(sql: str, index: int) -> int:
    while index < len(sql) and sql[index].isspace():
        index += 1
    return index


def _skip_parens(sql: str, index: int) -> int | None:
    depth = 0
    quote = False
    while index < len(sql):
        char = sql[index]
        if quote:
            if char == "'":
                if index + 1 < len(sql) and sql[index + 1] == "'":
                    index += 2
                    continue
                quote = False
            index += 1
            continue
        if char == "'":
            quote = True
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    return None
