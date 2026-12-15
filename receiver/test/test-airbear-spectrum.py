#!/usr/bin/env python3
#
# Checks airbear-spectrum and the spectrum parts of airbear_receiver.py without a dongle: on a Mac as well as a Pi,
# with the standard library only.
#
#   python3 -I test/test-airbear-spectrum.py
#
# airbear-spectrum runs with test/fake-pan.py for airbear-pan and test/fake-dsd-neo.py for dsd-neo, on ports picked
# for the test (not 4420). fake-pan.py's header says how to script the clip fraction and the PCM tone.
#
import base64
import collections
import json
import math
import os
import queue
import re
import shutil
import signal
import socket
import struct
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch
import wave

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from receiver_testing import (CONF, RECEIVER, check, equal, finish, free_udp_port, load, receiver,  # noqa: E402
                              start_process, stop_process, wait_until)

import receiver_testing  # noqa: E402

SERVICE = os.path.join(RECEIVER, "root", "usr", "lib", "airbear", "airbear-spectrum")
PAN = os.path.join(RECEIVER, "test", "fake-pan.py")
DECODER = os.path.join(RECEIVER, "test", "fake-dsd-neo.py")
dmr = load("airbear-dmr")
spectrum = load("airbear-spectrum")


def adpcm_decode(data: bytes, samples: int):
    """One IMA ADPCM block, the same steps as airbear-dmr's test, for `samples` samples."""
    if len(data) != 4 + samples // 2 or data[2] > 88:
        return None
    predictor = int.from_bytes(data[0:2], "little", signed=True)
    index = data[2]
    out = []
    for byte in data[4:]:
        for nibble in (byte & 0x0F, byte >> 4):
            step = dmr.IMA_STEPS[index]
            delta = step >> 3
            if nibble & 4:
                delta += step
            if nibble & 2:
                delta += step >> 1
            if nibble & 1:
                delta += step >> 2
            predictor = max(-32768, predictor - delta) if nibble & 8 else min(32767, predictor + delta)
            index = min(88, max(0, index + dmr.IMA_INDEX[nibble & 7]))
            out.append(predictor)
    return out


def test_adpcm():
    tone = [int(8000 * math.sin(2 * math.pi * 440 * n / 8000)) for n in range(320)]
    first, second = dmr.AdpcmEncoder(), dmr.AdpcmEncoder(160)
    equal(first.block(tone[:160]), second.block(tone[:160]), "160 samples, same bytes as a default encoder")
    equal(first.block(tone[160:]), second.block(tone[160:]), "and the next block, state and all")
    equal(spectrum.AdpcmEncoder(160).block(tone[:160]), dmr.AdpcmEncoder().block(tone[:160]),
          "spectrum's encoder is that one")
    block = dmr.AdpcmEncoder(320).block(tone)
    equal(len(block), 164, "320 samples: 4 byte header and 160 bytes of nibbles")
    equal((block[2] <= 88, block[3]), (True, 0), "header: step index, then the zero byte")
    decoded = adpcm_decode(block, 320)
    equal(len(decoded), 320, "a 320-sample block decodes to 320 samples")
    equal(decoded[:1], adpcm_decode(spectrum.AdpcmEncoder(320).block(tone), 320)[:1],
          "the same block from the spectrum service's encoder")
    # A fresh 160-sample block is still 84 bytes, which is what DMR's voice lines are built from.
    equal(len(dmr.AdpcmEncoder().block(tone[:160])), dmr.BLOCK_BYTES, "DMR's block is still 84 bytes")


def ride(guard, start: int, end: int, clip: float = 0.0, peak: float = -40.0) -> list:
    """One observation and one look a second, ticks `start` to `end`: the (tick, gain) of each change."""
    changes = []
    for tick in range(start, end + 1):
        guard.observe(clip, peak)
        gain = guard.step(tick)
        if gain is not None:
            changes.append((tick, gain))
    return changes


def test_clip_guard():
    equal((spectrum.GAIN_AUTO_START, spectrum.GAIN_AUTO_MAX, spectrum.GAIN_STEP_DOWN, spectrum.GAIN_STEP_UP,
           spectrum.GAIN_CEILING_MARGIN, spectrum.GAIN_QUIET_SECONDS, spectrum.GAIN_CEILING_SECONDS,
           spectrum.GAIN_MEMORY_SECONDS), (29, 32, 6, 3, 3, 30, 600, 3600),
          "the clip guard's numbers are Docs/Spectrum.md 4.6's: 29, 32, 6, 3, 3, 30 s, 10 min, 1 h")
    guard = spectrum.ClipGuard(None)
    equal((guard.auto, guard.gain, guard.ceiling, guard.cap()), (True, 29, None, 32),
          "a fresh auto starts at 29 dB with no ceiling")
    guard.observe(0.002, -10)
    equal(guard.step(0), None, "the first look only starts the second")
    guard.observe(0.002, -10)
    equal(guard.step(0.5), None, "and it looks at most once a second")
    equal(guard.step(1), 23, "0.1% at the rails steps down 6 dB")
    equal((guard.ceiling, guard.stepped_down, guard.cap()), (29, 1, 26),
          "the gain that clipped is the ceiling, from that second, and auto may climb only to 3 under it")
    guard.observe(0.0009, -10)
    equal(guard.step(2), None, "just under 0.1% is not a step down (nor quiet: the peak is above -20 dBFS)")
    changes = ride(guard, 3, 700)
    equal(changes[:1], [(33, 26)],
          "30 quiet seconds climb 3 dB, to 3 under the ceiling, not back to the 29 that clipped")
    equal(changes[1:2], [(601, 29)], "the ceiling expires 10 minutes after the step down, and the climb resumes")
    equal(changes[2:], [(631, 32)], "30 seconds later 32, and auto goes no higher")
    equal((guard.ceiling, guard.stepped_down), (None, None), "an expired ceiling is gone")

    again = spectrum.ClipGuard(None)
    ride(again, 0, 0)
    equal(ride(again, 1, 1, clip=0.002), [(1, 23)], "29 clips")
    equal(ride(again, 2, 99), [(32, 26)], "up to 26 under the ceiling of 29")
    equal(ride(again, 100, 100, clip=0.002), [(100, 20)], "26 clips too")
    equal((again.ceiling, again.stepped_down, again.cap()), (26, 100, 23), "the ceiling follows the latest clip")
    equal(ride(again, 101, 760), [(131, 23), (700, 26), (730, 29), (760, 32)],
          "the 10 minutes run from the latest step down (100), not the first (1)")

    burst = spectrum.ClipGuard(None, remembered=32)
    ride(burst, 0, 0)
    equal(ride(burst, 1, 7, clip=0.01), [(1, 26), (2, 20), (3, 14), (4, 8), (5, 2), (6, 0)],
          "seconds of overload walk 32 down to the floor, and not below 0")
    equal((burst.ceiling, burst.cap()), (2, -1), "the ceiling is the 2 dB that last clipped: no climb while it stands")
    equal(ride(burst, 8, 605), [], "quiet does not lift 0 dB while the ceiling stands")
    equal(ride(burst, 606, 935)[:2], [(606, 3), (636, 6)],
          "10 minutes after the last step down the climb resumes, 3 dB every 30 seconds")
    equal(burst.gain, 32, "back at 32 within 16 minutes of the overload, not pinned for a day")

    loud = spectrum.ClipGuard(None, remembered=20)
    ride(loud, 0, 0)
    equal(ride(loud, 1, 100, clip=0.0, peak=-20.0), [], "a peak at -20 dBFS is not quiet")
    equal(ride(loud, 101, 200, clip=0.0001, peak=-40.0), [], "a clip of 0.01% is not quiet")
    equal(ride(loud, 201, 231), [(231, 23)], "under both, 30 seconds climb")
    ride(loud, 232, 240, clip=0.0001)
    equal(ride(loud, 241, 270), [], "and a second that is not quiet starts the 30 seconds again")

    fixed = spectrum.ClipGuard(14)
    fixed.observe(0.5, 0)
    equal((fixed.auto, fixed.gain, fixed.step(5)), (False, 14, None), "a fixed gain does not move")
    equal(ride(fixed, 6, 100, clip=0.5) + ride(fixed, 101, 300), [], "neither down for clip nor up for quiet")
    equal(spectrum.ClipGuard(49).gain, 49, "a fixed gain may be 49")
    equal(spectrum.ClipGuard(None, remembered=45).gain, 32, "a remembered gain over 32 comes back as auto's 32")

    quiet = spectrum.ClipGuard(None, remembered=8, ceiling=14)
    equal((quiet.gain, quiet.ceiling), (8, None),
          "a remembered gain, and a ceiling without its step down's time is expired")
    quiet.observe(0, -40)
    equal(quiet.step(0), None, "arms the quiet watch")
    quiet.observe(0, -40)
    equal(quiet.step(1), None, "starts the quiet")
    quiet.observe(0, -40)
    equal(quiet.step(30), None, "29 seconds of quiet is not 30")
    quiet.observe(0, -40)
    equal(quiet.step(31), 11, "30 quiet seconds step up 3")
    equal(quiet.step(31.5), None, "and not twice in one second")
    equal(ride(quiet, 32, 400)[-1:], [(241, 32)], "and on to 32, 3 dB each 30 seconds")

    restored = spectrum.ClipGuard(None, remembered=20, ceiling=26, stepped_down=-500)
    equal((restored.gain, restored.ceiling, restored.cap()), (20, 26, 23), "a restored ceiling with its step down")
    ride(restored, 0, 0)
    equal(ride(restored, 1, 160), [(31, 23), (100, 26), (130, 29), (160, 32)],
          "holds under it until 10 minutes after that step down (tick 100), then climbs")


