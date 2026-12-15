#!/usr/bin/env python3
#
# A stand-in for dsd-neo, for airbear-dmr's tests and the app's on a Mac: it takes dsd-neo's arguments (--api PORT and
# -o are the ones it uses), writes a console fixture (dsd-neo's -Z dump) to standard error at the pace it was recorded,
# serves an API fixture on 127.0.0.1:PORT as dsd-neo's API does (the welcome line, replies to subscribe and to commands,
# the lines at the pace their seq numbers say) and sends readings (metrics lines) four times a second. With -o
# udp:HOST:PORT it sends the call's decoded voice there as dsd-neo does: 640-byte datagrams (20 ms of 8 kHz 16-bit
# audio, the one slot's on both channels), three at a time every 60 ms, ending 0.15 s before the call's event row, as
# the real decoder's did replaying the 23 October call (so it starts before the API shows the call). Then it does it
# all again, for ever unless told otherwise. Standard library only. See test/test-airbear-dmr.py for running
# airbear-dmr with it.
#
# The environment says what (airbear-dmr passes its environment on, but for DSD_NEO_*):
#
#   FAKE_DSD_CONSOLE  the console fixture (default test/dmr-fixtures/console-2026-10-30.txt: a call, two positions)
#   FAKE_DSD_API      the API fixture (default test/dmr-fixtures/dsd-neo-api-2026-10-30.jsonl: a call, two data rows)
#   FAKE_DSD_METRICS  the fixture whose metrics lines it sends, in turn (default dsd-neo-api-iq-2026-10-30.jsonl's,
#                     read from the radio path)
#   FAKE_DSD_SPEED    how many times faster than they were recorded (default 1)
#   FAKE_DSD_ROUNDS   how many times through (default 0: for ever)
#   FAKE_DSD_DELAY    seconds before the first round (default 0), sending readings meanwhile
#   FAKE_DSD_GAP      seconds between rounds (default 5)
#   FAKE_DSD_AFTER    once the rounds are done: "wait" (keep sending readings; the default), "quiet" (send nothing,
#                     keeping the connection, as a stuck dsd-neo would) or "exit" (exit status 3)
#   FAKE_DSD_CLIP     a percentage, such as 40.6: "WARNING: RF Level CLIP 40.6%: ..." in each round, alone on the
#                     air (a transmission too strong to decode), at FAKE_DSD_CLIP_AT seconds into the recording (default
#                     12, midway between the 30 October console's two positions)
#   FAKE_DSD_AUDIO    the call's decoded voice, 8 kHz mono 16-bit WAV (default
#                     test/dmr-fixtures/dm32uv-voice-decoded.wav: the 23 October call through dsd-neo, 4.68 s), or
#                     "none"; sent only with -o udp
#   FAKE_DSD_RECORD   a file it writes its arguments to, each command it's sent, when it wrote the clipping (just
#                     before) and when it sent the voice, one JSON line each
#   FAKE_DSD_GAIN     what it does with each rtl_set_gain in turn, separated by commas: "ok" (answers "ok": true, as
#                     dsd-neo does when its command queue takes one; the default, and for any after the list), "close"
#                     (closes the connection without answering) or "refuse" (answers "ok": false, "rejected")
#
import json
import os
import re
import socket
import sys
import threading
import time
import wave

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "dmr-fixtures")
METRICS_SECONDS = 0.25
SEQ_SECONDS = 0.05  # dsd-neo sends its five periodic topics four times a second: 20 seq numbers a second
DATAGRAM_SAMPLES = 160  # 20 ms at 8 kHz
BURST_DATAGRAMS = 3  # sent together, every 60 ms (a voice burst's three AMBE frames)
VOICE_BEFORE_ROW = 0.15  # seconds the last of a call's voice came before its event row (atc-pi2, 30 October)
VOICE_BEFORE_CALL = 0.11  # and the first before the call line that showed it, when there's no row


def setting(name: str, default: str) -> str:
    return os.environ.get(f"FAKE_DSD_{name}") or default


def record(entry: dict):
    path = os.environ.get("FAKE_DSD_RECORD")
    if path:
        with open(path, "a") as f:
            f.write(json.dumps(entry) + "\n")


