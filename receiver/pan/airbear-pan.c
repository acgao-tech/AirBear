#if defined(__linux__)
#define _GNU_SOURCE
#endif
/* airbear-pan: FFT, analog demod, RDS blocks, rtl_tcp loopback.
 * File input does not need librtlsdr (build with -DAIRBEAR_PAN_NO_RTL).
 * Baseband 0 is drawn at center+lo. In file mode there is no hardware tune,
 * so the shift is only in the FFT labels; the DC bin there is blanked.
 * Channel decimation is the largest power of two whose rate still meets the
 * section 4.3 floor (the table is 256/64/32/16/8 kHz at 2.048 MS/s). Each
 * factor of two is a low-pass then a discard, so a neighbor cannot alias in.
 * NFM de-emphasis is 750 µs even when deemphUs is the WFM 50/75.
 */

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <poll.h>
#include <signal.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <netinet/in.h>
#include <time.h>
#include <unistd.h>

#ifndef AIRBEAR_PAN_NO_RTL
#include <pthread.h>
#include <rtl-sdr.h>
#endif

#ifndef M_PI
#define M_PI 3.14159265358979323846
#endif

enum {
    MODE_OFF = 0,
    MODE_AM,
    MODE_NFM,
    MODE_WFM,
    MODE_USB,
    MODE_LSB,
    MODE_CW
};

enum {
    OFF_A = 0x0FC,
    OFF_B = 0x198,
    OFF_C = 0x168,
    OFF_CP = 0x350,
    OFF_D = 0x1B4
};

#define RDS_POLY 0x5B9u

static int64_t g_rate = 2048000;
static int64_t g_center = 100000000;
static int64_t g_lo = 0;
static int64_t g_vfo = 100000000;
static int g_gain = 8;
static int g_ppm = 0;
static int g_fps = 15;
static int g_view_bins = 800;
static int64_t g_rf0 = 0;
static int64_t g_rf1 = 0;
static int g_view_user = 0;
static int g_mode = MODE_OFF;
static int64_t g_bandwidth = 12500;
static int g_squelch = 30;
static int g_deemph_us = 75;
static int g_audio_rate = 16000;
static int g_audio_channels = 1;
static int64_t g_sample = 0;
static int g_stdin_eof = 0;

static FILE *g_iq = NULL;
static int g_loop = 0;
static int g_file = 0;

static uint32_t g_seq[5];

static int64_t g_clip_n = 0;
static int64_t g_clip_d = 0;
static int64_t g_frame_clip = 0;
static int64_t g_frame_n = 0;

static struct timespec g_pace_t0;
static int g_pace_on = 0;
static int64_t g_paced = 0;

#ifndef AIRBEAR_PAN_NO_RTL
static rtlsdr_dev_t *g_dev = NULL;

#endif

/* One whole line at a time: the tuner control thread logs too. */
static void elog(const char *fmt, ...) {
    va_list ap;
    flockfile(stderr);
    va_start(ap, fmt);
    vfprintf(stderr, fmt, ap);
    va_end(ap);
    fputc('\n', stderr);
    fflush(stderr);
    funlockfile(stderr);
}

static int iround(double x) {
    return (int)(x >= 0.0 ? x + 0.5 : x - 0.5);
}

static void wr_u16(uint8_t *p, uint16_t v) {
    p[0] = (uint8_t)(v & 255);
    p[1] = (uint8_t)((v >> 8) & 255);
}

static void wr_u32(uint8_t *p, uint32_t v) {
    p[0] = (uint8_t)(v & 255);
    p[1] = (uint8_t)((v >> 8) & 255);
    p[2] = (uint8_t)((v >> 16) & 255);
    p[3] = (uint8_t)((v >> 24) & 255);
}

static void wr_i16(uint8_t *p, int v) {
    if (v > 32767) v = 32767;
    if (v < -32768) v = -32768;
    wr_u16(p, (uint16_t)v);
}

static void wr_i32(uint8_t *p, int32_t v) {
    wr_u32(p, (uint32_t)v);
}

static void wr_i64(uint8_t *p, int64_t v) {
    uint64_t u = (uint64_t)v;
    for (int i = 0; i < 8; i++) p[i] = (uint8_t)((u >> (8 * i)) & 255);
}

static void emit_frame(int kind, const uint8_t *payload, uint32_t n) {
    uint8_t hdr[16];
    if (kind < 1 || kind > 4) return;
    wr_u32(hdr + 0, 0x4E415053u);
    wr_u16(hdr + 4, 1);
    wr_u16(hdr + 6, (uint16_t)kind);
    wr_u32(hdr + 8, g_seq[kind]++);
    wr_u32(hdr + 12, n);
    if (fwrite(hdr, 1, 16, stdout) != 16) exit(0);
    if (n && fwrite(payload, 1, n, stdout) != n) exit(0);
    fflush(stdout);
}

static int rate_ok(int64_t r) {
    return r == 1024000 || r == 1536000 || r == 1920000 || r == 2048000 || r == 2400000;
}

/* ---- JSON, just the keys this program reads ---- */

static const char *json_key(const char *s, const char *key) {
    size_t klen = strlen(key);
    const char *p = s;
    while ((p = strstr(p, key)) != NULL) {
        if (p > s && p[-1] == '"' && p[klen] == '"') {
            const char *v = p + klen + 1;
            while (*v == ' ' || *v == '\t' || *v == '\r' || *v == '\n') v++;
            if (*v == ':') {
                v++;
                while (*v == ' ' || *v == '\t') v++;
                return v;
            }
        }
        p += klen;
    }
    return NULL;
}

static int json_i64(const char *s, const char *key, int64_t *out) {
    const char *v = json_key(s, key);
    char *end = NULL;
    long long n;
    if (!v || *v == '"') return 0;
    n = strtoll(v, &end, 10);
    if (end == v) return 0;
    *out = (int64_t)n;
    return 1;
}

static int json_str(const char *s, const char *key, char *out, int outlen) {
    const char *v = json_key(s, key);
    int i = 0;
    if (!v || *v != '"') return 0;
    v++;
    while (*v && *v != '"' && i < outlen - 1) {
        if (*v == '\\' && v[1]) v++;
        out[i++] = *v++;
    }
    out[i] = 0;
    return 1;
}

static int json_bool(const char *s, const char *key, int *out) {
    const char *v = json_key(s, key);
    if (!v) return 0;
    if (strncmp(v, "true", 4) == 0) {
        *out = 1;
        return 1;
    }
    if (strncmp(v, "false", 5) == 0) {
        *out = 0;
        return 1;
    }
    return 0;
}

/* ---- FFT, periodic Hann, power / (sum w)^2 so a full-scale cisoid is 0 dBFS ---- */

static float g_fft_re[32768];
static float g_fft_im[32768];
static float g_fft_window[32768];
static int g_fft_window_n = 0;
static double g_fft_window_power = 1.0;
static double g_acc[32768];
static int g_fft_n = 4096;
static int g_fft_fill = 0;
static int g_fft_count = 0;
static int64_t g_spec_samples = 0;
static int64_t g_spec_span = 204800;

static void fft_radix2(float *re, float *im, int n) {
    for (int i = 1, j = 0; i < n; i++) {
        int bit = n >> 1;
        for (; j & bit; bit >>= 1) j ^= bit;
        j ^= bit;
        if (i < j) {
            float tr = re[i];
            float ti = im[i];
            re[i] = re[j];
            im[i] = im[j];
            re[j] = tr;
            im[j] = ti;
        }
    }
    for (int len = 2; len <= n; len <<= 1) {
        float ang = -2.f * (float)M_PI / (float)len;
        float wlen_r = cosf(ang);
        float wlen_i = sinf(ang);
        for (int i = 0; i < n; i += len) {
            float wr = 1.f, wi = 0.f;
            for (int k = 0; k < len / 2; k++) {
                int j = i + k;
                int m = j + len / 2;
                float tr = wr * re[m] - wi * im[m];
                float ti = wr * im[m] + wi * re[m];
                re[m] = re[j] - tr;
                im[m] = im[j] - ti;
                re[j] += tr;
                im[j] += ti;
                float nr = wr * wlen_r - wi * wlen_i;
                wi = wr * wlen_i + wi * wlen_r;
                wr = nr;
            }
        }
    }
}

static int choose_fft(int64_t rate, int64_t rf0, int64_t rf1, int bins) {
    static const int sizes[] = {2048, 4096, 8192, 16384, 32768};
    double width = (double)rf1 - (double)rf0;
    double target;
    if (width < 1.0) width = (double)rate;
    if (bins < 1) bins = 1;
    target = width / (double)bins;
    for (int i = 0; i < 5; i++) {
        double bw = (double)rate / (double)sizes[i];
        if (bw <= target + 1e-6) return sizes[i];
    }
    return 32768;
}

static void spectrum_setup(void) {
    int n = choose_fft(g_rate, g_rf0, g_rf1, g_view_bins);
    if (n > 32768) n = 32768;
    if (g_fft_window_n != n) {
        double sumw = 0.0;
        for (int k = 0; k < n; k++) {
            float w = 0.5f * (1.f - cosf(2.f * (float)M_PI * (float)k / (float)n));
            g_fft_window[k] = w;
            sumw += w;
        }
        g_fft_window_power = sumw * sumw;
        g_fft_window_n = n;
    }
    g_fft_n = n;
    g_fft_fill = 0;
    g_fft_count = 0;
    g_spec_samples = 0;
    memset(g_acc, 0, sizeof(double) * (size_t)n);
    g_spec_span = g_rate / (g_fps > 0 ? g_fps : 15);
    if (g_spec_span < n) g_spec_span = n;
    g_frame_clip = 0;
    g_frame_n = 0;
}