def test_gain_memory():
    """spectrum.json, per dongle: the gain and when it was saved, and while a ceiling stands, the ceiling and the
    wall-clock time of its step down. The guard's ticks are monotonic, so both clocks are pinned here."""
    wall, mono = 1_800_000_000.0, 5_000.0
    with tempfile.TemporaryDirectory(prefix="spectrum-gain-") as directory:
        service = audio_service(directory, [])
        service.dongle_key = "S1"
        path = service.gain_path

        def clocks(now=wall, tick=mono):
            return patch.object(spectrum.time, "time", return_value=now), \
                patch.object(spectrum.time, "monotonic", return_value=tick)

        def loaded(value, now=wall, tick=mono, guard=None):
            if value is None:
                if os.path.exists(path):
                    os.remove(path)
            else:
                receiver.write_json(path, value)
            service.guard = guard or spectrum.ClipGuard(None)
            wall_clock, monotonic = clocks(now, tick)
            with wall_clock, monotonic:
                service.load_gain()
            return service.guard

        def saved(now=wall, tick=mono):
            wall_clock, monotonic = clocks(now, tick)
            with wall_clock, monotonic:
                service.save_gain()
            return receiver.read_json(path)

        fresh = loaded(None)
        equal((fresh.gain, fresh.ceiling), (29, None), "no spectrum.json: a fresh start at 29 dB")

        receiver.write_json(path, {"#1": {"gain": 5, "time": int(wall)}})
        guard = spectrum.ClipGuard(None)
        service.guard = guard
        guard.observe(0.002, -10)
        guard.step(mono - 61)
        equal(guard.step(mono - 60), 23, "a step down, a minute ago on the monotonic clock")
        equal(saved(), {"#1": {"gain": 5, "time": int(wall)},
                        "S1": {"gain": 23, "time": int(wall), "ceiling": 29, "steppedDown": int(wall) - 60}},
              "saved: the gain, its time, the ceiling, and the step down's wall-clock time; other dongles kept")

        back = loaded(receiver.read_json(path), now=wall + 240, tick=9_000)
        equal((back.gain, back.ceiling, back.stepped_down, back.cap()), (23, 29, 8_700, 26),
              "4 minutes later the ceiling comes back, its step down 5 minutes before, on this run's clock")
        equal(saved(now=wall + 240, tick=9_000)["S1"],
              {"gain": 23, "time": int(wall) + 240, "ceiling": 29, "steppedDown": int(wall) - 60},
              "saved again, the step down's time is unchanged")
        ride(back, 9_000, 9_000)
        equal(ride(back, 9_001, 9_330), [(9_031, 26), (9_300, 29), (9_330, 32)],
              "and it expires 10 minutes after that step down, across the restart")

        def entry(**fields):
            return {"S1": fields}

        kept = loaded(entry(gain=23, time=wall - 599, ceiling=29, steppedDown=wall - 599))
        equal((kept.gain, kept.ceiling), (23, 29), "a step down 599 seconds old keeps its ceiling")
        dropped = loaded(entry(gain=23, time=wall - 600, ceiling=29, steppedDown=wall - 600))
        equal((dropped.gain, dropped.ceiling, dropped.cap()), (23, None, 32),
              "one 10 minutes old loses it and keeps the gain")
        hour = loaded(entry(gain=11, time=wall - 3600))
        equal((hour.gain, hour.ceiling), (11, None), "a gain saved an hour ago is still remembered")
        stale = loaded(entry(gain=11, time=wall - 3601, ceiling=14, steppedDown=wall - 3601))
        equal((stale.gain, stale.ceiling), (29, None), "one saved longer ago than an hour is a fresh start at 29")

        legacy = loaded(entry(gain=2, time=wall - 60, ceiling=2))
        equal((legacy.gain, legacy.ceiling, legacy.cap()), (2, None, 32),
              "an entry from before steppedDown loads: its gain, and its ceiling expired")
        ride(legacy, 0, 0)
        equal(ride(legacy, 1, 31), [(31, 5)], "so it climbs after 30 quiet seconds")
        day_old = loaded(entry(gain=2, time=wall - 86_400, ceiling=2))
        equal((day_old.gain, day_old.ceiling), (29, None), "the Nov 3 memory, a day old, is a fresh start at 29")

        for value, why in ((entry(gain=11), "no time"),
                           (entry(gain=11, time=wall + 60), "a time in the future"),
                           (entry(gain=11, time="soon"), "a time that is not a number"),
                           (entry(gain=True, time=wall), "a gain of true"),
                           (entry(gain="11", time=wall), "a gain in quotes"),
                           (entry(gain=50, time=wall), "a gain over 49"),
                           ({"S2": {"gain": 11, "time": wall}}, "another dongle's"),
                           ({"S1": [11]}, "an entry that is not an object"),
                           ([{"S1": {"gain": 11}}], "a file that is a list")):
            odd = loaded(value)
            equal((odd.gain, odd.ceiling), (29, None), f"{why}: a fresh start at 29")
        for fields, why in (({"ceiling": 14}, "no steppedDown"),
                            ({"ceiling": 14, "steppedDown": wall + 60}, "a step down in the future"),
                            ({"ceiling": True, "steppedDown": wall - 60}, "a ceiling of true"),
                            ({"ceiling": 14, "steppedDown": "now"}, "a step down that is not a number")):
            odd = loaded(entry(gain=11, time=wall - 60, **fields))
            equal((odd.gain, odd.ceiling), (11, None), f"{why}: the gain without a ceiling")

        fixed = loaded(entry(gain=2, time=wall - 60), guard=spectrum.ClipGuard(14))
        equal((fixed.auto, fixed.gain), (False, 14), "a fixed gain ignores the memory")

        service.guard = spectrum.ClipGuard(None, remembered=5, ceiling=11, stepped_down=mono - 10)
        wall_clock, monotonic = clocks()
        with wall_clock, monotonic:
            equal(service.apply_gain("auto", wall), True, "auto from the app")
        equal((service.guard.auto, service.guard.gain, service.guard.ceiling, service.guard.stepped_down),
              (True, 29, None, None), "starts fresh at 29 dB, the remembered 5 dB and its ceiling forgotten")
        equal(receiver.read_json(path).get("S1"), {"gain": 29, "time": int(wall)}, "and saves that, with no ceiling")


def test_wiring():
    equal(receiver.ROLES[-1], "spectrum", "spectrum is the last role")
    equal(receiver.ROLES[-2], "dmr", "DMR stays the role before it")
    equal(receiver.PREVIOUS_ROLES, ("adsb", "aprs", "ais", "uat", "sonde"), "an upgrade still keeps the old spares")
    equal([role for role, _title in receiver.ROLE_MENU], list(receiver.ROLES), "setup's menu in the same order")
    equal(receiver.ROLE_INFO["spectrum"],
          ("Spectrum", "Spectrum", "the open window", {"spectrum": 4420, "spectrumaudio": 4421}),
          "the role, for the app")
    equal([feed for feed in receiver.FEEDS if feed[1] == "spectrum"], [("Spectrum", "spectrum", 4420)],
          "the picture feed")
    check("spectrum" in receiver.CORRECTION_ROLES, "a generic dongle's correction applies")
    check("spectrum" not in [band for band, _seconds in receiver.LISTEN_BANDS], "listen does not probe it")
    for serial in ("SPECTRUM", "SPECTRUM98", "WINDOW", "AIRBEAR98"):
        check(receiver.hinted_role(serial) != "spectrum", f"{serial} is not taken for spectrum")
    suggested, verdicts = receiver.suggest_roles({"S": {"adsb": 0, "aprs": 0}}, current={"S": "spectrum"})
    equal(suggested.get("S"), "spectrum", "a spectrum dongle stays one when listening finds nothing")
    check("Spectrum isn't listened for" in verdicts["S"], verdicts["S"])
    nine = [receiver.Dongle(n, "x", f"S{n}") for n in range(9)]
    remembered = {f"S{n}": role for n, role in enumerate(receiver.ROLES[:8])}
    assigned, _needs = receiver.assign_roles(dict(receiver.DEFAULTS), nine, remembered=remembered)
    equal(assigned["spectrum"].serial, "S8", "it is taken only once every role before it is")
    for value in ("98.5M", "98.500M", "98.500000M", "24M", "1766M", "162.550M"):
        equal(receiver.setting_problem("SPECTRUM_CENTER", value), None, f"SPECTRUM_CENTER={value}")
    for value in ("10M", "23.9M", "1766.1M", "98.5", "98.5000000M", ""):
        check(receiver.setting_problem("SPECTRUM_CENTER", value) is not None, f"SPECTRUM_CENTER={value!r} refused")
    equal(receiver.setting_problem("SPECTRUM_VFO", "10M") is not None, True, "a VFO of 10M is refused too")
    equal(receiver.setting_problem("SPECTRUM_VFO", "98.5M"), None, "and 98.5M is a VFO")
    for value in ("auto", "0", "8", "49"):
        equal(receiver.setting_problem("SPECTRUM_GAIN", value), None, f"SPECTRUM_GAIN={value}")
    check(receiver.setting_problem("SPECTRUM_GAIN", "50") is not None, "gain 50 refused")
    equal(receiver.spectrum_hertz("98.5M"), 98500000, "98.5M is 98,500,000 Hz")
    equal(receiver.spectrum_detail(
        {"center": 98500000, "rate": 2048000, "mode": "wfm", "vfo": 98500000, "open": True, "gain": "auto",
         "gainNow": 8, "clip": 0.0}, dict(receiver.DEFAULTS)),
          "98.500 MHz, span 2.048 MHz, WFM, VFO 98.500 MHz, squelch open, gain 8 dB (auto)", "the status sentence")
    equal(receiver.spectrum_detail(
        {"center": 98500000, "rate": 2048000, "mode": "wfm", "vfo": 98500000, "open": True, "gain": "auto",
         "gainNow": 8, "clip": 0.002}, dict(receiver.DEFAULTS)).endswith("clip 0.2%"), True, "a clip fraction is said")
    shipped = receiver.read_config(CONF)
    for key in ("SPECTRUM_DONGLE", "SPECTRUM_CENTER", "SPECTRUM_RATE", "SPECTRUM_GAIN", "SPECTRUM_MODE",
                "SPECTRUM_VFO", "SPECTRUM_BANDWIDTH", "SPECTRUM_DEEMPH"):
        equal(shipped.get(key), receiver.DEFAULTS[key], f"airbear.conf ships {key} at its default")
    check("airbear-spectrum" in receiver.RADIO_UNITS, "a radio service apply may restart")
    flags = spectrum.decoder_command(DECODER, "-fd", 441000000, 0, 4426, 4424, 4425)
    check(flags[flags.index("-i") + 1].startswith("rtltcp:127.0.0.1:4426:441000000:0:0:48:0:2"),
          "digital audio is the loopback, not a dongle")
    check("-fd" in flags and "-H" not in flags and "-k" not in flags and not any(str(a).startswith("rtl:") for a in flags),
          "the mode's flag, and no key flag")
    check(os.stat(SERVICE).st_mode & 0o111, "airbear-spectrum is executable")


def test_package():
    def read(*parts):
        with open(os.path.join(RECEIVER, *parts)) as f:
            return f.read()

    units = ("root", "usr", "lib", "systemd", "system")
    service = read(*units, "airbear-spectrum.service")
    for line in ("User=airbear", "ExecStart=/usr/lib/airbear/airbear-spectrum", "Restart=always",
                 "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes",
                 "ReadWritePaths=/run/airbear /var/lib/airbear", "PartOf=airbear.target", "MemorySwapMax=0"):
        check(line in service.splitlines(), f"airbear-spectrum.service: {line}")
    check("airbear-spectrum.service" in read(*units, "airbear.target"), "airbear.target wants it")
    avahi = read("root", "etc", "avahi", "services", "airbear.service")
    check("<txt-record>spectrum=4420</txt-record>" in avahi, "Bonjour advertises spectrum=4420")
    check("<txt-record>spectrumaudio=4421</txt-record>" in avahi, "and spectrumaudio=4421")
    bridge = read("root", "usr", "lib", "airbear", "airbear-bridge")
    check(re.search(r"^\s+4420,\s+# airbear-spectrum", bridge, re.M) is not None, "the bridge allows 4420")
    check(re.search(r"^\s+4421,\s+# airbear-spectrum", bridge, re.M) is not None, "and 4421")
    check(re.search(r"^MAX_STREAMS_PER_DEVICE = 20$", bridge, re.M) is not None, "20 streams a device")
    check(re.search(r"^SPECTRUM_AUDIO_PORT\s+= 4421$", bridge, re.M) is not None, "the audio port's cap is 4421")
    check(re.search(r"^MAX_SPECTRUM_AUDIO_STREAMS_PER_DEVICE = 4$", bridge, re.M) is not None,
          "four spectrum audio streams a phone")
    check(receiver_testing.changelog_version() >= (1, 12, 0), "the changelog's top entry is 1.12.0 or later")
    scenario = json.loads(read("test", "admin-scenarios", "atc-pi2-spectrum.json"))
    check(scenario.get("description") and scenario.get("dongles") and "spectrum" in scenario["description"].lower(),
          "a spectrum scenario, the way DMR has one")