def console_lines(path: str) -> list:
    """[(seconds from the first timestamp, line as bytes)]: lines without a timestamp ("15:44:47 Sync: ...") go with the
    one before."""
    lines, first, at = [], None, 0.0
    with open(path, "rb") as f:
        for raw in f:
            match = re.match(rb"(\d\d):(\d\d):(\d\d) Sync:", raw)
            if match:
                seconds = int(match.group(1)) * 3600 + int(match.group(2)) * 60 + int(match.group(3))
                first = seconds if first is None else first
                at = max(at, float(seconds - first))
            lines.append((at, raw))
    return lines


def api_lines(path: str) -> list:
    """[(seconds from the first, message)]: the fixture's telemetry but for metrics (sent on their own clock), paced by
    seq; the welcome and replies are left out (they're the server's own)."""
    lines, first = [], None
    with open(path) as f:
        for raw in f:
            message = json.loads(raw)
            if message.get("type") in (None, "welcome", "metrics") or "seq" not in message:
                continue
            first = message["seq"] if first is None else first
            lines.append(((message["seq"] - first) * SEQ_SECONDS, message))
    return lines


def output_address(args: list):
    """Where -o udp[:host:port] sends the decoded voice (dsd-neo's default 127.0.0.1:23456), or None."""
    if "-o" not in args or args.index("-o") + 1 >= len(args):
        return None
    parts = args[args.index("-o") + 1].split(":")
    if parts[0] != "udp":
        return None
    host = parts[1] if len(parts) > 1 and parts[1] else "127.0.0.1"
    return host, int(parts[2]) if len(parts) > 2 and parts[2] else 23456