static void emit_spectrum(void) {
    int n = g_fft_n;
    int count = g_fft_count;
    const double fft_hz = (double)g_rate / (double)n;
    int64_t dc_hz = g_center + g_lo;
    int64_t f0 = dc_hz - g_rate / 2;
    int64_t rf0 = g_rf0 > f0 ? g_rf0 : f0;
    int64_t capture_end = f0 + g_rate;
    int64_t rf1 = g_rf1 < capture_end ? g_rf1 : capture_end;
    int64_t bin_hz;
    int want, nout, dc;
    uint8_t *buf;
    uint8_t storage[64 + 32768];
    int peak_fft = 0;
    double peak_p = -1.0;
    double floor_db = -120.0;
    int hist[121];
    int total = 0;
    int accn = 0;
    int clip_u = 0;

    if (count < 1 || rf1 <= rf0) return;
    dc = n / 2;
    if (dc > 0 && dc + 1 < n) {
        g_acc[dc] = 0.5 * (g_acc[dc - 1] + g_acc[dc + 1]);
    }
    /* Keep the FFT's fractional spacing until aggregation. The wire grid uses
     * whole hertz, so choose bins wholly inside the sampled/requested range. */
    want = g_view_bins;
    if (want < 1) want = 1;
    if (want > n) want = n;
    bin_hz = (int64_t)ceil((double)(rf1 - rf0) / (double)want);
    if ((double)bin_hz < fft_hz) bin_hz = (int64_t)ceil(fft_hz);
    nout = (int)((rf1 - rf0) / bin_hz);
    if (nout < 1) return;
    if (nout > 32768) nout = 32768;

    buf = storage;
    wr_i64(buf + 0, rf0);
    wr_i32(buf + 8, (int32_t)bin_hz);
    wr_i32(buf + 12, nout);
    wr_i16(buf + 16, -120);
    wr_i16(buf + 18, 0);
    memset(hist, 0, sizeof hist);

    for (int o = 0; o < nout; o++) {
        double p = 0.0;
        double db;
        int v;
        int hb;
        const double edge0 = (double)(rf0 - f0) + (double)o * (double)bin_hz;
        const double edge1 = edge0 + (double)bin_hz;
        int first = (int)ceil(edge0 / fft_hz - 1e-9);
        int last = (int)ceil(edge1 / fft_hz - 1e-9);
        int loudest = first;
        if (first < 0) first = 0;
        if (last > n) last = n;
        for (int k = first; k < last; k++) {
            if (g_acc[k] > p) {
                p = g_acc[k];
                loudest = k;
            }
        }
        p /= (double)count;
        if (p > peak_p) {
            peak_p = p;
            peak_fft = loudest;
        }
        db = 10.0 * log10(p + 1e-20);
        if (db < -120.0) db = -120.0;
        if (db > 0.0) db = 0.0;
        v = iround((db - (-120.0)) / 120.0 * 255.0);
        if (v < 0) v = 0;
        if (v > 255) v = 255;
        buf[34 + o] = (uint8_t)v;
        hb = (int)(-db);
        if (hb < 0) hb = 0;
        if (hb > 120) hb = 120;
        hist[hb]++;
        total++;
    }
    for (int h = 120; h >= 0; h--) {
        accn += hist[h];
        if (accn * 5 >= total) {
            floor_db = -(double)h;
            break;
        }
    }
    {
        double pdb = 10.0 * log10(peak_p + 1e-20);
        int64_t peak_hz = f0 + (int64_t)llround((double)peak_fft * fft_hz);
        wr_i16(buf + 20, iround(floor_db * 10.0));
        wr_i16(buf + 22, iround(pdb * 10.0));
        wr_i64(buf + 24, peak_hz);
    }
    if (g_frame_n > 0) {
        double c = (double)g_frame_clip * 10000.0 / (double)g_frame_n;
        if (c < 0) c = 0;
        if (c > 65535) c = 65535;
        clip_u = (int)(c + 0.5);
    }
    wr_u16(buf + 32, (uint16_t)clip_u);
    emit_frame(1, buf, (uint32_t)(34 + nout));
    g_frame_clip = 0;
    g_frame_n = 0;
}

static void spec_push(float i, float q) {
    int n = g_fft_n;
    g_fft_re[g_fft_fill] = i;
    g_fft_im[g_fft_fill] = q;
    g_fft_fill++;
    g_spec_samples++;
    if (g_fft_fill >= n) {
        for (int k = 0; k < n; k++) {
            float w = g_fft_window[k];
            g_fft_re[k] *= w;
            g_fft_im[k] *= w;
        }
        fft_radix2(g_fft_re, g_fft_im, n);
        for (int s = 0; s < n; s++) {
            int k = (s + n / 2) & (n - 1);
            double p = ((double)g_fft_re[k] * g_fft_re[k] + (double)g_fft_im[k] * g_fft_im[k]) / g_fft_window_power;
            g_acc[s] += p;
        }
        g_fft_count++;
        g_fft_fill = 0;
    }
    if (g_spec_samples >= g_spec_span && g_fft_count > 0) {
        emit_spectrum();
        g_spec_samples = 0;
        g_fft_count = 0;
        memset(g_acc, 0, sizeof(double) * (size_t)n);
    }
}

/* ---- filters ---- */

typedef struct {
    double b0, b1, b2, a1, a2, z1, z2;
} Biquad;

static void biquad_lpf(Biquad *q, double fs, double f, double Q) {
    double w0, cw, sw, alpha, b0, b1, b2, a0, a1, a2;
    if (f < 10.0) f = 10.0;
    if (f > fs * 0.45) f = fs * 0.45;
    if (Q < 0.2) Q = 0.2;
    w0 = 2.0 * M_PI * f / fs;
    cw = cos(w0);
    sw = sin(w0);
    alpha = sw / (2.0 * Q);
    b0 = (1.0 - cw) * 0.5;
    b1 = 1.0 - cw;
    b2 = (1.0 - cw) * 0.5;
    a0 = 1.0 + alpha;
    a1 = -2.0 * cw;
    a2 = 1.0 - alpha;
    q->b0 = b0 / a0;
    q->b1 = b1 / a0;
    q->b2 = b2 / a0;
    q->a1 = a1 / a0;
    q->a2 = a2 / a0;
    q->z1 = q->z2 = 0.0;
}

static void biquad_bpf(Biquad *q, double fs, double f0, double bw) {
    double w0, Q, alpha, cw, a0;
    if (f0 < 20.0) f0 = 20.0;
    if (bw < 20.0) bw = 20.0;
    if (f0 > fs * 0.45) f0 = fs * 0.45;
    Q = f0 / bw;
    if (Q < 0.5) Q = 0.5;
    w0 = 2.0 * M_PI * f0 / fs;
    cw = cos(w0);
    alpha = sin(w0) / (2.0 * Q);
    a0 = 1.0 + alpha;
    q->b0 = alpha / a0;
    q->b1 = 0.0;
    q->b2 = -alpha / a0;
    q->a1 = (-2.0 * cw) / a0;
    q->a2 = (1.0 - alpha) / a0;
    q->z1 = q->z2 = 0.0;
}

static double biquad_run(Biquad *q, double x) {
    double y = q->b0 * x + q->z1;
    q->z1 = q->b1 * x - q->a1 * y + q->z2;
    q->z2 = q->b2 * x - q->a2 * y;
    return y;
}

typedef struct {
    Biquad lp1, lp2;
    double last;
    double frac;
    double step;
    int started;
} RS;

static void rs_setup(RS *r, double in_fs, double out_fs, double cutoff) {
    memset(r, 0, sizeof *r);
    if (out_fs < 1000.0) out_fs = 1000.0;
    if (cutoff > out_fs * 0.45) cutoff = out_fs * 0.45;
    biquad_lpf(&r->lp1, in_fs, cutoff, 0.54119610);
    biquad_lpf(&r->lp2, in_fs, cutoff, 1.30656296);
    r->step = in_fs / out_fs;
    r->frac = r->step;
}

static int rs_push(RS *r, double x, float *out, int maxn) {
    double y = biquad_run(&r->lp2, biquad_run(&r->lp1, x));
    int n = 0;
    if (!r->started) {
        r->last = y;
        r->started = 1;
        return 0;
    }
    r->frac -= 1.0;
    while (r->frac <= 0.0 && n < maxn) {
        double t = 1.0 + r->frac;
        if (t < 0.0) t = 0.0;
        if (t > 1.0) t = 1.0;
        out[n++] = (float)(r->last + t * (y - r->last));
        r->frac += r->step;
    }
    r->last = y;
    return n;
}

static double bessel_i0(double x) {
    double s = 1.0, u = 1.0;
    for (int k = 1; k < 40; k++) {
        u *= (x * x) / (4.0 * (double)k * (double)k);
        s += u;
        if (u < 1e-12 * s) break;
    }
    return s;
}

static int design_lpf(float *h, double fs, double f_pass, double f_stop) {
    double df, fc, beta = 5.653, sum = 0.0;
    int n, mid;
    if (f_pass < 50.0) f_pass = 50.0;
    if (f_stop < f_pass * 1.05) f_stop = f_pass * 1.05;
    if (f_stop > fs * 0.49) f_stop = fs * 0.49;
    if (f_pass > f_stop * 0.9) f_pass = f_stop * 0.8;
    df = (f_stop - f_pass) / fs;
    if (df < 0.01) df = 0.01;
    n = (int)(3.8 / df);
    if (n < 15) n = 15;
    if (n > 255) n = 255;
    if ((n & 1) == 0) n++;
    fc = 0.5 * (f_pass + f_stop) / fs;
    mid = n / 2;
    for (int i = 0; i < n; i++) {
        double m = (double)i - (double)mid;
        double sinc = (fabs(m) < 1e-12) ? 2.0 * fc : sin(2.0 * M_PI * fc * m) / (M_PI * m);
        double r = (n == 1) ? 0.0 : (2.0 * (double)i / (double)(n - 1) - 1.0);
        double w = (r * r >= 1.0) ? 0.0 : bessel_i0(beta * sqrt(1.0 - r * r)) / bessel_i0(beta);
        h[i] = (float)(sinc * w);
        sum += h[i];
    }
    if (sum == 0.0) sum = 1.0;
    for (int i = 0; i < n; i++) h[i] = (float)(h[i] / sum);
    return n;
}

static int design_hilbert(float *h, int n) {
    int mid = n / 2;
    for (int i = 0; i < n; i++) {
        int k = i - mid;
        double v = 0.0;
        double w = 0.54 - 0.46 * cos(2.0 * M_PI * (double)i / (double)(n - 1));
        if (k != 0 && (k & 1)) v = 2.0 / (M_PI * (double)k);
        h[i] = (float)(v * w);
    }
    return n;
}

/* ---- RDS block layer ---- */

typedef enum {
    RDS_HUNT = -1, RDS_BLOCK_A, RDS_BLOCK_B, RDS_BLOCK_C, RDS_BLOCK_D
} RdsPhase;

typedef struct {
    uint32_t sr;
    int filled;
    RdsPhase phase;
    int wait;
    int synced;
    uint16_t blk[4];
    char ps[9];
    char rt[65];
    int pty;
    uint16_t pi;
    int have_pi;
    char group[4];
    int rt_ab;
    int rt_seen;
    int ps_dirty;
    int rt_dirty;
} Rds;

static Rds g_rds;
static int g_stereo_lock = 0;
static int64_t g_rds_last_emit = -1000000000;

static uint16_t rds_syndrome(uint32_t word) {
    uint32_t reg = 0;
    for (int i = 25; i >= 0; i--) {
        reg = ((reg << 1) | ((word >> i) & 1u)) & 0x7FFu;
        if (reg & 0x400u) reg ^= RDS_POLY;
    }
    return (uint16_t)(reg & 0x3FFu);
}

static uint32_t rds_encode_block(uint16_t data, uint16_t offset) {
    uint32_t crc = rds_syndrome(((uint32_t)data) << 10);
    uint16_t check = (uint16_t)(crc ^ offset);
    return (((uint32_t)data) << 10) | check;
}

static void rds_init(void) {
    memset(&g_rds, 0, sizeof g_rds);
    memset(g_rds.ps, ' ', 8);
    g_rds.ps[8] = 0;
    memset(g_rds.rt, ' ', 64);
    g_rds.rt[64] = 0;
    g_rds.phase = RDS_HUNT;
    g_rds.group[0] = 0;
    g_stereo_lock = 0;
}

static void rds_json_escape(const char *in, char *out, int outlen, int keep) {
    int j = 0;
    for (int i = 0; i < keep && in[i] && j < outlen - 1; i++) {
        unsigned char c = (unsigned char)in[i];
        if (c < 32 || c > 126) c = ' ';
        if (c == '"' || c == '\\') {
            if (j < outlen - 2) out[j++] = '\\';
        }
        out[j++] = (char)c;
    }
    out[j] = 0;
}

