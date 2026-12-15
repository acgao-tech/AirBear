#!/bin/bash
# Build airbear-pan and pin the DSP: tone bin, two-tone ratio, AM, NFM, WFM stereo and its lock.
set -euo pipefail
cd "$(dirname "$0")"
MAKE_IQ="$(cd ../test/spectrum-iq && pwd)/make_iq.py"

BUILD="$(mktemp -d "${TMPDIR:-/tmp}/airbear-pan-tests.XXXXXX")"
trap 'rm -rf "$BUILD"' EXIT
bash ./build-pan.sh "$BUILD/airbear-pan"
BIN="$BUILD/airbear-pan"

export PAN_BIN="$BIN"
export PAN_MAKE_IQ="$MAKE_IQ"
python3 -u - "$BIN" "$MAKE_IQ" << 'PY'
import json, math, os, socket, struct, subprocess, sys, threading, time

bin_path, make_iq = sys.argv[1], sys.argv[2]
RATE = 2048000
CENTER = 100000000
TMP = os.path.join(os.path.dirname(bin_path), "fixtures")
os.makedirs(TMP, exist_ok=True)

def fail(msg):
    print("FAIL:", msg, file=sys.stderr)
    sys.exit(1)

def gen(seconds, only, **kw):
    cmd = [sys.executable, make_iq, "--out", TMP, "--seconds", str(seconds), "--rate", str(kw.get("rate", RATE)), "--only", only]
    if "offset" in kw:
        cmd += ["--offset", str(kw["offset"])]
    if "amp" in kw:
        cmd += ["--amp", str(kw["amp"])]
    if "name" in kw:
        cmd += ["--name", kw["name"]]
    subprocess.check_call(cmd, stdout=subprocess.DEVNULL)

def read_exact(f, n):
    buf = b""
    while len(buf) < n:
        c = f.read(n - len(buf))
        if not c:
            return None
        buf += c
    return buf

def run_pan(iq, commands, loop=False, timeout=25, sample_rate=RATE):
    cmd = [bin_path, "--iq-file", iq, "--rate", str(sample_rate), "--center", str(CENTER)]
    if loop:
        cmd.append("--iq-loop")
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    err_lines = []
    def read_err():
        for line in p.stderr:
            err_lines.append(line.decode("utf-8", "replace").strip())
    t = threading.Thread(target=read_err, daemon=True)
    t.start()
    payload = "".join(json.dumps(c) + "\n" for c in commands).encode()
    p.stdin.write(payload)
    p.stdin.flush()
    frames = []
    def killer():
        time.sleep(timeout)
        if p.poll() is None:
            p.kill()
    threading.Thread(target=killer, daemon=True).start()
    while True:
        hdr = read_exact(p.stdout, 16)
        if hdr is None:
            break
        magic, ver, kind, seq, nbytes = struct.unpack("<IHHII", hdr)
        if magic != 0x4E415053 or ver != 1:
            p.kill()
            fail("bad frame header magic=%s ver=%s" % (hex(magic), ver))
        body = read_exact(p.stdout, nbytes) if nbytes else b""
        if body is None:
            break
        frames.append((kind, seq, body))
        if loop and len(frames) > 400:
            break
    if loop:
        p.terminate()
        try:
            p.wait(timeout=1)
        except subprocess.TimeoutExpired:
            p.kill()
    else:
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            p.kill()
            fail("airbear-pan hung on %s" % iq)
    t.join(timeout=1)
    return frames, err_lines, p.returncode

def spectrum_frames(frames):
    out = []
    for kind, seq, body in frames:
        if kind != 1 or len(body) < 34:
            continue
        rf0, bin_hz, n, db0, db1, floor, peak, peak_hz, clip = struct.unpack_from("<qiihhhhqH", body)
        bins = body[34:]
        if len(bins) != n:
            fail("spectrum n=%d payload bins=%d" % (n, len(bins)))
        out.append(dict(rf0=rf0, bin_hz=bin_hz, n=n, db0=db0, db1=db1, floor=floor,
                        peak=peak, peak_hz=peak_hz, clip=clip, bins=bins, seq=seq))
    return out

def db_of(frame, i):
    v = frame["bins"][i]
    return frame["db0"] + (frame["db1"] - frame["db0"]) * (v / 255.0)