class Client:
    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.sock.settimeout(0.5)
        self.buffer = b""

    def lines(self, until, timeout: float = 8) -> list:
        out, deadline = [], time.monotonic() + timeout
        while time.monotonic() < deadline:
            while b"\n" in self.buffer:
                raw, self.buffer = self.buffer.split(b"\n", 1)
                if not raw.strip():
                    continue
                line = json.loads(raw)
                out.append(line)
                if until(line):
                    return out
            try:
                data = self.sock.recv(65536)
            except (socket.timeout, TimeoutError):
                continue
            if not data:
                break
            self.buffer += data
        return out

    def ask(self, request: dict):
        self.sock.sendall((json.dumps(request) + "\n").encode())

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def test_service():
    directory = tempfile.mkdtemp(prefix="spectrum-")
    run = os.path.join(directory, "run")
    config = os.path.join(directory, "airbear.conf")
    record = os.path.join(directory, "dsd.jsonl")
    pan_record = os.path.join(directory, "pan.jsonl")
    log = os.path.join(directory, "out.txt")
    os.makedirs(run, exist_ok=True)
    shutil.copy(CONF, config)
    # Nov 3's memory for this dongle (--dongle 0 is "#0"), a day old: a 2 dB gain and ceiling, written before
    # steppedDown. It must not pin the start.
    memory_path = os.path.join(run, "state", "spectrum.json")
    os.makedirs(os.path.dirname(memory_path), exist_ok=True)
    receiver.write_json(memory_path, {"#0": {"gain": 2, "time": int(time.time()) - 86_400, "ceiling": 2}})
    api = os.path.join(directory, "api.jsonl")
    console = os.path.join(directory, "console.txt")
    metrics = os.path.join(directory, "metrics.jsonl")
    tone = os.path.join(directory, "tone.wav")
    with open(api, "w") as f:
        call = {"type": "call", "seq": 1, "slots": [{
            "slot": 0, "state": 2, "enc": True, "src_text": "1234567", "tg_text": "1", "tg_id": 1, "kind": 2,
            "protocol": 32, "algid": 33, "kid": 5}]}
        event = {"type": "event", "seq": 20, "update": False, "row": {
            "slot": 0, "category": 2, "enc": 1, "enc_alg": 33, "enc_key": 5, "source_id": 1234567, "target_id": 1,
            "gi": 0, "systype": 32, "src_str": "", "tgt_str": "",
            "event": "DMR TGT: 00000001; SRC: 01234567; ENC; "}}
        f.write(json.dumps(call) + "\n" + json.dumps(event) + "\n")
    with open(console, "w") as f:
        f.write("Sync: quiet\n")
    with open(metrics, "w") as f:
        f.write('{"type":"metrics","available":true,"stream_active":true,"snr_db":12.0}\n')
    samples = [int(6000 * math.sin(2 * math.pi * 440 * n / 8000)) for n in range(1600)]
    with wave.open(tone, "w") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(struct.pack("<" + "h" * len(samples), *samples))
    before = receiver_testing.failures

    voice_port = free_udp_port()

    def command(ports):
        picture, audio, api_port, rtl_port = ports
        return [sys.executable, "-I", SERVICE, "--pan", PAN, "--decoder", DECODER, "--port", str(picture),
                "--audio-port", str(audio), "--api-port", str(api_port), "--rtl-port", str(rtl_port),
                "--dsd-audio-port", str(voice_port), "--run-dir", run, "--config", config, "--dongle", "0",
                "--stall-seconds", "30"]

    env = {**os.environ, "FAKE_DSD_RECORD": record, "FAKE_DSD_API": api, "FAKE_DSD_CONSOLE": console,
           "FAKE_DSD_METRICS": metrics, "FAKE_DSD_AUDIO": tone, "FAKE_DSD_SPEED": "5", "FAKE_DSD_ROUNDS": "1",
           "FAKE_DSD_DELAY": "1", "FAKE_DSD_AFTER": "wait", "FAKE_DSD_GAP": "0", "FAKE_PAN_RECORD": pan_record,
           "FAKE_PAN_TONE_MS": "0"}
    process = None
    picture = audio = None
    try:
        # Five ports are named; only the picture greets on connect. The audio port says nothing until asked.
        process, ports = start_process(command, 4, log, opens=lambda got: [got[0]], greets=True, env=env,
                                       what="airbear-spectrum", timeout=15)
        picture_port, audio_port = ports[0], ports[1]
        picture, audio = Client(picture_port), Client(audio_port)
        hello = picture.lines(lambda line: line.get("type") == "hello", timeout=5)
        check(hello, "a hello")
        if hello:
            line = hello[-1]
            equal(line.get("feed"), "spectrum", "the picture feed")
            equal(line.get("center"), 98500000, "98.500 MHz")
            equal(line.get("rate"), 2048000, "2.048 MS/s")
            equal((line.get("gain"), line.get("gainNow")), ("auto", 29),
                  "auto, a fresh start at 29 dB, not the day-old 2 dB")
            equal(line.get("lo"), 0, "the capture window is centered on the advertised center")
            equal((line.get("mode"), line.get("vfo"), line.get("bandwidth")), ("wfm", 98500000, 200000),
                  "the demod the conf starts with")
            equal(line.get("direct"), False, "direct sampling is off")
            equal(line.get("rates"), [1024000, 1536000, 1920000, 2048000, 2400000], "the five rates")
            equal(line.get("range"), [24000000, 1766000000], "the tuner, until a dongle says otherwise")
            equal(line.get("version"), receiver.package_version(), "the package version")
        picture.ask({"op": "tune", "center": 100000000})
        tuned = picture.lines(lambda line: line.get("type") == "hello" and line.get("center") == 100000000, timeout=5)
        check(tuned, "a tune answers with the new center")
        if tuned:
            equal((tuned[-1].get("center"), tuned[-1].get("vfo"), tuned[-1].get("lo")),
                  (100000000, 100000000, 0), "the VFO keeps its offset, here zero")
        picture.ask({"op": "view", "rf0": 99000000, "rf1": 101000000, "bins": 200, "fps": 5})
        viewed = picture.lines(lambda line: line.get("type") == "spectrum" and line.get("n") == 200, timeout=5)
        check(viewed, "a view's frame")
        if viewed:
            frame = viewed[-1]
            raw = base64.b64decode(frame["bins"])
            equal(len(raw), frame["n"], "n is the byte count")
            equal(frame["n"], 200, "and the bin count that was asked for")
            equal((frame.get("db0"), frame.get("db1")), (-120, 0), "the full scale, on every frame")
        picture.ask({"op": "gain", "gain": 50})
        refused = picture.lines(lambda line: line.get("type") == "error", timeout=3)
        equal(refused[-1] if refused else None, {"type": "error", "op": "gain", "error": "out of range"},
              "gain 50 is refused")
        status_path = os.path.join(run, "spectrum.json")
        check(wait_until(lambda: os.path.exists(status_path), timeout=3), "the status file")
        if os.path.exists(status_path):
            with open(status_path) as f:
                status = json.load(f)
            equal(status.get("gainNow"), 29, "the refused gain did not stick")
            for key in ("started", "time", "clients", "audioClients", "center", "rate", "gain", "ppm", "mode", "vfo",
                        "open", "clip", "decoder"):
                check(key in status, f"status file has {key}")
        picture.ask({"op": "gain", "gain": 14})
        fixed = picture.lines(lambda line: line.get("type") == "hello" and line.get("gain") == 14, timeout=5)
        check(fixed and fixed[-1].get("gainNow") == 14, "a fixed 14 dB is taken")
        picture.ask({"op": "gain", "gain": "auto"})
        auto = picture.lines(lambda line: line.get("type") == "hello" and line.get("gain") == "auto", timeout=5)
        equal(auto[-1].get("gainNow") if auto else None, 29, "auto from the app starts fresh at 29 dB")
        remembered = (receiver.read_json(memory_path) or {}).get("#0") or {}
        equal((remembered.get("gain"), "ceiling" in remembered, "steppedDown" in remembered), (29, False, False),
              "and spectrum.json says 29, with no ceiling")
        audio.ask({"op": "audio", "on": True, "rate": 16000, "channels": 1})
        picture.ask({"op": "demod", "mode": "dmr", "vfo": 441000000, "bandwidth": 12500})

        def recorded():
            try:
                with open(record) as f:
                    return [json.loads(text) for text in f if text.strip()]
            except OSError:
                return []

        check(wait_until(lambda: any("-fs" in (row.get("args") or []) for row in recorded()), timeout=8),
              "DMR starts dsd-neo with -fs")
        digital_hello = picture.lines(lambda line: line.get("type") == "hello" and line.get("mode") == "dmr", timeout=5)
        check(digital_hello, "digital mode reports its actual capture rate")
        if digital_hello:
            equal((digital_hello[-1].get("rate"), digital_hello[-1].get("rates"), digital_hello[-1].get("lo")),
                  (1536000, [1536000], 0), "digital capture is centered at the decoder's sample rate")
        picture.ask({"op": "rate", "rate": 2048000})
        rate_error = picture.lines(lambda line: line.get("type") == "error" and line.get("op") == "rate", timeout=5)
        check(rate_error, "digital mode refuses an incompatible capture rate")
        args = next(row["args"] for row in recorded() if "-fs" in (row.get("args") or []))
        source = args[args.index("-i") + 1] if "-i" in args else ""
        check(source.startswith("rtltcp:127.0.0.1:"), f"through the loopback, not a dongle ({source})")
        check("-H" not in args and "-k" not in args, "and without a key flag")
        decoded = picture.lines(lambda line: line.get("type") == "decode" and line.get("encrypted") is True, timeout=8)
        check(decoded, "an encrypted event is a decode line")
        if decoded:
            row = decoded[-1]
            equal(row.get("protocol"), "DMR", "the mode's protocol")
            equal((row.get("source"), row.get("target"), row.get("encrypted")), ("1234567", "1", True),
                  "source, target and encrypted")
        heard = audio.lines(lambda _line: False, timeout=1.0)
        equal([line for line in heard if line.get("type") == "audio"], [], "and no audio for it")
        picture.ask({"op": "demod", "mode": "dstar", "vfo": 441000000, "bandwidth": 12500})
        check(wait_until(lambda: any("-fd" in (row.get("args") or []) for row in recorded()), timeout=8),
              "D-STAR starts it again with -fd")
        try:
            with open(pan_record) as f:
                commands = [json.loads(text) for text in f if text.strip()]
        except OSError:
            commands = []
        equal(sum(1 for cmd in commands if cmd.get("cmd") == "open"), 1, "pan opened the dongle once")
        equal(next((cmd for cmd in commands if cmd.get("cmd") == "gain"), None), {"cmd": "gain", "gain": 29},
              "and set it to 29 dB first")
        check(any(cmd.get("cmd") == "rate" and cmd.get("rate") == 1536000 for cmd in commands),
              "pan is configured at the decoder's actual input rate")
        check(any(cmd.get("cmd") == "rtl_tcp" and cmd.get("port") == ports[3] for cmd in commands),
              "the service passes its configured RTL port to pan")
        for mode, center, vfo, bandwidth in (("nfm", 162550000, 162550000, 12500),
                                             ("wfm", 98500000, 98500000, 200000),
                                             ("nfm", 162500000, 162550000, 12500)):
            picture.ask({"op": "demod", "mode": "dmr", "vfo": 441000000, "bandwidth": 12500})
            entered = picture.lines(lambda line: line.get("type") == "hello" and line.get("mode") == "dmr",
                                    timeout=5)
            check(entered and entered[-1].get("rate") == 1536000, "network handoff starts at the digital rate")
            batch = [{"op": "demod", "mode": "dstar", "vfo": 442000000, "bandwidth": 12500},
                     {"op": "demod", "mode": "off"}, {"op": "tune", "center": center},
                     {"op": "rate", "rate": 2048000},
                     {"op": "demod", "mode": mode, "vfo": vfo, "bandwidth": bandwidth}]
            picture.sock.sendall(b"".join((json.dumps(message) + "\n").encode() for message in batch))
            changed = picture.lines(lambda line: line.get("type") == "hello" and line.get("mode") == mode
                                    and line.get("vfo") == vfo, timeout=5)
            check(changed and changed[-1].get("center") == center and changed[-1].get("rate") == 2048000,
                  "network handoff reaches the requested analog capture and VFO")
            equal([line for line in changed if line.get("type") == "error"], [],
                  "back-to-back mode and rate operations cause no network rejection")
        picture.ask({"op": "demod", "mode": "nfm", "vfo": 146575000, "bandwidth": 12500, "squelch": 0})
        trial = picture.lines(lambda line: line.get("type") == "demod" and line.get("mode") == "nfm"
                              and line.get("vfo") == 146575000, timeout=5)
        check(trial, "network receive trial selects the narrow FM channel")
        saved = {"mode": "off", "vfo": 146625000, "bandwidth": 200000, "squelch": 30}
        picture.ask({"op": "demod", **saved})
        restored = picture.lines(lambda line: line.get("type") == "demod"
                                 and all(line.get(key) == value for key, value in saved.items()), timeout=5)
        check(restored, "Off undo acknowledges the complete saved channel over the network")
        greeting = [line for line in restored if line.get("type") == "hello" and line.get("mode") == "off"]
        check(greeting and greeting[-1].get("vfo") == saved["vfo"]
              and greeting[-1].get("bandwidth") == saved["bandwidth"],
              "the restored greeting agrees with the parked channel")
        equal([line for line in restored if line.get("type") == "error"], [],
              "a complete Off restoration causes no network rejection")
        quiet = audio.lines(lambda _line: False, timeout=0.3)
        equal([line for line in quiet if line.get("type") == "audio"], [], "Off restoration produces no audio")
    except Exception as error:
        receiver_testing.failures += 1
        receiver_testing.checks += 1
        print(f"FAIL: the service test raised {type(error).__name__}: {error}")
    finally:
        if picture:
            picture.close()
        if audio:
            audio.close()
        if process is not None:
            output = stop_process(process) or ""
        else:
            output = ""
        if receiver_testing.failures > before:
            text = output if isinstance(output, str) else ""
            try:
                with open(log, errors="replace") as f:
                    text = f.read()
            except OSError:
                pass
            print(text[-2000:])
        shutil.rmtree(directory, ignore_errors=True)