static void rds_emit(int force) {
    char ps[32], rt[160], body[512];
    char pi[8];
    int n;
    int64_t now = g_sample;
    if (g_mode != MODE_WFM && !force) return;
    if (!force && !g_rds.ps_dirty && !g_rds.rt_dirty) {
        if (now - g_rds_last_emit < g_rate / 2) return;
    }
    if (!force && !g_stereo_lock && !g_rds.have_pi && !g_rds.ps_dirty) return;
    g_rds.ps_dirty = 0;
    g_rds.rt_dirty = 0;
    g_rds_last_emit = now;
    rds_json_escape(g_rds.ps, ps, (int)sizeof ps, 8);
    rds_json_escape(g_rds.rt, rt, (int)sizeof rt, 64);
    if (g_rds.have_pi) snprintf(pi, sizeof pi, "%04X", g_rds.pi);
    else snprintf(pi, sizeof pi, "0000");
    n = snprintf(body, sizeof body,
                 "{\"vfo\":%lld,\"pi\":\"%s\",\"pty\":%d,\"ps\":\"%s\",\"rt\":\"%s\",\"stereo\":%s,\"group\":\"%s\"}\n",
                 (long long)g_vfo, pi, g_rds.pty, ps, rt, g_stereo_lock ? "true" : "false",
                 g_rds.group[0] ? g_rds.group : "");
    if (n < 0) return;
    if (n >= (int)sizeof body) n = (int)sizeof body - 1;
    emit_frame(4, (const uint8_t *)body, (uint32_t)n);
}

static void rds_on_group(Rds *r) {
    uint16_t b = r->blk[1];
    uint16_t c = r->blk[2];
    uint16_t d = r->blk[3];
    int gtype = (b >> 12) & 15;
    int gver = (b >> 11) & 1;
    int pty = (b >> 5) & 31;
    char ps_before[9], rt_before[65];
    memcpy(ps_before, r->ps, 9);
    memcpy(rt_before, r->rt, 65);
    r->pi = r->blk[0];
    r->have_pi = 1;
    r->pty = pty;
    snprintf(r->group, sizeof r->group, "%X%c", gtype, gver ? 'B' : 'A');
    if (gtype == 0) {
        int addr = b & 3;
        unsigned c0 = (d >> 8) & 0xFF;
        unsigned c1 = d & 0xFF;
        if (c0 < 32 || c0 > 126) c0 = ' ';
        if (c1 < 32 || c1 > 126) c1 = ' ';
        r->ps[addr * 2] = (char)c0;
        r->ps[addr * 2 + 1] = (char)c1;
        r->ps[8] = 0;
    } else if (gtype == 2 && gver == 0) {
        int addr = b & 15;
        int ab = (b >> 4) & 1;
        if (!r->rt_seen || ab != r->rt_ab) {
            memset(r->rt, ' ', 64);
            r->rt[64] = 0;
            r->rt_ab = ab;
            r->rt_seen = 1;
        }
        if (addr < 16) {
            unsigned ch[4];
            ch[0] = (c >> 8) & 0xFF;
            ch[1] = c & 0xFF;
            ch[2] = (d >> 8) & 0xFF;
            ch[3] = d & 0xFF;
            for (int i = 0; i < 4; i++) {
                if (ch[i] < 32 || ch[i] > 126) ch[i] = ' ';
                r->rt[addr * 4 + i] = (char)ch[i];
            }
        }
    }
    if (memcmp(ps_before, r->ps, 8) != 0) r->ps_dirty = 1;
    if (memcmp(rt_before, r->rt, 64) != 0) r->rt_dirty = 1;
    if (r->ps_dirty || r->rt_dirty) rds_emit(0);
}

static int rds_offset_ok(RdsPhase idx, uint16_t syn) {
    if (idx == RDS_BLOCK_A) return syn == OFF_A;
    if (idx == RDS_BLOCK_B) return syn == OFF_B;
    if (idx == RDS_BLOCK_C) return syn == OFF_C || syn == OFF_CP;
    if (idx == RDS_BLOCK_D) return syn == OFF_D;
    return 0;
}

static void rds_push_bit(Rds *r, int bit) {
    uint16_t syn;
    r->sr = ((r->sr << 1) | (uint32_t)(bit & 1)) & 0x03FFFFFFu;
    if (r->filled < 26) {
        r->filled++;
        if (r->filled < 26) return;
    }
    if (r->phase != RDS_HUNT) {
        r->wait--;
        if (r->wait > 0) return;
        syn = rds_syndrome(r->sr);
        if (!rds_offset_ok(r->phase, syn)) {
            r->phase = RDS_HUNT;
            return;
        }
        r->blk[r->phase] = (uint16_t)((r->sr >> 10) & 0xFFFFu);
        if (r->phase == RDS_BLOCK_D) {
            rds_on_group(r);
            r->synced = 1;
            r->phase = RDS_BLOCK_A;
        } else {
            r->phase++;
        }
        r->wait = 26;
        return;
    }
    syn = rds_syndrome(r->sr);
    if (syn == OFF_A) {
        r->blk[0] = (uint16_t)((r->sr >> 10) & 0xFFFFu);
        r->phase = RDS_BLOCK_B;
        r->wait = 26;
    }
}

static void rds_feed_word(Rds *r, uint32_t word) {
    for (int i = 25; i >= 0; i--) rds_push_bit(r, (int)((word >> i) & 1u));
}

static int rds_self_test(void) {
    static const uint16_t offs[] = {OFF_A, OFF_B, OFF_C, OFF_CP, OFF_D};
    const char *ps = "TEST1234";
    int fails = 0;
    for (int i = 0; i < 5; i++) {
        uint32_t w = rds_encode_block(0x1C5C, offs[i]);
        uint16_t s = rds_syndrome(w);
        if (s != offs[i]) {
            fprintf(stderr, "syndrome %d got 0x%03X want 0x%03X\n", i, s, offs[i]);
            fails++;
        }
        if (rds_syndrome(w ^ 1u) == offs[i]) {
            fprintf(stderr, "flipped block still matched offset %d\n", i);
            fails++;
        }
    }
    rds_init();
    for (int rep = 0; rep < 2; rep++) {
        for (int addr = 0; addr < 4; addr++) {
            uint16_t b = (uint16_t)(((7 & 31) << 5) | (addr & 3));
            uint16_t d = (uint16_t)(((unsigned char)ps[addr * 2] << 8) | (unsigned char)ps[addr * 2 + 1]);
            rds_feed_word(&g_rds, rds_encode_block(0x1C5C, OFF_A));
            rds_feed_word(&g_rds, rds_encode_block(b, OFF_B));
            rds_feed_word(&g_rds, rds_encode_block(0xCDCD, OFF_C));
            rds_feed_word(&g_rds, rds_encode_block(d, OFF_D));
        }
    }
    if (!g_rds.synced || g_rds.pi != 0x1C5C || g_rds.pty != 7 || strcmp(g_rds.ps, "TEST1234") != 0) {
        fprintf(stderr, "PS assembly pi=%04X pty=%d ps='%.8s' synced=%d group=%s\n",
                g_rds.pi, g_rds.pty, g_rds.ps, g_rds.synced, g_rds.group);
        fails++;
    }
    if (strcmp(g_rds.group, "0A") != 0) {
        fprintf(stderr, "group type '%s'\n", g_rds.group);
        fails++;
    }
    /* Group 2A radiotext, two segments: HELL O··· */
    {
        uint16_t b0 = (uint16_t)((2 << 12) | (7 << 5) | 0);
        uint16_t b1 = (uint16_t)((2 << 12) | (7 << 5) | 1);
        rds_feed_word(&g_rds, rds_encode_block(0x1C5C, OFF_A));
        rds_feed_word(&g_rds, rds_encode_block(b0, OFF_B));
        rds_feed_word(&g_rds, rds_encode_block((uint16_t)(('H' << 8) | 'E'), OFF_C));
        rds_feed_word(&g_rds, rds_encode_block((uint16_t)(('L' << 8) | 'L'), OFF_D));
        rds_feed_word(&g_rds, rds_encode_block(0x1C5C, OFF_A));
        rds_feed_word(&g_rds, rds_encode_block(b1, OFF_B));
        rds_feed_word(&g_rds, rds_encode_block((uint16_t)(('O' << 8) | ' '), OFF_C));
        rds_feed_word(&g_rds, rds_encode_block((uint16_t)((' ' << 8) | ' '), OFF_D));
    }
    if (strncmp(g_rds.rt, "HELLO", 5) != 0 || strcmp(g_rds.group, "2A") != 0) {
        fprintf(stderr, "RT '%.16s' group=%s\n", g_rds.rt, g_rds.group);
        fails++;
    }
    /* C' is accepted where a C block would be, and sync holds. */
    rds_feed_word(&g_rds, rds_encode_block(0x1C5C, OFF_A));
    rds_feed_word(&g_rds, rds_encode_block((uint16_t)((0 << 11) | (7 << 5) | 0), OFF_B));
    rds_feed_word(&g_rds, rds_encode_block(0x1C5C, OFF_CP));
    rds_feed_word(&g_rds, rds_encode_block((uint16_t)(('T' << 8) | 'E'), OFF_D));
    if (!g_rds.synced) {
        fprintf(stderr, "C' block did not keep sync\n");
        fails++;
    }
    if (fails) {
        fprintf(stderr, "rds self-test failed (%d)\n", fails);
        return 1;
    }
    printf("rds self-test ok\n");
    return 0;
}

/* ---- demod ---- */

static float g_fir_h[257];
static float g_fir_zi[257];
static float g_fir_zq[257];
static int g_fir_n = 1;
static int g_fir_p = 0;

static float g_hil_h[95];
static float g_hil_z[95];
static float g_dly_z[95];
static int g_hil_n = 63;
static int g_hil_p = 0;

static int g_decim = 1;
static int g_ch_rate = 2048000;
/* Power-of-two decimation, one halfband stage per factor of two, filtering
 * before the discard so a station a channel away cannot alias in. */
#define PAN_STAGES 12
static float g_st_h[PAN_STAGES][257];
static float g_st_zi[PAN_STAGES][257];
static float g_st_zq[PAN_STAGES][257];
static int g_st_n[PAN_STAGES];
static int g_st_p[PAN_STAGES];
static int g_st_phase[PAN_STAGES];
static int g_nstages = 0;

static double g_rot_r = 1, g_rot_i = 0, g_cis_r = 1, g_cis_i = 0;
static int g_rot_renorm = 0;
static double g_prev_i = 0, g_prev_q = 0;
static int g_disc_primed = 0;

static RS g_rs, g_rs_diff;
static double g_fm_scale = 75000.0;
static double g_de_a = 0.0;
static int g_do_deemph = 0;
static double g_de_y1 = 0, g_de_y2 = 0;
static double g_am_a = 0, g_am_x = 0, g_am_y = 0;
/* CW selectivity applies at zero frequency, before the audible beat tone. */
static Biquad g_cw_i1, g_cw_i2, g_cw_q1, g_cw_q2;
static double g_cw_phase = 0;
static int g_wfm_multiplex = 1;

static Biquad g_sq_voice, g_sq_noise;
static double g_sq_vp = 1e-8, g_sq_np = 1e-8;
static double g_sq_a = 0.9;
static double g_sq_voice_bw = 3000, g_sq_noise_bw = 3000;
static int g_sq_open = 0;
static int64_t g_sq_deadline = 0;
static double g_pow = 0, g_pow_a = 0.9;

static int16_t g_pcm[16384];
static int g_pcm_n = 0;
static uint8_t g_audio_buf[8 + 16384 * 2];

static int8_t g_scope[512];
static int g_scope_pos = 0;
static int g_scope_count = 0;
static int g_scope_dec = 1;
static int g_scope_phase = 0;
static int64_t g_scope_last = 0;

static double g_pll_phase = 0, g_pll_freq = 19000, g_pll_integ = 0;
static double g_pll_i = 0, g_pll_q = 0, g_pll_a = 0.99;

/* Lock detection compares the pilot with the noise in the empty guard band beside it, both through the
 * same two-pole 40 Hz filter: the PLL arms with a second section, and two probes at 17.5 and 20.5 kHz.
 * One pole was not enough. Its skirt let the pilot and the programme either side of the guard band into
 * probes at 16.5 and 21.5 kHz, and on a strong station they read 17 to 27 dB above the real noise. */
