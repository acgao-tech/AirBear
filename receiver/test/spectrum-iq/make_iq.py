#!/usr/bin/env python3
"""Write unsigned 8-bit IQ fixtures for airbear-pan.

CU8, so the fixtures and airbear-pan agree: I = round(127.5 + 127.5*i),
clamped to 0..255, and the same for Q. Half up, not banker's round.

The two-tone pair is amplitude 0.5 and 0.25. That is 6 dB, not the 30 dB
written in Docs/Spectrum.md section 11.1. The test pins 6 dB.
"""

import argparse
import math
import os
import random
import sys


def encode(x):
    v = int(math.floor(127.5 + 127.5 * x + 0.5))
    if v < 0:
        return 0
    if v > 255:
        return 255
    return v


def write_pairs(path, pairs):
    with open(path, "wb") as f:
        buf = bytearray()
        for i, q in pairs:
            buf.append(encode(i))
            buf.append(encode(q))
            if len(buf) >= 1 << 20:
                f.write(buf)
                buf.clear()
        if buf:
            f.write(buf)


def tone_iq(rate, seconds, offset_hz, amp):
    n = int(rate * seconds)
    phase = 0.0
    step = 2.0 * math.pi * offset_hz / rate
    out = []
    for _ in range(n):
        out.append((amp * math.cos(phase), amp * math.sin(phase)))
        phase += step
        if phase > 2.0 * math.pi:
            phase -= 2.0 * math.pi
    return out


def two_iq(rate, seconds):
    n = int(rate * seconds)
    p1 = 0.0
    p2 = 0.0
    s1 = 2.0 * math.pi * 10000.0 / rate
    s2 = 2.0 * math.pi * 250000.0 / rate
    out = []
    for _ in range(n):
        i = 0.5 * math.cos(p1) + 0.25 * math.cos(p2)
        q = 0.5 * math.sin(p1) + 0.25 * math.sin(p2)
        out.append((i, q))
        p1 += s1
        p2 += s2
    return out


def am_iq(rate, seconds):
    # Carrier at +50 kHz, 1 kHz AM, 50% modulation. Peak stays under full scale.
    n = int(rate * seconds)
    carrier = 2.0 * math.pi * 50000.0 / rate
    mod = 2.0 * math.pi * 1000.0 / rate
    pc = 0.0
    pm = 0.0
    out = []
    for _ in range(n):
        env = 0.45 * (1.0 + 0.5 * math.sin(pm))
        out.append((env * math.cos(pc), env * math.sin(pc)))
        pc += carrier
        pm += mod
    return out


def nfm_iq(rate, seconds):
    # Carrier +50 kHz, deviation 2.5 kHz, modulating tone 1 kHz.
    n = int(rate * seconds)
    fm = 1000.0
    dev = 2500.0
    fc = 50000.0
    phase = 0.0
    pm = 0.0
    out = []
    for _ in range(n):
        inst = fc + dev * math.sin(pm)
        phase += 2.0 * math.pi * inst / rate
        out.append((0.6 * math.cos(phase), 0.6 * math.sin(phase)))
        pm += 2.0 * math.pi * fm / rate
    return out


def _fm_from_mod(rate, seconds, mod_at, dev, amp):
    n = int(rate * seconds)
    phase = 0.0
    out = []
    for k in range(n):
        t = k / rate
        inst = dev * mod_at(t)
        phase += 2.0 * math.pi * inst / rate
        out.append((amp * math.cos(phase), amp * math.sin(phase)))
    return out


def wfm_iq(rate, seconds):
    # Mono 1 kHz at 90% plus a 19 kHz pilot at 9% of the ±75 kHz deviation.
    dev = 75000.0

    def mod(t):
        return 0.9 * math.sin(2.0 * math.pi * 1000.0 * t) + 0.09 * math.sin(
            2.0 * math.pi * 19000.0 * t
        )

    return _fm_from_mod(rate, seconds, mod, dev, 0.7)


def wfm_difference_iq(rate, seconds):
    # 1 kHz on the difference channel only, pilot 9%. L+R is zero.
    dev = 75000.0

    def mod(t):
        diff = math.sin(2.0 * math.pi * 1000.0 * t)
        return 0.9 * diff * math.sin(2.0 * math.pi * 38000.0 * t) + 0.09 * math.sin(
            2.0 * math.pi * 19000.0 * t
        )

    return _fm_from_mod(rate, seconds, mod, dev, 0.7)


