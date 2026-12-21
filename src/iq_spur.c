/* SPDX-License-Identifier: Apache-2.0 OR MIT */
#include "iq_unpack.h"
#include <complex.h>
#include <math.h>
#include <string.h>
#ifdef __SSE2__
#include <immintrin.h>
#endif

enum { MAX_BANK = 2040, FFT = 32768, BLOCKS = 32, TONES = 16, CLOCKS = 3 };
static const double tau = 6.2831853071795864769;

/* Four independent recurrences, one per double-precision AVX lane. */
enum { LANES = 4 };
struct poles {
    double pr[LANES], pi[LANES], fr[LANES], fi[LANES], i[LANES], q[LANES];
};

struct iq_spur {
    double rate, bank_hz, frame_hz, clocks[CLOCKS], lo;
    unsigned period, phase, banks, warmup;
    float step, mean_i, mean_q, bi[MAX_BANK], bq[MAX_BANK];
    unsigned active;
    double hz[TONES];
    struct poles poles[TONES / LANES];
    double complex gain;

    /* Analysis runs in bursts. Keep successive complex spectra for a
     * phase fit only on local peaks, independent of input frame boundaries. */
    unsigned n, blocks, block, fill, skip;
    double complex dc;
    uint16_t reverse[FFT];
    float window[FFT], power[FFT];
    float complex input[FFT], twiddle[FFT], spectra[BLOCKS][FFT];
};

size_t iq_spur_size(void) { return sizeof(struct iq_spur); }

static double actual_lo_hz(double hz)
{
    double step = hz < 84e6 ? .75e6 : hz < 356e6 ? 1.5e6 : 24e6;
    double coarse = round(hz / step) * step;
    return coarse + round((hz - coarse) * 8192 / step) * step / 8192;
}

int iq_spur_init(struct iq_spur *s, double rate, double tuned_hz, unsigned bank_samples,
                 unsigned frame_banks, unsigned decim, double bus_clock_hz)
{
    if (!(rate > 0 && rate <= 20e6) || !(tuned_hz > 0) || !bank_samples ||
        bank_samples > MAX_BANK || !frame_banks || !decim || !(bus_clock_hz > 0)) return -1;
    memset(s, 0, offsetof(struct iq_spur, reverse));
    s->rate = rate;
    s->period = bank_samples;
    s->bank_hz = rate / bank_samples;
    s->frame_hz = s->bank_hz / frame_banks;
    s->warmup = (unsigned)ceil(.05 * s->bank_hz);
    s->step = 1 - exp(-1 / (.08 * s->bank_hz));
    s->lo = actual_lo_hz(tuned_hz);
    s->clocks[0] = 12e6;
    s->clocks[1] = rate * 15 * decim;
    s->clocks[2] = bus_clock_hz / 2; /* Even harmonics cover PLL1 itself. */

    unsigned n = s->n = rate < 5e6 ? FFT / 2 : FFT;
    s->blocks = (unsigned)fmax(6, fmin(BLOCKS, ceil(.05 * rate / n)));
    s->reverse[0] = 0;
    for (unsigned k = 0; k < n; ++k) {
        s->reverse[k] = (s->reverse[k / 2] >> 1) | ((k & 1) * n / 2);
        s->window[k] = .5 - .5 * cos(tau * k / n);
        if (k < n / 2) s->twiddle[n/2 + k] = cexp(-I * tau * k / n);
    }
    /* Contiguous twiddles for each butterfly stage. */
    for (unsigned half = n / 4; half >= 2; half /= 2)
        for (unsigned j = 0; j < half; ++j)
            s->twiddle[half + j] = s->twiddle[2 * (half + j)];
    return 0;
}

static float power(float complex x)
{
    return crealf(x) * crealf(x) + cimagf(x) * cimagf(x);
}

static void butterflies(float complex *restrict lo, float complex *restrict hi,
                        const float complex *restrict twiddle, unsigned half)
{
    for (unsigned j = 0; j < half; ++j) {
        float complex a = lo[j], b = hi[j], w = twiddle[j];
        float re = crealf(b)*crealf(w) - cimagf(b)*cimagf(w);
        float im = crealf(b)*cimagf(w) + cimagf(b)*crealf(w);
        float complex t = re + I * im;
        lo[j] = a + t;
        hi[j] = a - t;
    }
}