def audio_pcm(frames):
    chunks = []
    rate = None
    channels = None
    for kind, seq, body in frames:
        if kind != 2 or len(body) < 6:
            continue
        r, ch = struct.unpack_from("<IH", body)
        pcm = body[6:]
        if len(pcm) % 2:
            fail("audio payload not s16")
        n = len(pcm) // 2
        samples = struct.unpack("<%dh" % n, pcm)
        if rate is None:
            rate, channels = r, ch
        elif r != rate or ch != channels:
            fail("audio format changed %s/%s -> %s/%s" % (rate, channels, r, ch))
        chunks.append(samples)
    if not chunks:
        return None, None, []
    flat = []
    for c in chunks:
        flat.extend(c)
    return rate, channels, flat

def mag_at(samples, rate, freq):
    if not samples:
        return 0.0
    w = 2.0 * math.pi * freq / rate
    cr, sr = math.cos(w), math.sin(w)
    c, s = 1.0, 0.0
    re = im = 0.0
    for i, x in enumerate(samples):
        re += x * c
        im += x * s
        c, s = c * cr - s * sr, c * sr + s * cr
        if (i & 1023) == 1023:
            nrm = math.hypot(c, s)
            if nrm > 0:
                c /= nrm
                s /= nrm
    return math.hypot(re, im) / len(samples)

def dominant(samples, rate, lo, hi, step):
    best_f, best_m = None, -1.0
    f = lo
    while f <= hi:
        m = mag_at(samples, rate, f)
        if m > best_m:
            best_m, best_f = m, f
        f += step
    return best_f, best_m

def assert_tone(samples, rate, hz, label, skip_s=0.12):
    if rate is None:
        fail("%s produced no audio" % label)
    skip = int(skip_s * rate)
    samples = samples[skip:]
    if len(samples) < rate // 10:
        fail("%s audio too short (%d)" % (label, len(samples)))
    peak_f, peak_m = dominant(samples, rate, 200, 4500, 25)
    # Refine.
    peak_f, peak_m = dominant(samples, rate, max(200, peak_f - 40), peak_f + 40, 5)
    if abs(peak_f - hz) > 30:
        fail("%s peak %.1f Hz, want %.1f" % (label, peak_f, hz))
    # Neighbors outside the main lobe, not the Hann skirt of an on-bin tone.
    neigh = 0.0
    for f in range(200, 5000, 50):
        if abs(f - hz) < 150:
            continue
        neigh = max(neigh, mag_at(samples, rate, f))
    if peak_m <= 0 or neigh <= 0:
        ratio = 99
    else:
        ratio = 20 * math.log10(peak_m / neigh)
    if ratio < 20:
        fail("%s is only %.1f dB above neighbors (peak %.1f Hz)" % (label, ratio, peak_f))
    print("ok %s peak %.0f Hz  %.1f dB over neighbors" % (label, peak_f, ratio))

def view_cmd(bins=4096, fps=10):
    half = RATE // 2
    return {"cmd": "view", "rf0": CENTER - half, "rf1": CENTER + half, "bins": bins, "fps": fps}

def tune_cmd(lo=0):
    return {"cmd": "tune", "center": CENTER, "lo": lo}

# --- RDS ---
r = subprocess.run([bin_path, "--rds-self-test"], capture_output=True, text=True)
if r.returncode != 0 or "rds self-test ok" not in r.stdout:
    sys.stderr.write(r.stdout + r.stderr)
    fail("rds self-test")
print("ok rds syndrome, offsets, PS and radiotext")

# --- tone ---
gen(0.35, "tone")
frames, err, rc = run_pan(os.path.join(TMP, "tone.cu8"), [tune_cmd(0), view_cmd()])
specs = spectrum_frames(frames)
if not specs:
    fail("no spectrum frames\n" + "\n".join(err[-20:]))
fr = specs[-1]
if fr["bin_hz"] != 500:
    fail("binHz %s, want 500 (fft size)" % fr["bin_hz"])
if fr["db0"] != -120 or fr["db1"] != 0:
    fail("db0/db1 %s %s" % (fr["db0"], fr["db1"]))