#define PILOT_PROBES 2
static const double g_probe_hz[PILOT_PROBES] = {17500.0, 20500.0};
static double g_pll_i2 = 0, g_pll_q2 = 0;
static double g_probe_r[PILOT_PROBES], g_probe_i[PILOT_PROBES];
static double g_probe_cr[PILOT_PROBES], g_probe_ci[PILOT_PROBES];
static double g_probe_s1[PILOT_PROBES][2], g_probe_s2[PILOT_PROBES][2];
static int g_probe_renorm = 0;
static double g_noise_pow = 0, g_noise_a = 0.999;
static int g_lock_age = 0;
/* Pilot power over noise power in that filter (31.4 Hz noise bandwidth: add 18 dB for dB-Hz). Measured
 * on atc-pi2 recordings: 97.1 and 99.3 stay above 60 dB-Hz. 98.5, with multipath, has a median of 48 and
 * never stays below 45 for 300 ms. 101.5 has a median of 41 and never holds 47.5 for 100 ms. Stereo starts
 * after 100 ms at 49 dB-Hz and ends after 300 ms below 41, so 98.5 holds stereo and 101.5 stays mono.
 * RDS needs only the pilot's phase and has its own checkwords, so it runs from 33 dB-Hz down to 27, far
 * above a channel with no pilot (16). Each state changes only once its test has held the whole time. */
#define STEREO_ACQUIRE 1259.0 /* 31 dB */
#define STEREO_RELEASE 200.0  /* 23 dB */
#define PILOT_ACQUIRE 31.6    /* 15 dB */
#define PILOT_RELEASE 7.9     /*  9 dB */
#define LOCK_ACQUIRE_S 0.1
#define LOCK_RELEASE_S 0.3
static int g_pilot_lock = 0;
static int g_pilot_run = 0;
static int g_lock_run = 0;
/* Mono and stereo crossfade over 60 ms rather than switching. */
static double g_blend = 0, g_blend_step = 1.0;

/* RDS: the 57 kHz subcarrier mixed down with both phases of the pilot's third harmonic, a biphase matched
 * filter on each (the difference of adjacent half-bit sums), bit timing from the sample phase where that
 * filter peaks, and differential detection that does not need the subcarrier's phase. */
#define RDS_RING 512
#define RDS_PHASES 16
static Biquad g_rds_lp[2];
static double g_rds_ring[2][RDS_RING];
static int g_rds_len = 108, g_rds_pos = 0;
static double g_rds_sum_new[2], g_rds_sum_old[2];
static double g_rds_clock = 0;
static int g_rds_bin = 0, g_rds_nudged = 0;
static double g_rds_hist[RDS_PHASES];
static double g_rds_last[2];

static int mode_from_name(const char *s) {
    if (!strcmp(s, "off")) return MODE_OFF;
    if (!strcmp(s, "am")) return MODE_AM;
    if (!strcmp(s, "nfm")) return MODE_NFM;
    if (!strcmp(s, "wfm")) return MODE_WFM;
    if (!strcmp(s, "usb")) return MODE_USB;
    if (!strcmp(s, "lsb")) return MODE_LSB;
    if (!strcmp(s, "cw")) return MODE_CW;
    return -1;
}

static void mixer_setup(void) {
    double bb;
    double w;
    bb = (double)(g_vfo - g_center - g_lo);
    w = 2.0 * M_PI * bb / (double)g_rate;
    g_cis_r = cos(w);
    g_cis_i = sin(w);
    g_rot_r = 1.0;
    g_rot_i = 0.0;
    g_rot_renorm = 0;
}

static void scope_setup(void) {
    g_scope_dec = g_ch_rate / 32000;
    if (g_scope_dec < 1) g_scope_dec = 1;
    g_scope_phase = 0;
    g_scope_pos = 0;
    g_scope_count = 0;
    g_scope_last = g_sample;
}

static void squelch_setup(void) {
    double ch = (double)g_ch_rate;
    g_sq_open = 0;
    g_sq_deadline = 0;
    g_pow = 0;
    g_pow_a = exp(-1.0 / (0.015 * ch));
    g_sq_a = exp(-1.0 / (0.020 * ch));
    g_sq_vp = 1e-6;
    g_sq_np = 1e-6;
    if (g_mode == MODE_WFM) {
        biquad_bpf(&g_sq_voice, ch, 2500, 4700);
        biquad_bpf(&g_sq_noise, ch, 10500, 9000);
        g_sq_voice_bw = 4700;
        g_sq_noise_bw = 9000;
    } else {
        biquad_bpf(&g_sq_voice, ch, 1900, 3200);
        biquad_bpf(&g_sq_noise, ch, 6500, 3000);
        g_sq_voice_bw = 3200;
        g_sq_noise_bw = 3000;
    }
}

static void demod_reset_runtime(void) {
    memset(g_fir_zi, 0, sizeof g_fir_zi);
    memset(g_fir_zq, 0, sizeof g_fir_zq);
    memset(g_hil_z, 0, sizeof g_hil_z);
    memset(g_dly_z, 0, sizeof g_dly_z);
    g_fir_p = 0;
    g_hil_p = 0;
    for (int s = 0; s < PAN_STAGES; s++) {
        g_st_p[s] = 0;
        g_st_phase[s] = 0;
        memset(g_st_zi[s], 0, sizeof g_st_zi[s]);
        memset(g_st_zq[s], 0, sizeof g_st_zq[s]);
    }
    g_prev_i = g_prev_q = 0;
    g_disc_primed = 0;
    g_de_y1 = g_de_y2 = 0;
    g_am_x = g_am_y = 0;
    g_cw_phase = 0;
    g_pcm_n = 0;
    g_pll_phase = 0;
    g_pll_freq = 19000;
    g_pll_integ = 0;
    g_pll_i = g_pll_q = 0;
    g_pll_i2 = g_pll_q2 = 0;
    for (int k = 0; k < PILOT_PROBES; k++) {
        double w = 2.0 * M_PI * g_probe_hz[k] / (double)g_ch_rate;
        g_probe_r[k] = 1.0;
        g_probe_i[k] = 0.0;
        g_probe_cr[k] = cos(w);
        g_probe_ci[k] = sin(w);
        g_probe_s1[k][0] = g_probe_s1[k][1] = 0;
        g_probe_s2[k][0] = g_probe_s2[k][1] = 0;
    }
    g_probe_renorm = 0;
    g_noise_pow = 0;
    g_lock_age = 0;
    g_pilot_lock = 0;
    g_pilot_run = 0;
    g_lock_run = 0;
    g_stereo_lock = 0;
    g_blend = 0;
    for (int k = 0; k < 2; k++) {
        g_rds_lp[k].z1 = g_rds_lp[k].z2 = 0;
        g_rds_sum_new[k] = g_rds_sum_old[k] = 0;
        g_rds_last[k] = 0;
    }
    memset(g_rds_ring, 0, sizeof g_rds_ring);
    g_rds_pos = 0;
    g_rds_clock = 0;
    g_rds_bin = g_rds_nudged = 0;
    memset(g_rds_hist, 0, sizeof g_rds_hist);
    rds_init();
    mixer_setup();
    squelch_setup();
    scope_setup();
}

static void demod_configure(int audio_rate_set, int channels_set, int squelch_set, int bw_set) {
    double ch, pass, stop, acut, tau;
    if (g_mode == MODE_OFF) {
        g_sq_open = 0;
        g_pcm_n = 0;
        return;
    }
    if (!bw_set) {
        if (g_mode == MODE_WFM) g_bandwidth = 200000;
        else if (g_mode == MODE_NFM) g_bandwidth = 12500;
        else if (g_mode == MODE_AM) g_bandwidth = 6000;
        else if (g_mode == MODE_CW) g_bandwidth = 500;
        else g_bandwidth = 2700;
    }
    if (g_mode == MODE_WFM) {
        if (g_bandwidth < 80000) g_bandwidth = 80000;
        if (g_bandwidth > 250000) g_bandwidth = 250000;
    } else if (g_mode == MODE_NFM) {
        if (g_bandwidth < 4000) g_bandwidth = 4000;
        if (g_bandwidth > 25000) g_bandwidth = 25000;
    } else if (g_mode == MODE_AM) {
        if (g_bandwidth < 3000) g_bandwidth = 3000;
        if (g_bandwidth > 16000) g_bandwidth = 16000;
    } else if (g_mode == MODE_CW) {
        if (g_bandwidth < 50) g_bandwidth = 50;
        if (g_bandwidth > 1500) g_bandwidth = 1500;
    } else {
        if (g_bandwidth < 500) g_bandwidth = 500;
        if (g_bandwidth > 6000) g_bandwidth = 6000;
    }
    if (!squelch_set) {
        if (g_mode == MODE_AM) g_squelch = -50;
        else if (g_mode == MODE_USB || g_mode == MODE_LSB || g_mode == MODE_CW) g_squelch = -60;
        else g_squelch = 30;
    }
    if (!channels_set) g_audio_channels = (g_mode == MODE_WFM) ? 2 : 1;
    if (!audio_rate_set) g_audio_rate = (g_mode == MODE_WFM) ? 48000 : 16000;
    if (g_mode != MODE_WFM) g_audio_channels = 1;
    if (g_audio_channels != 1 && g_audio_channels != 2) g_audio_channels = 1;
    if (g_audio_rate != 8000 && g_audio_rate != 16000 && g_audio_rate != 48000) g_audio_rate = 16000;

    {
        double floor_hz = 8000;
        double need;
        int d = 1;
        if (g_mode == MODE_WFM) floor_hz = fmax(256000.0, (double)g_bandwidth * 1.2);
        else if (g_mode == MODE_NFM) floor_hz = 48000;
        else if (g_mode == MODE_AM) floor_hz = 24000;
        else if (g_mode == MODE_USB || g_mode == MODE_LSB) floor_hz = 12000;
        need = floor_hz;
        if ((double)g_bandwidth > need) need = (double)g_bandwidth;
        if (need > (double)g_rate) need = (double)g_rate;
        while ((g_rate % (int64_t)(d * 2)) == 0) {
            double next = (double)g_rate / (double)(d * 2);
            if (next + 0.5 < need) break;
            d *= 2;
        }
        g_decim = d;
        g_ch_rate = (int)(g_rate / d);
        if (g_ch_rate < 1000) g_ch_rate = (int)g_rate;
    }
    ch = (double)g_ch_rate;
    if (g_mode == MODE_WFM || g_mode == MODE_NFM || g_mode == MODE_AM) {
        pass = (double)g_bandwidth * 0.5;
        stop = pass * 1.4;
    } else if (g_mode == MODE_CW) {
        pass = (double)g_bandwidth * 0.5;
        stop = pass * 1.4;
    } else {
        pass = (double)g_bandwidth;
        stop = pass * 1.4;
    }
    /* A narrow RF filter cannot preserve the full broadcast multiplex. */
    g_wfm_multiplex = g_mode == MODE_WFM && g_bandwidth >= 180000;
    g_nstages = 0;
    {
        double rate = (double)g_rate;
        int left = g_decim;
        while (left > 1 && g_nstages < PAN_STAGES) {
            int s = g_nstages;
            double stop_hz = rate * 0.5 - pass;
            if (stop_hz < pass * 1.15) stop_hz = pass * 1.15;
            g_st_n[s] = design_lpf(g_st_h[s], rate, pass, stop_hz);
            g_st_p[s] = 0;
            g_st_phase[s] = 0;
            memset(g_st_zi[s], 0, sizeof g_st_zi[s]);
            memset(g_st_zq[s], 0, sizeof g_st_zq[s]);
            g_nstages++;
            left /= 2;
            rate *= 0.5;
        }
    }
    g_fir_n = design_lpf(g_fir_h, ch, pass, stop);
    g_hil_n = design_hilbert(g_hil_h, 63);
    if (g_mode == MODE_CW) {
        /* The finite FIR cannot resolve a 25 Hz half-width at this rate.
         * A fourth-order Butterworth preserves that width before the BFO. */
        double cutoff = (double)g_bandwidth * 0.5;
        biquad_lpf(&g_cw_i1, ch, cutoff, 0.54119610);
        biquad_lpf(&g_cw_i2, ch, cutoff, 1.30656296);
        biquad_lpf(&g_cw_q1, ch, cutoff, 0.54119610);
        biquad_lpf(&g_cw_q2, ch, cutoff, 1.30656296);
    }

    if (g_mode == MODE_WFM) acut = 15000;
    else if (g_mode == MODE_NFM) {
        acut = (double)g_bandwidth / 3.0;
        if (acut < 3000) acut = 3000;
        if (acut > 6000) acut = 6000;
    } else if (g_mode == MODE_AM) {
        acut = (double)g_bandwidth * 0.5;
        if (acut < 2500) acut = 2500;
        if (acut > 6000) acut = 6000;
    } else if (g_mode == MODE_CW) {
        acut = 700.0 + (double)g_bandwidth;
        if (acut < 1200) acut = 1200;
        if (acut > 4000) acut = 4000;
    } else {
        acut = (double)g_bandwidth;
        if (acut > 6000) acut = 6000;
        if (acut < 800) acut = 800;
    }
    rs_setup(&g_rs, ch, (double)g_audio_rate, acut);
    rs_setup(&g_rs_diff, ch, (double)g_audio_rate, acut);

    g_do_deemph = (g_mode == MODE_WFM || g_mode == MODE_NFM);
    tau = (g_mode == MODE_NFM) ? 750e-6 : (double)g_deemph_us * 1e-6;
    if (tau < 1e-6) tau = 75e-6;
    g_de_a = exp(-1.0 / (tau * (double)g_audio_rate));
    g_am_a = exp(-2.0 * M_PI * 30.0 / ch);
    g_fm_scale = (g_mode == MODE_WFM) ? 75000.0 : 6000.0;
    g_pll_a = exp(-2.0 * M_PI * 40.0 / ch);
    g_noise_a = exp(-1.0 / (0.05 * ch));
    g_blend_step = 1.0 / (0.06 * (double)g_audio_rate);
    biquad_lpf(&g_rds_lp[0], ch, 2400.0, 0.70710678);
    biquad_lpf(&g_rds_lp[1], ch, 2400.0, 0.70710678);
    g_rds_len = iround(ch / 2375.0);
    if (g_rds_len < 8) g_rds_len = 8;
    if (g_rds_len > RDS_RING / 2) g_rds_len = RDS_RING / 2;
    demod_reset_runtime();
}

