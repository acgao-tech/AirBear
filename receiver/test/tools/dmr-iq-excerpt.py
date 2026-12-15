#!/usr/bin/env python3
#
# Made test/dmr-fixtures/dm32uv-positions_441000000Hz.wav and dm32uv-voice_441000000Hz.wav (its "centred" output,
# renamed) from dsd-neo's 23 October capture, which is kept outside the repository (Docs/DMR.md, 2.5 and 12.1; the
# fixtures' LICENSES.md). Needs numpy (python3-numpy, which the receiver package depends on), unlike the tests:
#
#   python3 test/tools/dmr-iq-excerpt.py cap.iq /tmp/out 0 500 -1000
#
# writes the two excerpts centred, and shifted by +500 and -1,000 Hz, as section 2.5's table measured.
#
# Cuts the DM-32UV's transmissions out of dsd-neo's 23 October cu8 capture (1.536 MS/s, centre 441.384 MHz), centred
# on the measured carrier plus OFFSET Hz, low-passed and decimated to 48 kHz complex, written as 16-bit two-channel WAV
# I/Q that dsd-neo --iq-replay reads (I left, Q right). Usage: iq-excerpt.py CAP OUTDIR [offsets...]
import json, sys, wave
import numpy as np
cap, outdir = sys.argv[1], sys.argv[2]
offsets = [int(x) for x in sys.argv[3:]] or [0]
meta = json.load(open(cap + ".json"))
rate = meta["sample_rate_hz"]
raw = np.memmap(cap, dtype=np.uint8, mode="r")
wanted = meta["center_frequency_hz"] - meta["capture_center_frequency_hz"]
def iq(t0, t1):
    s = raw[2 * int(t0 * rate):2 * int(t1 * rate)].astype(np.float32) - 127.5
    return (s[0::2] + 1j * s[1::2]) / 127.5
def lowpass(cutoff, fs, taps=511):
    n = np.arange(taps) - (taps - 1) / 2
    h = np.sinc(2 * cutoff / fs * n) * np.hamming(taps)
    return h / h.sum()
H = lowpass(16000, rate)
def down(x, t0, shift):
    t = (np.arange(len(x)) + int(t0 * rate)) / rate
    y = np.convolve(x * np.exp(-2j * np.pi * shift * t), H, mode="same")
    return y[::32]
# the carrier, as iq-fix.py measured it
offs = []
for t0, t1 in ((21.2, 26.0), (30.05, 30.8), (46.3, 47.05)):
    y = down(iq(t0, t1), t0, wanted)
    f = np.angle(y[1:] * np.conj(y[:-1])) * 48000 / (2 * np.pi)
    strong = np.abs(y[1:]) > 0.5 * np.percentile(np.abs(y), 95)
    offs.append(float(np.mean(f[strong])))
carrier_off = float(np.median(offs))
print(f"carrier {carrier_off:+.0f} Hz from where the dongle was tuned", offs)
pieces = {"voice": [(20.8, 26.4)], "positions": [(29.6, 31.2), (45.9, 47.5)]}
for name, spans in pieces.items():
    for extra in offsets:
        ys = [down(iq(a, b), a, wanted + carrier_off - extra) for a, b in spans]
        y = np.concatenate(ys)
        peak = np.max(np.abs(np.concatenate([y.real, y.imag])))
        pcm = np.empty(2 * len(y), dtype="<i2")
        pcm[0::2] = np.round(y.real / peak * 16000); pcm[1::2] = np.round(y.imag / peak * 16000)
        tag = f"{extra:+d}Hz" if extra else "centred"
        path = f"{outdir}/dm32uv-{name}-{tag}_441000000Hz.wav"
        w = wave.open(path, "wb"); w.setnchannels(2); w.setsampwidth(2); w.setframerate(48000); w.writeframes(pcm.tobytes()); w.close()
        print(path, len(y) / 48000, "s")
