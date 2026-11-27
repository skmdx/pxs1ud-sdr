/* SPDX-License-Identifier: Apache-2.0 OR MIT */
/* Two four-sample XOR24 groups. The overlapping loads stay inside the 24 bytes. */
#ifndef ISDBC_XOR24_H
#define ISDBC_XOR24_H
#ifdef __AVX2__
#include <immintrin.h>
#include <stdint.h>

static inline __m256i xor24_eight(const uint8_t *p)
{
    __m128i first = _mm_loadu_si128((const __m128i *)p);
    __m128i last = _mm_srli_si128(_mm_loadu_si128((const __m128i *)(p + 8)), 4);
    __m256i w = _mm256_set_m128i(last, first);
    __m256i high = _mm256_and_si256(w, _mm256_set1_epi32(0xf000f000u));
    __m256i d = _mm256_srli_epi32(_mm256_shuffle_epi32(high, 0x00), 12) |
                _mm256_srli_epi32(_mm256_shuffle_epi32(high, 0x55), 8) |
                _mm256_srli_epi32(_mm256_shuffle_epi32(high, 0xaa), 4);
    return _mm256_blend_epi32(w, _mm256_setzero_si256(), 0x88) ^
           _mm256_sllv_epi32(d, _mm256_setr_epi32(12,8,4,0,12,8,4,0));
}
#endif
#endif
