/* SPDX-License-Identifier: Apache-2.0 OR MIT */
#include "iq_unpack.h"
#include "isdbc_xor24.h"
#include <assert.h>
#include <complex.h>
#include <math.h>
#include <string.h>
#ifdef __SSE2__
#include <emmintrin.h>
#endif
#ifdef __SSSE3__
#include <tmmintrin.h>
#endif
typedef uint8_t byte;

static void write_lanes(byte *out, uint32_t word)
{
    /* Replicate bit 11 into bits 12..15 independently in both lanes. */
    uint32_t lanes = (word & 0x0fff0fffu) | ((word & 0x08000800u) * 30u);
    out[0] = lanes; out[1] = lanes >> 8;
    out[2] = lanes >> 16; out[3] = lanes >> 24;
}

#if defined(__GNUC__) && !defined(__clang__)
/* Keep the scalar tail scalar; the AVX2 body already processes two groups. */
__attribute__((optimize("no-tree-vectorize")))
#endif
void unpack_xor24(const byte *restrict input, byte *restrict output, size_t size)
{
#ifdef __AVX2__
    while (size >= 24) {
        __m256i w = xor24_eight(input);
        _mm256_storeu_si256((__m256i *)output, _mm256_srai_epi16(_mm256_slli_epi16(w, 4), 4));
        input += 24;
        output += 32;
        size -= 24;
    }
#endif
    const uint32_t mask = 0xf000f000u;
    for (size_t i = 0; i < size; i += 12, output += 16) {
        uint32_t a = read_le32(input + i), b = read_le32(input + i+4), c = read_le32(input + i+8);
        uint32_t d = ((a & mask) >> 12) | ((b & mask) >> 8) | ((c & mask) >> 4);
        write_lanes(output, a ^ (d << 12));
        write_lanes(output+4, b ^ (d << 8));
        write_lanes(output+8, c ^ (d << 4));
        write_lanes(output+12, d);
    }
}
/* Paired lanes on the wire, signed interleaved lanes at the DSP boundary. */
void unpack_paired(const byte *restrict input, byte *restrict output, size_t size, int format)
{
    assert(format == WIRE_OFFSET_PAIRED || format == WIRE_SIGNED_ROTATED);
#ifdef __SSSE3__
    const __m128i order = _mm_setr_epi8(0,2,1,3, 4,6,5,7, 8,10,9,11, 12,14,13,15);
#ifdef __AVX2__
    while (size >= 32) {
        __m256i w = _mm256_loadu_si256((const __m256i *)input);
        w = format == WIRE_SIGNED_ROTATED
            ? _mm256_or_si256(_mm256_srli_epi32(w, 4), _mm256_slli_epi32(w, 28))
            : _mm256_xor_si256(w, _mm256_set1_epi8(-128));
        _mm256_storeu_si256((__m256i *)output, _mm256_shuffle_epi8(w, _mm256_broadcastsi128_si256(order)));
        input += 32;
        output += 32;
        size -= 32;
    }
#endif
    while (size >= 16) {
        __m128i w = _mm_loadu_si128((const __m128i *)input);
        w = format == WIRE_SIGNED_ROTATED
            ? _mm_or_si128(_mm_srli_epi32(w, 4), _mm_slli_epi32(w, 28))
            : _mm_xor_si128(w, _mm_set1_epi8(-128));
        _mm_storeu_si128((__m128i *)output, _mm_shuffle_epi8(w, order));
        input += 16;
        output += 16;
        size -= 16;
    }
#endif
    for (size_t i = 0; i < size; i += 4) {
        uint32_t w = read_le32(input + i);
        w = format == WIRE_SIGNED_ROTATED ? ((w >> 4) | (w << 28)) : (w ^ 0x80808080u);
        output[i] = w;
        output[i + 1] = w >> 16;
        output[i + 2] = w >> 8;
        output[i + 3] = w >> 24;
    }
}

size_t iq_decimator_size(void) { return sizeof(struct decimator); }
_Static_assert(sizeof(struct decimator) <= 64 * 1024, "decimator must fit on the stream worker stack");

static void init_integer_taps(struct decimator *s, unsigned factor)
{
    int16_t *taps = s->integer.taps;
    unsigned n = s->history = 56 * factor;
    const double pi = acos(-1), cutoff = 0.45 / factor;
    double coeff[56 * MAX_FACTOR + 1], sum = 0;
    for (unsigned k = 0; k <= n; ++k) {
        int t = (int)k - (int)n / 2;
        double a = 2 * pi * k / n;
        double window = 0.42 - 0.5*cos(a) + 0.08*cos(2*a);
        coeff[k] = window * (t ? sin(2*pi*cutoff*t)/(pi*t) : 2*cutoff);
        sum += coeff[k];
    }
    int total = 0;
    for (unsigned k = 0; k <= n; ++k)
        total += (taps[k] = (int16_t)lround(32768 * coeff[k] / sum));
    taps[n/2] += 32768 - total;
    while (!taps[s->first_tap]) ++s->first_tap;
    s->last_tap = n;
    while (!taps[s->last_tap]) --s->last_tap;
}

