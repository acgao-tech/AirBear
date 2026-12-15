#!/usr/bin/env python3
"""Verify analog selectivity and stereo isolation with generated CU8 signals."""

import importlib.util
import json
import math
from pathlib import Path
import struct
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("make_iq", HERE.parent / "test/spectrum-iq/make_iq.py")
iq = importlib.util.module_from_spec(spec)
spec.loader.exec_module(iq)
RATE = 1024000
CENTER = 100000000


def magnitude(samples, rate, hz):
    angle = 2 * math.pi * hz / rate
    real = sum(value * math.cos(index * angle) for index, value in enumerate(samples))
    imag = sum(value * math.sin(index * angle) for index, value in enumerate(samples))
    return math.hypot(real, imag) / max(1, len(samples))


def run(binary, path, mode, bandwidth):
    commands = [{"cmd": "demod", "mode": mode, "vfo": CENTER,
                 "bandwidth": bandwidth, "squelch": -120 if mode == "cw" else 0}]
    result = subprocess.run([str(binary), "--iq-file", str(path), "--rate", str(RATE),
                             "--center", str(CENTER)],
                            input=("".join(json.dumps(value) + "\n" for value in commands)).encode(),
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, check=True)
    data, offset = result.stdout, 0
    samples, scopes, reports = [], [], []
    audio_rate = channels = None
    while offset < len(data):
        magic, version, kind, _sequence, length = struct.unpack_from("<IHHII", data, offset)
        assert (magic, version) == (0x4E415053, 1)
        offset += 16
        body = data[offset:offset + length]
        assert len(body) == length
        offset += length
        if kind == 2:
            audio_rate, channels = struct.unpack_from("<IH", body)
            samples.extend(struct.unpack("<%dh" % ((len(body) - 6) // 2), body[6:]))
        elif kind == 3:
            count = struct.unpack_from("<H", body)[0]
            scopes.append(struct.unpack("<%db" % (count * 2), body[2:]))
        elif kind == 4:
            reports.append(json.loads(body))
    return audio_rate, channels, samples, scopes, reports


def scope_level(scopes):
    # Ignore initial filter settling. A half-byte bound avoids log(0).
    values = [value for row in scopes[-2:] for value in row]
    assert values, "channel scope did not arrive"
    return max(0.5, math.sqrt(sum(value * value for value in values) / len(values)))


def verify():
    with tempfile.TemporaryDirectory(prefix="airbear-analog-") as directory:
        work = Path(directory)
        binary = work / "airbear-pan"
        subprocess.run(["bash", str(HERE / "build-pan.sh"), str(binary)], check=True)

        for left in (True, False):
            path = work / ("left.cu8" if left else "right.cu8")
            iq.write_pairs(path, iq.wfm_channel_iq(RATE, 0.75, left))
            rate, channels, samples, _scopes, reports = run(binary, path, "wfm", 200000)
            assert (rate, channels) == (48000, 2)
            assert any(value.get("stereo") is True for value in reports), "stereo did not lock"
            skip = int(0.3 * rate)
            levels = [magnitude(samples[channel::2][skip:], rate, 1000) for channel in (0, 1)]
            wanted, unwanted = levels if left else levels[::-1]
            separation = 20 * math.log10(wanted / max(1e-6, unwanted))
            assert separation >= 25, "stereo separation %.1f dB is below 25 dB" % separation
            print("PASS: %s isolation %.1f dB" % ("left" if left else "right", separation), flush=True)
            # A narrow broadcast filter must never claim stereo/RDS lock.
            _, _, _, _, narrow_reports = run(binary, path, "wfm", 80000)
            assert not any(value.get("stereo") is True for value in narrow_reports)

        path = work / "adjacent.cu8"
        iq.write_pairs(path, iq.tone_iq(RATE, 0.4, 90000, 0.6))
        narrow = scope_level(run(binary, path, "wfm", 80000)[3])
        wide = scope_level(run(binary, path, "wfm", 200000)[3])
        rejection = 20 * math.log10(wide / narrow)
        assert rejection >= 30, "80 kHz WFM filter rejection %.1f dB is below 30 dB" % rejection
        print("PASS: 80 kHz WFM rejects the 90 kHz carrier by %.1f dB" % rejection, flush=True)

        levels = {}
        for offset in (0, -500, 500):
            path = work / ("cw%d.cu8" % offset)
            iq.write_pairs(path, iq.tone_iq(RATE, 0.5, offset, 0.6))
            rate, channels, samples, scopes, _reports = run(binary, path, "cw", 50)
            levels[offset] = scope_level(scopes)
            if offset == 0:
                assert channels == 1 and rate == 16000
                audio = samples[int(rate * 0.15):]
                desired = magnitude(audio, rate, 700)
                assert desired > 1000, "selected CW carrier has no audible 700 Hz beat"
                assert desired > 20 * magnitude(audio, rate, 1200)
            else:
                wide = scope_level(run(binary, path, "cw", 1500)[3])
                assert wide > 20, "wide CW filter incorrectly rejects an in-band carrier"
        for offset in (-500, 500):
            rejection = 20 * math.log10(levels[0] / levels[offset])
            assert rejection >= 30, "50 Hz CW rejection %.1f dB is below 30 dB" % rejection
            print("PASS: 50 Hz CW rejects the %+d Hz carrier by %.1f dB" % (offset, rejection), flush=True)


if __name__ == "__main__":
    verify()
