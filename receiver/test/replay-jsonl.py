#!/usr/bin/env python3
#
# Serves a captured ADS-B feed again, as if it were live, so the app can be pointed at this computer and every check
# repeated: readsb JSON lines (a capture of port 30047) or SBS lines (port 30003).
#
#   ./replay-jsonl.py capture.jsonl            serves on 30047
#   ./replay-jsonl.py capture.txt --port 30003
#
# Each client gets the lines paced as they were recorded, with their times moved to now so ages and freshness read
# correctly, from the start again when the file ends. Copy a line and edit it to try something the sky didn't offer:
# an emergency squawk, a rare category, a made-up key.
#
import argparse
import datetime
import json
import socket
import sys
import threading
import time


def line_time(line: str):
    """The time a line was recorded: readsb's "now", or the SBS received date and time (UTC)."""
    if line.startswith("{"):
        try:
            return float(json.loads(line).get("now"))
        except (ValueError, TypeError):
            return None
    parts = line.split(",")
    if line.startswith("MSG,") and len(parts) >= 8:
        try:
            when = datetime.datetime.strptime(f"{parts[6]} {parts[7]}", "%Y/%m/%d %H:%M:%S.%f")
            return when.replace(tzinfo=datetime.timezone.utc).timestamp()
        except ValueError:
            return None
    return None


def retimed(line: str, now: float) -> str:
    if line.startswith("{"):
        try:
            record = json.loads(line)
        except ValueError:
            return line
        record["now"] = round(now, 3)
        return json.dumps(record, separators=(",", ":"))
    parts = line.split(",")
    if line.startswith("MSG,") and len(parts) >= 10:
        when = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
        parts[6] = parts[8] = when.strftime("%Y/%m/%d")
        parts[7] = parts[9] = when.strftime("%H:%M:%S.") + f"{when.microsecond // 1000:03d}"
        return ",".join(parts)
    return line


def serve(client: socket.socket, lines: list, speed: float):
    try:
        while True:
            start, first = time.time(), None
            for line in lines:
                recorded = line_time(line)
                if recorded is not None:
                    first = recorded if first is None else first
                    wait = start + (recorded - first) / speed - time.time()
                    if wait > 0:
                        time.sleep(min(wait, 10))
                ending = "\r\n" if line.startswith("MSG,") else "\n"
                client.sendall((retimed(line, time.time()) + ending).encode())
    except OSError:
        pass
    finally:
        client.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Replays a captured ADS-B feed on a TCP port.")
    parser.add_argument("capture")
    parser.add_argument("--port", type=int, default=30047)
    parser.add_argument("--speed", type=float, default=1.0, help="2 plays twice as fast")
    args = parser.parse_args()

    with open(args.capture) as f:
        lines = [line.rstrip("\r\n") for line in f if line.strip()]
    if not lines:
        sys.exit(f"{args.capture} is empty")

    server = socket.create_server(("", args.port), reuse_port=True)
    print(f"Serving {len(lines)} lines from {args.capture} on port {args.port}", flush=True)
    while True:
        client, address = server.accept()
        print(f"Client {address[0]}", flush=True)
        threading.Thread(target=serve, args=(client, lines, args.speed), daemon=True).start()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
