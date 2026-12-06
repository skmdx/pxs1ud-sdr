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
void unpack_xor24(const uint8_t *input, uint8_t *output, size_t size);
void unpack_paired(const uint8_t *input, uint8_t *output, size_t size, int format);
#ifdef __cplusplus
}
#endif
