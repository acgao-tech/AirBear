#
# airbear-history: record the Pi's feeds and serve the file on port 30200.
#
from __future__ import annotations

import json
import os
import signal
import sys
import threading
import time

from .api import serve
from .feeds import PORTS, start_feeds
from .recorder import Recorder
from .voice import start_voice

RUN_DIR = "/run/airbear"
STATUS_PATH = f"{RUN_DIR}/history.json"
DEFAULT_DB = "/var/lib/airbear/history/History.sqlite"
DEFAULT_PORT = 30200


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def main() -> None:
    path = os.environ.get("AIRBEAR_HISTORY_DB", DEFAULT_DB)
    try:
        port = int(os.environ.get("AIRBEAR_HISTORY_PORT", str(DEFAULT_PORT)))
    except ValueError:
        port = DEFAULT_PORT
    recorder = Recorder(path)
    server = serve(recorder, port)
    log(f"history listening on {server.port}")
    stop = threading.Event()

    def request_stop(_signum, _frame):
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    if os.environ.get("AIRBEAR_HISTORY_FEEDS", "1") != "0":
        for name in PORTS:
            recorder.feed_state[name] = "down"
        start_feeds(recorder, stop)
        start_voice(recorder, stop)
    last_flush = time.monotonic()
    last_status = 0.0
    try:
        while not stop.is_set():
            stop.wait(0.2)
            mono = time.monotonic()
            if recorder.due(mono) or mono - last_flush >= 30:
                recorder.flush()
                last_flush = mono
            if mono - last_status >= 5:
                write_status(recorder)
                last_status = mono
    finally:
        stop.set()
        recorder.flush()
        write_status(recorder)
        server.close()
        recorder.close()


def write_status(recorder: Recorder) -> None:
    if not os.path.isdir(RUN_DIR):
        return
    try:
        body = recorder.settings()
    except Exception:
        return
    document = {
        "state": "recording" if body["recording"] else "paused",
        "bytes": body["bytes"],
        "sightings": body["sightings"],
        "reports": body["reports"],
        "feeds": {name: recorder.feed_state.get(name, "down") for name in PORTS},
    }
    temporary = STATUS_PATH + ".tmp"
    try:
        with open(temporary, "w", encoding="utf-8") as handle:
            json.dump(document, handle)
            handle.write("\n")
        os.replace(temporary, STATUS_PATH)
    except OSError:
        pass
