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
    assert(format == WIRE_OFFSET_PAIRED || format == WIRE_SIGNED_ROTATED);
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

/* Inputs are in [-2048, 2047] or [-128, 127]. For factors 2..10 the Q15
 * taps have L1 norm <= 68156. Every partial sum fits in int32_t, so
 * grouping adjacent products gives the same integer result as the scalar FIR. */
static inline void fir_iq(const struct decimator *s, unsigned p, unsigned outputs,
                          int32_t *ai, int32_t *aq)
{
    const int16_t *in_i = s->in_i + p, *in_q = s->in_q + p;
#ifdef __SSE2__
    fir_vec vi[FIR_BATCH] = {0}, vq[FIR_BATCH] = {0};
    for (size_t k = s->first_tap; k <= s->last_tap; k += sizeof(fir_vec)/sizeof(int16_t)) {
        fir_vec t = fir_load(s->taps + k);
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

enum output_format { UC8, CS16, CF32 };

static inline void filter_outputs(const struct decimator *s, unsigned p, unsigned n,
                                  void *out, size_t at, enum output_format format, int wide)
{
    int32_t ai[FIR_BATCH], aq[FIR_BATCH];
    fir_iq(s, p, n, ai, aq);
    for (unsigned j = 0; j < n; ++j, at += 2) {
        if (format == CF32) {
            float *dst = out;
            const float scale = (wide ? 1.f/2048 : 1.f/128) / 32768;
            dst[at] = ai[j] * scale;
            dst[at+1] = aq[j] * scale;
        } else if (format == CS16) {
            int16_t *dst = out;
            unsigned shift = wide ? 11 : 7;
            dst[at] = rounded_s16(ai[j], shift);
            dst[at+1] = rounded_s16(aq[j], shift);
        } else {
            byte *dst = out;
            dst[at] = wide ? (byte)(((unsigned)rounded_s16(ai[j], 11) >> 8) ^ 128u) : rounded_u8(ai[j]);
            dst[at+1] = wide ? (byte)(((unsigned)rounded_s16(aq[j], 11) >> 8) ^ 128u) : rounded_u8(aq[j]);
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
            for (size_t k = 0; k < 2*samples; ++k) f32[k] = lane(in+k*stride,wide)*scale;
        else if (format == CS16)
            for (size_t k = 0; k < 2*samples; ++k) s16[k] = lane(in+k*stride,wide)*(wide ? 16 : 256);
        else
            for (size_t k = 0; k < 2*samples; ++k) u8[k] = (byte)((wide ? lane(in+2*k, 1) >> 4 : (int8_t)in[k]) ^ 128);
        return 2*samples;
    }
    size_t written = 0;
    const unsigned h = s->history;
    while (samples) {
        unsigned count = samples > IQ_BLOCK ? IQ_BLOCK : (unsigned)samples;
        split_lanes(in, s->in_i+h, s->in_q+h, count, wide);
        unsigned p = s->phase;
        for (; p + (FIR_BATCH-1)*s->factor < count; p += FIR_BATCH*s->factor) {
            filter_outputs(s, p, FIR_BATCH, out, written, format, wide);
            written += 2 * FIR_BATCH;
        }
        for (; p < count; p += s->factor) {
            filter_outputs(s, p, 1, out, written, format, wide);
            written += 2;
        }
        s->phase = p - count;
        memmove(s->in_i, s->in_i + count, h * sizeof(int16_t));
        memmove(s->in_q, s->in_q + count, h * sizeof(int16_t));
        samples -= count;
        in += 2*count*stride;
    }
    return written;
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