static void audio_out(const float *ch, int nch) {
    int need;
    if (!g_sq_open) {
        g_pcm_n = 0;
        return;
    }
    if (g_pcm_n + nch >= (int)(sizeof g_pcm / sizeof g_pcm[0])) g_pcm_n = 0;
    for (int c = 0; c < nch; c++) {
        float x = ch[c];
        int s;
        if (x > 1.4f) x = 1.4f;
        if (x < -1.4f) x = -1.4f;
        s = iround((double)x * 22000.0);
        if (s > 32767) s = 32767;
        if (s < -32768) s = -32768;
        g_pcm[g_pcm_n++] = (int16_t)s;
    }
    need = (g_audio_rate / 50) * nch;
    if (need < nch) need = nch;
    if (g_pcm_n >= need) {
        wr_u32(g_audio_buf, (uint32_t)g_audio_rate);
        wr_u16(g_audio_buf + 4, (uint16_t)nch);
        memcpy(g_audio_buf + 6, g_pcm, (size_t)need * 2);
        emit_frame(2, g_audio_buf, (uint32_t)(6 + need * 2));
        {
            int extra = g_pcm_n - need;
            memmove(g_pcm, g_pcm + need, (size_t)extra * 2);
            g_pcm_n = extra;
        }
    }
}

static float deemph(double *y, float x) {
    if (!g_do_deemph) return x;
    *y = (1.0 - g_de_a) * (double)x + g_de_a * (*y);
    return (float)(*y);
}

static void scope_push(double i, double q) {
    int s, t, idx;
    if (++g_scope_phase < g_scope_dec) return;
    g_scope_phase = 0;
    s = iround(i * 120.0);
    t = iround(q * 120.0);
    if (s > 127) s = 127;
    if (s < -128) s = -128;
    if (t > 127) t = 127;
    if (t < -128) t = -128;
    idx = g_scope_pos;
    g_scope[idx * 2] = (int8_t)s;
    g_scope[idx * 2 + 1] = (int8_t)t;
    g_scope_pos = (g_scope_pos + 1) % 256;
    if (g_scope_count < 256) g_scope_count++;
}

static void scope_emit(void) {
    uint8_t buf[2 + 512];
    int start;
    if (g_mode == MODE_OFF) return;
    if (g_sample - g_scope_last < g_rate / 10) return;
    g_scope_last = g_sample;
    if (g_scope_count < 256) return;
    wr_u16(buf, 256);
    start = g_scope_pos;
    for (int k = 0; k < 256; k++) {
        int idx = (start + k) % 256;
        buf[2 + k * 2] = (uint8_t)g_scope[idx * 2];
        buf[2 + k * 2 + 1] = (uint8_t)g_scope[idx * 2 + 1];
    }
    emit_frame(3, buf, 2 + 512);
}

static void squelch_power(double i, double q) {
    double p = i * i + q * q;
    double db;
    int hot;
    g_pow = g_pow_a * g_pow + (1.0 - g_pow_a) * p;
    db = 10.0 * log10(g_pow + 1e-20);
    hot = db >= (double)g_squelch;
    if (hot) {
        g_sq_open = 1;
        g_sq_deadline = g_sample + g_rate / 4;
    } else if (g_sq_open && g_sample > g_sq_deadline) {
        g_sq_open = 0;
        g_pcm_n = 0;
    }
}

static void squelch_fm(double dev) {
    double v = biquad_run(&g_sq_voice, dev);
    double nz = biquad_run(&g_sq_noise, dev);
    double rv, rn, ratio, thresh;
    int hot;
    g_sq_vp = g_sq_a * g_sq_vp + (1.0 - g_sq_a) * v * v;
    g_sq_np = g_sq_a * g_sq_np + (1.0 - g_sq_a) * nz * nz;
    rv = sqrt(g_sq_vp / g_sq_voice_bw);
    rn = sqrt(g_sq_np / g_sq_noise_bw);
    ratio = rn / (rv + 1e-12);
    thresh = 0.02 + 1.48 * (100.0 - (double)g_squelch) / 100.0;
    if (thresh < 0.02) thresh = 0.02;
    hot = ratio < thresh;
    if (hot) {
        g_sq_open = 1;
        g_sq_deadline = g_sample + g_rate / 4;
    } else if (g_sq_open && g_sample > g_sq_deadline) {
        g_sq_open = 0;
        g_pcm_n = 0;
    }
}

static void note_stereo(int locked) {
    if (locked == g_stereo_lock) return;
    g_stereo_lock = locked;
    rds_emit(1);
}

static void rds_baseband(double dev) {
    double x[2], m[2];
    int bin;
    /* IEC 62106 puts the subcarrier in phase or in quadrature with the pilot's third harmonic, and some
     * encoders here are not locked to the pilot at all: on 97.1 the phase turns every few seconds. */
    x[0] = biquad_run(&g_rds_lp[0], dev * sin(3.0 * g_pll_phase));
    x[1] = biquad_run(&g_rds_lp[1], dev * cos(3.0 * g_pll_phase));
    {
        /* Each ring holds two half-bits. Slot pos is 2L samples old, pos - L is L samples old. */
        int n = 2 * g_rds_len;
        int mid = g_rds_pos - g_rds_len;
        if (mid < 0) mid += n;
        for (int k = 0; k < 2; k++) {
            double *ring = g_rds_ring[k];
            g_rds_sum_new[k] += x[k] - ring[mid];
            g_rds_sum_old[k] += ring[mid] - ring[g_rds_pos];
            ring[g_rds_pos] = x[k];
            /* The second half of a bit minus its first: largest in magnitude where a bit ends. */
            m[k] = g_rds_sum_new[k] - g_rds_sum_old[k];
        }
        if (++g_rds_pos >= n) g_rds_pos = 0;
    }
    /* The bit clock is the pilot over 16 and keeps running while RDS is gated, so its phase survives. */
    g_rds_clock += g_pll_freq / 16.0 / (double)g_ch_rate;
    if (g_rds_clock >= 1.0) g_rds_clock -= 1.0;
    bin = (int)(g_rds_clock * RDS_PHASES);
    if (bin >= RDS_PHASES) bin = RDS_PHASES - 1;
    if (bin == g_rds_bin) return;
    g_rds_bin = bin;
    /* About 200 bits of history: at the right phase every bit scores, half a bit away only half do. */
    g_rds_hist[bin] = 0.995 * g_rds_hist[bin] + m[0] * m[0] + m[1] * m[1];
    if (bin == 0 && !g_rds_nudged) {
        /* Bits are read on entering the middle phase. Half a bit from there, nudge the clock at most one
         * phase a bit toward the strongest, so a reading never repeats or skips a bit. */
        int best = RDS_PHASES / 2, step;
        for (int k = 0; k < RDS_PHASES; k++)
            if (g_rds_hist[k] > g_rds_hist[best]) best = k;
        if (g_rds_hist[best] <= 1.1 * g_rds_hist[RDS_PHASES / 2]) return;
        g_rds_nudged = 1;
        step = best > RDS_PHASES / 2 ? -1 : 1;
        g_rds_clock += (double)step / RDS_PHASES;
        if (g_rds_clock < 0.0) g_rds_clock += 1.0;
        if (step > 0) {
            double last = g_rds_hist[RDS_PHASES - 1];
            memmove(g_rds_hist + 1, g_rds_hist, (RDS_PHASES - 1) * sizeof g_rds_hist[0]);
            g_rds_hist[0] = last;
        } else {
            double first = g_rds_hist[0];
            memmove(g_rds_hist, g_rds_hist + 1, (RDS_PHASES - 1) * sizeof g_rds_hist[0]);
            g_rds_hist[RDS_PHASES - 1] = first;
        }
        g_rds_bin = (int)(g_rds_clock * RDS_PHASES);
        return;
    }
    if (bin != RDS_PHASES / 2) return;
    g_rds_nudged = 0;
    {
        /* A data 1 inverts the biphase symbol: the filter output turns half a revolution. */
        int bit = m[0] * g_rds_last[0] + m[1] * g_rds_last[1] < 0.0;
        g_rds_last[0] = m[0];
        g_rds_last[1] = m[1];
        if (g_pilot_lock) rds_push_bit(&g_rds, bit);
    }
}

/* Changes state only once the test that would change it has held for `need` samples in a row. */
static int lock_hold(int state, int pass, int fail, int *run, int acquire, int release) {
    int need = state ? release : acquire;
    if (!(state ? fail : pass)) {
        *run = 0;
        return state;
    }
    if (++*run < need) return state;
    *run = 0;
    return !state;
}