static void spectrum(struct iq_spur *s)
{
    unsigned n = s->n;
    float complex *x = s->spectra[s->block];
    /* Fuse bit reversal with the first butterfly, writing in order. */
    for (unsigned k = 0; k < n; k += 2) {
        unsigned j = s->reverse[k];
        float complex a = s->input[j], b = s->input[j + n/2];
        x[k] = a + b;
        x[k+1] = a - b;
    }
    for (unsigned half = 2; half < n; half *= 2)
        for (unsigned base = 0; base < n; base += 2 * half)
            butterflies(x + base, x + base + half, s->twiddle + half, half);
    /* The first frame line can be only 1.2 bins from DC. Remove the
     * rectangular block mean's Hann sidelobes in the detector alone. */
    x[0] = 0;
    x[1] += s->dc * .25;
    x[n - 1] += s->dc * .25;
    s->dc = 0;
    for (unsigned k = 0; k < n; ++k)
        s->power[k] = (s->block ? s->power[k] : 0) + power(x[k]);
}

/* Only the USB host's microframe clock is asynchronous. All other lines
 * share the receiver crystal and can be locked to their exact frequencies. */
static double candidate(const struct iq_spur *s, double measured)
{
    double f = fabs(measured), half = s->rate / 2;
    if (f < 200 || f >= half) return 0;
    /* Nyquist itself is already a bank harmonic for every wire profile. */
    double lines[] = {3e6, 6e6, half / 2, s->frame_hz, 2 * s->frame_hz, 3 * s->frame_hz,
                      s->bank_hz - s->frame_hz, s->bank_hz + s->frame_hz};
    for (unsigned i = 0; i < sizeof(lines) / sizeof(*lines); ++i)
        if (lines[i] >= 200 && lines[i] < half && fabs(f - lines[i]) < 4)
            return copysign(lines[i], measured);
    for (unsigned i = 0; i < CLOCKS; ++i) {
        double clock = s->clocks[i];
        for (int sign = -1; sign <= 1; sign += 2) {
            double harmonic = round((s->lo + sign * f) / clock);
            double line = fabs(harmonic * clock - s->lo);
            if (harmonic > 0 && line >= 200 && line < half && fabs(f - line) < 4)
                return copysign(line, measured);
        }
    }
    double usb = round(f / 8000) * 8000;
    /* Higher multiples overlap common RF channel spacings. */
    if (usb < 8000 || usb > 256000 || usb >= half) return 0;
    return fabs(f - usb) <= usb * .0002 ? measured : 0;
}

static double complex correlation(const struct iq_spur *s, unsigned k, unsigned lag)
{
    double re = 0, im = 0;
    for (unsigned b = lag; b < s->blocks; ++b) {
        float complex x = s->spectra[b][k], y = s->spectra[b - lag][k];
        re += crealf(x)*crealf(y) + cimagf(x)*cimagf(y);
        im += cimagf(x)*crealf(y) - crealf(x)*cimagf(y);
    }
    return re + I * im;
}

/* The detector and pole fit operate on bounded, finite inputs. */
static double complex product(double complex a, double complex b)
{
    double re = creal(a)*creal(b) - cimag(a)*cimag(b);
    double im = creal(a)*cimag(b) + cimag(a)*creal(b);
    return re + I * im;
}

static double verified_line(const struct iq_spur *s, unsigned k, double noise)
{
    /* Unwrap lag one around the interpolated Hann peak, including peaks
     * straddling two bins. Refine on a longer baseline before testing CW. */
    double left = sqrt(s->power[k - 1]), right = sqrt(s->power[(k + 1) & (s->n - 1)]);
    double offset = 2 * (right - left) / (left + 2 * sqrt(s->power[k]) + right);
    double phase = carg(correlation(s, k, 1));
    phase += tau * round(offset - phase / tau);
    unsigned lag = s->blocks / 2;
    phase += remainder(carg(correlation(s, k, lag)) - lag * phase, tau) / lag;
    double hz = candidate(s, remainder(k + phase / tau, s->n) * s->rate / s->n);
    if (!hz) return 0;
    double complex rot = cexp(-I * tau * hz * s->n / s->rate), sum = 0;
    for (unsigned b = s->blocks; b-- > 0;)
        sum = product(sum, rot) + s->spectra[b][k];
    double coherent = power(sum) / s->blocks;
    /* At high SNR insist on a steady envelope too. Otherwise strong narrow
     * modulation could pass the fractional coherence test on its carrier. */
    if (s->power[k] - coherent > 4 * noise + .02 * s->power[k]) return 0;
    return coherent > .72 * s->power[k] ? hz : 0;
}

struct peak {
    double hz;
    float power;
};

/* Keep poles separated before forming partial fractions.
 * Stronger peaks come first, so a losing candidate leaves the list intact. */
