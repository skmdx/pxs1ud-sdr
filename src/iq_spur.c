/* SPDX-License-Identifier: Apache-2.0 OR MIT */
#include "iq_unpack.h"
#include <complex.h>
#include <math.h>
#include <string.h>

enum { MAX_BANK = 2040, FFT = 32768, BLOCKS = 32, TONES = 16, CLOCKS = 3 };
static const double tau = 6.2831853071795864769;

/* Four independent recurrences at a time, so the compiler can vectorize
 * across tones without changing the sample order or rounding history. */
enum { LANES = 4 };
struct poles {
    double pr[LANES], pi[LANES], fr[LANES], fi[LANES], i[LANES], q[LANES];
};

struct iq_spur {
    double rate, bank_hz, frame_hz, clocks[CLOCKS], lo;
    unsigned period, phase, banks, warmup;
    float step, mean[2], bins[2 * MAX_BANK];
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
    float complex twiddle[FFT / 2], spectra[BLOCKS][FFT];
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
        if (k < n / 2) s->twiddle[k] = cexp(-I * tau * k / n);
    }
    return 0;
}

static float power(float complex x)
{
    return crealf(x) * crealf(x) + cimagf(x) * cimagf(x);
}

static void spectrum(struct iq_spur *s)
{
    unsigned n = s->n;
    float complex *x = s->spectra[s->block];
    for (unsigned half = 1; half < n; half *= 2) {
        unsigned stride = n / (2 * half);
        for (unsigned base = 0; base < n; base += 2 * half) {
            for (unsigned j = 0; j < half; ++j) {
                float complex a = x[base + j], b = x[base + j + half] * s->twiddle[j * stride];
                x[base + j] = a + b;
                x[base + j + half] = a - b;
            }
        }
    }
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
    double complex sum = 0;
    for (unsigned b = lag; b < s->blocks; ++b)
        sum += s->spectra[b][k] * conjf(s->spectra[b - lag][k]);
    return sum;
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
        sum = sum * rot + s->spectra[b][k];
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
        s->gain *= (1 - pole[j]) / (1 - center[j]); /* unity at DC */
    }
    /* Partial fractions of gain * product((z - center) / (z - pole)).
     * Parallel single poles retain exact zeros even for nearby sidebands. */
    struct poles next[TONES / LANES] = {0};
    for (unsigned j = 0; j < count; ++j) {
        double complex feed = s->gain * (pole[j] - center[j]);
        for (unsigned k = 0; k < count; ++k)
            if (k != j) feed *= (pole[j] - center[k]) / (pole[j] - pole[k]);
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

static void observe(struct iq_spur *s, const float *x, unsigned count)
{
    if (s->skip) {
        s->skip -= count;
        return;
    }
    for (unsigned k = 0; k < count; ++k) {
        unsigned j = s->fill++;
        float complex v = x[2*k] + I * x[2*k+1];
        s->dc += v;
        s->spectra[s->block][s->reverse[j]] = v * s->window[j];
    }
    if (s->fill == s->n) {
        spectrum(s);
        s->fill = 0;
        ++s->block;
    }
}

static void cancel(struct iq_spur *s, float *restrict x, unsigned count)
{
    for (unsigned k = 0; k < 2 * count; k += 2) {
        double i = x[k], q = x[k+1];
        double y[LANES] = {0}, z[LANES] = {0};
        for (unsigned j = 0; j < s->active; j += LANES) {
            struct poles *p = &s->poles[j / LANES];
            for (unsigned a = 0; a < LANES; ++a) {
                double u = p->i[a], v = p->q[a];
                y[a] += u;
                z[a] += v;
                p->i[a] = (p->pr[a]*u - p->pi[a]*v) + (p->fr[a]*i - p->fi[a]*q);
                p->q[a] = (p->pr[a]*v + p->pi[a]*u) + (p->fr[a]*q + p->fi[a]*i);
            }
        }
        double re = i * creal(s->gain) - q * cimag(s->gain);
        double im = q * creal(s->gain) + i * cimag(s->gain);
        for (unsigned a = 0; a < LANES; ++a) {
            re += y[a];
            im += z[a];
        }
        x[k] = re;
        x[k+1] = im;
    }
}

static void finish_bank(struct iq_spur *s)
{
    double i = 0, q = 0;
    for (unsigned k = 0; k < s->period; ++k) {
        i += s->bins[2*k];
        q += s->bins[2*k+1];
    }
    s->mean[0] = i / s->period;
    s->mean[1] = q / s->period;
    s->phase = 0;
    if (s->banks < s->warmup) ++s->banks;
}

void iq_spur_apply(struct iq_spur *s, uint8_t *lanes, size_t samples, int wide)
{
    if (!wide) {
        for (size_t k = 2 * samples; k-- > 0;) {
            uint16_t v = (int8_t)lanes[k] * 16;
            lanes[2*k] = v;
            lanes[2*k+1] = v >> 8;
        }
    }
    float x[2 * MAX_BANK];
    while (samples) {
        unsigned count = s->period - s->phase;
        unsigned left = s->skip ? s->skip : s->n - s->fill;
        if (count > left) count = left;
        if (count > samples) count = samples;
        float *bins = s->bins + 2 * s->phase;
        float step = s->banks < s->warmup ? 1.f / (s->banks + 1) : s->step;
        for (unsigned k = 0; k < 2 * count; ++k) {
            float v = (int16_t)(lanes[2*k] | lanes[2*k+1] << 8);
            x[k] = v - (bins[k] - s->mean[k & 1]);
            bins[k] += step * (v - bins[k]);
        }
        s->phase += count;
        if (s->phase == s->period) finish_bank(s);
        observe(s, x, count);
        if (s->active) cancel(s, x, count);
        if (s->block == s->blocks) {
            refresh(s);
            s->block = 0;
            s->skip = (unsigned)(s->rate * .75);
        }
        for (unsigned k = 0; k < 2 * count; ++k) {
            int v = (int)nearbyintf(x[k]);
            uint16_t word = v < -2048 ? -2048 : v > 2047 ? 2047 : v;
            lanes[2*k] = word;
            lanes[2*k+1] = word >> 8;
        }
        samples -= count;
        lanes += 4 * count;
    }
}