static void pll_update(double dev) {
    double err, wn, kp, ki, pilot, noise = 0.0;
    double a = g_pll_a, b = 1.0 - g_pll_a;
    double s = sin(g_pll_phase);
    double c = cos(g_pll_phase);
    int present, acquire, release;
    g_pll_i = a * g_pll_i + b * dev * s;
    g_pll_q = a * g_pll_q + b * dev * c;
    err = atan2(g_pll_q, g_pll_i);
    wn = 2.0 * M_PI * 12.0;
    kp = 2.0 * 0.707 * wn;
    ki = wn * wn;
    g_pll_integ += ki * err / (double)g_ch_rate;
    g_pll_freq = 19000.0 + g_pll_integ + kp * err;
    if (g_pll_freq < 18850.0) g_pll_freq = 18850.0;
    if (g_pll_freq > 19150.0) g_pll_freq = 19150.0;
    g_pll_phase += 2.0 * M_PI * g_pll_freq / (double)g_ch_rate;
    if (g_pll_phase > 2.0 * M_PI) g_pll_phase -= 2.0 * M_PI;
    if (g_pll_phase < 0) g_pll_phase += 2.0 * M_PI;

    g_pll_i2 = a * g_pll_i2 + b * g_pll_i;
    g_pll_q2 = a * g_pll_q2 + b * g_pll_q;
    for (int k = 0; k < PILOT_PROBES; k++) {
        double r = g_probe_r[k] * g_probe_cr[k] - g_probe_i[k] * g_probe_ci[k];
        g_probe_i[k] = g_probe_r[k] * g_probe_ci[k] + g_probe_i[k] * g_probe_cr[k];
        g_probe_r[k] = r;
        g_probe_s1[k][0] = a * g_probe_s1[k][0] + b * dev * g_probe_i[k];
        g_probe_s1[k][1] = a * g_probe_s1[k][1] + b * dev * g_probe_r[k];
        g_probe_s2[k][0] = a * g_probe_s2[k][0] + b * g_probe_s1[k][0];
        g_probe_s2[k][1] = a * g_probe_s2[k][1] + b * g_probe_s1[k][1];
        noise += g_probe_s2[k][0] * g_probe_s2[k][0] + g_probe_s2[k][1] * g_probe_s2[k][1];
    }
    if (++g_probe_renorm >= 4096) {
        for (int k = 0; k < PILOT_PROBES; k++) {
            double mag = hypot(g_probe_r[k], g_probe_i[k]);
            g_probe_r[k] /= mag;
            g_probe_i[k] /= mag;
        }
        g_probe_renorm = 0;
    }
    g_noise_pow = g_noise_a * g_noise_pow + (1.0 - g_noise_a) * noise / PILOT_PROBES;
    pilot = g_pll_i2 * g_pll_i2 + g_pll_q2 * g_pll_q2;
    /* Let the filters and the noise average settle after a reset before judging. */
    if (g_lock_age < g_ch_rate / 20) {
        g_lock_age++;
        return;
    }
    present = pilot > 80.0 * 80.0;
    acquire = (int)(LOCK_ACQUIRE_S * g_ch_rate);
    release = (int)(LOCK_RELEASE_S * g_ch_rate);
    g_pilot_lock = lock_hold(g_pilot_lock, present && pilot > PILOT_ACQUIRE * g_noise_pow,
                             !present || pilot < PILOT_RELEASE * g_noise_pow, &g_pilot_run, acquire, release);
    /* The stereo tests are the stricter ones, so stereo never holds without the pilot lock. */
    note_stereo(lock_hold(g_stereo_lock, present && pilot > STEREO_ACQUIRE * g_noise_pow,
                          !present || pilot < STEREO_RELEASE * g_noise_pow, &g_lock_run, acquire, release));
}

static void wfm_sample(double dev) {
    float mo[8], df[8];
    int n1, n2, n;
    double mono_in = dev / g_fm_scale;
    double diff_in = (2.0 * dev * sin(2.0 * g_pll_phase)) / g_fm_scale;
    if (g_wfm_multiplex) {
        pll_update(dev);
        rds_baseband(dev);
    }
    n1 = rs_push(&g_rs, mono_in, mo, 8);
    n2 = rs_push(&g_rs_diff, diff_in, df, 8);
    n = n1 < n2 ? n1 : n2;
    for (int k = 0; k < n; k++) {
        float m = deemph(&g_de_y1, mo[k]);
        float d = deemph(&g_de_y2, df[k]);
        if (g_audio_channels == 2) {
            /* L = M + S and R = M - S, so a centred voice is as loud in stereo as in mono. */
            float lr[2];
            if (g_stereo_lock) g_blend = fmin(1.0, g_blend + g_blend_step);
            else g_blend = fmax(0.0, g_blend - g_blend_step);
            lr[0] = m + (float)g_blend * d;
            lr[1] = m - (float)g_blend * d;
            audio_out(lr, 2);
        } else {
            audio_out(&m, 1);
        }
    }
}

static void channel_sample(double i, double q) {
    if (g_mode == MODE_CW) {
        float outs[8];
        int n;
        i = biquad_run(&g_cw_i2, biquad_run(&g_cw_i1, i));
        q = biquad_run(&g_cw_q2, biquad_run(&g_cw_q1, q));
        scope_push(i, q);
        squelch_power(i, q);
        /* Add the 700 Hz beat only after rejecting adjacent RF carriers. */
        n = rs_push(&g_rs, i * cos(g_cw_phase) - q * sin(g_cw_phase), outs, 8);
        g_cw_phase += 2.0 * M_PI * 700.0 / (double)g_ch_rate;
        if (g_cw_phase >= 2.0 * M_PI) g_cw_phase -= 2.0 * M_PI;
        for (int k = 0; k < n; k++) audio_out(&outs[k], 1);
        return;
    }
    scope_push(i, q);
    if (g_mode == MODE_LSB) q = -q;
    if (g_mode == MODE_AM) {
        double mag = hypot(i, q);
        double hp = g_am_a * (g_am_y + mag - g_am_x);
        float outs[8];
        int n;
        g_am_y = hp;
        g_am_x = mag;
        squelch_power(i, q);
        n = rs_push(&g_rs, hp * 4.0, outs, 8);
        for (int k = 0; k < n; k++) audio_out(&outs[k], 1);
        return;
    }
    if (g_mode == MODE_USB || g_mode == MODE_LSB) {
        float di, hq = 0.f, audio;
        float outs[8];
        int n;
        int p = g_hil_p;
        int idx;
        int delayed;
        /* h[0] multiplies the newest sample. Reversing the impulse only flips sign. */
        g_dly_z[p] = (float)i;
        g_hil_z[p] = (float)q;
        idx = p;
        for (int k = 0; k < g_hil_n; k++) {
            hq += g_hil_h[k] * g_hil_z[idx];
            if (--idx < 0) idx = g_hil_n - 1;
        }
        delayed = p - (g_hil_n / 2);
        if (delayed < 0) delayed += g_hil_n;
        di = g_dly_z[delayed];
        g_hil_p++;
        if (g_hil_p >= g_hil_n) g_hil_p = 0;
        audio = 0.5f * (di - hq);
        squelch_power(i, q);
        n = rs_push(&g_rs, audio, outs, 8);
        for (int k = 0; k < n; k++) audio_out(&outs[k], 1);
        return;
    }
    /* FM */
    if (!g_disc_primed) {
        g_prev_i = i;
        g_prev_q = q;
        g_disc_primed = 1;
        return;
    }
    {
        double cross = g_prev_i * q - g_prev_q * i;
        double dot = g_prev_i * i + g_prev_q * q;
        double dphi = atan2(cross, dot);
        double dev = dphi * (double)g_ch_rate / (2.0 * M_PI);
        g_prev_i = i;
        g_prev_q = q;
        squelch_fm(dev);
        if (g_mode == MODE_WFM) {
            wfm_sample(dev);
        } else {
            float outs[8];
            int n = rs_push(&g_rs, dev / g_fm_scale, outs, 8);
            for (int k = 0; k < n; k++) {
                float y = deemph(&g_de_y1, outs[k]);
                audio_out(&y, 1);
            }
        }
    }
}

static int stage_push(int s, double *i, double *q) {
    int n = g_st_n[s];
    int p = g_st_p[s];
    int idx;
    float fi = 0.f, fq = 0.f;
    if (n < 1) n = 1;
    g_st_zi[s][p] = (float)(*i);
    g_st_zq[s][p] = (float)(*q);
    if (++g_st_p[s] >= n) g_st_p[s] = 0;
    /* Retain history for every input, but calculate only the output we keep. */
    g_st_phase[s] ^= 1;
    if (g_st_phase[s]) return 0;
    idx = p;
    for (int k = 0; k < n; k++) {
        fi += g_st_h[s][k] * g_st_zi[s][idx];
        fq += g_st_h[s][k] * g_st_zq[s][idx];
        if (--idx < 0) idx = n - 1;
    }
    *i = fi;
    *q = fq;
    return 1;
}

static void decim_push(double i, double q) {
    double oi, oq;
    for (int s = 0; s < g_nstages; s++) {
        if (!stage_push(s, &i, &q)) return;
    }
    oi = i;
    oq = q;
    if (g_fir_n > 1) {
        int p = g_fir_p;
        float fi = 0, fq = 0;
        int idxi, idxq;
        g_fir_zi[p] = (float)oi;
        g_fir_zq[p] = (float)oq;
        idxi = idxq = p;
        for (int k = 0; k < g_fir_n; k++) {
            fi += g_fir_h[k] * g_fir_zi[idxi];
            fq += g_fir_h[k] * g_fir_zq[idxq];
            if (--idxi < 0) idxi = g_fir_n - 1;
            if (--idxq < 0) idxq = g_fir_n - 1;
        }
        g_fir_p++;
        if (g_fir_p >= g_fir_n) g_fir_p = 0;
        oi = fi;
        oq = fq;
    }
    channel_sample(oi, oq);
}

static void mix_and_demod(float i, float q) {
    double mi, mq, nr, ni;
    if (g_mode == MODE_OFF) return;
    nr = g_rot_r * g_cis_r - g_rot_i * g_cis_i;
    ni = g_rot_r * g_cis_i + g_rot_i * g_cis_r;
    g_rot_r = nr;
    g_rot_i = ni;
    if (++g_rot_renorm >= 2048) {
        double m = hypot(g_rot_r, g_rot_i);
        if (m > 0) {
            g_rot_r /= m;
            g_rot_i /= m;
        }
        g_rot_renorm = 0;
    }
    mi = (double)i * g_rot_r + (double)q * g_rot_i;
    mq = (double)q * g_rot_r - (double)i * g_rot_i;
    decim_push(mi, mq);
}

/* ---- rtl_tcp ---- */

static volatile sig_atomic_t g_stop = 0;
static int g_listen = -1;
static int g_client = -1;
static uint8_t g_cmd[8];
static int g_cmd_n = 0;
static int g_rtl_port = 4426;
static int g_rtl_rate_ready = 0, g_rtl_freq_ready = 0, g_rtl_centered = 0;

static void hw_apply(void);

static void rtl_close_client(void) {
    if (g_client >= 0) close(g_client);
    g_client = -1;
    g_cmd_n = 0;
    g_rtl_rate_ready = g_rtl_freq_ready = g_rtl_centered = 0;
}

static void rtl_stop(void) {
    rtl_close_client();
    if (g_listen >= 0) close(g_listen);
    g_listen = -1;
}