static unsigned insert_peak(struct peak *peaks, unsigned count, struct peak peak)
{
    const double min_spacing_hz = 30;
    unsigned pos = 0;
    while (pos < count && peaks[pos].power >= peak.power) {
        if (fabs(peaks[pos].hz - peak.hz) < min_spacing_hz) return count;
        ++pos;
    }
    if (pos == TONES) return count;

    /* A stronger peak can displace a weaker neighbour on either side. */
    unsigned kept = pos;
    for (unsigned j = pos; j < count; ++j)
        if (fabs(peaks[j].hz - peak.hz) >= min_spacing_hz) peaks[kept++] = peaks[j];
    if (kept < TONES) ++kept;
    for (unsigned j = kept - 1; j > pos; --j) peaks[j] = peaks[j - 1];
    peaks[pos] = peak;
    return kept;
}

static void lock_tones(struct iq_spur *s, const struct peak *peaks, unsigned count)
{
    double complex center[TONES], pole[TONES];
    s->gain = 1;
    for (unsigned j = 0; j < count; ++j) {
        center[j] = cexp(I * tau * peaks[j].hz / s->rate);
        double width = fmin(15, fabs(peaks[j].hz) / 32);
        pole[j] = center[j] * exp(-tau * width / s->rate);
        s->gain = product(s->gain, (1 - pole[j]) / (1 - center[j])); /* unity at DC */
    }
    /* Partial fractions of gain * product((z - center) / (z - pole)).
     * Parallel single poles retain exact zeros even for nearby sidebands. */
    struct poles next[TONES / LANES] = {0};
    for (unsigned j = 0; j < count; ++j) {
        double complex feed = product(s->gain, pole[j] - center[j]);
        for (unsigned k = 0; k < count; ++k)
            if (k != j) feed = product(feed, (pole[j] - center[k]) / (pole[j] - pole[k]));
        struct poles *p = &next[j / LANES];
        unsigned a = j % LANES;
        p->pr[a] = creal(pole[j]);
        p->pi[a] = cimag(pole[j]);
        p->fr[a] = creal(feed);
        p->fi[a] = cimag(feed);
        for (unsigned k = 0; k < s->active; ++k) {
            if (fabs(peaks[j].hz - s->hz[k]) >= 15) continue;
            p->i[a] = s->poles[k / LANES].i[k % LANES];
            p->q[a] = s->poles[k / LANES].q[k % LANES];
        }
    }
    memcpy(s->poles, next, sizeof(next));
    for (unsigned j = 0; j < count; ++j) s->hz[j] = peaks[j].hz;
    s->active = count;
}

static void refresh(struct iq_spur *s)
{
    struct peak next[TONES];
    unsigned count = 0, mask = s->n - 1;
    for (unsigned k = 1; k < s->n; ++k) {
        float peak = s->power[k];
        if (peak <= s->power[k - 1] || peak <= s->power[(k + 1) & mask]) continue;
        /* Drop the largest neighbour so a nearby carrier cannot set the floor. */
        float sum = 0, largest = 0;
        unsigned neighbours = 0;
        for (int d = -10; d <= 10; ++d) {
            if (d >= -2 && d <= 2) continue;
            unsigned j = (k + d) & mask;
            if (!j) continue;
            float p = s->power[j];
            ++neighbours;
            sum += p;
            if (p > largest) largest = p;
        }
        double noise = (sum - largest) / (neighbours - 1);
        if (peak < 2 * noise) continue;
        double hz = verified_line(s, k, noise);
        if (hz) count = insert_peak(next, count, (struct peak){hz, peak});
    }
    lock_tones(s, next, count);
}

static void observe(struct iq_spur *s, const float *xi, const float *xq, unsigned count)
{
    if (s->skip) {
        s->skip -= count;
        return;
    }
    for (unsigned k = 0; k < count; ++k) {
        unsigned j = s->fill + k;
        float complex v = xi[k] + I * xq[k];
        s->dc += v;
        s->input[j] = v * s->window[j];
    }
    s->fill += count;
    if (s->fill == s->n) {
        spectrum(s);
        s->fill = 0;
        ++s->block;
    }
}

/* Keep the parallel sums in L1. Every pole sees the same unmodified input,
 * and the reduction order is independent of caller and analysis boundaries. */
enum { CHUNK = 256 };

#if defined(__AVX2__) && defined(__FMA__)
_Static_assert(TONES % (2 * LANES) == 0, "pole storage must hold complete group pairs");

struct group {
    __m256d pr, pi, fr, fi, u, v;
};