/* Kaiser beta=8. Its common I0(beta) divisor cancels during DC normalization. */
static double kaiser(double position)
{
    double x = 16 * (1 - position * position), term = 1, sum = 1;
    for (unsigned k = 1; k <= 20; ++k) {
        term *= x / (k * k);
        sum += term;
    }
    return sum;
}

static void init_polyphase_taps(struct decimator *s, unsigned up, unsigned down)
{
    struct rational_fir *r = &s->rational;
    r->up = up;
    r->down = down;
    unsigned n = 56 * down;
    s->last_tap = s->history = n / up;
    r->tap_stride = s->history + 1 + FIR_PAD;
    /* For long filters, normalize eight input subphases separately and average
     * them at output. This keeps small sidelobes representable in Q15. Store
     * their taps interleaved so the FIR still uses contiguous SIMD loads. */
    r->average_shift = down > 12 * up ? 3 : 0;
    unsigned branches = 1u << r->average_shift;
    double omega = acos(-1) * 0.9 / down;
    for (unsigned phase = 0; phase < up; ++phase) {
        int16_t *taps = r->taps + phase * r->tap_stride;
        for (unsigned b = 0; b < branches; ++b) {
            double coeff[56 * 16 + 1], sum = 0;
            unsigned length = 0, peak = 0;
            for (unsigned k = phase + b*up; k <= n; k += up*branches) {
                int t = (int)k - (int)n / 2;
                double c = kaiser(2.0*t/n) * (t ? sin(omega*t)/(omega*t) : 1);
                coeff[length] = c;
                if (c > coeff[peak]) peak = length;
                sum += c;
                ++length;
            }
            int total = 0;
            for (unsigned i = 0; i < length; ++i)
                total += (taps[s->history - b - i*branches] = (int16_t)lround(32768 * coeff[i] / sum));
            /* Spread the rounding residual around the main lobe, one LSB per tap. */
            int error = 32768 - total;
            unsigned count = error < 0 ? -error : error;
            assert(count / 2 <= peak && peak - count / 2 + count <= length);
            for (unsigned i = 0; i < count; ++i)
                taps[s->history - b - (peak - count/2 + i)*branches] += error < 0 ? -1 : 1;
        }
    }
}

int iq_decimator_ratio(unsigned *up, unsigned *down)
{
    if (!*up || *up > *down) return -1;
    unsigned a = *up, b = *down;
    while (b) {
        unsigned rem = a % b;
        a = b;
        b = rem;
    }
    *up /= a;
    *down /= a;
    return *up <= IQ_MAX_UP && *down <= IQ_MAX_DOWN ? 0 : -1;
}

int iq_decimator_init_rational(struct decimator *s, unsigned up, unsigned down)
{
    if (iq_decimator_ratio(&up, &down)) return -1;
    if (up == 1 && down <= MAX_FACTOR) {
        memset(s, 0, offsetof(struct decimator, integer) + sizeof(s->integer));
        s->factor = down;
        if (down > 1) init_integer_taps(s, down);
    } else {
        memset(s, 0, sizeof(*s));
        init_polyphase_taps(s, up, down);
    }
    return 0;
}

void iq_decimator_init(struct decimator *s, unsigned factor)
{
    int result = iq_decimator_init_rational(s, 1, factor);
    assert(result == 0);
    (void)result;
}

#ifdef __AVX2__
typedef __m256i fir_vec;
#define fir_madd _mm256_madd_epi16
#define fir_add  _mm256_add_epi32
#elif defined(__SSE2__)
typedef __m128i fir_vec;
#define fir_madd _mm_madd_epi16
#define fir_add  _mm_add_epi32
#endif

#ifdef __SSE2__
enum { FIR_BATCH = 4 };
_Static_assert(FIR_PAD >= sizeof(fir_vec) / sizeof(int16_t) - 1, "FIR SIMD tail needs padding");

static inline fir_vec fir_load(const int16_t *p)
{
    fir_vec v;
    memcpy(&v, p, sizeof(v));
    return v;
}

static inline int32_t fir_sum(fir_vec v)
{
#ifdef __AVX2__
    __m128i s = _mm_add_epi32(_mm256_castsi256_si128(v), _mm256_extracti128_si256(v, 1));
#else
    __m128i s = v;
#endif
    s = _mm_add_epi32(s, _mm_srli_si128(s, 8));
    return _mm_cvtsi128_si32(_mm_add_epi32(s, _mm_srli_si128(s, 4)));
}
#else
enum { FIR_BATCH = 1 };
#endif

