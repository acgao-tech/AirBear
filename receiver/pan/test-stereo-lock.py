#!/usr/bin/env python3
"""Hold WFM stereo and RDS through the programme, fading and noise that made the old lock flap.

The old detector compared the pilot with one-pole probes at 16.5 and 21.5 kHz. Treble near the 15 kHz edge
and the L-R sideband near 23 kHz leaked into them, and one failing sample dropped stereo. On atc-pi2 that
was 3 to 6 stereo changes a second on the strongest stations, each a 6 dB jump in centre level, and RDS
lost sync each time. These generated broadcasts reproduce that: the old binary changes 15 times on the
first. Stereo must now be taken once and kept, fade in, keep centre level, and leave a noisy station mono.
"""

import argparse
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
SECONDS = 2.5
AUDIO_RATE = 48000
RDS = (0x1234, "AIRBEAR ")

# Name, generator arguments. Pilot-to-noise in the pilot's band is about 80 dB-Hz unless noise is added:
# 18 kHz rms of multiplex noise is 35 dB-Hz, 4.55 kHz is 47.
CASES = {
    # Programme into both guard-band edges, RDS turning against the pilot, a 100 ms noise burst at
    # 1.0 s, and a new programme service name from 1.15 s.
    "programme": dict(burst=(1.0, 0.1, 18000.0), rds=RDS + ("STEREO  ", 1.15)),
    # Multipath-like noise swinging 42 to 52 dB-Hz at 1.3 Hz, across the old single threshold.
    "fading": dict(mux_noise_hz=4550.0, noise_swing_db=5.0, rds=RDS),
    # Steady at 35 dB-Hz: too noisy for stereo.
    "weak": dict(mux_noise_hz=18000.0, rds=RDS),
    # A mono station, treble and all, with no pilot.
    "mono": dict(pilot=0.0),
}


def start(binary, path):
    command = {"cmd": "demod", "mode": "wfm", "vfo": CENTER, "bandwidth": 200000, "squelch": 0, "deemphUs": 75}
    process = subprocess.Popen([str(binary), "--iq-file", str(path), "--rate", str(RATE), "--center", str(CENTER)],
                               stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    process.stdin.write((json.dumps(command) + "\n").encode())
    process.stdin.close()
    return process


def collect(process):
    """Audio as (left, right), and each RDS report with its time in seconds of audio before it."""
    data = process.stdout.read()
    assert process.wait(timeout=30) == 0, "airbear-pan failed"
    offset, left, right, reports = 0, [], [], []
    while offset < len(data):
        magic, version, kind, _sequence, length = struct.unpack_from("<IHHII", data, offset)
        assert (magic, version) == (0x4E415053, 1)
        body = data[offset + 16:offset + 16 + length]
        offset += 16 + length
        if kind == 2:
            rate, channels = struct.unpack_from("<IH", body)
            assert (rate, channels) == (AUDIO_RATE, 2)
            pcm = struct.unpack("<%dh" % ((len(body) - 6) // 2), body[6:])
            left.extend(pcm[0::2])
            right.extend(pcm[1::2])
        elif kind == 4:
            reports.append((len(left) / AUDIO_RATE, json.loads(body)))
    return left, right, reports


def changes(reports):
    state, count = False, 0
    for _time, report in reports:
        if bool(report.get("stereo")) != state:
            state = not state
            count += 1
    return count


def rms(values):
    return math.sqrt(sum(v * v for v in values) / max(1, len(values)))


def check_fade(left, right):
    """L-R must rise over the 60 ms crossfade, and the centre (L+R)/2 must not change level."""
    window = AUDIO_RATE // 100
    side, centre = [], []
    for start_at in range(0, int(1.0 * AUDIO_RATE), window):
        l, r = left[start_at:start_at + window], right[start_at:start_at + window]
        side.append(rms([a - b for a, b in zip(l, r)]) / 2)
        centre.append(rms([a + b for a, b in zip(l, r)]) / 2)
    ratio = [s / max(1.0, c) for s, c in zip(side, centre)]
    steady = sorted(ratio[50:95])[22]
    t10 = next(k for k, value in enumerate(ratio) if value >= 0.1 * steady)
    t90 = next(k for k in range(t10, len(ratio)) if ratio[k] >= 0.9 * steady)
    rise = (t90 - t10) * 10
    assert rise >= 30, "stereo switched in %d ms; it must fade over 60" % rise
    jump = 20 * math.log10(sum(centre[t90 + 1:t90 + 4]) / sum(centre[t10 - 3:t10]))
    assert abs(jump) <= 3, "centre level changed %.1f dB when stereo began" % jump
    print("PASS: stereo fades in over %d ms; centre level changes %+.1f dB" % (rise, jump), flush=True)


def verify(binary):
    with tempfile.TemporaryDirectory(prefix="airbear-stereo-lock-") as directory:
        work = Path(directory)
        runs = {}
        for name, arguments in CASES.items():
            path = work / (name + ".cu8")
            path.write_bytes(iq.wfm_broadcast_cu8(RATE, SECONDS, **arguments))
            runs[name] = start(binary, path)
        results = {name: collect(process) for name, process in runs.items()}

    left, right, reports = results["programme"]
    first = next((time for time, report in reports if report.get("stereo")), None)
    assert first is not None and first <= 0.5, "stereo did not lock within 0.5 s (%s)" % first
    count = changes(reports)
    assert count == 1 and reports[-1][1].get("stereo") is True, \
        "stereo changed %d times on a strong station with a 100 ms noise burst" % count
    names = [report.get("ps") for _time, report in reports if report.get("pi") == "1234"]
    assert "AIRBEAR " in names and names[-1] == "STEREO  ", "RDS names %s" % names
    print("PASS: strong station locks at %.2f s and holds stereo and RDS through a 100 ms burst" % first,
          flush=True)
    check_fade(left, right)

    left, right, reports = results["fading"]
    count = changes(reports)
    assert count <= 1, "stereo changed %d times while the noise swung 42 to 52 dB-Hz" % count
    print("PASS: fading station changes stereo state %d time(s)" % count, flush=True)

    for name in ("weak", "mono"):
        left, right, reports = results[name]
        assert not any(report.get("stereo") for _time, report in reports), "%s station claimed stereo" % name
        assert len(left) > AUDIO_RATE and left == right, "%s station is not mono audio" % name
        print("PASS: %s station stays mono" % name, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pan", help="airbear-pan to test; built from this directory when omitted")
    args = parser.parse_args()
    if args.pan:
        verify(Path(args.pan).resolve())
        return
    with tempfile.TemporaryDirectory(prefix="airbear-stereo-build-") as directory:
        binary = Path(directory) / "airbear-pan"
        subprocess.run(["bash", str(HERE / "build-pan.sh"), str(binary)], check=True)
        verify(binary)


if __name__ == "__main__":
    main()