def test_spectrum_slice():
    frame = {"rf0": 1000, "binHz": 100, "n": 10, "bins": bytes(range(10))}
    equal(spectrum.slice_bins(frame, 1000, 2000, 10), (1000, 100, bytes(range(10))),
          "an identical view preserves its exact grid")
    rf0, spacing, bins = spectrum.slice_bins(frame, 0, 3000, 10)
    equal((rf0, spacing, len(bins)), (1000, 100, 10),
          "a wider request is clipped to actual samples")
    equal(bins, bytes(range(10)), "missing frequencies do not repeat edge bins")
    rf0, spacing, bins = spectrum.slice_bins(frame, 1000, 1500, 10)
    equal((rf0, spacing, len(bins)), (1000, 100, 5),
          "a narrow view cannot report spacing below its source resolution")
    equal(list(bins), [0, 1, 2, 3, 4], "a narrow view does not repeat source bins")
    rf0, spacing, bins = spectrum.slice_bins(frame, 1050, 1950, 100)
    equal((rf0, spacing, bins), (1100, 100, bytes(range(1, 9))),
          "a slice retains the source grid and reports only complete bins")
    for index in range(10):
        peak = bytes(255 if i == index else 0 for i in range(10))
        reduced = spectrum.slice_bins({**frame, "bins": peak}, 1000, 2000, 5)
        equal((reduced[1], len(reduced[2]), max(reduced[2])), (200, 5, 255),
              f"reduction retains a narrow peak at source bin {index}")
    equal(spectrum.slice_bins(frame, 0, 999, 10)[2], b"", "an unavailable window contains no fabricated data")
    equal(spectrum.slice_bins(frame, 1050, 1090, 10)[2], b"", "a partial source bin cannot fabricate a finer sample")