/* The Q15 L1 norm per branch is below 73000. Even with eight branches
 * and full-scale 12-bit input, every partial sum fits in int32_t. */
static inline void fir_iq(const struct decimator *s, const int16_t *taps,
                          const int16_t *in_i, const int16_t *in_q, unsigned outputs,
                          int32_t *ai, int32_t *aq)
{
#ifdef __SSE2__
    fir_vec vi[FIR_BATCH] = {0}, vq[FIR_BATCH] = {0};
    for (size_t k = s->first_tap; k <= s->last_tap; k += sizeof(fir_vec)/sizeof(int16_t)) {
        fir_vec t = fir_load(taps + k);
        for (unsigned j = 0; j < outputs; ++j) {
            size_t offset = k + j * s->factor;
            vi[j] = fir_add(vi[j], fir_madd(t, fir_load(in_i + offset)));
            vq[j] = fir_add(vq[j], fir_madd(t, fir_load(in_q + offset)));
        }
    }
    for (unsigned j = 0; j < outputs; ++j) {
        ai[j] = fir_sum(vi[j]);
        aq[j] = fir_sum(vq[j]);
    }
#else
    (void)outputs;
    int32_t i = 0, q = 0;
    for (unsigned k = s->first_tap; k <= s->last_tap; ++k) {
        i += in_i[k] * taps[k];
        q += in_q[k] * taps[k];
    }
    *ai = i;
    *aq = q;
#endif
}

static byte rounded_u8(int acc)
{
    int v = (acc + (128 << 15) + 16384) / 32768;
    return v < 0 ? 0 : v > 255 ? 255 : (byte)v;
}

/* Unpacked lanes are signed 8-bit or sign-extended 12-bit little endian. */
static int16_t lane(const byte *p, int wide)
{
    return wide ? (int16_t)((unsigned)p[0] | (unsigned)p[1]<<8) : (int8_t)*p;
}

size_t iq_dc_size(void) { return sizeof(struct iq_dc); }

size_t iq_balance_size(void) { return sizeof(struct iq_balance); }

void iq_balance_init(struct iq_balance *s, double rate)
{
    *s = (struct iq_balance){.window = (unsigned)fmax(1, round(rate * .05)), .scale_i = 1, .scale_q = 1};
}

static void update_balance(struct iq_balance *s)
{
    double n = s->window;
    double i = 0, q = 0, ii = 0, qq = 0, iq = 0;
    for (unsigned j = 0; j < IQ_MOMENTS; ++j) {
        i += s->sums.i[j];
        q += s->sums.q[j];
        ii += s->sums.ii[j];
        qq += s->sums.qq[j];
        iq += s->sums.iq[j];
    }
    s->mean_i = i / n;
    s->mean_q = q / n;
    ii -= s->mean_i * i;
    qq -= s->mean_q * q;
    iq -= s->mean_i * q;
    s->sums = (struct iq_moments){0};
    s->count = 0;

    /* For circular x and z = x + w conj(x), E[z²]/E[|z|²] = 2w/(1+|w|²).
     * Use centered moments so enabling balance never requires DC removal.
     * Reject silence and strongly correlated inputs such as zero-IF AM:
     * circularity above 0.25 would imply an image stronger than -18 dBc. */
    double power = ii + qq, re = ii - qq, im = 2 * iq;
    double mag2 = re*re + im*im;
    if (power <= 0 || mag2 > power*power/16) {
        s->cross = 0;
        s->scale_i = s->scale_q = 1;
        return;
    }
    double denom = power + sqrt(power*power - mag2);
    re /= denom;
    im /= denom;
    double gain = 1 / (1 - re*re - im*im);
    s->scale_i = (1 - re)*gain;
    s->scale_q = (1 + re)*gain;
    s->cross = -im*gain;
}

static inline int16_t balance_s16(double value)
{
    long v = lrint(value);
    return v < INT16_MIN ? INT16_MIN : v > INT16_MAX ? INT16_MAX : (int16_t)v;
}

static inline void balance_one(struct iq_balance *s, unsigned j, const float *in, float *out,
                                int16_t *lanes, size_t k)
{
    double x = lanes ? lanes[k] : in[k], y = lanes ? lanes[k+1] : in[k+1];
    struct iq_moments *m = &s->sums;
    m->i[j] += x;
    m->q[j] += y;
    m->ii[j] += x*x;
    m->qq[j] += y*y;
    m->iq[j] += x*y;

    /* Invert the previous window's mixing matrix, preserving the input mean. */
    double a = x - s->mean_i, b = y - s->mean_q;
    x = s->mean_i + (s->scale_i*a + s->cross*b);
    y = s->mean_q + (s->scale_q*b + s->cross*a);
    if (lanes) {
        lanes[k] = balance_s16(x);
        lanes[k+1] = balance_s16(y);
    } else {
        out[k] = (float)x;
        out[k+1] = (float)y;
    }
}