static inline struct group load_group(const struct poles *p)
{
    return (struct group){_mm256_loadu_pd(p->pr), _mm256_loadu_pd(p->pi),
                          _mm256_loadu_pd(p->fr), _mm256_loadu_pd(p->fi),
                          _mm256_loadu_pd(p->i), _mm256_loadu_pd(p->q)};
}

static inline void advance(struct group *g, __m256d i, __m256d q)
{
    __m256d re = _mm256_fmsub_pd(g->fr, i, _mm256_mul_pd(g->fi, q));
    __m256d im = _mm256_fmadd_pd(g->fr, q, _mm256_mul_pd(g->fi, i));
    re = _mm256_fnmadd_pd(g->pi, g->v, re);
    im = _mm256_fmadd_pd(g->pi, g->u, im);
    g->u = _mm256_fmadd_pd(g->pr, g->u, re);
    g->v = _mm256_fmadd_pd(g->pr, g->v, im);
}

static inline void cancel_output(__m256d y, __m256d z, __m128d gi, __m128d gq, float *i, float *q)
{
    __m256d pairs = _mm256_hadd_pd(y, z);
    __m128d sum = _mm_add_pd(_mm256_castpd256_pd128(pairs), _mm256_extractf128_pd(pairs, 1));
    __m128d out = _mm_fmadd_pd(gi, _mm_set1_pd(*i), _mm_mul_pd(gq, _mm_set1_pd(*q)));
    __m128 v = _mm_cvtpd_ps(_mm_add_pd(out, sum));
    *i = _mm_cvtss_f32(v);
    *q = _mm_cvtss_f32(_mm_shuffle_ps(v, v, 1));
}

/* Inlining into the bank and FFT loops makes GCC spill pole coefficients. */
#ifdef __GNUC__
__attribute__((noinline))
#endif
static void cancel(struct iq_spur *s, float *restrict xi, float *restrict xq, unsigned count)
{
    /* Interleave two groups to overlap dependent FMAs and share broadcasts. */
    __m128d gi = _mm_set_pd(cimag(s->gain), creal(s->gain));
    __m128d gq = _mm_set_pd(creal(s->gain), -cimag(s->gain));
    __m256d y[CHUNK], z[CHUNK];
    for (unsigned j = 0; j < s->active; j += 2 * LANES) {
        struct poles *p = &s->poles[j / LANES];
        int pair = j + LANES < s->active;
        int last = j + 2*LANES >= s->active;
        struct group a = load_group(p), b = load_group(p + 1);
        for (unsigned k = 0; k < count; ++k) {
            __m256d u = pair ? _mm256_add_pd(a.u, b.u) : a.u;
            __m256d v = pair ? _mm256_add_pd(a.v, b.v) : a.v;
            if (j) {
                u = _mm256_add_pd(y[k], u);
                v = _mm256_add_pd(z[k], v);
            }
            __m256d i = _mm256_cvtps_pd(_mm_broadcast_ss(xi + k));
            __m256d q = _mm256_cvtps_pd(_mm_broadcast_ss(xq + k));
            advance(&a, i, q);
            if (pair) advance(&b, i, q);
            if (last) {
                cancel_output(u, v, gi, gq, xi+k, xq+k);
            } else {
                y[k] = u;
                z[k] = v;
            }
        }
        _mm256_storeu_pd(p->i, a.u);
        _mm256_storeu_pd(p->q, a.v);
        _mm256_storeu_pd(p[1].i, b.u);
        _mm256_storeu_pd(p[1].q, b.v);
    }
}
#else
static void cancel(struct iq_spur *s, float *restrict xi, float *restrict xq, unsigned count)
{
    double y[CHUNK][LANES], z[CHUNK][LANES];
    for (unsigned j = 0; j < s->active; j += LANES) {
        struct poles *p = &s->poles[j / LANES];
        for (unsigned k = 0; k < count; ++k) {
            double i = xi[k], q = xq[k];
            for (unsigned a = 0; a < LANES; ++a) {
                double u = p->i[a], v = p->q[a];
                y[k][a] = j ? y[k][a] + u : u;
                z[k][a] = j ? z[k][a] + v : v;
                p->i[a] = (p->pr[a]*u - p->pi[a]*v) + (p->fr[a]*i - p->fi[a]*q);
                p->q[a] = (p->pr[a]*v + p->pi[a]*u) + (p->fr[a]*q + p->fi[a]*i);
            }
        }
    }
    for (unsigned k = 0; k < count; ++k) {
        double i = xi[k], q = xq[k];
        double re = i * creal(s->gain) - q * cimag(s->gain);
        double im = q * creal(s->gain) + i * cimag(s->gain);
        for (unsigned a = 0; a < LANES; ++a) {
            re += y[k][a];
            im += z[k][a];
        }
        xi[k] = re;
        xq[k] = im;
    }
}
#endif