def test_view_resolution():
    service = spectrum.Spectrum.__new__(spectrum.Spectrum)
    service.center, service.rate, service.pan = 100000000, 2048000, None
    whole0, whole1 = service.whole()
    wide = SimpleNamespace(rf0=whole0, rf1=whole1, bins=1200, fps=5)
    zoom = SimpleNamespace(rf0=99995000, rf1=100005000, bins=800, fps=15)
    service.picture = SimpleNamespace(live=lambda: [wide, zoom])
    equal(service.desired_view(), (whole0, whole1, 32768, 15),
          "a wide client does not cap the internal grid needed by a zoom client")
    frame = {"rf0": whole0, "binHz": 63, "n": service.rate // 63,
             "bins": bytes([100]) * (service.rate // 63)}
    for client in (wide, zoom):
        rf0, spacing, bins = spectrum.slice_bins(frame, client.rf0, client.rf1, client.bins)
        check(0 < len(bins) <= client.bins <= 1200, "each client retains its network limit")
        check(spacing >= frame["binHz"], "each client reports actual source resolution")
    equal(spectrum.slice_bins(frame, zoom.rf0, zoom.rf1, zoom.bins)[1], 63,
          "the zoom client retains native resolution beside a wide client")
    for rate in spectrum.RATES:
        service.rate = rate
        minimum = math.ceil(rate / 32768) * 32
        before = (zoom.rf0, zoom.rf1, zoom.bins, zoom.fps)
        check(not service.apply_view(zoom, {"rf0": service.center, "rf1": service.center + minimum - 1,
                                            "bins": 800, "fps": 15}),
              f"the server rejects views below the physical minimum at {rate} samples/s")
        equal((zoom.rf0, zoom.rf1, zoom.bins, zoom.fps), before, "rejection preserves the accepted view")
        check(service.apply_view(zoom, {"rf0": service.center, "rf1": service.center + minimum,
                                       "bins": 800, "fps": 15}),
              f"the physical minimum is accepted at {rate} samples/s")
        window0, window1 = service.whole()
        check(not service.apply_view(zoom, {"rf0": window1 - 1, "rf1": window1 + minimum,
                                            "bins": 800, "fps": 15}),
              "a view with insufficient sampled overlap is rejected")
        check(not service.apply_view(zoom, {"rf0": window0, "rf1": window1,
                                            "bins": 1201, "fps": 15}),
              "the internal grid does not raise the client network limit")

    service.rate = 2048000
    window0, window1 = service.whole()
    zoom.rf0, zoom.rf1 = service.center - 5000, service.center + 5000
    check(service.apply_view(wide, {"rf0": 0, "rf1": 4000000000, "bins": 1200, "fps": 5}),
          "an oversized view with sufficient captured overlap is accepted")
    equal((wide.rf0, wide.rf1), (window0, window1), "accepted views store only captured bounds")
    equal(service.desired_view(), (window0, window1, 32768, 15),
          "an oversized client cannot enlarge the source span and degrade another client's zoom")
    wide.rf0, wide.rf1 = 0, 4000000000
    equal(service.desired_view(), (window0, window1, 32768, 15),
          "shared resolution selection also clips existing client bounds to capture")
    before = (wide.rf0, wide.rf1, wide.bins, wide.fps)
    for rf0, rf1 in ((0, window0), (window1, 4000000000)):
        check(not service.apply_view(wide, {"rf0": rf0, "rf1": rf1, "bins": 800, "fps": 15}),
              "a view without captured overlap is rejected")
        equal((wide.rf0, wide.rf1, wide.bins, wide.fps), before,
              "a rejected view preserves the accepted client state")


def test_view_lifetime():
    with tempfile.TemporaryDirectory(prefix="spectrum-view-lifetime-") as directory:
        service = audio_service(directory, [])
        commands, handlers, peers = [], {}, []
        port = spectrum.Port.__new__(spectrum.Port)
        port.lock = threading.Lock()
        port.clients = []
        port.listener = SimpleNamespace(close=lambda: None)
        for _ in range(2):
            connection, peer = socket.socketpair()
            port.clients.append(spectrum.Client(connection))
            peers.append(peer)
        zoom, reader = port.clients
        service.picture = port
        service.audio.close = lambda: None
        service.pan = SimpleNamespace(send=commands.append, proc=SimpleNamespace(poll=lambda: None))
        low, high = service.whole()
        narrow0, narrow1 = service.center - 5000, service.center + 5000
        defaults = {"cmd": "view", "rf0": low, "rf1": high, "bins": 800, "fps": 15}
        zoom_view = {"cmd": "view", "rf0": narrow0, "rf1": narrow1, "bins": 1200, "fps": 25}
        reader_view = {**zoom_view, "bins": 800, "fps": 5}
        expected = [defaults, zoom_view, {**defaults, "bins": 32768, "fps": 25}, defaults,
                    reader_view, defaults, defaults, defaults]
        counts = [1, 2, 3, 4, 5, 6, 6, 6]
        names = ["first read-only join", "zoom request", "second read-only join", "zoom client close",
                 "remaining narrow view", "last client close", "unchanged empty view", "shutdown"]
        step = -1

        def get(**_kwargs):
            nonlocal step
            step += 1
            if step == 0:
                return "join", zoom, service.prepare_picture
            if step == 1:
                return "op", zoom, {"op": "view", **{key: value for key, value in zoom_view.items() if key != "cmd"}}
            if step == 2:
                return "join", reader, service.prepare_picture
            if step == 3:
                # Closed clients can retain pending requests, but must leave the active view.
                zoom.requests = 1
                zoom.close()
            if step == 4:
                return "op", reader, {"op": "view", **{key: value for key, value in reader_view.items() if key != "cmd"}}
            if step == 5:
                reader.close()
            if step == 7:
                handlers[signal.SIGTERM]()
            return None

        def pump(_now, _tick):
            equal(commands[-1], expected[step], f"{names[step]} updates source demand before frame delivery")
            equal(len(commands), counts[step], f"{names[step]} sends only changed source commands")

        service.events = SimpleNamespace(get=get)
        service.pump_spectrum = pump
        try:
            with patch.object(spectrum.signal, "signal", side_effect=lambda number, handler: handlers.update({number: handler})), \
                    patch.object(spectrum, "stop_group"):
                service.run(os.path.join(directory, "status.json"))
        finally:
            port.close()
            for peer in peers:
                peer.close()


def test_runtime_settings():
    with tempfile.TemporaryDirectory(prefix="spectrum-settings-") as directory:
        config_path = os.path.join(directory, "airbear.conf")
        shutil.copy(CONF, config_path)
        with open(config_path, "rb") as source:
            original = source.read()
        os.chmod(config_path, 0o444)
        config = receiver.read_config(config_path)
        args = SimpleNamespace(config=config_path, gain_path=os.path.join(directory, "spectrum.json"),
                               stall_seconds=5, rtl_port=4426, api_port=4425, dsd_audio_port=4424, decoder=DECODER)
        service = spectrum.Spectrum(args, config)
        expected = {"center": 104300000, "vfo": 104400000, "rate": 1920000, "gain": 14,
                    "mode": "wfm", "bandwidth": 180000, "deemph": 50}
        service._apply_settings(expected)
        service.mark()
        service.flush_settings(10)
        equal(service.dirty, False, "a successful state write clears pending settings")
        check(os.path.exists(service.settings_path), "runtime settings use the writable state directory")
        restored = spectrum.Spectrum(args, receiver.read_config(config_path))
        equal((restored.center, restored.vfo, restored.rate, restored.guard.gain, restored.mode,
               restored.bandwidth, restored.deemph), (104300000, 104400000, 1920000, 14, "wfm", 180000, 50),
              "restart restores all seven runtime settings")
        restored.configure(receiver.read_config(config_path))
        equal((restored.center, restored.vfo, restored.deemph), (104300000, 104400000, 50),
              "the config reread after waiting for a dongle retains saved runtime settings")
        with open(config_path, "rb") as source:
            equal(source.read(), original, "instrument controls never rewrite the root configuration")

        changed = {**config, "SPECTRUM_CENTER": "110M"}
        overridden = spectrum.Spectrum(args, changed)
        equal((overridden.center, overridden.vfo, overridden.rate, overridden.guard.auto),
              (110000000, 110000000, 2048000, True), "an administrator change overrides saved runtime settings")

        saved = receiver.read_json(service.settings_path)
        malformed = [None, [], {**saved, "schema": True}, {**saved, "schema": 2},
                     {**saved, "values": {**saved["values"], "SPECTRUM_RATE": "999M"}},
                     {**saved, "values": {**saved["values"], "SPECTRUM_CENTER": True}},
                     {**saved, "values": {key: value for key, value in saved["values"].items()
                                          if key != "SPECTRUM_DEEMPH"}}]
        for value in malformed:
            receiver.write_json(service.settings_path, value)
            ignored = spectrum.Spectrum(args, config)
            equal((ignored.center, ignored.rate, ignored.mode), (98500000, 2048000, "wfm"),
                  f"invalid runtime settings are ignored: {value}")
        with open(service.settings_path, "w") as target:
            target.write("not JSON")
        equal(spectrum.Spectrum(args, config).center, 98500000, "corrupt JSON does not block startup")

        service._apply_settings({**expected, "mode": "dmr", "vfo": 441000000, "bandwidth": 12500})
        service.mark()
        service.flush_settings(20)
        digital = spectrum.Spectrum(args, config)
        equal((digital.mode, digital.center, digital.rate), ("dmr", 441000000, 1536000),
              "restored digital settings retain the decoder's fixed input rate")

        service.mark()
        logs = []
        with patch.object(receiver, "write_json", side_effect=OSError("disk unavailable")) as write, \
                patch.object(receiver, "log", side_effect=logs.append):
            service.flush_settings(30)
            equal(service.dirty, True, "a failed write retains pending settings")
            service.flush_settings(30.2)
            equal(write.call_count, 1, "failed writes do not retry on every housekeeping step")
            service.flush_settings(31)
            equal(write.call_count, 2, "failed writes retry after one second")
            equal(len(logs), 1, "repeated failures produce one warning per minute")
            service.flush_settings(90)
            equal(len(logs), 2, "a persistent failure remains visible")
        service.flush_settings(91)
        equal(service.dirty, False, "a recovered write saves pending settings")
        equal(service.last_settings_warning, None, "a successful retry clears the warning interval")

        # Even selecting the existing airbear.conf value must override a runtime tune.
        request = {"seq": 1, "config": {"SPECTRUM_CENTER": config["SPECTRUM_CENTER"]},
                   "restart": ["airbear-spectrum"]}
        actions = []

        def systemctl(command, **_kwargs):
            actions.append(command)
            if "stop" in command:
                check(os.path.exists(service.settings_path), "the old service stops before runtime state is cleared")
                check("--no-block" not in command, "the administrator waits for the old service to stop")
            if "restart" in command:
                check(not os.path.exists(service.settings_path), "runtime state is cleared before the service starts")
            return SimpleNamespace(returncode=0, stderr="")

        os.chmod(config_path, 0o644)
        with patch.object(receiver, "read_request", return_value=request), \
                patch.object(receiver, "SPECTRUM_SETTINGS_PATH", service.settings_path), \
                patch.object(receiver.subprocess, "run", side_effect=systemctl):
            equal(receiver.apply(os.path.join(directory, "request.json"), os.path.join(directory, "result.json"),
                                 config_path), 0, "an explicit unchanged admin value clears the saved runtime tune")
        equal(len(actions), 2, "the admin apply stops and restarts Spectrum")
        equal(spectrum.Spectrum(args, receiver.read_config(config_path)).center, 98500000,
              "the explicit administrator center takes precedence over the old runtime center")


class AudioPeer:
    def __init__(self, rate=16000, channels=1):
        self.on = True
        self.rate, self.channels = rate, channels
        self.out = spectrum.AudioOut()
        self.out.reset(rate, channels)
        self.messages = []

    def send(self, message):
        self.messages.append(message)
        return True


def audio_service(directory, peers):
    args = SimpleNamespace(config=CONF, gain_path=os.path.join(directory, "spectrum.json"), stall_seconds=5,
                           rtl_port=4426, api_port=4425, dsd_audio_port=4424, decoder=DECODER)
    service = spectrum.Spectrum(args, receiver.read_config(CONF))
    service.audio = SimpleNamespace(live=lambda: peers)
    service.picture = SimpleNamespace(live=lambda: [])
    return service


def test_source_recording():
    frames = [[int(6000 * math.sin(2 * math.pi * 1000 * index / 48000)) for index in range(4800)],
              [int(4000 * math.sin(2 * math.pi * 700 * index / 48000)) for index in range(4800)]]
    canonical = None
    for formats in ([], [(16000, 1)], [(16000, 1), (16000, 1)], [(16000, 1), (48000, 2)]):
        with tempfile.TemporaryDirectory(prefix="spectrum-source-") as directory:
            peers = [AudioPeer(*format_) for format_ in formats]
            service = audio_service(directory, peers)
            for index in range(10):
                service.deliver_pcm(48000, frames, 100 + index / 10, 1 + index / 10)
            service.finish_source_audio(101)
            equal((service.ring.ms, len(service.ring.chunks), service.ring.rate, service.ring.channels),
                  (1000, 10, 48000, 2), f"one source recording for listeners {formats}")
            data = b"".join(chunk[0] for chunk in service.ring.chunks)
            if canonical is None:
                canonical = data
            equal(data, canonical, "listener formats do not change canonical ADPCM")
            for peer in peers:
                equal(sum(1 for value in peer.messages if value["type"] == "audio"), 10,
                      "every listener receives exactly one second of live audio")
                equal(peer.messages[-1]["type"], "audio-end", "every listener receives its end marker")

    with tempfile.TemporaryDirectory(prefix="spectrum-source-tail-") as directory:
        peers = [AudioPeer(), AudioPeer()]
        service = audio_service(directory, peers)
        original = spectrum.AudioConverter.take
        with patch.object(spectrum.AudioConverter, "take", autospec=True,
                          side_effect=lambda converter, data: original(converter, data)) as convert:
            service.deliver_pcm(48000, [channel[:960] for channel in frames], 100, 1)
            equal(convert.call_count, 1, "equal client formats share one conversion")
        equal(service.ring.ms, 0, "a short source tail waits for a full line")
        service.finish_source_audio(101)
        equal(service.ring.ms, 20, "a short tail is recorded once on squelch closure")
        service.finish_source_audio(102)
        equal(service.ring.ms, 20, "ending an already drained source adds no duplicate tail")
        service.deliver_pcm(16000, [[1000] * 1600], 103, 2)
        equal((service.ring.rate, service.ring.channels, service.ring.ms), (16000, 1, 100),
              "a changed source format starts a consistent recording")


def test_shared_encoding():
    def packets(peer):
        return [line for line in peer.messages if line["type"] == "audio"]

    def raw(peer):
        return b"".join(base64.b64decode(line["data"]) for line in packets(peer))

    def recorded(service):
        return b"".join(chunk[0] for chunk in service.ring.chunks)

    stereo = [[round(6000 * math.sin(2 * math.pi * hz * index / 48000)) for index in range(4800)]
              for hz in (1000, 700)]
    with tempfile.TemporaryDirectory(prefix="spectrum-shared-") as directory:
        peers = [AudioPeer(48000, 2) for _ in range(3)] + \
                [AudioPeer(16000, 1) for _ in range(3)] + [AudioPeer(8000, 1) for _ in range(2)] + \
                [AudioPeer(48000, 1) for _ in range(2)]
        service = audio_service(directory, peers)
        original = spectrum.AdpcmEncoder.block
        counts = collections.Counter()

        def encode(encoder, samples):
            counts[len(samples)] += 1
            return original(encoder, samples)

        with patch.object(spectrum.AdpcmEncoder, "block", encode):
            for index in range(10):
                service.deliver_pcm(48000, stereo, 100 + index / 10, 1 + index / 10)
            service.finish_source_audio(101)
        equal(dict(counts), {960: 150, 320: 50, 160: 50},
              "one encoder per channel and active format, independent of ten listeners")
        equal(raw(peers[0]), recorded(service), "matching live audio reuses the canonical recording bytes")
        for first, second in ((0, 1), (1, 2), (3, 4), (4, 5), (6, 7), (8, 9)):
            equal(raw(peers[first]), raw(peers[second]), "matching listeners receive identical compressed blocks")
        for peer in peers:
            equal([line["seq"] for line in packets(peer)], list(range(10)),
                  "each listener owns its consecutive packet sequence")
            equal((peer.messages[-1]["seq"], peer.messages[-1]["ms"]), (10, 1000),
                  "each listener owns its end sequence and duration")
        block_bytes = 4 + 960 // 2
        chunks = [recorded(service)[offset:offset + block_bytes]
                  for offset in range(0, len(recorded(service)), block_bytes)]
        check(all(adpcm_decode(block, 960) is not None for block in chunks),
              "all shared stereo blocks have independently decodable headers")
        equal(chunks[0], spectrum.AdpcmEncoder(960).block(stereo[0][:960]),
              "the first interleaved block is the left channel")
        equal(chunks[1], spectrum.AdpcmEncoder(960).block(stereo[1][:960]),
              "the second interleaved block is the right channel")

    uneven = [channel + channel[:123] for channel in stereo]
    encoders = [spectrum.AdpcmEncoder(960), spectrum.AdpcmEncoder(960)]
    reference = b"".join(encoder.block(channel[offset:offset + 960] +
                                      [0] * max(0, offset + 960 - len(channel)))
                         for offset in range(0, len(uneven[0]), 960)
                         for encoder, channel in zip(encoders, uneven))
    for formats in ([], [(48000, 2)], [(48000, 2), (16000, 1), (8000, 1)]):
        with tempfile.TemporaryDirectory(prefix="spectrum-uneven-") as directory:
            peers = [AudioPeer(*format_) for format_ in formats]
            service = audio_service(directory, peers)
            offset = 0
            for count in (7, 953, 3, 277, 1000, 1913, 770):
                service.deliver_pcm(48000, [channel[offset:offset + count] for channel in uneven], 100, 1)
                offset += count
            service.finish_source_audio(101)
            equal(recorded(service), reference,
                  f"irregular source chunks and a partial tail keep canonical codec bytes for {formats}")
            if peers:
                equal(raw(peers[0]), reference, "an aligned source listener receives every irregular chunk and tail")

    with tempfile.TemporaryDirectory(prefix="spectrum-late-") as directory:
        early = AudioPeer(48000, 2)
        peers = [early]
        service = audio_service(directory, peers)
        service.deliver_pcm(48000, [channel[:3360] for channel in stereo], 100, 1)  # 70 ms
        late = AudioPeer(48000, 2)
        peers.append(late)
        service.deliver_pcm(48000, [channel[3360:] for channel in stereo], 101, 2)
        service.finish_source_audio(102)
        equal(raw(early), recorded(service), "a late join does not change earlier audio or the canonical recording")
        equal(raw(late), recorded(service)[-2 * block_bytes:],
              "a sub-block late join skips pre-join PCM and starts at the next 20 ms boundary")
        equal((packets(late)[0]["seq"], late.messages[-1]["ms"]), (0, 20),
              "a late listener has its own sequence and duration inside an existing source packet")

    with tempfile.TemporaryDirectory(prefix="spectrum-stop-") as directory:
        first, second = AudioPeer(48000, 2), AudioPeer(48000, 2)
        service = audio_service(directory, [first, second])
        service.deliver_pcm(48000, stereo, 100, 1)
        tail = [[12000] * 240, [-12000] * 240]  # 5 ms
        service.deliver_pcm(48000, tail, 101, 2)
        before = [(encoder.predictor, encoder.index) for encoder in service.recorder.encoders]
        service.on_audio_op(first, "audio", {"on": False}, 102)
        equal([(encoder.predictor, encoder.index) for encoder in service.recorder.encoders], before,
              "an individual stop does not change shared encoder state")
        equal([len(channel) for channel in service.recorder.pending], [240, 240],
              "an individual stop retains the shared partial PCM")
        equal((first.messages[-1]["seq"], first.messages[-1]["ms"]), (2, 120),
              "an individual stop flushes its own padded partial tail")
        service.on_audio_op(first, "audio", {"on": True, "rate": 48000, "channels": 2}, 103)
        equal(first.messages[-1]["type"], "hello", "a restart announces an independent live segment")
        service.deliver_pcm(48000, [[-5000] * 720, [5000] * 720], 104, 3)
        service.deliver_pcm(48000, stereo, 105, 4)
        service.finish_source_audio(106)
        equal(raw(second), recorded(service), "another listener and the recording ignore stop-tail padding")
        restarted = first.messages[first.messages.index(next(line for line in first.messages
                      if line["type"] == "hello")) + 1:]
        equal([line["seq"] for line in restarted if line["type"] == "audio"], [0],
              "a restarted listener starts its own sequence and skips the old incomplete block")
        equal(first.messages[-1]["ms"], 100, "a restarted listener counts only its new blocks")
        previous = recorded(service)
        service.finish_source_audio(107)
        equal(recorded(service), previous, "repeated source closure never duplicates a shared partial tail")
        service.deliver_pcm(48000, stereo, 108, 5)
        service.on_audio_op(first, "audio", {"on": True, "rate": 16000, "channels": 1}, 109)
        service.deliver_pcm(48000, stereo, 110, 6)
        service.deliver_pcm(8000, [[1000] * 163], 111, 7, digital=True)
        service.finish_source_audio(112)
        last_hello = [line for line in first.messages if line["type"] == "hello"][-1]
        equal((last_hello["rate"], last_hello["channels"]), (8000, 1),
              "source and decoder format transitions announce the new shared format")
        equal((service.ring.rate, service.ring.channels, service.ring.ms), (8000, 1, 40),
              "a changed source records the complete canonical padded tail")
        service.deliver_pcm(8000, [[2000] * 800], 113, 8, digital=True)
        equal(base64.b64decode(packets(first)[-1]["data"])[:4], bytes(4),
              "a new source burst starts with a reset predictor and step index")
        service.deliver_pcm(8000, [[30000] * 80], 114, 9, digital=True)
        service._discard_audio()
        equal((service.recorder.pending, service.recorder.packets.pending, first.out.pending),
              ([[]], [], []), "decoder discard removes partial PCM and all unsent compressed blocks")
        service.deliver_pcm(8000, [[-2000] * 800], 115, 10, digital=True)
        equal(base64.b64decode(packets(first)[-1]["data"])[:4], bytes(4),
              "decoder discard resets the shared encoder before accepting new audio")
        service.reset_channel(116)
        equal((service.outputs, service.converters, first.out.source, service.recorder.pending),
              ({}, {}, None, []), "a channel reset releases shared formats and each listener subscription")


def test_audio_conversion():
    samples = [round(8000 * math.sin(2 * math.pi * 1000 * index / 48000) +
                     8000 * math.sin(2 * math.pi * 10000 * index / 48000)) for index in range(48000)]
    whole = spectrum.RateConverter(48000, 16000).take(samples)
    converter = spectrum.RateConverter(48000, 16000)
    split, offset, lengths = [], 0, (7, 113, 1000, 3, 480, 2)
    while offset < len(samples):
        length = lengths[offset % len(lengths)]
        split.extend(converter.take(samples[offset:offset + length]))
        offset += length
    equal(split, whole, "irregular PCM chunk boundaries preserve every converted sample")
    equal(len(whole), 16000, "downsampling preserves the exact sample clock")

    def magnitude(hz):
        data = whole[1000:]
        return abs(sum(value * complex(math.cos(2 * math.pi * hz * index / 16000),
                                       math.sin(2 * math.pi * hz * index / 16000))
                       for index, value in enumerate(data))) / len(data)

    desired, aliased = magnitude(1000), magnitude(6000)
    rejection = 20 * math.log10(desired / max(aliased, 1e-9))
    check(desired > 3900, f"1 kHz passes the conversion filter: magnitude {desired:.1f}")
    check(rejection > 45, f"10 kHz cannot alias into 16 kHz audio: rejection {rejection:.1f} dB")
    print(f"Audio conversion: 10 kHz alias rejection {rejection:.1f} dB")
    up = spectrum.RateConverter(8000, 16000)
    together = spectrum.RateConverter(8000, 16000).take(samples[:1000])
    equal(up.take(samples[:317]) + up.take(samples[317:1000]), together,
          "upsampling retains interpolation history across chunks")


def test_recording_replay():
    with tempfile.TemporaryDirectory(prefix="spectrum-replay-") as directory:
        service = audio_service(directory, [])
        out = spectrum.SourceAudioOut()
        out.reset(48000, 2)
        out.add([[1000] * 4800, [-1000] * 4800])
        raw = out.take()[0][1]
        for _ in range(600):
            service.ring.add(raw, 100, 48000, 2)
        server, reader = socket.socketpair()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 2048)
        reader.settimeout(5)
        client = spectrum.Client(server)
        try:
            service.send_recording(client, 100)
            time.sleep(0.03)
            check(not client.closed, "a 60-second replay does not overflow the live/control queue")
            check(len(client.queue) <= 1, "replay does not enqueue its 600 lines")
            client.send({"type": "status", "priority": True})
            # Changing the ring cannot mutate the writer's recording snapshot.
            service.ring.chunks.clear()
            buffer, lines = b"", []
            while not lines or lines[-1]["type"] != "recording-end":
                buffer += reader.recv(65536)
                while b"\n" in buffer:
                    raw_line, buffer = buffer.split(b"\n", 1)
                    lines.append(json.loads(raw_line))
            records = [line for line in lines if line["type"] == "recording"]
            equal(len(records), 600, "the slow writer sends all replay chunks without disconnecting")
            equal([line["seq"] for line in records], list(range(600)), "replay order remains complete")
            equal((records[0]["rate"], records[0]["channels"], records[0]["blockSamples"]), (48000, 2, 960),
                  "recording packets declare their own canonical block format")
            check(next(index for index, line in enumerate(lines) if line["type"] == "status") <= 2,
                  "control responses precede the rest of a recording")
            equal(lines[-1]["ms"], 60000, "the recording snapshot retains its duration")
            check(not client.closed, "the replay leaves the connection available for live audio")

            client.replay(iter([{"type": "recording", "old": True}] * 600))
            time.sleep(0.03)
            client.replay(iter([{"type": "recording-end", "replacement": True}]))
            replacement, old = False, 0
            while not replacement:
                buffer += reader.recv(65536)
                while b"\n" in buffer:
                    raw_line, buffer = buffer.split(b"\n", 1)
                    line = json.loads(raw_line)
                    old += bool(line.get("old"))
                    replacement = replacement or bool(line.get("replacement"))
            check(old < 600, "a new replay cancels the preceding replay")
        finally:
            client.close()
            reader.close()
        equal(client.recording, None, "closing a client releases its recording snapshot")


def test_decoder_boundaries():
    with tempfile.TemporaryDirectory(prefix="spectrum-boundary-") as directory:
        peer = AudioPeer()
        service = audio_service(directory, [peer])
        pictures = []
        service.picture = SimpleNamespace(live=lambda: pictures)
        commands = []
        service.pan = SimpleNamespace(send=commands.append)
        service.ensure_decoder = lambda: None
        check(service.apply_demod({"mode": "dmr", "vfo": 441000000}, 100), "DMR starts")
        service.encrypted[1] = True
        service.slot_state[1] = 2
        service.named_slot = 1
        service.stereo = True
        service.rds = {"ps": "OLD"}
        service.squelch_open = True
        service.deliver_pcm(8000, [[1000] * 160], 100, 1, digital=False)
        check(service.apply_demod({"mode": "dstar", "vfo": 442000000}, 101), "D-STAR starts")
        equal((service.encrypted, service.slot_state, service.named_slot, service.stereo, service.rds),
              ({}, {}, None, False, None), "new digital channel clears all call and station state")
        equal((service.squelch_open, service.last_pcm, service.ring.ms, service.recorder.pending),
              (False, 0, 0, []), "new channel has no old pending audio or recording")
        check(not service.drop_digital(), "encrypted DMR cannot silence a later D-STAR channel")

        old = service.dec_gen
        current = old + 1
        service.dec_gen = current
        captured = []
        service.tell = captured.append
        event = {"type": "event", "row": {"slot": 0, "enc": True, "category": 2, "event": "old voice"}}
        pcm = struct.pack("<" + "h" * 640, *([1000] * 640))
        for kind, value in (("api", event), ("pcm", pcm), ("trace", "old trace"),
                            ("api-failed", "old failure"), ("decoder-exit", None)):
            service.handle((kind, value, old), 102, 2)
        equal(captured, [], "stale API, PCM, trace, failure and exit events are ignored")
        equal((service.encrypted, service.ring.ms, service.api), ({}, 0, None),
              "stale events cannot change current decoder state")
        service.handle(("trace", "current trace", current), 103, 3)
        check(any(value.get("text") == "current trace" for value in captured), "current trace is accepted")
        service.handle(("pcm", pcm, current), 103, 3)
        check(service.squelch_open, "current PCM is accepted")
        service.handle(("api", event, current), 103, 3)
        check(service.encrypted.get(1), "current API event is accepted")
        equal(service.recorder.pending, [[]], "encryption discards the canonical pending PCM too")
        api_closed = []
        service.api = SimpleNamespace(close=lambda: api_closed.append(True))
        service.stop_decoder()
        equal(api_closed, [True], "stopping the decoder closes its API reader")
        check(service.dec_gen > current, "stopping invalidates the decoder generation")
        equal((service.encrypted, service.slot_state, service.squelch_open), ({}, {}, False),
              "a decoder restart clears call state")

        service.mode, service.digital, service.flag = "wfm", False, None
        stereo_pcm = spectrum.AUDIO_FRAME.pack(48000, 2) + struct.pack("<hh", 1000, 1000)
        service.handle(("frame", 2, stereo_pcm), 103, 3)
        check(not service.stereo, "two PCM channels do not imply a locked FM stereo pilot")
        service.squelch_open, service.stereo = True, True
        service.rds = {"ps": "CURRENT", "pi": "AB12", "stereo": True}
        joined = AudioPeer()
        service.prepare_picture(joined)
        equal([message["type"] for message in joined.messages], ["hello", "demod", "rds"],
              "late picture clients receive the full current state")
        equal((joined.messages[1]["open"], joined.messages[1]["stereo"], joined.messages[2]["ps"]),
              (True, True, "CURRENT"), "late join does not wait for another squelch or RDS change")
        service.rds = None
        service.on_rds(json.dumps({"vfo": service.vfo + 100000, "ps": "OLD", "stereo": False}).encode(), 104)
        equal((service.rds, service.stereo), (None, True), "old-frequency RDS cannot repopulate the station cache")
        service.on_rds(json.dumps({"vfo": service.vfo, "ps": "NEW", "stereo": True}).encode(), 104)
        equal(service.rds.get("ps"), "NEW", "current-frequency RDS is cached")
        captured.clear()
        service.on_rds(json.dumps({"vfo": service.vfo, "ps": "NEW", "stereo": False}).encode(), 105)
        equal([value["type"] for value in captured], ["rds", "demod"], "stereo loss reaches current clients")
        equal(captured[-1]["stereo"], False, "the demodulator reports lost stereo lock")
        captured.clear()
        service.on_rds(json.dumps({"vfo": service.vfo, "ps": "NEW", "stereo": True}).encode(), 106)
        equal(captured[-1]["stereo"], True, "stereo acquisition reaches current clients")
        service.rds = None
        joined = AudioPeer()
        service.prepare_picture(joined)
        equal([message["type"] for message in joined.messages], ["hello", "demod"], "absent RDS is not fabricated")
        service._set_off(107)
        captured.clear()
        service.deliver_pcm(16000, [[1000] * 1600], 108, 4)
        service.on_scope(struct.pack("<Hbb", 1, 100, 100), 108, 4)
        equal((service.squelch_open, service.ring.ms, captured), (False, 0, []),
              "queued PCM and scope cannot reopen or populate an off instrument")


def test_rate_passband():
    with tempfile.TemporaryDirectory(prefix="spectrum-rate-") as directory:
        service = audio_service(directory, [])
        commands = []
        service.pan = SimpleNamespace(send=commands.append)
        for mode, bandwidth, offset in (("nfm", 12500, 900000), ("wfm", 250000, 500000),
                                        ("usb", 6000, 510000), ("lsb", 6000, -510000)):
            service.mode, service.bandwidth = mode, bandwidth
            service.digital = False
            service.center, service.rate = 100000000, 2048000
            service.vfo = service.center + offset
            station = service.vfo
            commands.clear()
            check(service.apply_rate(1024000, 100), f"{mode} accepts smaller capture rate")
            low, high = service.whole()
            start, end = service.passband()
            check(low <= start <= end <= high, f"{mode} complete passband remains captured")
            equal(service.vfo, station, f"{mode} preserves the tuned station")
            kinds = [command["cmd"] for command in commands]
            check("tune" in kinds and "demod" in kinds and kinds.index("tune") < kinds.index("demod"),
                  f"{mode} updates tuner before demodulator")
        service.center, service.rate = 100000000, 1024000
        check(service.apply_demod({"mode": "usb", "vfo": 100511999, "bandwidth": 6000}, 101),
              "USB near capture edge is accepted")
        check(service.whole()[0] <= service.passband()[0] and service.passband()[1] <= service.whole()[1],
              "USB recenters when its upper sideband crosses the old edge")
        for center, offset in ((service.tuner[0], -100000), (service.tuner[1], 100000)):
            service.mode, service.bandwidth = "nfm", 12500
            service.center, service.vfo = 100000000, 100000000 + offset
            check(service.move_center(center, 102), "panning to a tuner endpoint succeeds")
            equal(service.vfo, center, "the VFO cannot cross the advertised tuner endpoint")
        service.mode, service.digital, service.rate = "dmr", True, 1536000
        check(not service.apply_rate(1024000, 102), "digital input rate stays fixed")


def test_preset_handoff():
    for mode, center, vfo, bandwidth in (("nfm", 162550000, 162550000, 12500),
                                         ("wfm", 98500000, 98500000, 200000),
                                         ("nfm", 162500000, 162550000, 12500)):
        with tempfile.TemporaryDirectory(prefix="spectrum-preset-") as directory:
            service = audio_service(directory, [])
            commands = []
            service.pan = SimpleNamespace(send=commands.append)
            service.ensure_decoder = lambda: None
            client = SimpleNamespace(kind="picture", closed=False, send=lambda value: commands.append(value))

            def op(message, tick):
                service.handle(("op", client, message), 100 + tick, tick)

            op({"op": "demod", "mode": "dmr", "vfo": 441000000}, 10)
            equal((service.mode, service.rate), ("dmr", 1536000), "entering digital sets the fixed capture rate")
            op({"op": "demod", "mode": "dstar", "vfo": 442000000}, 10.001)
            check(service.pending_demod is not None, "rapid digital change waits for the debounce")
            op({"op": "demod", "mode": "off"}, 10.002)
            equal((service.mode, service.digital, service.pending_demod), ("off", False, None),
                  "Off applies immediately and clears the older pending digital change")
            op({"op": "tune", "center": center}, 10.003)
            op({"op": "rate", "rate": 2048000}, 10.004)
            equal((service.center, service.rate), (center, 2048000), "capture changes succeed before the analog demod")
            op({"op": "demod", "mode": mode, "vfo": vfo, "bandwidth": bandwidth}, 10.005)
            service.flush_demod(10.2, 110.2)
            equal((service.mode, service.digital, service.center, service.rate, service.vfo),
                  (mode, False, center, 2048000, vfo), "the analog preset keeps its requested capture and VFO offset")
            equal([value for value in commands if value.get("type") == "error"], [],
                  "the rapid digital-to-analog preset causes no rejection")
            service.flush_demod(11, 111)
            equal(service.mode, mode, "an older pending digital demod cannot reappear")
            op({"op": "tune", "center": 441000000}, 11.001)
            op({"op": "rate", "rate": 1536000}, 11.002)
            op({"op": "demod", "mode": "dmr", "vfo": 441000000, "bandwidth": 12500}, 11.003)
            equal((service.mode, service.rate, service.vfo), ("dmr", 1536000, 441000000),
                  "the digital preset uses its supported rate after an analog preset")
            service.on_op(client, {"op": "demod", "mode": "dstar", "vfo": 442000000}, 111.004, 11.004)
            service.on_op(client, {"op": "demod", "mode": "off"}, 111.005, 11.005)
            equal((service.mode, service.digital, service.pending_demod), ("off", False, None),
                  "an explicit Off also stops immediately through the direct operation handler")


def test_off_restoration():
    with tempfile.TemporaryDirectory(prefix="spectrum-off-restore-") as directory:
        peer = AudioPeer()
        service = audio_service(directory, [peer])
        service.center, service.vfo = 146575000, 146575000
        service.mode, service.bandwidth, service.squelch = "nfm", 12500, 0
        commands, messages = [], []
        service.pan = SimpleNamespace(send=commands.append)
        service.tell = messages.append
        service.dirty = False

        def state():
            return (service.mode, service.center, service.vfo, service.bandwidth, service.squelch,
                    service.digital, service.dec_gen, service.dirty)

        before = state()
        saved = {"mode": "off", "vfo": 146625000, "bandwidth": 200000, "squelch": 30}
        invalid = {
            "vfo": [True, None, "146625000", 146625000.0, -1, 1766000001,
                    service.center + service.rate // 2 + 1],
            "bandwidth": [True, None, "200000", 200000.0, -1, 0, 1, 49, 250001],
            "squelch": [True, None, "30", 0.5, -121, 101, float("nan"), float("inf"), 10 ** 1000],
        }
        for key, values in invalid.items():
            for value in values:
                check(not service.apply_demod({**saved, key: value}, 100), f"Off rejects invalid {key}: {value}")
                equal(state(), before, "a refused Off request leaves all channel and decoder state unchanged")
        equal((commands, messages), ([], []), "refused Off values cause no hardware or subscriber changes")

        check(service.apply_demod(saved, 101), "Off accepts a complete parked receive setup")
        equal((service.mode, service.vfo, service.bandwidth, service.squelch),
              ("off", 146625000, 200000, 30), "Off preserves the complete requested parked channel")
        equal([line["type"] for line in messages], ["hello", "demod"],
              "Off reports both the greeting and demodulator acknowledgement")
        equal({key: messages[-1].get(key) for key in saved}, saved,
              "the Off acknowledgement matches the client restoration fields")
        equal(commands[-1], {"cmd": "demod", "mode": "off"}, "parked controls never enable a demodulator")
        service.deliver_pcm(16000, [[1000] * 1600], 102, 2)
        equal((service.squelch_open, service.ring.ms, [line for line in peer.messages if line["type"] == "audio"]),
              (False, 0, []), "Off ignores later samples and does not record or play them")

        check(service.apply_demod({"mode": "off"}, 103), "legacy Off without parked controls is accepted")
        equal((service.vfo, service.bandwidth, service.squelch), (146625000, 200000, 30),
              "legacy Off keeps the existing parked controls")
        check(service.apply_demod({"mode": "off", "squelch": -120}, 104), "Off permits a parked power squelch")
        equal((service.vfo, service.bandwidth, service.squelch), (146625000, 200000, -120),
              "a partial parked update preserves omitted controls")

        for width in (50, 200000):
            check(service.apply_demod({**saved, "bandwidth": width}, 105),
                  f"Off accepts a persistable {width} Hz parked filter")
            service.flush_settings(105, force=True)
            equal(service.dirty, False, "the complete parked profile is saved")
            restored = audio_service(directory, [])
            equal((restored.center, restored.vfo, restored.rate, restored.mode, restored.bandwidth,
                   restored.guard.auto, restored.deemph),
                  (service.center, service.vfo, service.rate, "off", width, service.guard.auto, service.deemph),
                  f"the complete parked profile reloads with its {width} Hz filter")


def test_decoder_udp_generation():
    with tempfile.TemporaryDirectory(prefix="spectrum-udp-") as directory:
        service = audio_service(directory, [])
        service.open_udp(0, 7)
        port = service.udp.getsockname()[1]
        old_thread = service.udp_thread
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
            sender.sendto(b"old PCM", ("127.0.0.1", port))
            equal(service.events.get(timeout=2), ("pcm", b"old PCM", 7), "UDP reader retains its immutable generation")
            service.close_udp()
            check(not old_thread.is_alive(), "old UDP reader exits before its socket is replaced")
            service.open_udp(port, 8)
            sender.sendto(b"new PCM", ("127.0.0.1", port))
            equal(service.events.get(timeout=2), ("pcm", b"new PCM", 8), "replacement UDP reader tags only the new generation")
        service.close_udp()


def test_api_close():
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    listener.settimeout(2)
    api = spectrum._Api(listener.getsockname()[1], lambda *_event: None, wait=1)
    import threading
    thread = threading.Thread(target=api._run)
    thread.start()
    connection, _ = listener.accept()
    try:
        check(wait_until(lambda: api.connection is not None, timeout=1), "API tracks an incomplete handshake")
        api.close()
        thread.join(timeout=2)
        check(not thread.is_alive(), "closing API cancels an incomplete handshake and prevents reconnect")
        equal(api._connect(), None, "closed API cannot attach to a later decoder")
    finally:
        connection.close()
        listener.close()
        api.close()
        thread.join(timeout=2)


def drain_events(events):
    while True:
        try:
            events.get_nowait()
        except queue.Empty:
            return


def test_request_credits():
    with tempfile.TemporaryDirectory(prefix="spectrum-requests-") as directory:
        service = audio_service(directory, [])
        prepared = []

        def prepare(client):
            prepared.append(client)
            client.kind = "picture"
            client.send({"type": "hello"})

        port = spectrum.Port(0, service.events, prepare)
        address = ("127.0.0.1", port.listener.getsockname()[1])
        peers = []
        try:
            primary = socket.create_connection(address, timeout=2)
            peers.append(primary)
            check(wait_until(lambda: service.events.qsize() == 1, timeout=2), "join enters the ordered event queue")
            equal(prepared, [], "the accept thread cannot greet from inconsistent receiver state")
            equal(port.live(), [], "unprepared connections cannot receive a broadcast before their hello")
            service.handle(service.events.get(timeout=2), 100, 1)
            first = prepared[0]
            equal(port.live(), [first], "the main loop publishes a client after its complete greeting")
            primary.sendall(b'{"op":"unknown"}\n' * 100)
            check(wait_until(lambda: first.requests == spectrum.CLIENT_REQUESTS, timeout=2),
                  "a flood stops after the client's request credits are used")
            equal(service.events.qsize(), spectrum.CLIENT_REQUESTS, "one client cannot grow the request queue")
            secondary = socket.create_connection(address, timeout=2)
            peers.append(secondary)
            secondary.sendall(b'{"op":"scope","on":true}\n')
            check(wait_until(lambda: len(port.clients) == 2, timeout=2), "another client can join during a flood")
            service.events.put(("hardware-test", None))
            seen_hardware = seen_secondary = False
            for _ in range(spectrum.CLIENT_REQUESTS * 3):
                event = service.events.get(timeout=2)
                if event[0] == "hardware-test":
                    seen_hardware = True
                service.handle(event, 100, 1)
                seen_secondary = len(prepared) == 2 and prepared[1].scope
                check(first.requests <= spectrum.CLIENT_REQUESTS, "request accounting stays bounded while work drains")
                if seen_hardware and seen_secondary:
                    break
            check(seen_hardware, "client credits never block a hardware event")
            check(seen_secondary, "a second client makes progress while the first floods")
            first.close()
            check(not service.events.put(("op", first, {})), "a closed client cannot enqueue another request")
        finally:
            port.close()
            for peer in peers:
                peer.close()
            drain_events(service.events)


def test_reconnect_request_bound():
    events = spectrum.EventQueue()
    port = spectrum.Port(0, events, lambda _client: None)
    address = ("127.0.0.1", port.listener.getsockname()[1])
    peers = []
    try:
        for index in range(spectrum.CLIENTS):
            peer = socket.create_connection(address, timeout=2)
            peers.append(peer)
            peer.sendall(b'{"op":"unknown"}\n' * 20)
            check(wait_until(lambda: len(port.clients) == index + 1, timeout=2), "the connection takes one bounded place")
            client = port.clients[-1]
            check(wait_until(lambda: client.requests == spectrum.CLIENT_REQUESTS, timeout=2),
                  "join and requests share the client's fixed credit budget")
            client.close()
            equal(port.live(), [], "closed clients are no longer broadcast targets")
            equal(len(port.clients), index + 1, "pending requests retain a closed client's place")
        equal(events.qsize(), spectrum.CLIENTS * spectrum.CLIENT_REQUESTS,
              "disconnect and reconnect cannot exceed the port's total request bound")
        refused = socket.create_connection(address, timeout=2)
        refused.settimeout(2)
        peers.append(refused)
        equal(refused.recv(1), b"", "new clients cannot bypass pending closed-client work")
        equal(events.qsize(), spectrum.CLIENTS * spectrum.CLIENT_REQUESTS, "refused connections create no queued joins")
        events.put(("hardware-test", None))
        equal(events.qsize(), spectrum.CLIENTS * spectrum.CLIENT_REQUESTS + 1,
              "the client bound leaves hardware delivery available")
        drain_events(events)
        equal(port.live(), [], "drained credits release the closed clients")
        equal(port.clients, [], "no closed client remains after its final request drains")
        replacement = socket.create_connection(address, timeout=2)
        peers.append(replacement)
        check(wait_until(lambda: events.qsize() == 1, timeout=2), "a new client can join after credits drain")
    finally:
        port.close()
        for peer in peers:
            peer.close()
        drain_events(events)


def test_malformed_requests():
    with tempfile.TemporaryDirectory(prefix="spectrum-malformed-") as directory:
        service = audio_service(directory, [])
        port = object.__new__(spectrum.Port)
        port.events = service.events
        server, peer = socket.socketpair()
        client = spectrum.Client(server)
        client.kind = "picture"
        original_loads = json.loads

        def parse(raw):
            if raw == b"deep":
                raise RecursionError("synthetic parser nesting limit")
            return original_loads(raw)

        try:
            with patch.object(spectrum.json, "loads", side_effect=parse):
                reader = threading.Thread(target=port._read, args=(client,))
                reader.start()
                peer.sendall(b'{bad}\ndeep\n[0]\n{"op":"scope","on":true}\n')
                for _ in range(4):
                    service.handle(service.events.get(timeout=2), 100, 1)
                check(client.scope, "valid requests still work after invalid and deeply nested JSON")
                check(not client.closed, "malformed lines do not terminate the reader")
                client.close()
                reader.join(timeout=2)
                check(not reader.is_alive(), "closing a client wakes its reader")
        finally:
            client.close()
            peer.close()
            drain_events(service.events)

        server, peer = socket.socketpair()
        client = spectrum.Client(server)
        try:
            def failed_greeting(_client):
                raise RuntimeError("synthetic greeting failure")
            try:
                service.handle(("join", client, failed_greeting), 100, 1)
            except RuntimeError:
                pass
            check(client.closed and not client.ready, "a failed greeting closes its unprepared connection")
            client.finish_greeting()
            check(client.closed, "a late greeting cannot reopen a closed connection")
        finally:
            client.close()
            peer.close()

        for failure in (RuntimeError("unexpected parser failure"),):
            server, peer = socket.socketpair()
            client = spectrum.Client(server)
            try:
                with patch.object(receiver, "request_lines", side_effect=failure), patch.object(receiver, "log"):
                    port._read(client)
                check(client.closed, "unexpected reader failures always close the connection")
            finally:
                client.close()
                peer.close()
        server, peer = socket.socketpair()
        client = spectrum.Client(server)
        try:
            reader = threading.Thread(target=port._read, args=(client,))
            reader.start()
            peer.sendall(b"x" * 17000)
            reader.join(timeout=2)
            check(client.closed and not reader.is_alive(), "oversized lines close and release the reader")
        finally:
            client.close()
            peer.close()


def test_realtime_backlog():
    server, peer = socket.socketpair()
    client = object.__new__(spectrum.Client)
    # Pause the writer so this checks queued transport behavior deterministically.
    client.conn = server
    client.phase = spectrum.ClientPhase.READY
    client.queue = spectrum.collections.deque()
    client.condition = threading.Condition()
    client.answers = 0
    client.recording = None
    try:
        client.send({"type": "hello"})
        for sequence in range(20):
            client.send({"type": "spectrum", "seq": sequence}, droppable=True)
            client.send({"type": "scope", "seq": sequence}, droppable=True)
            if sequence == 8:
                client.send({"type": "audio-end"})
        equal(len(client.queue), 2 + 2 * spectrum.REALTIME_BACKLOG,
              "each realtime frame type has a small bounded backlog")
        lines = [json.loads(client._next()) for _ in range(len(client.queue))]
        equal([line["type"] for line in lines[:2]], ["hello", "audio-end"],
              "replacing old frames preserves required control order")
        for kind in ("spectrum", "scope"):
            equal([line["seq"] for line in lines if line["type"] == kind], [16, 17, 18, 19],
                  "a slow client receives the newest frames instead of stale history")
        equal(client.answers, 0, "draining required lines releases answer credits")
    finally:
        client.close()
        peer.close()


def test_private_frame_limits():
    for rate in (8000, 16000, 48000):
        check(spectrum.parse_audio(struct.pack("<IHh", rate, 1, 100)) is not None,
              "a supported source audio rate is accepted")
    equal(spectrum.parse_audio(struct.pack("<IHh", 16001, 1, 100)), None, "unsupported source rates are dropped")
    equal(spectrum.parse_audio(struct.pack("<IHh", 16000, 3, 100)), None, "unsupported source channels are dropped")
    equal(spectrum.parse_audio(struct.pack("<IH", 16000, 1) + b"x"), None, "partial source samples are dropped")
    equal(spectrum.parse_audio(struct.pack("<IH", 8000, 1) + bytes(3202)), None, "oversized source audio is dropped")
    for count in (0, 32769):
        payload = spectrum.SPECTRUM_FRAME.pack(1000, 100, count, -120, 0, -900, -300, 1000, 0) + bytes(count)
        equal(spectrum.parse_spectrum(payload), None, "spectrum bin counts stay within the FFT limit")
    payload = spectrum.SPECTRUM_FRAME.pack(1000, 100, 1, -120, 0, -900, -300, 1000, 0) + b"ab"
    equal(spectrum.parse_spectrum(payload), None, "trailing spectrum samples cannot hide a malformed frame")
    with tempfile.TemporaryDirectory(prefix="spectrum-frame-bounds-") as directory:
        messages = []
        service = audio_service(directory, [])
        equal(spectrum.finite(10 ** 1000), None, "oversized numeric input cannot overflow conversion")
        check(not service.apply_demod({"mode": []}, 100), "a mode must be a string before dictionary lookup")
        check(not service.apply_demod({"mode": "am", "squelch": 10 ** 1000}, 100),
              "an oversized squelch is refused before arithmetic")
        view = SimpleNamespace(rf0=1000, rf1=2000, bins=100, fps=5)
        check(not service.apply_view(view, {"rf0": 0, "rf1": 10 ** 1000, "bins": 100, "fps": 5}),
              "RF view bounds cannot poison shared source calculations")
        equal((view.rf0, view.rf1), (1000, 2000), "invalid view bounds never change accepted client state")
        client = SimpleNamespace(scope=True, next_scope=0, send=lambda message, **_options: messages.append(message))
        service.picture = SimpleNamespace(live=lambda: [client])
        for count in (0, 257):
            service.on_scope(struct.pack("<H", count) + bytes(count * 2), 100, 1)
        service.on_scope(struct.pack("<H", 1) + b"abc", 100, 1)
        equal(messages, [], "scope counts and complete payload lengths are checked")
        service.on_scope(struct.pack("<H", 256) + bytes(512), 100, 1)
        equal(len(messages), 1, "a complete bounded scope frame is accepted")
        audio = AudioPeer()
        service.on_audio_op(audio, "audio", {"on": True, "rate": 16000, "channels": True}, 100)
        equal(audio.messages[-1]["type"], "error", "boolean channel counts are not numeric settings")


def main():
    test_request_credits()
    test_reconnect_request_bound()
    test_malformed_requests()
    test_private_frame_limits()
    test_realtime_backlog()
    test_decoder_boundaries()
    test_rate_passband()
    test_preset_handoff()
    test_off_restoration()
    test_decoder_udp_generation()
    test_api_close()
    test_source_recording()
    test_shared_encoding()
    test_audio_conversion()
    test_recording_replay()
    test_spectrum_slice()
    test_view_resolution()
    test_view_lifetime()
    test_runtime_settings()
    test_adpcm()
    test_clip_guard()
    test_gain_memory()
    test_wiring()
    test_package()
    test_service()
    return finish()


if __name__ == "__main__":
    sys.exit(main())