/* Each window position always contributes to the same SIMD lane, even
 * when a call ends inside a group. Read moments before correcting in place. */
static inline void balance(struct iq_balance *s, const float *in, float *out,
                           int16_t *lanes, size_t samples)
{
    for (size_t pos = 0; pos < samples;) {
        size_t n = s->window - s->count;
        if (n > samples - pos) n = samples - pos;
        size_t at = pos;
#ifdef __AVX2__
        unsigned lane = s->count % IQ_MOMENTS;
        for (; lane && at < pos+n; ++at, lane = (lane+1) % IQ_MOMENTS)
            balance_one(s, lane, in, out, lanes, 2*at);
        __m256d i = _mm256_loadu_pd(s->sums.i), q = _mm256_loadu_pd(s->sums.q);
        __m256d ii = _mm256_loadu_pd(s->sums.ii), qq = _mm256_loadu_pd(s->sums.qq);
        __m256d iq = _mm256_loadu_pd(s->sums.iq);
        for (; at + 4 <= pos+n; at += 4) {
            __m256d x, y;
            if (lanes) {
                __m128i pairs;
                memcpy(&pairs, lanes + 2*at, sizeof(pairs));
                x = _mm256_cvtepi32_pd(_mm_srai_epi32(_mm_slli_epi32(pairs, 16), 16));
                y = _mm256_cvtepi32_pd(_mm_srai_epi32(pairs, 16));
            } else {
                __m128 lo = _mm_loadu_ps(in + 2*at), hi = _mm_loadu_ps(in + 2*at+4);
                x = _mm256_cvtps_pd(_mm_shuffle_ps(lo, hi, _MM_SHUFFLE(2,0,2,0)));
                y = _mm256_cvtps_pd(_mm_shuffle_ps(lo, hi, _MM_SHUFFLE(3,1,3,1)));
            }
            i = _mm256_add_pd(i, x);
            q = _mm256_add_pd(q, y);
            ii = _mm256_add_pd(ii, _mm256_mul_pd(x, x));
            qq = _mm256_add_pd(qq, _mm256_mul_pd(y, y));
            iq = _mm256_add_pd(iq, _mm256_mul_pd(x, y));
            __m256d mi = _mm256_set1_pd(s->mean_i), mq = _mm256_set1_pd(s->mean_q);
            __m256d a = _mm256_sub_pd(x, mi), b = _mm256_sub_pd(y, mq);
            __m256d cross = _mm256_set1_pd(s->cross);
            x = _mm256_add_pd(mi, _mm256_add_pd(_mm256_mul_pd(_mm256_set1_pd(s->scale_i), a),
                                                _mm256_mul_pd(cross, b)));
            y = _mm256_add_pd(mq, _mm256_add_pd(_mm256_mul_pd(_mm256_set1_pd(s->scale_q), b),
                                                _mm256_mul_pd(cross, a)));
            if (lanes) {
                __m128i u = _mm256_cvtpd_epi32(x), v = _mm256_cvtpd_epi32(y);
                __m128i pairs = _mm_packs_epi32(_mm_unpacklo_epi32(u,v), _mm_unpackhi_epi32(u,v));
                memcpy(lanes + 2*at, &pairs, sizeof(pairs));
            } else {
                __m128 u = _mm256_cvtpd_ps(x), v = _mm256_cvtpd_ps(y);
                _mm_storeu_ps(out + 2*at, _mm_unpacklo_ps(u,v));
                _mm_storeu_ps(out + 2*at+4, _mm_unpackhi_ps(u,v));
            }
        }
        _mm256_storeu_pd(s->sums.i, i);
        _mm256_storeu_pd(s->sums.q, q);
        _mm256_storeu_pd(s->sums.ii, ii);
        _mm256_storeu_pd(s->sums.qq, qq);
        _mm256_storeu_pd(s->sums.iq, iq);
#endif
        for (; at < pos+n; ++at)
            balance_one(s, (s->count + at-pos) % IQ_MOMENTS, in, out, lanes, 2*at);
        pos += n;
        s->count += n;
        if (s->count == s->window) update_balance(s);
    }
}

void iq_balance_float(struct iq_balance *s, const float *in, float *out, size_t samples)
{
    balance(s, in, out, NULL, samples);
}

void iq_balance_cs16(struct iq_balance *s, int16_t *lanes, size_t samples)
{
    balance(s, NULL, NULL, lanes, samples);
}

