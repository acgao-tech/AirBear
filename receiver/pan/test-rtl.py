#!/usr/bin/env python3
"""Verify centered IQ, RTL commands, backpressure, and an optional real decoder."""

import argparse
import json
import math
import os
from pathlib import Path
import socket
import struct
import subprocess
import tempfile
import threading
import time


HERE = Path(__file__).resolve().parent
RATE = 1536000
CENTER = 441000000


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def exact(stream, count):
    data = b""
    while len(data) < count:
        chunk = stream.recv(count - len(data)) if hasattr(stream, "recv") else stream.read(count - len(data))
        if not chunk:
            raise EOFError("stream ended")
        data += chunk
    return data


def wait_until(predicate, seconds=3):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not become true")


class Source:
    def __init__(self, binary, path, rtl_port):
        self.port = rtl_port
        self.frames, self.events = [], []
        self.proc = subprocess.Popen([str(binary), "--iq-file", str(path), "--iq-loop",
                                      "--rate", str(RATE), "--center", str(CENTER)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threading.Thread(target=self.read_frames, daemon=True).start()
        threading.Thread(target=self.read_events, daemon=True).start()
        self.proc.stdin.write((json.dumps({"cmd": "rtl_tcp", "on": True, "port": rtl_port}) + "\n").encode())
        self.proc.stdin.flush()

    def read_frames(self):
        try:
            while True:
                header = exact(self.proc.stdout, 16)
                magic, version, kind, _sequence, length = struct.unpack("<IHHII", header)
                assert (magic, version) == (0x4E415053, 1)
                body = exact(self.proc.stdout, length)
                if kind == 1:
                    self.frames.append(struct.unpack_from("<qiihhhhqH", body))
        except EOFError:
            pass

    def read_events(self):
        for raw in self.proc.stderr:
            self.events.append(json.loads(raw))

    def connect(self, small_buffer=False):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            sock = socket.socket()
            if small_buffer:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.settimeout(0.25)
            try:
                sock.connect(("127.0.0.1", self.port))
                assert exact(sock, 12)[:4] == b"RTL0"
                sock.settimeout(2)
                return sock
            except (OSError, EOFError):
                sock.close()
                time.sleep(0.02)
        raise AssertionError("RTL TCP did not provide its header")

    def close(self):
        self.proc.terminate()
        try:
            self.proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


def command(sock, kind, value, fragmented=False):
    raw = struct.pack(">BI", kind, value)
    if fragmented:
        for byte in raw:
            sock.sendall(bytes([byte]))
            time.sleep(0.002)
    else:
        sock.sendall(raw)


def negotiate(sock):
    command(sock, 0x0a, 1)
    command(sock, 0x01, CENTER)
    command(sock, 0x02, RATE)


def rejected(sock):
    try:
        assert sock.recv(1) == b"", "incompatible request still produced IQ"
    except ConnectionResetError:
        pass
    finally:
        sock.close()


def real_decoder(source, binary):
    api, audio = port(), port()
    env = {**os.environ, "DSD_NEO_RTL_OFFSET_TUNING": "1"}
    args = [binary, "-fs", "-i", f"rtltcp:127.0.0.1:{source.port}:{CENTER}:0:0:48:0:2",
            "-o", f"udp:127.0.0.1:{audio}", "--frontend", "none", "-Z", "--api", str(api)]
    before = len(source.events)
    with tempfile.TemporaryFile() as output:
        proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=output)
        try:
            wait_until(lambda: any(value.get("cmd") == "set_rate" and value.get("rate") == RATE
                                   for value in source.events[before:]), 8)
            wait_until(lambda: any(value.get("cmd") == "set_freq" and value.get("hz") == CENTER
                                   for value in source.events[before:]), 8)
            time.sleep(1.5)
            assert proc.poll() is None, "real decoder exited during IQ input"
            errors = [value for value in source.events[before:] if value.get("kind") == "error"]
            assert not errors, errors
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            output.seek(0)
            text = output.read().decode(errors="replace")
            print(text[-1600:], flush=True)
    print("PASS: real dsd-neo requests centered 1.536 MS/s and continues reading IQ", flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pan")
    parser.add_argument("--decoder", help="optional packaged dsd-neo executable")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="airbear-rtl-test-") as directory:
        work = Path(directory)
        binary = Path(args.pan).resolve() if args.pan else work / "airbear-pan"
        if not args.pan:
            subprocess.run(["bash", str(HERE / "build-pan.sh"), str(binary)], check=True)
        pattern = bytes(value for sample in range(64)
                        for value in (round(127.5 + 60 * math.cos(2 * math.pi * sample / 64)),
                                      round(127.5 + 60 * math.sin(2 * math.pi * sample / 64))))
        path = work / "tone.cu8"
        path.write_bytes(pattern * 8192)
        source = Source(binary, path, port())
        try:
            sock = source.connect()
            command(sock, 0x0a, 1, fragmented=True)
            command(sock, 0x01, CENTER, fragmented=True)
            sock.settimeout(0.04)
            try:
                assert not sock.recv(1), "IQ arrived before the sample rate was confirmed"
            except socket.timeout:
                pass
            sock.settimeout(2)
            command(sock, 0x02, RATE, fragmented=True)
            data = exact(sock, 8192)
            assert (pattern * 66).find(data) >= 0, "IQ bytes or I/Q order changed"
            wait_until(lambda: bool(source.frames))
            rf0, spacing, count, _db0, _db1, _floor, _peak, peak_hz, _clip = source.frames[-1]
            assert rf0 == CENTER - RATE // 2
            assert 0 <= CENTER + RATE // 2 - (rf0 + spacing * count) < spacing
            assert abs(peak_hz - (CENTER + RATE // 64)) <= spacing
            extra = socket.create_connection(("127.0.0.1", source.port), timeout=2)
            extra.settimeout(2)
            rejected(extra)
            sock.close()
            print("PASS: custom port, fragmented commands, exact raw IQ and frequency geometry", flush=True)

            for kind, value in ((0x02, 2048000), (0x01, CENTER + RATE // 4), (0x0a, 0)):
                sock = source.connect()
                command(sock, kind, value)
                rejected(sock)
            print("PASS: incompatible rate, offset frequency and uncentered IQ are rejected", flush=True)

            before = len(source.events)
            sock = source.connect(small_buffer=True)
            negotiate(sock)
            exact(sock, 128)
            wait_until(lambda: any(value.get("text") == "rtl_tcp client cannot keep up"
                                   for value in source.events[before:]), 4)
            count = len(source.frames)
            time.sleep(0.15)
            assert len(source.frames) > count, "a slow decoder stalled the FFT"
            sock.close()
            print("PASS: a slow consumer ends at a clean connection boundary while FFT continues", flush=True)
            if args.decoder:
                real_decoder(source, args.decoder)
        finally:
            source.close()


if __name__ == "__main__":
    main()