static void rtl_start(void) {
    struct sockaddr_in addr;
    int yes = 1;
    int fd;
    if (g_listen >= 0) return;
    fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) {
        elog("{\"kind\":\"error\",\"text\":\"rtl_tcp socket failed\"}");
        return;
    }
    setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, sizeof yes);
    memset(&addr, 0, sizeof addr);
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)g_rtl_port);
    inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);
    if (bind(fd, (struct sockaddr *)&addr, sizeof addr) != 0 || listen(fd, 1) != 0) {
        elog("{\"kind\":\"error\",\"text\":\"rtl_tcp bind 127.0.0.1:%d failed\"}", g_rtl_port);
        close(fd);
        return;
    }
    fcntl(fd, F_SETFL, O_NONBLOCK);
    g_listen = fd;
}

static void rtl_accept(void) {
    int c;
    uint8_t hdr[12];
    uint32_t tuner, gains;
    if (g_listen < 0) return;
    c = accept(g_listen, NULL, NULL);
    if (c < 0) return;
    if (g_client >= 0) {
        close(c);
        return;
    }
    fcntl(c, F_SETFL, O_NONBLOCK);
    memcpy(hdr, "RTL0", 4);
    tuner = htonl(5);
    gains = htonl(29);
    memcpy(hdr + 4, &tuner, 4);
    memcpy(hdr + 8, &gains, 4);
    if (send(c, hdr, 12, MSG_NOSIGNAL) != 12) {
        close(c);
        return;
    }
    g_client = c;
    g_cmd_n = 0;
}

static void rtl_commands(void) {
    if (g_client < 0) return;
    for (;;) {
        ssize_t n = recv(g_client, g_cmd + g_cmd_n, (size_t)(5 - g_cmd_n), MSG_DONTWAIT);
        uint8_t cmd;
        uint32_t arg;
        if (n < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) return;
            rtl_close_client();
            return;
        }
        if (n == 0) {
            rtl_close_client();
            return;
        }
        g_cmd_n += (int)n;
        if (g_cmd_n < 5) return;
        g_cmd_n = 0;
        cmd = g_cmd[0];
        arg = ((uint32_t)g_cmd[1] << 24) | ((uint32_t)g_cmd[2] << 16) | ((uint32_t)g_cmd[3] << 8) | g_cmd[4];
        if (cmd == 0x01) {
            int64_t hz = (int64_t)arg;
            /* This virtual frontend has centered IQ. Large frequency changes
             * belong to the service, which restarts the decoder at that VFO. */
            if (g_lo != 0 || hz < 24000000 || hz > 1766000000 ||
                llabs(hz - g_center) > 100000) {
                elog("{\"kind\":\"error\",\"text\":\"incompatible rtl_tcp frequency\"}");
                rtl_close_client();
                return;
            }
            if (hz != g_center) {
                int64_t delta = hz - g_center;
                g_center = g_vfo = hz;
                g_rf0 += delta;
                g_rf1 += delta;
                hw_apply();
                mixer_setup();
                spectrum_setup();
            }
            g_rtl_freq_ready = 1;
            elog("{\"kind\":\"rtl\",\"cmd\":\"set_freq\",\"hz\":%lld}", (long long)hz);
        } else if (cmd == 0x02) {
            /* Never claim a rate while sending a different sample clock. */
            if ((int64_t)arg != g_rate) {
                elog("{\"kind\":\"error\",\"text\":\"incompatible rtl_tcp sample rate\"}");
                rtl_close_client();
                return;
            }
            g_rtl_rate_ready = 1;
            elog("{\"kind\":\"rtl\",\"cmd\":\"set_rate\",\"rate\":%u}", arg);
        } else if (cmd == 0x0a) {
            if (arg != 1) {
                elog("{\"kind\":\"error\",\"text\":\"rtl_tcp requires centered IQ\"}");
                rtl_close_client();
                return;
            }
            g_rtl_centered = 1;
        }
        /* Gain, gain mode, PPM and bandwidth remain service-owned. */
    }
}

static void rtl_send(const uint8_t *p, int nbytes) {
    int off = 0;
    int waits = 0;
    /* A client that stops reading must not stall the FFT. Commands are read
     * on the same socket, so a blocked send would also hide set_freq. */
    if (g_client < 0 || nbytes <= 0 || !g_rtl_rate_ready || !g_rtl_freq_ready || !g_rtl_centered) return;
    while (off < nbytes && g_client >= 0) {
        ssize_t n = send(g_client, p + off, (size_t)(nbytes - off), MSG_NOSIGNAL | MSG_DONTWAIT);
        if (n > 0) {
            off += (int)n;
            waits = 0;
            continue;
        }
        if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            struct pollfd pf;
            pf.fd = g_client;
            pf.events = POLLIN | POLLOUT;
            pf.revents = 0;
            poll(&pf, 1, 2);
            rtl_commands();
            if (++waits > 4) {
                /* Dropping part of a CU8 buffer can swap I and Q. A new
                 * connection gives the decoder a clean stream boundary. */
                elog("{\"kind\":\"error\",\"text\":\"rtl_tcp client cannot keep up\"}");
                rtl_close_client();
                return;
            }
            continue;
        }
        rtl_close_client();
        return;
    }
}

/* ---- device ----
 * Commands arrive in rtl_callback, which librtlsdr runs inside libusb's event handler. A register write is a
 * synchronous control transfer, and libusb refuses one from there (LIBUSB_ERROR_BUSY, -6): every tune, gain and
 * rate sent while streaming failed, and the dongle stayed where it opened. So once streaming starts, hw_apply
 * hands the settings to a control thread, as rtl_tcp and rtl_fm retune from theirs. The DSP state stays on the
 * callback's thread; only the USB writes move. Before streaming, hw_apply writes directly. */

#ifndef AIRBEAR_PAN_NO_RTL
struct hw_settings {
    int64_t rate;
    int64_t freq;
    int gain;
    int ppm;
};

static pthread_mutex_t g_hw_mu = PTHREAD_MUTEX_INITIALIZER;
static pthread_cond_t g_hw_cv = PTHREAD_COND_INITIALIZER;
static struct hw_settings g_hw_want;
static int g_hw_dirty = 0;
static int g_hw_streaming = 0;
/* What the tuner holds. Written by the main thread before streaming, then only by the control thread. */
static struct hw_settings g_hw_done;
static int g_hw_done_valid = 0;

/* Writes what changed. A new rate also rewrites the frequency, and the first write sets everything. */
static void hw_write(const struct hw_settings *s) {
    const int all = !g_hw_done_valid;
    const int rate = all || s->rate != g_hw_done.rate;
    int r;
    if (rate && (r = rtlsdr_set_sample_rate(g_dev, (uint32_t)s->rate)) < 0)
        elog("{\"kind\":\"error\",\"text\":\"tuner refused rate %lld (%d)\"}", (long long)s->rate, r);
    if ((rate || s->freq != g_hw_done.freq) && (r = rtlsdr_set_center_freq(g_dev, (uint32_t)s->freq)) < 0)
        elog("{\"kind\":\"error\",\"text\":\"tuner refused frequency %lld (%d)\"}", (long long)s->freq, r);
    if (all) rtlsdr_set_tuner_gain_mode(g_dev, 1);
    if ((all || s->gain != g_hw_done.gain) && (r = rtlsdr_set_tuner_gain(g_dev, s->gain * 10)) < 0)
        elog("{\"kind\":\"error\",\"text\":\"tuner refused gain %d dB (%d)\"}", s->gain, r);
    /* -2 means the correction was already this value. */
    if ((all || s->ppm != g_hw_done.ppm) && (r = rtlsdr_set_freq_correction(g_dev, s->ppm)) < 0 && r != -2)
        elog("{\"kind\":\"error\",\"text\":\"tuner refused correction %d ppm (%d)\"}", s->ppm, r);
    g_hw_done = *s;
    g_hw_done_valid = 1;
}

static void *hw_thread(void *arg) {
    (void)arg;
    pthread_mutex_lock(&g_hw_mu);
    for (;;) {
        struct hw_settings s;
        while (!g_hw_dirty) pthread_cond_wait(&g_hw_cv, &g_hw_mu);
        /* Only the latest settings matter; a burst of commands becomes one write. */
        s = g_hw_want;
        g_hw_dirty = 0;
        pthread_mutex_unlock(&g_hw_mu);
        hw_write(&s);
        pthread_mutex_lock(&g_hw_mu);
    }
    return NULL;
}
#endif

static void hw_apply(void) {
#ifndef AIRBEAR_PAN_NO_RTL
    struct hw_settings s;
    if (!g_dev) return;
    s.rate = g_rate;
    s.freq = g_center + g_lo;
    s.gain = g_gain;
    s.ppm = g_ppm;
    if (!g_hw_streaming) {
        hw_write(&s);
        return;
    }
    pthread_mutex_lock(&g_hw_mu);
    g_hw_want = s;
    g_hw_dirty = 1;
    pthread_cond_signal(&g_hw_cv);
    pthread_mutex_unlock(&g_hw_mu);
#else
    (void)0;
#endif
}

static int hw_open(int index) {
#ifndef AIRBEAR_PAN_NO_RTL
    int r = rtlsdr_open(&g_dev, (uint32_t)index);
    if (r < 0) {
        elog("{\"kind\":\"error\",\"text\":\"rtlsdr_open failed\"}");
        g_dev = NULL;
        return -1;
    }
    hw_apply();
    rtlsdr_reset_buffer(g_dev);
    return 0;
#else
    (void)index;
    elog("{\"kind\":\"error\",\"text\":\"librtlsdr not linked\"}");
    return -1;
#endif
}

/* ---- commands and the read loop ---- */