void iq_dc_init(struct iq_dc *dc, double rate)
{
    /* Match the 65536-sample observation time at 2.4 Msps at all input rates. */
    double n = fmax(1, round(rate * (65536.0 / 2400000.0)));
    *dc = (struct iq_dc){.step = 1.0/n, .warmup = (unsigned)n};
}

static inline void track_dc(struct iq_dc *dc, double i, double q)
{
    /* Start with a cumulative mean, then track drift without frame-edge steps. */
    double step = dc->count < dc->warmup ? 1.0 / ++dc->count : dc->step;
    dc->i += step * (i - dc->i);
    dc->q += step * (q - dc->q);
}

void iq_dc_float(struct iq_dc *dc, const float *in, float *out, size_t samples)
{
    for (size_t k = 0; k < 2*samples; k += 2) {
        track_dc(dc, in[k], in[k+1]);
        out[k] = in[k] - dc->i;
        out[k+1] = in[k+1] - dc->q;
    }
}

enum { CHANNEL_MAX = 20000000 / 240000, CHANNEL_LANES = (2*CHANNEL_MAX + 7) & ~7 };
struct iq_channel {
    unsigned d, used;
    struct iq_dc dc;
    double omega;
    double complex phase, advance, overlap;
    float pending[2*CHANNEL_MAX];
    float re[2][CHANNEL_LANES], im[2][CHANNEL_LANES], step[CHANNEL_LANES];
};

size_t iq_channel_size(void) { return sizeof(struct iq_channel); }

int iq_channel_init(struct iq_channel *s, unsigned factor)
{
    if (!factor || factor > CHANNEL_MAX) return -1;
    *s = (struct iq_channel){.d = factor, .phase = 1};
    return 0;
}

/* Rotate once per output, folding the within-block oscillator into both
 * half windows. After warmup the DC tracker is linear with constant step a.
 * Relative to the incoming mean, sample k contributes r*x[k] now and
 * -a*r^j*x[k] at each later k+j (r = 1-a). Fold those terms into the taps
 * backwards, and retain the weights for the outgoing mean separately. */
static void channel_taps(struct iq_channel *s)
{
    unsigned d = s->d;
    double a = s->dc.count == s->dc.warmup ? s->dc.step : 0, r = 1-a;
    double complex tail[2] = {0};
    double scale = a;
    for (unsigned k = d; k-- > 0;) {
        double complex osc = cexp(I * (k*s->omega));
        for (unsigned h = 0; h < 2; ++h) {
            double angle = 2 * acos(-1) * (k+h*d) / (2*d-1);
            double complex w = osc * ((1-cos(angle)) / (2*d-1));
            double complex t = r * (w - tail[h]);
            s->re[h][2*k] = s->re[h][2*k+1] = creal(t);
            s->im[h][2*k] = -cimag(t);
            s->im[h][2*k+1] = cimag(t);
            tail[h] = a*w + r*tail[h];
        }
        s->step[2*k] = s->step[2*k+1] = scale;
        scale *= r;
    }
}

void iq_channel_tune(struct iq_channel *s, double radians, double dc_rate, int reset_dc)
{
    if (reset_dc) {
        if (dc_rate) iq_dc_init(&s->dc, dc_rate);
        else s->dc = (struct iq_dc){0};
    }
    s->omega = radians;
    s->advance = cexp(I * (s->d*radians));
    if (s->d > 1) channel_taps(s);
}

#ifdef __AVX2__
static inline void channel_sum(__m256 v, float out[2])
{
    __m128 pairs = _mm_add_ps(_mm256_castps256_ps128(v), _mm256_extractf128_ps(v, 1));
    pairs = _mm_add_ps(pairs, _mm_movehl_ps(pairs, pairs));
    memcpy(out, &pairs, 2*sizeof(float));
}
#endif