center_i = int(round((CENTER - fr["rf0"]) / fr["bin_hz"]))
peak_i = max(range(fr["n"]), key=lambda i: fr["bins"][i])
if abs(peak_i - (center_i + 20)) > 1:
    fail("tone peak bin %d, center bin %d, rf0 %d binHz %d peakHz %d" % (
        peak_i, center_i, fr["rf0"], fr["bin_hz"], fr["peak_hz"]))
if abs(fr["peak_hz"] - (CENTER + 10000)) > fr["bin_hz"]:
    fail("peakHz %d" % fr["peak_hz"])
# Displayed center sits on a bin. DC was not rotated (lo 0).
if abs((CENTER - fr["rf0"]) - center_i * fr["bin_hz"]) > 0:
    fail("rf0 not on the bin grid")
if not any('"kind":"clip"' in e or '"kind": "clip"' in e for e in err):
    fail("no clip fraction on stderr: %s" % err[-5:])
print("ok tone peak bin %d (center+%d)  peakHz %d" % (peak_i, peak_i - center_i, fr["peak_hz"]))

# Every supported rate covers the advertised window, including both outer quarters.
# 1.920 and 2.400 MS/s require fractional native FFT spacing.
for sample_rate in (1024000, 1536000, 1920000, 2048000, 2400000):
    for offset in (-sample_rate * 42 // 100, 500000, sample_rate * 42 // 100):
        name = "grid-%d-%d.cu8" % (sample_rate, offset)
        gen(0.13, "tone", rate=sample_rate, offset=offset, amp=0.5, name=name)
        view = {"cmd": "view", "rf0": CENTER - sample_rate // 2,
                "rf1": CENTER + sample_rate // 2, "bins": 4096, "fps": 15}
        frames, err, rc = run_pan(os.path.join(TMP, name), [view], sample_rate=sample_rate)
        specs = spectrum_frames(frames)
        if rc != 0 or not specs:
            fail("grid test has no spectrum at rate %d: %s" % (sample_rate, err[-5:]))
        fr = specs[-1]
        end = fr["rf0"] + fr["bin_hz"] * fr["n"]
        if fr["rf0"] != view["rf0"] or not 0 <= view["rf1"] - end < fr["bin_hz"]:
            fail("capture range mismatch at rate %d: %s" % (sample_rate, fr))
        if abs(fr["peak_hz"] - (CENTER + offset)) > fr["bin_hz"]:
            fail("grid drift at rate %d: peak %d, want %d, bin %d" %
                 (sample_rate, fr["peak_hz"], CENTER + offset, fr["bin_hz"]))
        peak = max(range(fr["n"]), key=lambda i: fr["bins"][i])
        if abs((fr["rf0"] + peak * fr["bin_hz"]) - (CENTER + offset)) > fr["bin_hz"] * 2:
            fail("trace grid differs from tone frequency at rate %d" % sample_rate)
    print("ok full capture and frequency grid at %d samples/s" % sample_rate)

# --- two tone, 6 dB not the spec's 30 ---
gen(0.35, "two")
frames, err, rc = run_pan(os.path.join(TMP, "two.cu8"), [tune_cmd(0), view_cmd()])
specs = spectrum_frames(frames)
if not specs:
    fail("no two-tone frames")
fr = specs[-1]
center_i = int(round((CENTER - fr["rf0"]) / fr["bin_hz"]))
i10 = center_i + int(round(10000 / fr["bin_hz"]))
i250 = center_i + int(round(250000 / fr["bin_hz"]))
peak_i = max(range(fr["n"]), key=lambda i: fr["bins"][i])
if abs(peak_i - i10) > 1:
    fail("two-tone peak bin %d want %d" % (peak_i, i10))
delta = db_of(fr, i10) - db_of(fr, i250)
if abs(delta - 6.0206) > 2.0:
    fail("two-tone delta %.2f dB (want 6 ± 2). levels %.2f %.2f" % (delta, db_of(fr, i10), db_of(fr, i250)))
print("ok two-tone +10 kHz over +250 kHz by %.2f dB" % delta)

# --- LO rotation: DC drawn at center+lo and blanked; tone moves with it ---
gen(0.35, "dc")
lo = RATE // 4
frames, err, rc = run_pan(os.path.join(TMP, "dc.cu8"), [tune_cmd(lo), view_cmd()])
specs = spectrum_frames(frames)
if not specs:
    fail("no lo frames")
fr = specs[-1]
dc_hz = CENTER + lo
tone_hz = dc_hz + 10000
dc_i = int(round((dc_hz - fr["rf0"]) / fr["bin_hz"]))
tone_i = int(round((tone_hz - fr["rf0"]) / fr["bin_hz"]))
if not (0 < dc_i < fr["n"] - 1 and 0 <= tone_i < fr["n"]):
    fail("lo bins dc %d tone %d n %d rf0 %d" % (dc_i, tone_i, fr["n"], fr["rf0"]))
# Blanked bin is not a spike above its neighbors. Unblanked Hann DC is ~6 dB up.
if db_of(fr, dc_i) > db_of(fr, dc_i - 1) + 1.5 or db_of(fr, dc_i) > db_of(fr, dc_i + 1) + 1.5:
    fail("DC bin not blanked: %s neighbors %s %s" % (db_of(fr, dc_i), db_of(fr, dc_i - 1), db_of(fr, dc_i + 1)))
if abs(tone_i - (dc_i + 20)) > 1:
    fail("rotated tone index %d dc %d" % (tone_i, dc_i))
# Frame is still labeled from the displayed center, not from hardware center+lo.
center_i = int(round((CENTER - fr["rf0"]) / fr["bin_hz"]))
if abs((center_i + (lo // fr["bin_hz"])) - dc_i) > 1:
    fail("displayed center bin %d vs DC %d lo %d" % (center_i, dc_i, lo))
if not (fr["rf0"] <= CENTER <= fr["rf0"] + fr["n"] * fr["bin_hz"]):
    fail("displayed center outside frame rf0=%d n=%d" % (fr["rf0"], fr["n"]))
print("ok lo rotation DC blanked at center+%d, tone +10 kHz from there" % lo)

def demod_case(kind, mode, vfo, bw, squelch, deemph, seconds, hz, channels, label, extra=None):
    gen(seconds, kind)
    commands = [
        tune_cmd(0),
        view_cmd(bins=1024, fps=8),
        {"cmd": "demod", "mode": mode, "vfo": vfo, "bandwidth": bw, "squelch": squelch, "deemphUs": deemph},
    ]
    if extra:
        commands[-1].update(extra)
    frames, err, rc = run_pan(os.path.join(TMP, kind + ".cu8"), commands, timeout=30)
    rate, ch, pcm = audio_pcm(frames)
    if ch != channels:
        fail("%s channels %s want %s (stderr %s)" % (label, ch, channels, err[-8:]))
    # Split stereo.
    if ch == 2:
        left = pcm[0::2]
        right = pcm[1::2]
        return frames, err, rate, left, right
    return frames, err, rate, pcm, None

# --- AM ---
frames, err, rate, pcm, _ = demod_case("am", "am", CENTER + 50000, 6000, -60, 75, 0.5, 1000, 1, "am")
assert_tone(pcm, rate, 1000, "am", skip_s=0.08)
scopes = [b for k, s, b in frames if k == 3]
if not scopes:
    fail("am produced no scope frame")
n = struct.unpack_from("<H", scopes[-1])[0]
if n != 256 or len(scopes[-1]) != 2 + 512:
    fail("scope n=%s len=%s" % (n, len(scopes[-1])))
print("ok scope 256 IQ pairs")

# Squelch closed: no audio frames.
frames, err, rc = run_pan(
    os.path.join(TMP, "am.cu8"),
    [tune_cmd(0), view_cmd(bins=256, fps=5),
     {"cmd": "demod", "mode": "am", "vfo": CENTER + 50000, "bandwidth": 6000, "squelch": 0, "deemphUs": 75}],
    timeout=20)
rate, ch, pcm = audio_pcm(frames)
if pcm:
    fail("squelch 0 dBFS still emitted %d audio samples" % len(pcm))
print("ok am squelch closed emits no audio")

# --- NFM ---
frames, err, rate, pcm, _ = demod_case("nfm", "nfm", CENTER + 50000, 12500, 0, 750, 0.55, 1000, 1, "nfm")
assert_tone(pcm, rate, 1000, "nfm", skip_s=0.12)
if rate != 16000:
    fail("nfm rate %s" % rate)

# --- WFM stereo ---
frames, err, rate, left, right = demod_case("wfm", "wfm", CENTER, 200000, 0, 75, 0.7, 1000, 2, "wfm")
if rate != 48000:
    fail("wfm rate %s" % rate)
assert_tone(left, rate, 1000, "wfm L", skip_s=0.2)
assert_tone(right, rate, 1000, "wfm R", skip_s=0.2)
stereo = False
for kind, seq, body in frames:
    if kind != 4:
        continue
    try:
        obj = json.loads(body.decode("utf-8").strip())
    except Exception:
        continue
    if obj.get("stereo") is True:
        stereo = True
if not stereo:
    fail("wfm stereo did not lock. stderr tail:\n" + "\n".join(err[-15:]))
print("ok wfm stereo lock")

# Difference channel only.
gen(0.7, "wfm-difference")
frames, err, rc = run_pan(
    os.path.join(TMP, "wfm-difference.cu8"),
    [tune_cmd(0), view_cmd(bins=256, fps=4),
     {"cmd": "demod", "mode": "wfm", "vfo": CENTER, "bandwidth": 200000, "squelch": 0, "deemphUs": 75}],
    timeout=30)
rate, ch, pcm = audio_pcm(frames)
if ch != 2:
    fail("wfm-difference channels %s" % ch)
skip = int(0.25 * rate)
left = pcm[0::2][skip:]
right = pcm[1::2][skip:]
diff = [r - l for l, r in zip(left, right)]
mono = [r + l for l, r in zip(left, right)]
df, dm = mag_at(diff, rate, 1000), mag_at(mono, rate, 1000)
if dm <= 0:
    ratio = 99
else:
    ratio = 20 * math.log10((df + 1e-12) / dm)
peak_f, _ = dominant(diff, rate, 400, 2500, 25)
if abs(peak_f - 1000) > 40 or ratio < 10:
    fail("difference R-L peak %.0f Hz, %.1f dB over L+R" % (peak_f, ratio))
print("ok wfm difference R-L at %.0f Hz (%.1f dB over mono)" % (peak_f, ratio))

# --- USB and CW, same audio check ---
gen(0.45, "tone", offset=1000, amp=0.45, name="usb.cu8")
frames, err, rc = run_pan(
    os.path.join(TMP, "usb.cu8"),
    [tune_cmd(0), view_cmd(bins=256, fps=4),
     {"cmd": "demod", "mode": "usb", "vfo": CENTER, "bandwidth": 2700, "squelch": -70, "deemphUs": 75}],
    timeout=25)
rate, ch, pcm = audio_pcm(frames)
assert_tone(pcm, rate, 1000, "usb", skip_s=0.08)

gen(0.45, "tone", offset=-1000, amp=0.45, name="lsb.cu8")
frames, err, rc = run_pan(
    os.path.join(TMP, "lsb.cu8"),
    [tune_cmd(0), view_cmd(bins=256, fps=4),
     {"cmd": "demod", "mode": "lsb", "vfo": CENTER, "bandwidth": 2700, "squelch": -70, "deemphUs": 75}],
    timeout=25)
rate, ch, pcm = audio_pcm(frames)
assert_tone(pcm, rate, 1000, "lsb", skip_s=0.08)

gen(0.45, "tone", offset=0, amp=0.45, name="cw.cu8")
frames, err, rc = run_pan(
    os.path.join(TMP, "cw.cu8"),
    [tune_cmd(0), view_cmd(bins=256, fps=4),
     {"cmd": "demod", "mode": "cw", "vfo": CENTER, "bandwidth": 500, "squelch": -70, "deemphUs": 75}],
    timeout=25)
rate, ch, pcm = audio_pcm(frames)
assert_tone(pcm, rate, 700, "cw", skip_s=0.08)

# The RTL TCP contract has its own bounded, deterministic test.
subprocess.check_call([sys.executable, "test-rtl.py", "--pan", bin_path])
subprocess.check_call([sys.executable, "test-spectrum-resolution.py"])
subprocess.check_call([sys.executable, "test-stereo-lock.py", "--pan", bin_path])

print("all pan tests passed")
PY
