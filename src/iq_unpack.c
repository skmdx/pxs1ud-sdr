/* SPDX-License-Identifier: Apache-2.0 OR MIT */
#include "iq_unpack.h"
#include "isdbc_xor24.h"
#include <assert.h>
#include <math.h>
#include <string.h>
#ifdef __SSE2__
#include <emmintrin.h>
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
    for (size_t i = 0; i < size; i += 4) {
        uint32_t w = read_le32(input + i);
        if (format == 3) w = (w >> 4) | (w << 28);
        if (format == 1) w ^= 0x80808080u;
        output[i] = w;
        output[i + 1] = w >> 16;
        output[i + 2] = w >> 8;
        output[i + 3] = w >> 24;
    }
}

size_t iq_decimator_size(void) { return sizeof(struct decimator); }

void iq_decimator_init(struct decimator *s, unsigned factor)
{
    assert(factor >= 1 && factor <= MAX_FACTOR);
    memset(s, 0, sizeof(*s));
    s->factor = factor;
    if (factor == 1) return;
    unsigned n = s->history = 56 * factor;
    const double pi = acos(-1), cutoff = 0.45 / factor;
    double coeff[FIR_HISTORY + 1], sum = 0;
    for (unsigned k = 0; k <= n; ++k) {
        int t = (int)k - (int)n / 2;
        double a = 2 * pi * k / n;
        double window = 0.42 - 0.5*cos(a) + 0.08*cos(2*a);
        coeff[k] = window * (t ? sin(2*pi*cutoff*t)/(pi*t) : 2*cutoff);
        sum += coeff[k];
    }
    int total = 0;
    for (unsigned k = 0; k <= n; ++k)
        total += (s->taps[k] = (int16_t)lround(32768 * coeff[k] / sum));
    s->taps[n/2] += 32768 - total;
    while (!s->taps[s->first_tap]) ++s->first_tap;
    s->last_tap = n;
    while (!s->taps[s->last_tap]) --s->last_tap;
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
#endif

/* Inputs are in [-2048, 2047] or [-128, 127]. For factors 2..6 the Q15
 * taps have L1 norm <= 68156. Every partial sum fits in int32_t, so
 * grouping adjacent products gives the same integer result as the scalar FIR. */
static inline void fir_iq(const struct decimator *s, unsigned p, int32_t *ai, int32_t *aq)
{
    const int16_t *in_i = s->in_i + p, *in_q = s->in_q + p;
#ifdef __SSE2__
    fir_vec vi = {0}, vq = {0};
    for (size_t k = s->first_tap; k <= s->last_tap; k += sizeof(fir_vec)/sizeof(int16_t)) {
        fir_vec t = fir_load(s->taps + k);
        vi = fir_add(vi, fir_madd(t, fir_load(in_i + k)));
        vq = fir_add(vq, fir_madd(t, fir_load(in_q + k)));
    }
    *ai = fir_sum(vi);
    *aq = fir_sum(vq);
#else
    int32_t i = 0, q = 0;
    for (unsigned k = s->first_tap; k <= s->last_tap; ++k) {
        i += in_i[k] * s->taps[k];
        q += in_q[k] * s->taps[k];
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

static int16_t rounded_s16(int32_t acc, unsigned shift)
{
    /* Convert Q15 directly to left-aligned CS16, retaining fractional ADC bits. */
    int32_t v = (acc + (1 << (shift - 1))) >> shift;
    return v < INT16_MIN ? INT16_MIN : v > INT16_MAX ? INT16_MAX : (int16_t)v;
}

enum output_format { UC8, CS16, CF32 };

static size_t decimate(struct decimator *s, const byte *restrict in, void *out,
                       size_t samples, int wide, enum output_format format)
{
    byte *u8 = out;
    int16_t *s16 = out;
    float *f32 = out;
    const unsigned stride = wide ? 2 : 1;
    const float scale = wide ? 1.f/2048 : 1.f/128;
    const unsigned shift = wide ? 11 : 7;
    if (s->factor == 1) {
        if (format == CF32)
            for (size_t k = 0; k < 2*samples; ++k) f32[k] = lane(in+k*stride,wide)*scale;
        else if (format == CS16)
            for (size_t k = 0; k < 2*samples; ++k) s16[k] = lane(in+k*stride,wide)*(wide ? 16 : 256);
        else
            for (size_t k = 0; k < 2*samples; ++k) u8[k] = in[k] ^ 128;
        return 2*samples;
    }
    size_t written = 0;
    const unsigned h = s->history;
    while (samples) {
        unsigned count = samples > IQ_BLOCK ? IQ_BLOCK : (unsigned)samples;
        for (unsigned k = 0; k < count; ++k) {
            s->in_i[h+k] = lane(in+2*k*stride,wide);
            s->in_q[h+k] = lane(in+(2*k+1)*stride,wide);
        }
        unsigned p = s->phase;
        for (; p < count; p += s->factor) {
            int32_t ai, aq;
            fir_iq(s, p, &ai, &aq);
            if (format == CF32) {
                f32[written++] = ai*(scale/32768);
                f32[written++] = aq*(scale/32768);
            } else if (format == CS16) {
                s16[written++] = rounded_s16(ai, shift);
                s16[written++] = rounded_s16(aq, shift);
            } else {
                u8[written++] = rounded_u8(ai);
                u8[written++] = rounded_u8(aq);
            }
        }
        s->phase = p - count;
        memmove(s->in_i, s->in_i + count, h * sizeof(int16_t));
        memmove(s->in_q, s->in_q + count, h * sizeof(int16_t));
        samples -= count;
        in += 2*count*stride;
    }
    return written;
}

size_t iq_to_u8_decim(struct decimator *s, const byte *in, byte *out, size_t samples)
{
    return decimate(s, in, out, samples, 0, UC8);
}

size_t iq_to_float_decim(struct decimator *s, const byte *in, float *out, size_t samples, int wide)
{
    return decimate(s, in, out, samples, wide, CF32) * sizeof(float);
}

size_t iq_to_cs16_decim(struct decimator *s, const byte *in, int16_t *out, size_t samples, int wide)
{
    return decimate(s, in, out, samples, wide, CS16) / 2;
}
