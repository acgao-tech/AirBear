#!/usr/bin/env python3
#
# A stand-in for airbear-pan, for airbear-spectrum's tests: the stdin/stdout SPAN protocol of Docs/Spectrum.md
# section 4.1, and nothing else. It does not open a dongle. Standard library only.
#
# stdin is one JSON command a line (open, rate, tune, gain, view, demod, rtl_tcp, stop). stdout is binary SPAN
# frames (magic 0x4E415053, version 1): a canned spectrum frame at the view's bin count, and, while a demod is on,
# s16le PCM. stderr is JSON: {"kind":"ready"} as it starts, and a clip line when asked. Each frame is flushed.
#
# The environment (airbear-spectrum passes its own through):
#
#   FAKE_PAN_CLIP     a fraction, such as 0.002: that fraction of samples at the rails. The spectrum frame's clip
#                     field carries it, and {"kind":"clip","fraction":...} is written to stderr once a second.
#                     Unset means no clip (the field is 0 and no clip line).
#   FAKE_PAN_TONE     the PCM tone's frequency in hertz (default 1000). "none" sends no PCM.
#   FAKE_PAN_TONE_MS  how many milliseconds of that tone to send each time a demod is turned on (default 200).
#                     0 sends none. A demod of "off" stops it.
#   FAKE_PAN_RATE     the PCM sample rate (default 16000), one channel.
#   FAKE_PAN_RECORD   a file. Each command is appended as one JSON line, so a test can see open, tune and demod.
#
import json
import math
import os
import select
import struct
import sys
import time

SPAN = 0x4E415053
HEADER = struct.Struct("<IHHII")
SPECTRUM = struct.Struct("<qiihhhhqH")
AUDIO = struct.Struct("<IH")


def setting(name: str, default: str) -> str:
    return os.environ.get(f"FAKE_PAN_{name}") or default


def record(obj: dict):
    path = os.environ.get("FAKE_PAN_RECORD")
    if not path:
        return
    with open(path, "a") as f:
        f.write(json.dumps(obj) + "\n")


def stderr_line(obj: dict):
    sys.stderr.write(json.dumps(obj, separators=(",", ":")) + "\n")
    sys.stderr.flush()


class Pan:
    def __init__(self):
        self.seq = 0
        self.center = 98_500_000
        self.rate = 2_048_000
        self.rf0 = self.center - self.rate // 2
        self.rf1 = self.center + self.rate // 2
        self.bins = 800
        self.fps = 15
        self.demod = "off"
        self.audio_rate = int(setting("RATE", "16000"))
        self.tone_hz = 0 if setting("TONE", "1000") == "none" else int(setting("TONE", "1000"))
        self.tone_ms = int(setting("TONE_MS", "200"))
        self.tone_left = 0
        self.phase = 0.0
        clip = os.environ.get("FAKE_PAN_CLIP")
        self.clip = float(clip) if clip not in (None, "") else 0.0
        self.clip_lines = clip not in (None, "")
        self.next_clip = time.monotonic() + 1
        self.running = True

    def frame(self, kind: int, payload: bytes):
        sys.stdout.buffer.write(HEADER.pack(SPAN, 1, kind, self.seq, len(payload)) + payload)
        sys.stdout.buffer.flush()
        self.seq += 1

    def spectrum(self):
        n = self.bins
        width = max(1, self.rf1 - self.rf0)
        bin_hz = max(1, int(round(width / n))) if n else 1
        peak = n // 2
        bins = bytes(200 if i == peak else 40 for i in range(n))
        clip = max(0, min(65535, int(round(self.clip * 10000))))
        payload = SPECTRUM.pack(self.rf0, bin_hz, n, -120, 0, -900, -280, self.rf0 + peak * bin_hz, clip) + bins
        self.frame(1, payload)

    def audio(self):
        count = max(1, self.audio_rate // 50)  # 20 ms
        samples = []
        for _ in range(count):
            samples.append(int(8000 * math.sin(self.phase)))
            self.phase += 2 * math.pi * self.tone_hz / self.audio_rate
        payload = AUDIO.pack(self.audio_rate, 1) + struct.pack("<" + "h" * count, *samples)
        self.frame(2, payload)
        self.tone_left -= count

    def command(self, obj: dict):
        record(obj)
        cmd = obj.get("cmd")
        if cmd == "stop":
            self.running = False
            return
        if cmd == "tune" and isinstance(obj.get("center"), int):
            self.center = obj["center"]
        elif cmd == "rate" and isinstance(obj.get("rate"), int):
            self.rate = obj["rate"]
        elif cmd == "view":
            if isinstance(obj.get("rf0"), int) and isinstance(obj.get("rf1"), int) and obj["rf1"] > obj["rf0"]:
                self.rf0, self.rf1 = obj["rf0"], obj["rf1"]
            if isinstance(obj.get("bins"), int) and obj["bins"] > 0:
                self.bins = obj["bins"]
            if isinstance(obj.get("fps"), int) and obj["fps"] > 0:
                self.fps = obj["fps"]
        elif cmd == "demod":
            mode = obj.get("mode") or "off"
            self.demod = mode
            if mode == "off" or self.tone_hz == 0 or self.tone_ms <= 0:
                self.tone_left = 0
            else:
                self.tone_left = max(1, int(self.audio_rate * self.tone_ms / 1000))
                self.phase = 0.0

    def once(self):
        if self.clip_lines and time.monotonic() >= self.next_clip:
            stderr_line({"kind": "clip", "fraction": self.clip})
            self.next_clip += 1
        self.spectrum()
        if self.demod != "off" and self.tone_left > 0:
            self.audio()


def main():
    pan = Pan()
    pending = b""
    stderr_line({"kind": "ready"})
    pan.once()
    while pan.running:
        timeout = 1 / max(1, min(pan.fps, 50))
        ready, _, _ = select.select([sys.stdin], [], [], timeout)
        if ready:
            chunk = os.read(sys.stdin.fileno(), 8192)
            if not chunk:
                return
            pending += chunk
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if isinstance(obj, dict):
                    pan.command(obj)
        if pan.running:
            pan.once()


if __name__ == "__main__":
    main()
