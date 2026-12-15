#!/usr/bin/env python3
"""Check the native grid, peak reduction, and rejected views without a dongle."""

import json
import math
import os
from pathlib import Path
import struct
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
RATES = (1024000, 1536000, 1920000, 2048000, 2400000)
HARNESS = r'''
#define AIRBEAR_PAN_NO_RTL
#define main pan_main
#include PAN_SOURCE
#undef main
#include <assert.h>

static void view(int64_t first, int64_t last, int bins) {
    char line[256];
    snprintf(line, sizeof(line), "{\"cmd\":\"view\",\"rf0\":%lld,\"rf1\":%lld,\"bins\":%d,\"fps\":15}",
             (long long)first, (long long)last, bins);
    handle_command(line);
}

int main(void) {
    const int rates[] = {1024000, 1536000, 1920000, 2048000, 2400000};
    g_center = 100000000;
    g_lo = 0;
    for (int r = 0; r < 5; r++) {
        g_rate = rates[r];
        int64_t first = g_center - g_rate / 2, last = first + g_rate;
        int64_t minimum = ((g_rate + 32767) / 32768) * 32;
        view(first, last, 32768);
        assert(g_view_bins == 32768 && g_fft_n == 32768);
        g_acc[1] = 1;
        g_fft_count = 1;
        emit_spectrum();

        /* Each rejection must preserve both the view and the pending FFT. */
        view(g_center, g_center + 1, 800);
        view(g_center, g_center + minimum - 1, 800);
        view(last - 1, last + minimum, 800);
        view(first, last, 32769);
        assert(g_rf0 == first && g_rf1 == last && g_view_bins == 32768);
        assert(g_fft_count == 1 && g_fft_n == 32768);
        emit_spectrum();

        view(g_center, g_center + minimum, 800);
        assert(g_rf0 == g_center && g_rf1 == g_center + minimum);
        assert(g_fft_n == 32768);
        g_acc[g_fft_n / 2 + 16] = 1;
        g_fft_count = 1;
        emit_spectrum();

        view(first, last, 64);
        g_acc[1] = 1;
        g_fft_count = 1;
        emit_spectrum();
    }
    return 0;
}
'''


def frames(raw):
    result = []
    while raw:
        magic, version, kind, _sequence, length = struct.unpack_from("<IHHII", raw)
        assert (magic, version, kind) == (0x4E415053, 1, 1)
        payload, raw = raw[16:16 + length], raw[16 + length:]
        rf0, spacing, count, _db0, _db1, _floor, _peak, peak_hz, _clip = struct.unpack_from("<qiihhhhqH", payload)
        assert len(payload) == 34 + count
        result.append((rf0, spacing, count, peak_hz, payload[34:]))
    return result


def main():
    with tempfile.TemporaryDirectory(prefix="airbear-spectrum-resolution-") as directory:
        work = Path(directory)
        source, binary = work / "resolution.c", work / "resolution"
        source.write_text(HARNESS.replace("PAN_SOURCE", json.dumps(str(HERE / "airbear-pan.c"))))
        subprocess.run([os.environ.get("CC", "cc"), "-std=c11", "-O2", "-Wall", "-Wextra",
                        str(source), "-lm", "-o", str(binary)], check=True)
        run = subprocess.run([str(binary)], check=True, capture_output=True, timeout=10)
        output = frames(run.stdout)
        assert len(output) == len(RATES) * 4
        errors = [json.loads(line) for line in run.stderr.splitlines()]
        assert len(errors) == len(RATES) * 4 and all(event.get("text") == "bad view" for event in errors)
        for index, rate in enumerate(RATES):
            wide, continued, minimum, reduced = output[index * 4:index * 4 + 4]
            native = math.ceil(rate / 32768)
            assert wide[0] == 100000000 - rate // 2
            assert wide[1:3] == (native, rate // native), (rate, wide[:4])
            assert continued == wide, "a rejected view stopped or changed the previous grid"
            assert minimum[0:3] == (100000000, native, 32), (rate, minimum[:4])
            assert max(reduced[4]) == 255, "reduction diluted a full-scale narrow peak"
    print("PASS: all rates preserve the native grid, retain narrow peaks, and continue after rejected views")


if __name__ == "__main__":
    main()