static void handle_command(char *line) {
    char cmd[32];
    int64_t n = 0;
    if (!json_str(line, "cmd", cmd, (int)sizeof cmd)) {
        elog("{\"kind\":\"error\",\"text\":\"missing cmd\"}");
        return;
    }
    if (!strcmp(cmd, "stop")) {
        g_stop = 1;
        rtl_stop();
#ifndef AIRBEAR_PAN_NO_RTL
        if (g_dev) rtlsdr_cancel_async(g_dev);
#endif
        exit(0);
    }
    if (!strcmp(cmd, "open")) {
        int64_t index = 0, ppm = 0;
        if (g_file) {
            elog("{\"kind\":\"error\",\"text\":\"file input has no dongle\"}");
            return;
        }
        json_i64(line, "index", &index);
        json_i64(line, "ppm", &ppm);
        g_ppm = (int)ppm;
        if (hw_open((int)index) == 0) elog("{\"kind\":\"ready\"}");
        return;
    }
    if (!strcmp(cmd, "rate")) {
        if (!json_i64(line, "rate", &n) || !rate_ok(n)) {
            elog("{\"kind\":\"error\",\"text\":\"bad rate\"}");
            return;
        }
        if (g_rate != n) rtl_close_client();
        g_rate = n;
        if (!g_view_user) {
            g_rf0 = g_center - g_rate / 2;
            g_rf1 = g_center + g_rate / 2;
        }
        hw_apply();
        spectrum_setup();
        if (g_mode != MODE_OFF) demod_configure(1, 1, 1, 1);
        return;
    }
    if (!strcmp(cmd, "tune")) {
        int64_t center = g_center, lo = g_lo;
        json_i64(line, "center", &center);
        json_i64(line, "lo", &lo);
        g_center = center;
        g_lo = lo;
        if (!g_view_user) {
            g_rf0 = g_center - g_rate / 2;
            g_rf1 = g_center + g_rate / 2;
        }
        hw_apply();
        spectrum_setup();
        mixer_setup();
        return;
    }
    if (!strcmp(cmd, "gain")) {
        const char *v = json_key(line, "gain");
        if (v && *v == '"') {
            elog("{\"kind\":\"error\",\"text\":\"gain auto is not this program\"}");
            return;
        }
        if (!json_i64(line, "gain", &n) || n < 0 || n > 49) {
            elog("{\"kind\":\"error\",\"text\":\"bad gain\"}");
            return;
        }
        g_gain = (int)n;
        hw_apply();
        return;
    }
    if (!strcmp(cmd, "view")) {
        int64_t rf0 = g_rf0, rf1 = g_rf1, bins = g_view_bins, fps = g_fps;
        const int64_t window0 = g_center + g_lo - g_rate / 2;
        const int64_t window1 = window0 + g_rate;
        const int64_t minimum = ((g_rate + 32767) / 32768) * 32;
        json_i64(line, "rf0", &rf0);
        json_i64(line, "rf1", &rf1);
        json_i64(line, "bins", &bins);
        json_i64(line, "fps", &fps);
        if (rf0 < 0 || rf1 > UINT32_MAX || rf1 <= rf0 || bins < 1 || bins > 32768 || fps < 1 || fps > 50) {
            elog("{\"kind\":\"error\",\"text\":\"bad view\"}");
            return;
        }
        if ((rf1 < window1 ? rf1 : window1) - (rf0 > window0 ? rf0 : window0) < minimum) {
            elog("{\"kind\":\"error\",\"text\":\"bad view\"}");
            return;
        }
        g_rf0 = rf0;
        g_rf1 = rf1;
        g_view_bins = (int)bins;
        g_fps = (int)fps;
        g_view_user = 1;
        spectrum_setup();
        return;
    }
    if (!strcmp(cmd, "demod")) {
        char mode[16];
        int ar_set = 0, ch_set = 0, sq_set = 0, bw_set = 0;
        int64_t v;
        if (!json_str(line, "mode", mode, (int)sizeof mode)) {
            elog("{\"kind\":\"error\",\"text\":\"bad demod\"}");
            return;
        }
        {
            int m = mode_from_name(mode);
            if (m < 0) {
                /* Digital modes are dsd-neo's. No analog audio; the service sets lo. */
                g_mode = MODE_OFF;
                g_sq_open = 0;
                g_pcm_n = 0;
                return;
            }
            g_mode = m;
        }
        if (json_i64(line, "vfo", &v)) g_vfo = v;
        if (json_i64(line, "bandwidth", &v)) {
            g_bandwidth = v;
            bw_set = 1;
        }
        if (json_i64(line, "squelch", &v)) {
            g_squelch = (int)v;
            sq_set = 1;
        }
        if (json_i64(line, "deemphUs", &v)) g_deemph_us = (int)v;
        if (json_i64(line, "audioRate", &v)) {
            g_audio_rate = (int)v;
            ar_set = 1;
        }
        if (json_i64(line, "channels", &v)) {
            g_audio_channels = (int)v;
            ch_set = 1;
        }
        demod_configure(ar_set, ch_set, sq_set, bw_set);
        return;
    }
    if (!strcmp(cmd, "rtl_tcp")) {
        int on = 0;
        if (!json_bool(line, "on", &on)) {
            elog("{\"kind\":\"error\",\"text\":\"bad rtl_tcp\"}");
            return;
        }
        if (on) {
            int64_t port = g_rtl_port;
            json_i64(line, "port", &port);
            if (port < 1 || port > 65535) {
                elog("{\"kind\":\"error\",\"text\":\"bad rtl_tcp port\"}");
                return;
            }
            if (port != g_rtl_port) rtl_stop();
            g_rtl_port = (int)port;
            rtl_start();
        } else rtl_stop();
        return;
    }
    elog("{\"kind\":\"error\",\"text\":\"unknown command\"}");
}

static char g_line[8192];
static int g_line_n = 0;

static void stdin_drain(void) {
    char tmp[2048];
    for (;;) {
        ssize_t n = read(STDIN_FILENO, tmp, sizeof tmp);
        if (n < 0) {
            if (errno == EAGAIN || errno == EWOULDBLOCK) return;
            g_stdin_eof = 1;
            return;
        }
        if (n == 0) {
            g_stdin_eof = 1;
            return;
        }
        for (ssize_t i = 0; i < n; i++) {
            if (tmp[i] == '\n') {
                g_line[g_line_n] = 0;
                if (g_line_n) handle_command(g_line);
                g_line_n = 0;
            } else if (g_line_n < (int)sizeof g_line - 1) {
                g_line[g_line_n++] = tmp[i];
            }
        }
    }
}

static void commands_poll(int timeout_ms) {
    struct pollfd pf;
    pf.fd = STDIN_FILENO;
    pf.events = POLLIN;
    pf.revents = 0;
    poll(&pf, 1, timeout_ms);
    stdin_drain();
}

static void pace(int nsamp) {
    double need, elapsed, delay;
    struct timespec now;
    if (!g_pace_on) {
        clock_gettime(CLOCK_MONOTONIC, &g_pace_t0);
        g_pace_on = 1;
        g_paced = 0;
    }
    g_paced += nsamp;
    need = (double)g_paced / (double)g_rate;
    clock_gettime(CLOCK_MONOTONIC, &now);
    elapsed = (double)(now.tv_sec - g_pace_t0.tv_sec) + (double)(now.tv_nsec - g_pace_t0.tv_nsec) * 1e-9;
    delay = need - elapsed;
    if (delay > 0.0005) {
        struct timespec ts;
        ts.tv_sec = (time_t)delay;
        ts.tv_nsec = (long)((delay - (double)ts.tv_sec) * 1e9);
        if (ts.tv_nsec < 0) ts.tv_nsec = 0;
        nanosleep(&ts, NULL);
    }
}

static void report_clip(int force) {
    if (g_clip_d <= 0) return;
    if (!force && g_clip_d < g_rate) return;
    elog("{\"kind\":\"clip\",\"fraction\":%.6f}", (double)g_clip_n / (double)g_clip_d);
    g_clip_n = 0;
    g_clip_d = 0;
}

static void consume(const uint8_t *raw, int nsamp) {
    for (int k = 0; k < nsamp; k++) {
        uint8_t ib = raw[2 * k];
        uint8_t qb = raw[2 * k + 1];
        float i = ((float)ib - 127.5f) / 127.5f;
        float q = ((float)qb - 127.5f) / 127.5f;
        int clipped = (ib == 0 || ib == 255 || qb == 0 || qb == 255);
        g_clip_n += clipped;
        g_clip_d++;
        g_frame_clip += clipped;
        g_frame_n++;
        g_sample++;
        spec_push(i, q);
        mix_and_demod(i, q);
        if (g_clip_d >= g_rate) report_clip(0);
    }
    rtl_accept();
    rtl_commands();
    rtl_send(raw, nsamp * 2);
    scope_emit();
}

static int read_file_chunk(uint8_t *buf, int nsamp) {
    int got = 0;
    while (got < nsamp) {
        size_t want = (size_t)(nsamp - got) * 2;
        size_t r = fread(buf + (size_t)got * 2, 1, want, g_iq);
        if (r < 2) {
            if (g_loop && feof(g_iq)) {
                clearerr(g_iq);
                if (fseek(g_iq, 0, SEEK_SET) != 0) return got;
                continue;
            }
            return got;
        }
        if (r & 1u) r--;
        got += (int)(r / 2);
        if (r < want && !g_loop) return got;
    }
    return got;
}

static void run_file(void) {
    uint8_t raw[8192 * 2];
    const int chunk = 8192;
    for (;;) {
        int n;
        commands_poll(0);
        rtl_accept();
        rtl_commands();
        n = read_file_chunk(raw, chunk);
        if (n <= 0) break;
        pace(n);
        consume(raw, n);
    }
    if (g_fft_count > 0) emit_spectrum();
    report_clip(1);
}

#ifndef AIRBEAR_PAN_NO_RTL
/* librtlsdr drops samples when this returns slower than the dongle, and the audio clock is the sample
 * clock: a dropped stretch comes out as silence and a restart. A deep queue absorbs the stalls. */
static void rtl_callback(unsigned char *buf, uint32_t len, void *ctx) {
    (void)ctx;
    commands_poll(0);
    if (g_stop) {
        rtlsdr_cancel_async(g_dev);
        return;
    }
    rtl_accept();
    rtl_commands();
    if (len >= 2) consume(buf, (int)(len / 2));
}

static void run_device(void) {
    int r;
    pthread_t control;
    if (!g_dev) {
        elog("{\"kind\":\"error\",\"text\":\"no device\"}");
        exit(1);
    }
    if (pthread_create(&control, NULL, hw_thread, NULL) != 0) {
        elog("{\"kind\":\"error\",\"text\":\"cannot start the tuner control thread\"}");
        exit(1);
    }
    pthread_detach(control);
    /* From here, hw_apply runs inside the read callback and must not write registers itself. */
    g_hw_streaming = 1;
    r = rtlsdr_read_async(g_dev, rtl_callback, NULL, 32, 256 * 1024);
    if (r < 0 && !g_stop) elog("{\"kind\":\"error\",\"text\":\"device read ended\"}");
}
#endif

static void usage(void) {
    fprintf(stderr, "usage: airbear-pan [--iq-file PATH --rate HZ --center HZ] [--iq-loop]\n");
}

int main(int argc, char **argv) {
    const char *path = NULL;
    int self = 0;
    signal(SIGPIPE, SIG_IGN);
    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--iq-file") && i + 1 < argc) path = argv[++i];
        else if (!strcmp(argv[i], "--rate") && i + 1 < argc) g_rate = atoll(argv[++i]);
        else if (!strcmp(argv[i], "--center") && i + 1 < argc) g_center = atoll(argv[++i]);
        else if (!strcmp(argv[i], "--iq-loop")) g_loop = 1;
        else if (!strcmp(argv[i], "--rds-self-test")) self = 1;
        else if (!strcmp(argv[i], "--help")) {
            usage();
            return 0;
        } else {
            elog("{\"kind\":\"error\",\"text\":\"bad argument\"}");
            return 2;
        }
    }
    if (self) return rds_self_test();
    if (!rate_ok(g_rate)) {
        elog("{\"kind\":\"error\",\"text\":\"bad rate\"}");
        return 2;
    }
    g_lo = 0;
    g_vfo = g_center;
    g_rf0 = g_center - g_rate / 2;
    g_rf1 = g_center + g_rate / 2;
    rds_init();
    spectrum_setup();
    setvbuf(stdout, NULL, _IONBF, 0);
    fcntl(STDIN_FILENO, F_SETFL, O_NONBLOCK);

    if (path) {
        g_iq = fopen(path, "rb");
        if (!g_iq) {
            elog("{\"kind\":\"error\",\"text\":\"cannot open iq file\"}");
            return 1;
        }
        g_file = 1;
        elog("{\"kind\":\"ready\"}");
        commands_poll(300);
        run_file();
        fclose(g_iq);
        rtl_stop();
        return 0;
    }
    elog("{\"kind\":\"ready\"}");
    commands_poll(300);
    if (!g_file) {
#ifndef AIRBEAR_PAN_NO_RTL
        if (!g_dev) {
            /* Service sends open after ready. Give it a moment. */
            for (int i = 0; i < 50 && !g_dev; i++) commands_poll(100);
        }
        if (!g_dev) {
            elog("{\"kind\":\"error\",\"text\":\"open was not received\"}");
            return 1;
        }
        run_device();
#else
        elog("{\"kind\":\"error\",\"text\":\"no iq file and librtlsdr not linked\"}");
        return 1;
#endif
    }
    return 0;
}
