/* SPDX-License-Identifier: Apache-2.0 OR MIT */
#ifndef ISDBC_FFT_H
#define ISDBC_FFT_H
#include <math.h>

/* ---------- Minimal iterative radix-2 FFT (zero external dependency) ---------- */
typedef struct {
    float re, im;
} c32;

static void fft_c32(c32 *a, int n)
{
    for (int i = 1, j = 0; i < n; i++) {
        int bit = n >> 1;
        for (; j & bit; bit >>= 1)
            j ^= bit;
        j ^= bit;
        if (i < j) {
            c32 t = a[i];
            a[i] = a[j];
            a[j] = t;
        }
    }
    const double two_pi = 6.28318530717958647692;
    for (int len = 2; len <= n; len <<= 1) {
        double ang = -two_pi / (double)len;
        float wlen_re = (float)cos(ang);
        float wlen_im = (float)sin(ang);
        int half = len >> 1;
        for (int i = 0; i < n; i += len) {
            float wr = 1.0f, wi = 0.0f;
            for (int j = 0; j < half; j++) {
                c32 u = a[i + j];
                c32 v = a[i + j + half];
                float vr = v.re * wr - v.im * wi;
                float vi = v.re * wi + v.im * wr;
                a[i + j].re = u.re + vr;
                a[i + j].im = u.im + vi;
                a[i + j + half].re = u.re - vr;
                a[i + j + half].im = u.im - vi;
                float nwr = wr * wlen_re - wi * wlen_im;
                wi = wr * wlen_im + wi * wlen_re;
                wr = nwr;
            }
        }
    }
}
#endif
