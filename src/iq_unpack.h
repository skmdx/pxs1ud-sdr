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
size_t iq_to_float_decim(struct decimator *s, const uint8_t *in, float *out, size_t samples, int wide);
size_t iq_to_cs16_decim(struct decimator *s, const uint8_t *in, int16_t *out, size_t samples, int wide);
#ifdef __cplusplus
}
#endif
