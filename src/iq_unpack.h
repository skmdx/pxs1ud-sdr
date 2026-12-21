/* SPDX-License-Identifier: Apache-2.0 OR MIT */
#pragma once
#include <stddef.h>
#include <stdint.h>

static inline uint32_t read_le32(const uint8_t *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

#ifdef __cplusplus
extern "C" {
#endif
enum wire_format { WIRE_OFFSET_PAIRED, WIRE_SIGNED_ROTATED, WIRE_XOR24_12BIT };
void unpack_xor24(const uint8_t *input, uint8_t *output, size_t size);
void unpack_paired(const uint8_t *input, uint8_t *output, size_t size, int format);

/* One heap-backed state per continuous native stream. Apply in place before
 * the FIR. Even for signed byte input, reserve four bytes per complex sample.
 * The result is always a pair of signed 12-bit lanes in little-endian words. */
struct iq_spur;
size_t iq_spur_size(void);
int iq_spur_init(struct iq_spur *s, double rate, double tuned_hz, unsigned bank_samples,
                 unsigned frame_banks, unsigned decim, double bus_clock_hz);
void iq_spur_apply(struct iq_spur *s, uint8_t *lanes, size_t samples, int wide);

/* One estimator per continuous stream, before any frequency translation. */
struct iq_dc {
    double i, q, step;
    unsigned count, warmup;
};
size_t iq_dc_size(void);
void iq_dc_init(struct iq_dc *dc, double rate);
void iq_dc_remove(struct iq_dc *dc, uint8_t *lanes, size_t samples, int wide);
void iq_dc_float(struct iq_dc *dc, const float *in, float *out, size_t samples);

/* One oscillator and overlapping 2*factor Hann window per audio channel.
 * Output capacity is ceil(samples/factor) complex samples. */
struct iq_channel;
size_t iq_channel_size(void);
int iq_channel_init(struct iq_channel *s, unsigned factor);
void iq_channel_tune(struct iq_channel *s, double radians, double dc_rate, int reset_dc);
size_t iq_channel_process(struct iq_channel *s, const float *in, float *out, size_t samples);

/* WFM at the channelizer output rate. Supply 49 channel and audio taps
 * and up to 49 de-emphasis taps, in causal order. */
struct iq_wfm;
size_t iq_wfm_size(void);
void iq_wfm_init(struct iq_wfm *s, const float *channel, const float *audio,
                 const float *deemph, size_t n, double step, unsigned decim, float scale);
size_t iq_wfm_process(struct iq_wfm *s, const float *in, float *out, size_t samples, double *power);

/* Estimate image leakage from the uncorrected output of the real FIR.
 * Use one state per uninterrupted stream, before frequency translation. */
enum { IQ_MOMENTS = 4 };
struct iq_moments {
    double i[IQ_MOMENTS], q[IQ_MOMENTS], ii[IQ_MOMENTS], qq[IQ_MOMENTS], iq[IQ_MOMENTS];
};
struct iq_balance {
    unsigned window, count;
    struct iq_moments sums;
    double mean_i, mean_q, scale_i, scale_q, cross;
};
size_t iq_balance_size(void);
void iq_balance_init(struct iq_balance *s, double rate);
void iq_balance_float(struct iq_balance *s, const float *in, float *out, size_t samples);
void iq_balance_cs16(struct iq_balance *s, int16_t *lanes, size_t samples);

/* Keeping only the high byte would reintroduce a negative half-LSB bias. */
static inline uint8_t iq_cs8(int16_t x, int round_nearest)
{
    if (!round_nearest) return (uint16_t)x >> 8;
    int v = (x + 128 - (x < 0)) >> 8;
    return (uint8_t)(v > 127 ? 127 : v);
}

enum { MAX_FACTOR = 10, IQ_MAX_UP = 64, IQ_MAX_DOWN = 128, FIR_HISTORY = 56 * IQ_MAX_DOWN,
       IQ_BLOCK = 1024, FIR_PAD = 15 };
struct rational_fir {
    unsigned up, down, tap_stride, average_shift;
    /* Each phase has at most 56*down/up + 1 taps and its own SIMD tail padding. */
    int16_t taps[FIR_HISTORY + IQ_MAX_UP * (1 + FIR_PAD)];
    int16_t in_i[FIR_HISTORY + IQ_BLOCK + FIR_PAD], in_q[FIR_HISTORY + IQ_BLOCK + FIR_PAD];
};
struct decimator {
    unsigned factor, history, phase, first_tap, last_tap;
    union {
        /* Preserve the allocation and layout used by legacy integer callers. */
        struct {
            int16_t taps[56 * MAX_FACTOR + 1 + FIR_PAD];
            int16_t in_i[56 * MAX_FACTOR + IQ_BLOCK + FIR_PAD], in_q[56 * MAX_FACTOR + IQ_BLOCK + FIR_PAD];
        } integer;
        struct rational_fir rational; /* factor == 0 */
    };
};
size_t iq_decimator_size(void);
void iq_decimator_init(struct decimator *s, unsigned factor);
/* Reduce a positive ratio in place and check it against the FIR storage bounds. */
int iq_decimator_ratio(unsigned *up, unsigned *down);
int iq_decimator_init_rational(struct decimator *s, unsigned up, unsigned down);
/* UC8 and float return bytes (IQDecimator ABI). CS16 returns complex samples. */
size_t iq_to_u8_decim(struct decimator *s, const uint8_t *in, uint8_t *out, size_t samples, int wide);
/* With balance enabled out must hold two aligned int16_t lanes per output
 * sample. The converter packs the final UC8 bytes into the same buffer. */
size_t iq_correct_to_u8_decim(struct decimator *s, struct iq_dc *dc, struct iq_balance *balance,
                              struct iq_spur *spur, uint8_t *lanes, uint8_t *out, size_t samples, int wide);
size_t iq_to_float_decim(struct decimator *s, const uint8_t *in, float *out, size_t samples, int wide);
size_t iq_to_cs16_decim(struct decimator *s, const uint8_t *in, int16_t *out, size_t samples, int wide);
#ifdef __cplusplus
}
#endif