static inline void channel_block(struct iq_channel *s, const float *in, float *out)
{
    double complex y;
    if (s->d == 1) {
        if (s->dc.warmup) track_dc(&s->dc, in[0], in[1]);
        y = s->phase * ((in[0]-s->dc.i) + I*(in[1]-s->dc.q));
    } else {
        int warmup = s->dc.count < s->dc.warmup;
        float mi = s->dc.i, mq = s->dc.q;
        if (warmup) {
            iq_dc_float(&s->dc, in, s->pending, s->d);
            in = s->pending;
            mi = mq = 0;
        }
        float a[2], b[2], delta[2];
#ifdef __AVX2__
        __m256 va = _mm256_setzero_ps(), vb = va, vd = va;
        __m256 mean = _mm256_setr_ps(mi,mq,mi,mq,mi,mq,mi,mq);
        for (unsigned k = 0; k < 2*s->d; k += 8) {
            __m256 x;
            if (k+8 <= 2*s->d) {
                x = _mm256_loadu_ps(in+k);
            } else {
                __m256i mask = _mm256_cmpgt_epi32(_mm256_set1_epi32(2*s->d-k),
                                                  _mm256_setr_epi32(0,1,2,3,4,5,6,7));
                x = _mm256_maskload_ps(in+k, mask);
            }
            x = _mm256_sub_ps(x, mean);
            __m256 z = _mm256_permute_ps(x, _MM_SHUFFLE(2,3,0,1));
            va = _mm256_add_ps(va, _mm256_add_ps(_mm256_mul_ps(x, _mm256_loadu_ps(s->re[0]+k)),
                                                 _mm256_mul_ps(z, _mm256_loadu_ps(s->im[0]+k))));
            vb = _mm256_add_ps(vb, _mm256_add_ps(_mm256_mul_ps(x, _mm256_loadu_ps(s->re[1]+k)),
                                                 _mm256_mul_ps(z, _mm256_loadu_ps(s->im[1]+k))));
            vd = _mm256_add_ps(vd, _mm256_mul_ps(x, _mm256_loadu_ps(s->step+k)));
        }
        channel_sum(va, a);
        channel_sum(vb, b);
        channel_sum(vd, delta);
#else
        for (unsigned j = 0; j < 2; ++j) {
            a[j] = b[j] = delta[j] = 0;
            for (unsigned k = j; k < 2*s->d; k += 2) {
                float x = in[k] - (j ? mq : mi), z = in[k^1] - (j ? mi : mq);
                a[j] += x*s->re[0][k] + z*s->im[0][k];
                b[j] += x*s->re[1][k] + z*s->im[1][k];
                delta[j] += x*s->step[k];
            }
        }
#endif
        s->dc.i += delta[0];
        s->dc.q += delta[1];
        if (warmup && s->dc.count == s->dc.warmup) channel_taps(s);
        y = s->overlap + s->phase * (b[0] + I*b[1]);
        s->overlap = s->phase * (a[0] + I*a[1]);
    }
    out[0] = creal(y);
    out[1] = cimag(y);
    s->phase *= s->advance;
}

size_t iq_channel_process(struct iq_channel *s, const float *in, float *out, size_t samples)
{
    size_t written = 0;
    while (samples) {
        const float *block = in;
        size_t n = s->d;
        if (s->used || samples < n) {
            n -= s->used;
            if (n > samples) n = samples;
            memcpy(s->pending + 2*s->used, in, n * 2*sizeof(float));
            s->used += n;
            if (s->used < s->d) break;
            s->used = 0;
            block = s->pending;
        }
        channel_block(s, block, out + 2*written++);
        samples -= n;
        in += 2*n;
    }
    return written;
}

enum { WFM_TAPS = 49 };
struct iq_wfm {
    float channel[WFM_TAPS], audio[WFM_TAPS], deemph[WFM_TAPS];
    float i[WFM_TAPS], q[WFM_TAPS], mpx[WFM_TAPS], mono[WFM_TAPS];
    float prev_i, prev_q, prev_audio, scale;
    double step, pos;
    unsigned decim, count;
};

size_t iq_wfm_size(void) { return sizeof(struct iq_wfm); }

void iq_wfm_init(struct iq_wfm *s, const float *channel, const float *audio,
                 const float *deemph, size_t n, double step, unsigned decim, float scale)
{
    assert(n <= WFM_TAPS && step > 0);
    *s = (struct iq_wfm){.prev_i = 1, .step = step, .decim = decim, .scale = scale};
    memcpy(s->channel, channel, sizeof(s->channel));
    memcpy(s->audio, audio, sizeof(s->audio));
    memcpy(s->deemph, deemph, n*sizeof(float));
}

/* Transposed FIR: successive partial sums are independent SIMD lanes. */
static inline float wfm_fir(float *restrict tail, const float *restrict taps, float x)
{
    float y = tail[0] + taps[0]*x;
    for (unsigned j = 1; j < WFM_TAPS; ++j)
        tail[j-1] = tail[j] + taps[j]*x;
    return y;
}