static void finish_bank(struct iq_spur *s)
{
    double si[LANES] = {0}, sq[LANES] = {0};
    unsigned k = 0;
    for (; k + LANES <= s->period; k += LANES) {
        for (unsigned a = 0; a < LANES; ++a) {
            si[a] += s->bi[k+a];
            sq[a] += s->bq[k+a];
        }
    }
    double i = 0, q = 0;
    for (unsigned a = 0; a < LANES; ++a) {
        i += si[a];
        q += sq[a];
    }
    for (; k < s->period; ++k) {
        i += s->bi[k];
        q += s->bq[k];
    }
    s->mean_i = i / s->period;
    s->mean_q = q / s->period;
    s->phase = 0;
    if (s->banks < s->warmup) ++s->banks;
}

static void promote(uint8_t *lanes, size_t bytes)
{
    /* Expand backwards so that output cannot overwrite unread samples. */
#ifdef __SSE2__
    while (bytes >= 16) {
        bytes -= 16;
        __m128i v = _mm_loadu_si128((const __m128i *)(lanes + bytes));
        __m128i lo = _mm_unpacklo_epi8(_mm_setzero_si128(), v);
        __m128i hi = _mm_unpackhi_epi8(_mm_setzero_si128(), v);
        _mm_storeu_si128((__m128i *)(lanes + 2*bytes), _mm_srai_epi16(lo, 4));
        _mm_storeu_si128((__m128i *)(lanes + 2*bytes + 16), _mm_srai_epi16(hi, 4));
    }
#endif
    while (bytes) {
        --bytes;
        uint16_t v = (int8_t)lanes[bytes] * 16;
        lanes[2*bytes] = v;
        lanes[2*bytes+1] = v >> 8;
    }
}

static uint16_t rounded(float x)
{
    int v = (int)nearbyintf(x);
    return v < -2048 ? -2048 : v > 2047 ? 2047 : v;
}

static void pack(uint8_t *restrict lanes, const float *xi, const float *xq, unsigned count)
{
    unsigned k = 0;
#ifdef __SSE2__
    for (; k + 4 <= count; k += 4) {
        __m128i i = _mm_cvtps_epi32(_mm_loadu_ps(xi + k));
        __m128i q = _mm_cvtps_epi32(_mm_loadu_ps(xq + k));
        __m128i v = _mm_packs_epi32(i, q);
        v = _mm_max_epi16(_mm_set1_epi16(-2048), _mm_min_epi16(_mm_set1_epi16(2047), v));
        _mm_storeu_si128((__m128i *)(lanes + 4*k), _mm_unpacklo_epi16(v, _mm_srli_si128(v, 8)));
    }
#endif
    for (; k < count; ++k) {
        uint16_t i = rounded(xi[k]), q = rounded(xq[k]);
        lanes[4*k] = i;
        lanes[4*k+1] = i >> 8;
        lanes[4*k+2] = q;
        lanes[4*k+3] = q >> 8;
    }
}

void iq_spur_apply(struct iq_spur *s, uint8_t *lanes, size_t samples, int wide)
{
    if (!wide) promote(lanes, 2 * samples);
    float xi[CHUNK], xq[CHUNK];
    while (samples) {
        unsigned count = s->period - s->phase;
        if (count > CHUNK) count = CHUNK;
        unsigned left = s->skip ? s->skip : s->n - s->fill;
        if (count > left) count = left;
        if (count > samples) count = samples;
        float *bi = s->bi + s->phase, *bq = s->bq + s->phase;
        float step = s->banks < s->warmup ? 1.f / (s->banks + 1) : s->step;
        for (unsigned k = 0; k < count; ++k) {
            uint32_t pair = read_le32(lanes + 4*k);
            float i = (int32_t)(pair << 16) >> 16, q = (int32_t)pair >> 16;
            xi[k] = i - (bi[k] - s->mean_i);
            xq[k] = q - (bq[k] - s->mean_q);
            bi[k] += step * (i - bi[k]);
            bq[k] += step * (q - bq[k]);
        }
        s->phase += count;
        if (s->phase == s->period) finish_bank(s);
        observe(s, xi, xq, count);
        if (s->active) cancel(s, xi, xq, count);
        if (s->block == s->blocks) {
            refresh(s);
            s->block = 0;
            s->skip = (unsigned)(s->rate * .75);
        }
        pack(lanes, xi, xq, count);
        samples -= count;
        lanes += 4 * count;
    }
}