def wfm_channel_iq(rate, seconds, left):
    # A single channel exercises both L+R and L-R at their correct relative gain.
    def mod(t):
        tone = math.sin(2.0 * math.pi * 1000.0 * t)
        difference = tone if left else -tone
        return (0.45 * tone + 0.45 * difference * math.sin(2.0 * math.pi * 38000.0 * t)
                + 0.09 * math.sin(2.0 * math.pi * 19000.0 * t))

    return _fm_from_mod(rate, seconds, mod, 75000.0, 0.7)


def rds_block(data, offset):
    """One 26-bit RDS block: 16 data bits, then the (26,16) checkword XOR the block's offset word."""
    reg = data << 10
    for bit in range(25, 9, -1):
        if reg & (1 << bit):
            reg ^= 0x5B9 << (bit - 10)
    return (data << 10) | ((reg & 0x3FF) ^ offset)


def rds_0a_bits(pi, ps, pty=10):
    """Bits of the four 0A groups that carry an eight-character programme service name."""
    bits = []
    for address in range(4):
        b = (pty << 5) | address
        d = (ord(ps[2 * address]) << 8) | ord(ps[2 * address + 1])
        for data, offset in ((pi, 0x0FC), (b, 0x198), (0xE0CD, 0x168), (d, 0x1B4)):
            word = rds_block(data, offset)
            bits.extend((word >> k) & 1 for k in range(25, -1, -1))
    return bits


def wfm_broadcast_cu8(rate, seconds, pilot=0.09, mux_noise_hz=0.0, noise_swing_db=0.0, burst=None, rds=None,
                      rds_turn_hz=0.3, treble=True, seed=1):
    """CU8 bytes of a broadcast-like stereo multiplex, with no numpy.

    Programme is two tone clusters for each of L+R and L-R, as music sits: a body to 15 kHz and a treble
    shelf from 15 to 16.5 kHz that comes and goes 3 times a second. L-R up to 16.5 kHz puts its lower
    sideband down at 21.5 kHz, so the guard band either side of the pilot is all the clean spectrum left.
    rds is (pi, ps) or (pi, ps, later_ps, at_seconds): 0A groups on a 57 kHz subcarrier that turns against
    the pilot's third harmonic at rds_turn_hz, as some encoders do. mux_noise_hz is the rms of flat noise
    added to the multiplex below 60 kHz; noise_swing_db swings that noise up and down by that much at
    1.3 Hz, like multipath. burst is (start, seconds, noise_hz): that noise instead, for that long."""
    rng = random.Random(seed)
    period = 16384
    df = rate / period
    if abs(19000 / df - round(19000 / df)) > 1e-9:
        raise ValueError("the pilot must sit on the table grid")
    n_total = int(rate * seconds)

    def cluster(lo, hi, count, tilt):
        freqs = [round(rng.uniform(lo, hi) / df) * df for _ in range(count)]
        phases = [rng.uniform(0, 2 * math.pi) for _ in range(count)]
        amps = [(f / 1000.0) ** -tilt for f in freqs]
        table = [0.0] * period
        for f, ph, a in zip(freqs, phases, amps):
            w = 2 * math.pi * f / rate
            for k in range(period):
                table[k] += a * math.sin(w * k + ph)
        rms = math.sqrt(sum(v * v for v in table) / period)
        return [v / rms for v in table]

    w19 = 2 * math.pi * 19000 / rate
    pil = [math.sin(w19 * k) for k in range(period)]
    sub38 = [math.sin(2 * w19 * k) for k in range(period)]
    s57 = [math.sin(3 * w19 * k) for k in range(period)]
    c57 = [math.cos(3 * w19 * k) for k in range(period)]
    body = [0.22 * m + 0.08 * d * s for m, d, s in zip(cluster(100, 15000, 40, 0.5),
                                                       cluster(100, 15000, 40, 0.5), sub38)]
    if treble:
        high = [0.05 * m + 0.03 * d * s for m, d, s in zip(cluster(15000, 16500, 16, 0.0),
                                                          cluster(15000, 16500, 16, 0.0), sub38)]
    else:
        high = [0.0] * period
    pil = [pilot * v for v in pil]

    nn = 1 << 17
    white = [rng.gauss(0.0, 1.0) for _ in range(nn)]
    noise = [0.0] * nn
    a = math.exp(-2 * math.pi * 60000.0 / rate)
    y1 = y2 = 0.0
    for _ in range(2):
        for k in range(nn):
            y1 = a * y1 + (1 - a) * white[k]
            y2 = a * y2 + (1 - a) * y1
            noise[k] = y2
    rms = math.sqrt(sum(v * v for v in noise) / nn)
    noise = [v / rms / 75000.0 for v in noise]

    levels = [0.0]
    if rds:
        pi, ps = rds[0], rds[1]
        later, at = (rds[2], rds[3]) if len(rds) > 2 else (ps, seconds)
        bits = []
        while len(bits) < 1187.5 * seconds + 2:
            bits += rds_0a_bits(pi, ps if len(bits) < 1187.5 * at else later)
        levels, d = [], 0
        for b in bits:
            d ^= b
            levels.append(1.0 if d else -1.0)
    shape = [0.03 * math.sin(2 * math.pi * k / 1024) for k in range(1024)]
    bits_per_sample = 1187.5 / rate
    bit_offset = 0.37

    out = bytearray(2 * n_total)
    kf = 2 * math.pi * 75000.0 / rate
    phase = 0.0
    block = rate // 1000
    cos, sin = math.cos, math.sin
    nlev = len(levels)
    for start in range(0, n_total, block):
        t = start / rate
        eb = 0.7 + 0.3 * math.sin(2 * math.pi * 1.7 * t)
        et = (0.5 + 0.5 * math.sin(2 * math.pi * 3.1 * t)) ** 3
        rho = 2 * math.pi * rds_turn_hz * t + 0.9
        cr, sr = cos(rho), sin(rho)
        gn = mux_noise_hz * 10 ** (noise_swing_db * math.sin(2 * math.pi * 1.3 * t) / 20.0)
        if burst and burst[0] <= t < burst[0] + burst[1]:
            gn = burst[2]
        stop = min(n_total, start + block)
        for n in range(start, stop):
            k = n & (period - 1)
            pos = n * bits_per_sample + bit_offset
            b = int(pos)
            sym = levels[b % nlev] * shape[int((pos - b) * 1024.0)]
            c = (eb * body[k] + et * high[k] + pil[k] + sym * (s57[k] * cr + c57[k] * sr)
                 + gn * noise[n & (nn - 1)])
            phase += kf * c
            out[2 * n] = int(128.0 + 89.25 * cos(phase))
            out[2 * n + 1] = int(128.0 + 89.25 * sin(phase))
        phase = math.fmod(phase, 2 * math.pi)
    return out