size_t iq_wfm_process(struct iq_wfm *s, const float *in, float *out, size_t samples, double *power)
{
    size_t written = 0;
    double sum = 0;
    for (size_t k = 0; k < samples; ++k) {
        float i = wfm_fir(s->i, s->channel, in[2*k]);
        float q = wfm_fir(s->q, s->channel, in[2*k+1]);
        sum += i*i + q*q;
        float angle = atan2f(q*s->prev_i - i*s->prev_q, i*s->prev_i + q*s->prev_q);
        s->prev_i = i;
        s->prev_q = q;
        float x = wfm_fir(s->mpx, s->audio, angle*s->scale);
        if (s->decim) {
            /* Emit the first sample of each complete integer group. */
            if (!s->count) s->prev_audio = x;
            if (++s->count == s->decim) {
                out[written++] = wfm_fir(s->mono, s->deemph, s->prev_audio);
                s->count = 0;
            }
        } else {
            while (s->pos < 1) {
                float f = s->pos;
                out[written++] = wfm_fir(s->mono, s->deemph, (1-f)*s->prev_audio + f*x);
                s->pos += s->step;
            }
            s->pos -= 1;
            s->prev_audio = x;
        }
    }
    *power = samples ? sum/samples : 0;
    return written;
}

static inline int centered(int value, double mean, int limit)
{
    int v = value - (int)lrint(mean);
    return v < -limit ? -limit : v >= limit ? limit-1 : v;
}

void iq_dc_remove(struct iq_dc *dc, byte *lanes, size_t samples, int wide)
{
    for (size_t k = 0; k < samples; ++k, lanes += wide ? 4 : 2) {
        int i = lane(lanes, wide), q = lane(lanes + (wide ? 2 : 1), wide);
        track_dc(dc, i, q);
        if (wide) {
            uint16_t a = centered(i, dc->i, 2048), b = centered(q, dc->q, 2048);
            lanes[0] = a; lanes[1] = a >> 8;
            lanes[2] = b; lanes[3] = b >> 8;
        } else {
            lanes[0] = centered(i, dc->i, 128);
            lanes[1] = centered(q, dc->q, 128);
        }
    }
}

static void split_lanes(const byte *restrict in, int16_t *restrict i, int16_t *restrict q,
                        size_t count, int wide)
{
    if (!wide) {
        for (size_t k = 0; k < count; ++k) {
            i[k] = (int8_t)in[2*k];
            q[k] = (int8_t)in[2*k+1];
        }
        return;
    }
    size_t k = 0;
#ifdef __SSE2__
    for (; k + 8 <= count; k += 8) {
#ifdef __AVX2__
        __m256i x;
        memcpy(&x, in + 4*k, sizeof(x));
        const __m128i order = _mm_setr_epi8(0,1,4,5,8,9,12,13, 2,3,6,7,10,11,14,15);
        x = _mm256_shuffle_epi8(x, _mm256_broadcastsi128_si256(order));
        x = _mm256_permute4x64_epi64(x, _MM_SHUFFLE(3,1,2,0));
        __m128i vi = _mm256_castsi256_si128(x), vq = _mm256_extracti128_si256(x, 1);
#else
        __m128i a, b;
        memcpy(&a, in + 4*k, sizeof(a));
        memcpy(&b, in + 4*k + sizeof(a), sizeof(b));
        __m128i vi = _mm_packs_epi32(_mm_srai_epi32(_mm_slli_epi32(a, 16), 16),
                                     _mm_srai_epi32(_mm_slli_epi32(b, 16), 16));
        __m128i vq = _mm_packs_epi32(_mm_srai_epi32(a, 16), _mm_srai_epi32(b, 16));
#endif
        memcpy(i+k, &vi, sizeof(vi));
        memcpy(q+k, &vq, sizeof(vq));
    }
#endif
    for (; k < count; ++k) {
        i[k] = lane(in+4*k, 1);
        q[k] = lane(in+4*k+2, 1);
    }
}

static int16_t rounded_s16(int32_t acc, unsigned shift)
{
    /* Convert Q15 directly to left-aligned CS16, retaining fractional ADC bits. */
    int32_t v = (acc + (1 << (shift - 1))) >> shift;
    return v < INT16_MIN ? INT16_MIN : v > INT16_MAX ? INT16_MAX : (int16_t)v;
}

enum output_format { UC8, UC8_NEAREST, CS16, CF32 };

static inline void filter_outputs(const struct decimator *s, const int16_t *taps,
                                  const int16_t *in_i, const int16_t *in_q, unsigned n, unsigned average_shift,
                                  void *out, size_t at, enum output_format format, int wide)
{
    int32_t ai[FIR_BATCH], aq[FIR_BATCH];
    fir_iq(s, taps, in_i, in_q, n, ai, aq);
    for (unsigned j = 0; j < n; ++j, at += 2) {
        if (format == CF32) {
            float *dst = out;
            const float scale = (wide ? 1.f/2048 : 1.f/128) / (32768u << average_shift);
            dst[at] = ai[j] * scale;
            dst[at+1] = aq[j] * scale;
        } else if (format == CS16) {
            int16_t *dst = out;
            unsigned shift = (wide ? 11 : 7) + average_shift;
            dst[at] = rounded_s16(ai[j], shift);
            dst[at+1] = rounded_s16(aq[j], shift);
        } else {
            byte *dst = out;
            int32_t i = ai[j] >> average_shift, q = aq[j] >> average_shift;
            dst[at] = wide ? iq_cs8(rounded_s16(i, 11), format == UC8_NEAREST) ^ 128 : rounded_u8(i);
            dst[at+1] = wide ? iq_cs8(rounded_s16(q, 11), format == UC8_NEAREST) ^ 128 : rounded_u8(q);
        }
    }
}