def voice_datagrams(path: str, telemetry: list) -> list:
    """[(seconds, datagram)]: the voice in `path` (8 kHz mono 16-bit), as dsd-neo sends a lone slot's (the same on both
    channels), placed in the API fixture's first call: ending VOICE_BEFORE_ROW before its event row, or starting
    VOICE_BEFORE_CALL before the call line that first shows it."""
    with wave.open(path) as w:
        frames = w.readframes(w.getnframes())
    stereo = bytearray()
    for n in range(0, len(frames) - 1, 2):
        stereo += frames[n:n + 2] * 2
    size = DATAGRAM_SAMPLES * 4
    datagrams = [bytes(stereo[n:n + size]).ljust(size, b"\0") for n in range(0, len(stereo), size)]
    seconds = len(datagrams) * DATAGRAM_SAMPLES / 8000
    row = next((at for at, m in telemetry if m.get("type") == "event" and (m.get("row") or {}).get("category") == 2),
               None)
    call = next((at for at, m in telemetry if m.get("type") == "call" and
                 any(isinstance(s, dict) and s.get("state") == 2 for s in m.get("slots") or [])), None)
    if row is not None:
        start = max(0.0, row - VOICE_BEFORE_ROW - seconds)
    elif call is not None:
        start = max(0.0, call - VOICE_BEFORE_CALL)
    else:
        return []
    burst = BURST_DATAGRAMS * DATAGRAM_SAMPLES / 8000
    return [(start + (n // BURST_DATAGRAMS) * burst, datagram) for n, datagram in enumerate(datagrams)]


def metrics_lines(path: str) -> list:
    with open(path) as f:
        found = [json.loads(raw) for raw in f if '"type":"metrics"' in raw]
    return found or [{"type": "metrics", "available": True, "stream_active": True, "snr_db": 12.0, "cfo_hz": 0,
                      "carrier_lock": False}]


class Api:
    """dsd-neo's API, enough of it: any number of clients, each sent the welcome, a reply to each request, and the
    topics it subscribed to."""

    def __init__(self, port: int):
        self.clients = {}  # socket: subscribed topics
        self.lock = threading.Lock()
        self.seq = 0
        self.gains = [word.strip() for word in setting("GAIN", "").split(",") if word.strip()]
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(("127.0.0.1", port))
        self.listener.listen(8)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            conn, _ = self.listener.accept()
            welcome = {"type": "welcome", "protocol": 1, "auth_required": False,
                       "topics": ["call", "event", "system", "metrics", "quality", "status", "result"],
                       "commands": 184, "max_line": 262144}
            self._write(conn, welcome)
            with self.lock:
                self.clients[conn] = set()
            threading.Thread(target=self._read, args=(conn,), daemon=True).start()

    def _read(self, conn):
        try:
            for raw in conn.makefile("rb"):
                request = json.loads(raw)
                record({"command": request, "time": time.time()})
                if request.get("cmd") == "subscribe":
                    topics = request.get("topics") or (request.get("params") or {}).get("topics") or []
                    with self.lock:
                        self.clients[conn] = set(topics)
                    self._write(conn, {"id": request.get("id"), "ok": True, "topics": topics})
                    continue
                with self.lock:
                    then = self.gains.pop(0) if request.get("cmd") == "rtl_set_gain" and self.gains else "ok"
                if then == "close":
                    conn.shutdown(socket.SHUT_RDWR)
                    break
                if then == "refuse":
                    self._write(conn, {"id": request.get("id"), "ok": False, "cmd": request.get("cmd"),
                                       "error": {"code": "rejected",
                                                 "message": "not admitted: no decoder session is open"}})
                else:
                    self._write(conn, {"id": request.get("id"), "ok": True, "cmd": request.get("cmd"),
                                       "status": "queued"})
        except (OSError, ValueError):
            pass
        with self.lock:
            self.clients.pop(conn, None)
        conn.close()

    def _write(self, conn, message: dict):
        try:
            conn.sendall((json.dumps(message, separators=(",", ":")) + "\n").encode())
        except OSError:
            pass

    def publish(self, message: dict):
        with self.lock:
            self.seq += 1
            message = dict(message, seq=self.seq)
            clients = [c for c, topics in self.clients.items() if message.get("type") in topics]
        for conn in clients:
            self._write(conn, message)


def main():
    args = sys.argv[1:]
    record({"args": args})
    if "--api" not in args:
        sys.exit("fake-dsd-neo: --api PORT is needed")
    api = Api(int(args[args.index("--api") + 1]))

    speed = float(setting("SPEED", "1"))
    rounds = int(setting("ROUNDS", "0"))
    gap = float(setting("GAP", "5"))
    delay = float(setting("DELAY", "0"))
    after = setting("AFTER", "wait")
    clip = os.environ.get("FAKE_DSD_CLIP")
    clip_at = float(setting("CLIP_AT", "12"))
    console = console_lines(setting("CONSOLE", os.path.join(FIXTURES, "console-2026-10-30.txt")))
    telemetry = api_lines(setting("API", os.path.join(FIXTURES, "dsd-neo-api-2026-10-30.jsonl")))
    readings = metrics_lines(setting("METRICS", os.path.join(FIXTURES, "dsd-neo-api-iq-2026-10-30.jsonl")))
    address = output_address(args)
    audio = setting("AUDIO", os.path.join(FIXTURES, "dm32uv-voice-decoded.wav"))
    voice = voice_datagrams(audio, telemetry) if address and audio != "none" else []
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM) if voice else None

    quiet = threading.Event()

    def send_metrics():
        n = 0
        while not quiet.is_set():
            api.publish(readings[n % len(readings)])
            n += 1
            time.sleep(METRICS_SECONDS)

    threading.Thread(target=send_metrics, daemon=True).start()
    time.sleep(delay)

    done = 0
    while rounds == 0 or done < rounds:
        start = time.time()
        timeline = [(at, "console", line) for at, line in console] + [(at, "api", m) for at, m in telemetry] + \
            [(at, "voice", datagram) for at, datagram in voice]
        sent = 0
        if clip:
            timeline.append((clip_at, "console", f"WARNING: RF Level CLIP {clip}%: lower RF gain or add "
                                                 "filtering/attenuation\n".encode()))
        timeline.sort(key=lambda item: item[0])
        for at, where, item in timeline:
            delay = start + at / speed - time.time()
            if delay > 0:
                time.sleep(delay)
            if where == "console":
                # (the clipping's time as it's about to be written: airbear-dmr can't have it any sooner, and taken
                # after, it could be late by however long this process waited for the processor in between)
                match = re.search(rb"RF Level CLIP (\d+(?:\.\d+)?)%", item)
                if match:
                    record({"clip": float(match.group(1)), "time": time.time()})
                sys.stderr.buffer.write(item)
                sys.stderr.buffer.flush()
            elif where == "voice":
                try:
                    udp.sendto(item, address)
                except OSError:
                    pass
                sent += 1
                if sent in (1, len(voice)):
                    record({"voice": "first" if sent == 1 else "last", "datagrams": sent, "time": time.time()})
            else:
                api.publish(item)
        done += 1
        if rounds == 0 or done < rounds:
            time.sleep(gap / speed)

    if after == "exit":
        sys.exit(3)
    if after == "quiet":
        quiet.set()
    while True:
        time.sleep(3600)


if __name__ == "__main__":
    main()
