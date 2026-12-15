#!/usr/bin/env python3
"""Check bounded DSP state and decimator parity with address/undefined sanitizers."""

import json
from pathlib import Path
import subprocess
import tempfile


HERE = Path(__file__).resolve().parent
HARNESS = r'''
#define AIRBEAR_PAN_NO_RTL
#define main pan_main
#include PAN_SOURCE
#undef main
#include <assert.h>
#include <limits.h>

/* The pre-optimization decimator computes both phases. Compare its retained
 * samples and history with the optimized implementation. */
typedef struct {
    float i[257], q[257];
    int pos, phase;
} Reference;

static int reference_push(Reference *r, int stage, double *i, double *q) {
    int n = g_st_n[stage], idx = r->pos;
    float fi = 0, fq = 0;
    r->i[idx] = (float)*i;
    r->q[idx] = (float)*q;
    for (int k = 0; k < n; k++) {
        fi += g_st_h[stage][k] * r->i[idx];
        fq += g_st_h[stage][k] * r->q[idx];
        if (--idx < 0) idx = n - 1;
    }
    if (++r->pos == n) r->pos = 0;
    r->phase ^= 1;
    if (r->phase) return 0;
    *i = fi;
    *q = fq;
    return 1;
}

static void check_decimation(void) {
    Reference refs[PAN_STAGES] = {0};
    g_mode = MODE_NFM;
    g_bandwidth = 12500;
    demod_configure(0, 0, 0, 1);
    assert(g_nstages > 1);
    for (int sample = 0; sample < 200000; sample++) {
        double i = sin(sample * 0.127) + 0.2 * cos(sample * 0.811);
        double q = cos(sample * 0.127) - 0.3 * sin(sample * 0.991);
        double ri = i, rq = q;
        for (int stage = 0; stage < g_nstages; stage++) {
            int keep = stage_push(stage, &i, &q);
            int reference_keep = reference_push(&refs[stage], stage, &ri, &rq);
            assert(keep == reference_keep);
            assert(g_st_phase[stage] == 0 || g_st_phase[stage] == 1);
            if (!keep) break;
            assert(i == ri && q == rq);
        }
    }
    puts("PASS: decimator outputs match the original filter on every retained sample");
}

static void check_scope(void) {
    g_ch_rate = 32000;
    scope_setup();
    for (int sample = 0; sample < 200000; sample++) {
        scope_push((sample % 200 - 100) / 120.0, 0);
        assert(g_scope_pos == (sample + 1) % 256);
        assert(g_scope_count == (sample < 255 ? sample + 1 : 256));
    }
    for (int sample = 0; sample < 256; sample++) {
        int index = (g_scope_pos + sample) % 256;
        int source = 200000 - 256 + sample;
        assert(g_scope[index * 2] == source % 200 - 100);
    }
    puts("PASS: scope wraps safely and preserves the newest 256 samples in order");
}

static void check_stereo_lock(void) {
    int acquire, release, saved, quiet;
    g_mode = MODE_WFM;
    g_ch_rate = 256000;
    acquire = (int)(LOCK_ACQUIRE_S * g_ch_rate);
    release = (int)(LOCK_RELEASE_S * g_ch_rate);
    /* Freeze the filters so the test sets the measured pilot and noise directly. */
    g_pll_a = 1;
    g_noise_a = 1;
    g_pll_i = g_pll_i2 = 1000;
    g_pll_q = g_pll_q2 = 0;
    memset(g_probe_s1, 0, sizeof g_probe_s1);
    memset(g_probe_s2, 0, sizeof g_probe_s2);
    g_noise_pow = 1;
    g_lock_age = g_ch_rate;
    g_pilot_lock = g_stereo_lock = 0;
    g_pilot_run = g_lock_run = 0;
    /* Lock changes write an RDS report to stdout. */
    fflush(stdout);
    saved = dup(STDOUT_FILENO);
    quiet = open("/dev/null", O_WRONLY);
    dup2(quiet, STDOUT_FILENO);
    for (int sample = 1; sample < acquire; sample++) pll_update(0);
    assert(!g_pilot_lock && !g_stereo_lock);
    for (int sample = 0; sample < 200000; sample++) {
        pll_update(0);
        assert(g_pilot_lock && g_stereo_lock);
        assert(g_lock_run == 0 && g_pilot_run == 0);
    }
    /* A short loss is held through; a long one releases both after the hold time. */
    g_pll_i2 = 0;
    for (int sample = 1; sample < release / 2; sample++) pll_update(0);
    g_pll_i2 = 1000;
    pll_update(0);
    assert(g_stereo_lock && g_lock_run == 0);
    g_pll_i2 = 0;
    for (int sample = 1; sample < release; sample++) pll_update(0);
    assert(g_pilot_lock && g_stereo_lock);
    pll_update(0);
    assert(!g_pilot_lock && !g_stereo_lock && g_lock_run == 0 && g_pilot_run == 0);
    fflush(stdout);
    dup2(saved, STDOUT_FILENO);
    close(saved);
    close(quiet);
    puts("PASS: stereo lock counters stay bounded; a pilot loss releases only after the hold time");
}

static void check_fft_window(void) {
    for (int n = 2048; n <= 32768; n *= 2) {
        g_rate = 2048000;
        g_rf0 = g_center - g_rate / 2;
        g_rf1 = g_center + g_rate / 2;
        g_view_bins = n;
        spectrum_setup();
        assert(g_fft_n == n);
        g_spec_span = INT64_MAX;
        for (int sample = 0; sample < n; sample++) {
            double phase = 2 * M_PI * 31 * sample / n;
            spec_push((float)cos(phase), (float)sin(phase));
        }
        assert(g_fft_count == 1);
        double power = g_acc[n / 2 + 31];
        assert(fabs(10 * log10(power)) < 0.01);
        assert(g_acc[n / 2 + 50] < 1e-8);
    }
    puts("PASS: cached Hann windows preserve full-scale tone calibration at every FFT size");
}

int main(void) {
    check_decimation();
    check_scope();
    check_stereo_lock();
    check_fft_window();
    return 0;
}
'''


def main():
    with tempfile.TemporaryDirectory(prefix="airbear-dsp-lifetime-") as directory:
        work = Path(directory)
        source = work / "lifetime.c"
        binary = work / "lifetime"
        source.write_text(HARNESS.replace("PAN_SOURCE", json.dumps(str(HERE / "airbear-pan.c"))))
        subprocess.run(["clang", "-std=c11", "-O1", "-g", "-Wall", "-Wextra",
                        "-fsanitize=address,undefined", "-fno-sanitize-recover=all",
                        str(source), "-lm", "-o", str(binary)], check=True)
        subprocess.run([str(binary)], check=True, timeout=30)


if __name__ == "__main__":
    main()