static size_t decimate(struct decimator *s, const byte *restrict in, void *out,
                       size_t samples, int wide, enum output_format format)
{
    byte *u8 = out;
    int16_t *s16 = out;
    float *f32 = out;
    const unsigned stride = wide ? 2 : 1;
    const float scale = wide ? 1.f/2048 : 1.f/128;
    if (s->factor == 1) {
        if (format == CF32)
            for (size_t k = 0; k < 2*samples; ++k) f32[k] = (wide ? lane(in+2*k, 1) : (int8_t)in[k])*scale;
        else if (format == CS16)
            for (size_t k = 0; k < 2*samples; ++k) s16[k] = wide ? lane(in+2*k, 1)*16 : (int8_t)in[k]*256;
        else if (wide)
            for (size_t k = 0; k < 2*samples; ++k) u8[k] = iq_cs8(lane(in+2*k, 1)*16, format == UC8_NEAREST) ^ 128;
        else
            for (size_t k = 0; k < 2*samples; ++k) u8[k] = in[k] ^ 128;
        return 2*samples;
    }
    size_t written = 0;
    const unsigned h = s->history;
    int16_t *in_i = s->factor ? s->integer.in_i : s->rational.in_i;
    int16_t *in_q = s->factor ? s->integer.in_q : s->rational.in_q;
    while (samples) {
        unsigned count = samples > IQ_BLOCK ? IQ_BLOCK : (unsigned)samples;
        split_lanes(in, in_i+h, in_q+h, count, wide);
        unsigned p = s->phase;
        if (s->factor) {
            for (; p + (FIR_BATCH-1)*s->factor < count; p += FIR_BATCH*s->factor) {
                filter_outputs(s, s->integer.taps, in_i+p, in_q+p, FIR_BATCH, 0, out, written, format, wide);
                written += 2 * FIR_BATCH;
            }
            for (; p < count; p += s->factor) {
                filter_outputs(s, s->integer.taps, in_i+p, in_q+p, 1, 0, out, written, format, wide);
                written += 2;
            }
            s->phase = p - count;
        } else {
            /* p is the next output time in ticks of 1/up input samples. */
            const struct rational_fir *r = &s->rational;
            for (; p < count*r->up; p += r->down) {
                const int16_t *taps = r->taps + (p % r->up)*r->tap_stride;
                unsigned input = p / r->up;
                filter_outputs(s, taps, in_i+input, in_q+input, 1, r->average_shift, out, written, format, wide);
                written += 2;
            }
            s->phase = p - count*r->up;
        }
        memmove(in_i, in_i + count, h * sizeof(int16_t));
        memmove(in_q, in_q + count, h * sizeof(int16_t));
        samples -= count;
        in += 2*count*stride;
    }
    return written;
}

size_t iq_correct_to_u8_decim(struct decimator *s, struct iq_dc *dc, struct iq_balance *balance,
                              struct iq_spur *spur, byte *lanes, byte *out, size_t samples, int wide)
{
    if (spur) {
        iq_spur_apply(spur, lanes, samples, wide);
        wide = 1;
    }
    if (dc) iq_dc_remove(dc, lanes, samples, wide);
    if (!balance) return decimate(s, lanes, out, samples, wide, dc || spur ? UC8_NEAREST : UC8);
    int16_t *tmp = (int16_t *)out;
    size_t count = iq_to_cs16_decim(s, lanes, tmp, samples, wide);
    iq_balance_cs16(balance, tmp, count);
    for (size_t k = 0; k < 2*count; ++k) out[k] = iq_cs8(tmp[k], 1) ^ 128;
    return 2*count;
}

size_t iq_to_u8_decim(struct decimator *s, const byte *in, byte *out, size_t samples, int wide)
{
    return decimate(s, in, out, samples, wide, UC8);
}

size_t iq_to_float_decim(struct decimator *s, const byte *in, float *out, size_t samples, int wide)
{
    return decimate(s, in, out, samples, wide, CF32) * sizeof(float);
}

size_t iq_to_cs16_decim(struct decimator *s, const byte *in, int16_t *out, size_t samples, int wide)
{
    return decimate(s, in, out, samples, wide, CS16) / 2;
}