def dc_iq(rate, seconds):
    # Strong DC plus a weaker +10 kHz tone, so blanking the DC bin is visible.
    n = int(rate * seconds)
    step = 2.0 * math.pi * 10000.0 / rate
    phase = 0.0
    out = []
    for _ in range(n):
        i = 0.55 + 0.2 * math.cos(phase)
        q = 0.2 * math.sin(phase)
        out.append((i, q))
        phase += step
    return out


KINDS = {
    "tone": lambda rate, seconds, offset, amp: tone_iq(rate, seconds, offset, amp),
    "two": lambda rate, seconds, offset, amp: two_iq(rate, seconds),
    "am": lambda rate, seconds, offset, amp: am_iq(rate, seconds),
    "nfm": lambda rate, seconds, offset, amp: nfm_iq(rate, seconds),
    "wfm": lambda rate, seconds, offset, amp: wfm_iq(rate, seconds),
    "wfm-difference": lambda rate, seconds, offset, amp: wfm_difference_iq(rate, seconds),
    "wfm-left": lambda rate, seconds, offset, amp: wfm_channel_iq(rate, seconds, True),
    "wfm-right": lambda rate, seconds, offset, amp: wfm_channel_iq(rate, seconds, False),
    "dc": lambda rate, seconds, offset, amp: dc_iq(rate, seconds),
}


def main():
    p = argparse.ArgumentParser(description="Write airbear-pan CU8 fixtures")
    p.add_argument("--out", required=True, help="directory to write into")
    p.add_argument("--seconds", type=float, default=1.0)
    p.add_argument("--rate", type=float, default=2048000.0)
    p.add_argument("--center", type=float, default=100000000.0, help="documented only; IQ is baseband")
    p.add_argument("--only", default="all", help="all or a comma list of kinds")
    p.add_argument("--offset", type=float, default=10000.0, help="tone offset Hz when --only tone")
    p.add_argument("--amp", type=float, default=0.5)
    p.add_argument("--name", default="", help="file name when writing a single kind")
    args = p.parse_args()
    os.makedirs(args.out, exist_ok=True)
    if args.only == "all":
        kinds = ["tone", "two", "am", "nfm", "wfm", "wfm-difference"]
    else:
        kinds = [k.strip() for k in args.only.split(",") if k.strip()]
    for kind in kinds:
        if kind not in KINDS:
            print("unknown kind %s" % kind, file=sys.stderr)
            return 2
        name = args.name if args.name and len(kinds) == 1 else kind + ".cu8"
        path = os.path.join(args.out, name)
        pairs = KINDS[kind](args.rate, args.seconds, args.offset, args.amp)
        write_pairs(path, pairs)
        print(path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
