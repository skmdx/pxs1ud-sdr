/* SPDX-License-Identifier: Apache-2.0 OR MIT */
/* Native hot paths. USB hosts and demodulator hosts can build independently. */
#define _POSIX_C_SOURCE 200809L
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <threads.h>

#ifdef BUILD_USB
#include <libusb.h>
#include <errno.h>
#include <poll.h>
#include <sys/uio.h>
#include <time.h>
enum { DEPTH = 16, MAX_PACKET = 65536, BATCH = 6 };
int usb_queue_depth(void) { return DEPTH; }
struct receiver {
    libusb_context *ctx;
    libusb_device_handle *handle;
    struct libusb_transfer *slots[DEPTH], *ready[DEPTH];
    unsigned char *dma[DEPTH];
    unsigned head, tail;
    int pending, closing, claimed;
};

static void LIBUSB_CALL completed(struct libusb_transfer *t)
{
    struct receiver *r = t->user_data;
    r->pending--;
    if (!r->closing)
        r->ready[r->tail++ % DEPTH] = t;
}

void usb_finish(struct receiver *r)
{
    if (!r)
        return;
    r->closing = 1;
    for (unsigned i = 0; i < DEPTH; i++)
        if (r->slots[i])
            libusb_cancel_transfer(r->slots[i]);
    while (r->pending)
        libusb_handle_events(r->ctx);
    for (unsigned i = 0; i < DEPTH; i++) {
        if (r->dma[i])
            libusb_dev_mem_free(r->handle, r->dma[i], MAX_PACKET);
        else if (r->slots[i])
            free(r->slots[i]->buffer);
        libusb_free_transfer(r->slots[i]);
    }
    if (r->claimed)
        libusb_release_interface(r->handle, 0);
    if (r->handle)
        libusb_close(r->handle);
    if (r->ctx)
        libusb_exit(r->ctx);
    free(r);
}

int usb_start(struct receiver **result)
{
    struct receiver *r = calloc(1, sizeof(*r));
    if (!r)
        return LIBUSB_ERROR_NO_MEM;
    int rc = libusb_init(&r->ctx);
    if (rc < 0)
        goto fail;
    libusb_device **list;
    ssize_t count = libusb_get_device_list(r->ctx, &list);
    if (count < 0) {
        rc = (int)count;
        goto fail;
    }
    rc = LIBUSB_ERROR_NO_DEVICE;
    for (ssize_t i = 0; i < count; i++) {
        struct libusb_device_descriptor d;
        if (libusb_get_device_descriptor(list[i], &d) || d.idVendor != 0x3275 || d.idProduct != 0x0080)
            continue;
        if (r->handle) {
            rc = LIBUSB_ERROR_BUSY;
            break;
        }
        if (libusb_get_max_packet_size(list[i], 0x81) != 512) {
            rc = LIBUSB_ERROR_NOT_SUPPORTED;
            break;
        }
        rc = libusb_open(list[i], &r->handle);
        if (rc < 0)
            break;
    }
    libusb_free_device_list(list, 1);
    if (rc < 0)
        goto fail;
    rc = libusb_claim_interface(r->handle, 0);
    if (rc < 0)
        goto fail;
    r->claimed = 1;
    for (unsigned i = 0; i < DEPTH; i++) {
        struct libusb_transfer *t = r->slots[i] = libusb_alloc_transfer(0);
        if (!t) {
            rc = LIBUSB_ERROR_NO_MEM;
            goto fail;
        }
        r->dma[i] = libusb_dev_mem_alloc(r->handle, MAX_PACKET);
        unsigned char *buf = r->dma[i] ? r->dma[i] : malloc(MAX_PACKET);
        if (!buf) { rc = LIBUSB_ERROR_NO_MEM; goto fail; }
        libusb_fill_bulk_transfer(t, r->handle, 0x81, buf, MAX_PACKET, completed, r, 0);
        rc = libusb_submit_transfer(t);
        if (rc < 0)
            goto fail;
        r->pending++;
    }
    *result = r;
    return 0;
fail:
    usb_finish(r);
    return rc;
}

int usb_send(struct receiver *r, unsigned char *data, int len)
{
    int sent;
    int rc = libusb_bulk_transfer(r->handle, 2, data, len, &sent, 1500);
    return rc < 0 ? rc : sent;
}

static int usb_next(struct receiver *r, int ms, struct libusb_transfer **out)
{
    struct timeval tv = {ms / 1000, (ms % 1000) * 1000};
    if (r->head == r->tail) {
        int rc = libusb_handle_events_timeout(r->ctx, &tv);
        if (rc < 0 && rc != LIBUSB_ERROR_INTERRUPTED)
            return rc;
        if (r->head == r->tail)
            return LIBUSB_ERROR_TIMEOUT;
    }
    struct libusb_transfer *t = r->ready[r->head++ % DEPTH];
    if (t->status != LIBUSB_TRANSFER_COMPLETED)
        return LIBUSB_ERROR_IO;
    *out = t;
    return 0;
}
static int usb_rearm(struct receiver *r, struct libusb_transfer *t)
{
    int rc = libusb_submit_transfer(t);
    if (rc < 0)
        return rc;
    r->pending++;
    return 0;
}

int usb_read(struct receiver *r, unsigned char *data, int ms)
{
    struct libusb_transfer *t;
    int rc = usb_next(r, ms, &t);
    if (rc < 0) return rc;
    int n = t->actual_length;
    memcpy(data, t->buffer, n);
    rc = usb_rearm(r, t);
    return rc < 0 ? rc : n;
}

static uint32_t usb_le32(const unsigned char *p)
{
    return p[0] | (uint32_t)p[1]<<8 | (uint32_t)p[2]<<16 | (uint32_t)p[3]<<24;
}

struct stream_plan {
    uint32_t id, hz, format, bank_bytes, frame_banks, banks, terminal_bytes, frame_ns;
    uint64_t received, frames;
    int write_error;
};

/* Python owns the control records. Hold each USB payload until both iovecs are
   consumed, including partial writes. A slow or dead client still drains USB. */
static int send_frames(int fd, struct iovec *vec, int count)
{
    for (int i = 0; i < count;) {
        ssize_t n = writev(fd, vec+i, count-i);
        if (n <= 0) {
            if (n < 0 && errno == EINTR) continue;
            if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
                struct pollfd wait = {.fd=fd, .events=POLLOUT};
                int ready;
                do { ready = poll(&wait, 1, 100); } while (ready < 0 && errno == EINTR);
                if (ready > 0) continue;
                return ready ? errno : ETIMEDOUT;
            }
            return n ? errno : EPIPE;
        }
        while (i < count && (size_t)n >= vec[i].iov_len)
            n -= (ssize_t)vec[i++].iov_len;
        if (i < count) {
            vec[i].iov_base = (char *)vec[i].iov_base + n;
            vec[i].iov_len -= (size_t)n;
        }
    }
    return 0;
}

int usb_forward(struct receiver *r, struct stream_plan *s, int fd,
                const char *full, const char *last, unsigned char *control, int ms)
{
    struct libusb_transfer *held[BATCH];
    struct iovec vec[2 * BATCH];
    int used = 0, vectors = 0, control_size = 0;
    while (used < BATCH) {
        struct libusb_transfer *t;
        int rc = usb_next(r, used ? 4 : ms, &t);
        if (rc == LIBUSB_ERROR_TIMEOUT) break;
        if (rc < 0) return rc;
        held[used++] = t;
        unsigned char *p = t->buffer;
        int n = t->actual_length;
        int len = n >= 8 ? p[4] + (p[5]<<8) : 0;
        unsigned flags = n >= 8 ? p[6] + (p[7]<<8) : 0;
        int offset = flags & 4 ? 512 + ((flags >> 8) & 3) : 8;
        if (len < 8 || offset + len - 8 > n)
            return LIBUSB_ERROR_OVERFLOW;
        unsigned tag = p[0] + (p[1]<<8);
        unsigned char *body = p + offset;
        if (tag != 693) {
            if (tag == 504 && len >= 12 && !memcmp(body, "BQS3", 4) &&
                (p[2] != 11 || p[3] != 0 || flags || (unsigned)len != 8 + s->terminal_bytes ||
                 usb_le32(body+4) != s->id))
                return LIBUSB_ERROR_OVERFLOW;
            memcpy(control, p, (size_t)n);
            control_size = n;
            break;
        }
        uint32_t count = s->frame_banks;
        if (s->banks && s->received + count > s->banks)
            count = (uint32_t)(s->banks - s->received);
        if (p[2] != 11 || p[3] != 1 || (flags & ~0x300u) != 5 || !count ||
            (uint64_t)len != 8 + 28 + (uint64_t)count*s->bank_bytes ||
            memcmp(body, "IQB3", 4) || usb_le32(body+4) != s->id ||
            ((uint64_t)usb_le32(body+12)<<32 | usb_le32(body+8)) != s->received+1 ||
            usb_le32(body+16) != count || usb_le32(body+20) != s->hz ||
            usb_le32(body+24) != s->format)
            return LIBUSB_ERROR_OVERFLOW;
        const char *header = count == s->frame_banks ? full : last;
        vec[vectors++] = (struct iovec){(void *)header, strlen(header)};
        vec[vectors++] = (struct iovec){body + 28, count * s->bank_bytes};
        s->received += count;
        s->frames++;
        if (s->banks && s->received == s->banks) break;
        /* The controller continues filling the other posted URBs. Reap a
           batch together instead of waking userspace for every completion. */
        if (used == 1 && fd >= 0 && r->head == r->tail &&
            (!s->banks || s->banks - s->received >= (BATCH - 1) * s->frame_banks)) {
            struct timespec wait = {0, (long)(BATCH - 1) * s->frame_ns};
            nanosleep(&wait, NULL);
        }
    }
    if (fd >= 0 && !s->write_error)
        s->write_error = send_frames(fd, vec, vectors);
    for (int i = 0; i < used; i++) {
        int rc = usb_rearm(r, held[i]);
        if (rc < 0) return rc;
    }
    return control_size;
}

/* The fourth power of symbol-spaced square QAM has a carrier line at 4*CFO.
 * Average both sampling phases over three blocks before selecting the line. */
#include <complex.h>
#include "isdbc_fft.h"
double usb_qam_offset(const void *iq, int samples, uint32_t rate_num, uint32_t rate_den, int lane_bytes)
{
    enum { N = 16384, BLOCKS = 3, TAPS = 97 };
    const double pi = 3.141592653589793, baud = 5274000.;
    if (!rate_den || rate_num < baud * rate_den) return NAN;
    const double fs = (double)rate_num / rate_den;
    const double required = ceil(N * BLOCKS * fs / baud) + TAPS + 2;
    if (samples < required || (lane_bytes != 1 && lane_bytes != 2)) return NAN;
    int length = (int)required - TAPS + 1;
    float complex *channel = malloc((size_t)length * sizeof(*channel));
    if (!channel) return NAN;
    size_t lanes = 2 * (size_t)required;
    float *input = malloc(lanes * sizeof(*input));
    if (!input) { free(channel); return NAN; }
    if (lane_bytes == 1) {
        const int8_t *p = iq;
        for (size_t k = 0; k < lanes; k++) input[k] = p[k];
    } else {
        const uint8_t *p = iq;
        for (size_t k = 0; k < lanes; k++, p += 2)
            input[k] = (int)((p[0] | p[1] << 8) ^ 0x8000) - 32768;
    }
    /* Select the wanted channel before symbol-rate interpolation and x^4.
       In particular a Nyquist-centred adjacent channel straddles both edges. */
    float taps[TAPS];
    double cutoff = 2750000. / fs;
    for (int k = 0; k < TAPS; k++) {
        int n = k - TAPS / 2;
        double a = 2 * pi * k / (TAPS - 1);
        taps[k] = (float)((n ? sin(2*pi*cutoff*n)/(pi*n) : 2*cutoff) *
                          (.42 - .5*cos(a) + .08*cos(2*a)));
    }
    double wanted_power = 0, input_power = 0;
    for (int j = 0; j < length; j++) {
        float re = 0, im = 0;
        for (int k = 0; k < TAPS; k++) {
            re += taps[k] * input[2*(j+k)];
            im += taps[k] * input[2*(j+k)+1];
        }
        channel[j] = re + I*im;
        wanted_power += re*re + im*im;
        input_power += input[2*j]*input[2*j] + input[2*j+1]*input[2*j+1];
    }
    free(input);
    if (wanted_power < .005 * input_power || !input_power) {
        free(channel);
        return NAN;
    }
    c32 *bins = malloc(N * sizeof(*bins));
    float *power = calloc(N, sizeof(*power));
    if (!bins || !power) {
        free(channel);
        free(bins);
        free(power);
        return NAN;
    }
    for (int segment = 0; segment < BLOCKS * 2; segment++) {
        for (int k = 0; k < N; k++) {
            double t = (N * (segment / 2) + k + .5 * (segment % 2)) * (fs / baud);
            int j = (int)t;
            float f = t - j;
            float complex a = channel[j], b = channel[j+1];
            float complex x = a + f * (b-a);
            x *= x;
            x = x*x * (float)(.5-.5*cos(6.283185307179586*k/(N-1)));
            bins[k] = (c32){crealf(x), cimagf(x)};
        }
        fft_c32(bins, N);
        for (int k = 0; k < N; k++)
            power[k] += bins[k].re*bins[k].re + bins[k].im*bins[k].im;
    }
    int peak = 0;
    double total = 0;
    for (int k = 0; k < N; k++) {
        total += power[k];
        if (power[k] > power[peak]) peak = k;
    }
    double hz = power[peak] * N > 75 * total ?
        (peak < N/2 ? peak : peak-N) * (5274000. / (4*N)) : NAN;
    free(channel);
    free(bins);
    free(power);
    return hz;
}
#else
#include <stdio.h>
#ifdef __AVX2__
#include "isdbc_xor24.h"
#endif
typedef uint8_t byte;
static uint32_t read_le32(const byte *p)
{
    return (uint32_t)p[0] | (uint32_t)p[1] << 8 | (uint32_t)p[2] << 16 | (uint32_t)p[3] << 24;
}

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

enum { MAX_FACTOR = 6, FIR_HISTORY = 56 * MAX_FACTOR, IQ_BLOCK = 1024 };
struct decimator {
    unsigned factor, history, phase;
    int16_t taps[FIR_HISTORY + 1];
    int16_t in_i[FIR_HISTORY + IQ_BLOCK], in_q[FIR_HISTORY + IQ_BLOCK];
};

size_t iq_decimator_size(void) { return sizeof(struct decimator); }

void iq_decimator_init(struct decimator *s, unsigned factor)
{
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
}

static byte rounded_u8(int acc)
{
    int v = (acc + (128 << 15) + 16384) / 32768;
    return v < 0 ? 0 : v > 255 ? 255 : (byte)v;
}

/* Zero history at tune time. Keep both history and output phase across USB frames. */
static int16_t lane(const byte *p, int wide)
{
    return wide ? (int16_t)((unsigned)p[0] | (unsigned)p[1]<<8) : (int8_t)*p;
}

static size_t decimate(struct decimator *s, const byte *restrict in, byte *u8,
                       float *f32, size_t samples, int wide)
{
    const unsigned stride = wide ? 2 : 1;
    const float scale = wide ? 1.f/2048 : 1.f/128;
    if (s->factor == 1) {
        if (f32)
            for (size_t k = 0; k < 2*samples; ++k) f32[k] = lane(in+k*stride,wide)*scale;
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
            int ai = 0, aq = 0;
            for (unsigned k = 0; k <= h; ++k) {
                ai += s->in_i[p+k] * s->taps[k];
                aq += s->in_q[p+k] * s->taps[k];
            }
            if (f32) {
                f32[written++] = ai*(scale/32768);
                f32[written++] = aq*(scale/32768);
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
    return decimate(s,in,out,NULL,samples,0);
}

size_t iq_to_float_decim(struct decimator *s, const byte *in, float *out, size_t samples, int wide)
{
    return decimate(s,in,NULL,out,samples,wide)*sizeof(float);
}

static byte exponents[510], logarithms[256], product[256][256];
static _Alignas(32) byte prbs[8][192];
struct remainder { uint64_t lo, hi; };
static struct remainder parity[8][256];
static byte inverse(byte x) { return exponents[255 - logarithms[x]]; }

/* Six-bit Annex C label for each constellation point and preceding quadrant. */
static byte diff_map[2][64][64];

static void init_tables(void)
{
    static const byte differential[4][4] = {{0, 1, 2, 3}, {2, 0, 3, 1}, {1, 3, 0, 2}, {3, 2, 1, 0}};
    for (int id = 0; id < 64; id++) {
        int i = id >> 3, q = id & 7;
        int quadrant = (i < 4) * 2 + (q < 4);
        for (int flip = 0; flip < 2; flip++) {
            int curr = quadrant ^ flip;
            int x = abs(2 * i - 7) / 2, y = abs(2 * q - 7) / 2;
            if (curr == 1 || curr == 2) {
                int tmp = x;
                x = y;
                y = tmp;
            }
            x ^= x >> 1;
            y ^= y >> 1;
            int low = (x & 1) | ((y & 1) << 1) | ((x & 2) << 1) | ((y & 2) << 2);
            for (int prev = 0; prev < 64; prev++) {
                int prior = (prev < 32) * 2 + ((prev & 7) < 4);
                diff_map[flip][prev][id] = (differential[prior ^ flip][curr] << 4) | low;
            }
        }
    }
    unsigned x = 1;
    for (int i = 0; i < 255; i++) {
        exponents[i] = exponents[i + 255] = x;
        logarithms[x] = i;
        x <<= 1;
        if (x & 256)
            x ^= 0x11d;
    }
    for (int i = 1; i < 256; i++)
        for (int j = 1; j < 256; j++)
            product[i][j] = exponents[logarithms[i] + logarithms[j]];
    byte gen[17] = {1};
    for (int i = 0; i < 16; i++)
        for (int j = i + 1; j > 0; j--)
            gen[j] ^= product[exponents[i]][gen[j - 1]];
    for (unsigned i = 0; i < 256; i++)
        for (unsigned j = 0; j < 8; j++) {
            parity[0][i].lo |= (uint64_t)product[i][gen[j + 1]] << (8 * j);
            parity[0][i].hi |= (uint64_t)product[i][gen[j + 9]] << (8 * j);
        }
    /* Contribution of a byte followed by k zero bytes in the RS register. */
    for (unsigned k = 1; k < 8; k++)
        for (unsigned i = 0; i < 256; i++) {
            struct remainder r = parity[k - 1][i], next = parity[0][(byte)r.lo];
            parity[k][i].lo = (r.lo >> 8 | r.hi << 56) ^ next.lo;
            parity[k][i].hi = (r.hi >> 8) ^ next.hi;
        }
    unsigned reg = 0xa9;
    for (int p = 0; p < 8; p++) {
        for (int j = p == 0 ? 1 : 0; j < 188; j++) {
            byte v = 0;
            for (int k = 0; k < 8; k++) {
                unsigned bit = ((reg >> 14) ^ (reg >> 13)) & 1;
                reg = (reg << 1 | bit) & 0x7fff;
                v = (v << 1) | bit;
            }
            if (j)
                prbs[p][j] = v;
        }
    }
}

/* Systematic shortened RS over GF(256), roots alpha^0 through alpha^15. */
static int clean_word(const byte *word)
{
    uint64_t lo = 0, hi = 0;
    /* Pad the first four bytes on the left with zero: 204 = 4 + 25*8. */
    for (unsigned k = 0; k < 4; k++) {
        struct remainder v = parity[3-k][word[k]];
        lo ^= v.lo;
        hi ^= v.hi;
    }
    for (unsigned i = 4; i < 204; i += 8) {
        uint64_t x = lo ^ (read_le32(word+i) | (uint64_t)read_le32(word+i+4) << 32);
        lo = hi;
        hi = 0;
        for (unsigned k = 0; k < 8; k++) {
            struct remainder v = parity[7-k][(byte)(x >> (8*k))];
            lo ^= v.lo;
            hi ^= v.hi;
        }
    }
    return !(lo | hi);
}

static int correct_word(byte *w)
{
    if (clean_word(w))
        return 0;
    byte s[16], locator[17] = {1}, last[17] = {1}, saved[17], prev = 1;
    for (int j = 0; j < 16; j++) {
        byte v = 0;
        for (int i = 0; i < 204; i++)
            v = product[exponents[j]][v] ^ w[i];
        s[j] = v;
    }
    int degree = 0, offset = 1;
    for (int n = 0; n < 16; n++) {
        byte discrepancy = s[n];
        for (int j = 1; j <= degree; j++)
            discrepancy ^= product[locator[j]][s[n - j]];
        if (!discrepancy) {
            offset++;
            continue;
        }
        memcpy(saved, locator, 17);
        byte scale = product[discrepancy][inverse(prev)];
        for (int j = 0; j + offset <= 16; j++)
            locator[j + offset] ^= product[scale][last[j]];
        if (2 * degree <= n) {
            degree = n + 1 - degree;
            memcpy(last, saved, 17);
            prev = discrepancy;
            offset = 1;
        } else
            offset++;
    }
    if (!degree || degree > 8)
        return -1;
    int pos[8], found = 0;
    byte matrix[8][9] = {{0}};
    for (int i = 0; i < 204; i++) {
        byte v = locator[degree], root = exponents[255 - (203 - i)];
        for (int j = degree - 1; j >= 0; j--)
            v = product[root][v] ^ locator[j];
        if (v)
            continue;
        if (found == degree)
            return -1;
        pos[found] = i;
        v = 1;
        for (int k = 0; k < degree; k++) {
            matrix[k][found] = v;
            v = product[v][exponents[203 - i]];
        }
        found++;
    }
    if (found != degree)
        return -1;
    for (int i = 0; i < degree; i++)
        matrix[i][degree] = s[i];
    for (int j = 0; j < degree; j++) {
        int k = j;
        while (k < degree && !matrix[k][j])
            k++;
        if (k == degree)
            return -1;
        for (int a = j; a <= degree; a++) {
            byte b = matrix[j][a];
            matrix[j][a] = matrix[k][a];
            matrix[k][a] = b;
        }
        byte scale = inverse(matrix[j][j]);
        for (int a = j; a <= degree; a++)
            matrix[j][a] = product[scale][matrix[j][a]];
        for (int i = 0; i < degree; i++)
            if (i != j) {
                byte f = matrix[i][j];
                for (int a = j; a <= degree; a++)
                    matrix[i][a] ^= product[f][matrix[j][a]];
            }
    }
    for (int i = 0; i < degree; i++)
        w[pos[i]] ^= matrix[i][degree];
    return clean_word(w) ? degree : -1;
}

enum { TRAIN = 16384 };
struct metrics {
    uint64_t symbols, words, clean, corrected, corrected_bytes, failed, valid_ts;
    uint64_t cc_checked, cc_errors, scrambled, pid_classes[8];
    double power, error;
};
struct decoder {
    struct metrics stats;
    byte training[TRAIN], delay[12][187], word[204], last_cc[8192], pmt[8192];
    uint64_t fingerprints[8192], packets;
    unsigned trained, locked, conjugate, skip_bits, skip_bytes, epoch, word_pos;
    unsigned delay_pos[12], acc, bits, bad_run;
    int prev;
    void *slot_ctx;
    byte *(*slot_buffer)(void *, const byte *);
    void (*deliver_slot)(void *, const byte *);
};

void *qam_create(void)
{
    static once_flag tables = ONCE_FLAG_INIT;
    call_once(&tables, init_tables);
    struct decoder *s = calloc(1, sizeof(*s));
    if (s) {
        s->prev = -1;
        memset(s->last_cc, 255, sizeof(s->last_cc));
    }
    return s;
}
/* TSMF assigns streams by physical slot, including undecodable packets. */
void *qam_create_slots(void *ctx, byte *(*buffer)(void *, const byte *),
                       void (*deliver)(void *, const byte *))
{
    struct decoder *s = qam_create();
    if (s) {
        s->slot_ctx = ctx;
        s->slot_buffer = buffer;
        s->deliver_slot = deliver;
    }
    return s;
}
void qam_destroy(struct decoder *s) { free(s); }
void qam_metrics(const struct decoder *s, struct metrics *out) { *out = s->stats; }
void qam_lose_lock(struct decoder *s)
{
    s->locked = 0;
    s->trained = 0;
}

static unsigned map_symbol(unsigned previous, unsigned current, int conjugate)
{
    return diff_map[conjugate][previous][current];
}

/* Serialize six-bit symbols MSB first. There are at most 7 carry bits. */
static int next_byte(unsigned value, unsigned *skip, unsigned *acc, unsigned *bits)
{
    unsigned drop = *skip > 6 ? 6 : *skip, n = 6 - drop;
    *skip -= drop;
    *acc = (*acc << n) | (value & ((1u << n) - 1));
    *bits += n;
    if (*bits < 8)
        return -1;
    *bits -= 8;
    int result = *acc >> *bits;
    *acc &= (1u << *bits) - 1;
    return result;
}

static int acquire(struct decoder *s)
{
    int best = 0, packets = 0;
    for (unsigned flip = 0; flip < 2; flip++) {
        byte symbols[TRAIN - 1];
        for (unsigned i = 1; i < TRAIN; i++)
            symbols[i - 1] = map_symbol(s->training[i - 1], s->training[i], flip);
        for (unsigned skip = 0; skip < 8; skip++) {
            int hits[204] = {0}, inversions[204][8] = {{0}};
            unsigned drop = skip, acc = 0, bits = 0, bytes = 0;
            for (unsigned i = 0; i < TRAIN - 1; i++) {
                int v = next_byte(symbols[i], &drop, &acc, &bits);
                if (v < 0)
                    continue;
                if (v == 0x47 || v == 0xb8) {
                    unsigned j = bytes % 204;
                    hits[j]++;
                    inversions[j][(bytes / 204) % 8] += v == 0xb8 ? 1 : -1;
                }
                bytes++;
            }
            packets = bytes / 204;
            for (unsigned j = 0; j < 204; j++)
                if (hits[j] > best) {
                    unsigned ep = 0;
                    for (unsigned k = 1; k < 8; k++)
                        if (inversions[j][k] > inversions[j][ep])
                            ep = k;
                    best = hits[j];
                    s->epoch = (8 - ep) % 8;
                    s->conjugate = flip;
                    s->skip_bytes = j;
                    s->skip_bits = skip;
                }
        }
    }
    return best >= packets * 0.75;
}

static int valid_ts_header(const byte *p)
{
    unsigned af = (p[3] >> 4) & 3, sc = p[3] >> 6;
    if (p[0] != 0x47 || (p[1] & 128) || !af || sc == 1)
        return 0;
    if ((af & 2) && (af == 2 ? p[4] != 183 : p[4] > 182))
        return 0;
    return 1;
}

static void count_ts_header(struct decoder *s, const byte *p)
{
    unsigned pid = (p[1] & 31) * 256 + p[2], af = (p[3] >> 4) & 3, sc = p[3] >> 6, cc = p[3] & 15;
    unsigned idx = 4 + ((af & 2) ? 1 + p[4] : 0);
    if (!pid && (af & 1) && !sc && (p[1] & 64) && idx < 188) {
        unsigned q = idx + 1 + p[idx];
        if (q + 12 <= 188 && !p[q]) {
            unsigned end = q + 3 + (p[q + 1] & 15) * 256 + p[q + 2];
            if (end <= 188)
                for (unsigned j = q + 8; j + 8 <= end; j += 4)
                    if (p[j] || p[j + 1])
                        s->pmt[(p[j + 2] & 31) * 256 + p[j + 3]] = 1;
        }
    }
    unsigned category = pid == 0      ? 0
                        : pid == 16   ? 1
                        : pid == 17   ? 2
                        : pid == 20   ? 3
                        : pid == 8190 ? 4
                        : pid == 8191 ? 5
                        : s->pmt[pid] ? 6
                                      : 7;
    s->stats.pid_classes[category]++;
    s->stats.scrambled += sc != 0;
    if (pid != 8191) {
        uint64_t hash = UINT64_C(14695981039346656037);
        for (unsigned i = 0; i < 188; i++)
            hash = (hash ^ p[i]) * UINT64_C(1099511628211);
        if (s->last_cc[pid] != 255 && !((af & 2) && p[4] && (p[5] & 128))) {
            s->stats.cc_checked++;
            unsigned expect = (s->last_cc[pid] + (af & 1)) % 16;
            if (cc != expect && !((af & 1) && cc == s->last_cc[pid] && hash == s->fingerprints[pid]))
                s->stats.cc_errors++;
        }
        s->last_cc[pid] = cc;
        s->fingerprints[pid] = hash;
    }
}

static size_t erased_packet(const struct decoder *s)
{
    if (s->deliver_slot) s->deliver_slot(s->slot_ctx, NULL);
    return 0;
}

static size_t finish_word(struct decoder *s, byte *out)
{
    /* A 204-byte word advances every convolutional branch by exactly
     * 17 bytes. Its delayed slice never wraps inside a word. */
    for (unsigned branch = 0; branch < 11; branch++) {
        unsigned k = s->delay_pos[branch];
        for (unsigned i = 0; i < 17; i++) {
            byte *v = &s->word[12 * i + branch];
            byte delayed = s->delay[branch][k + i];
            s->delay[branch][k + i] = *v;
            *v = delayed;
        }
        s->delay_pos[branch] = k + 17 == (11 - branch) * 17 ? 0 : k + 17;
    }
    s->word_pos = 0;
    if (s->packets++ < 11)
        return 0;
    s->stats.words++;
    unsigned ep = (s->packets - 12 + s->epoch) % 8;
    int fixed = correct_word(s->word);
    if (fixed < 0) {
        s->stats.failed++;
        if (++s->bad_run >= 64)
            qam_lose_lock(s);
        return erased_packet(s);
    }
    s->bad_run = 0;
    if (fixed) {
        s->stats.corrected++;
        s->stats.corrected_bytes += fixed;
    } else
        s->stats.clean++;
    byte hdr[5];
    for (unsigned j = 0; j < sizeof(hdr); j++)
        hdr[j] = s->word[j] ^ prbs[ep][j];
    if (!ep) hdr[0] ^= 255;
    if (!valid_ts_header(hdr))
        return erased_packet(s);
    s->stats.valid_ts++;
    if (s->slot_buffer) {
        out = s->slot_buffer(s->slot_ctx, hdr);
        if (!out) return erased_packet(s);
    }
    for (unsigned j = 0; j < 188; j++)
        out[j] = s->word[j] ^ prbs[ep][j];
    out[0] = hdr[0];
    if (s->deliver_slot) {
        s->deliver_slot(s->slot_ctx, out);
        return 0;
    }
    count_ts_header(s, out);
    return 188;
}

static size_t decode_symbol(struct decoder *s, int symbol, byte *out)
{
    int prev = s->prev;
    s->prev = symbol;
    if (prev < 0)
        return 0;
    int v = next_byte(map_symbol(prev, symbol, s->conjugate), &s->skip_bits, &s->acc, &s->bits);
    if (v < 0)
        return 0;
    if (s->skip_bytes) {
        s->skip_bytes--;
        return 0;
    }
    s->word[s->word_pos++] = v;
    return s->word_pos == 204 ? finish_word(s, out) : 0;
}

static inline size_t feed_decision(struct decoder *s, byte id, byte *out)
{
    if (s->locked)
        return decode_symbol(s, id, out);
    s->training[s->trained++] = id;
    if (s->trained != TRAIN)
        return 0;
    s->trained = 0;
    if (!acquire(s))
        return 0;
    s->locked = 1;
    s->prev = -1;
    s->acc = s->bits = s->word_pos = s->packets = s->bad_run = 0;
    memset(s->delay_pos, 0, sizeof(s->delay_pos));
    memset(s->last_cc, 255, sizeof(s->last_cc));
    size_t bytes = 0;
    for (unsigned j = 0; j < TRAIN; j++)
        bytes += decode_symbol(s, s->training[j], out + bytes);
    return bytes;
}

/* Both inputs need n + TRAIN + 204 bytes of output space for acquisition replay. */
size_t qam_decode_ids(struct decoder *s, const byte *ids, size_t n,
                      double power, double error, byte *out)
{
    size_t bytes = 0;
    for (size_t k = 0; k < n;) {
        size_t groups = (n - k) / 4;
        unsigned room = (204 - s->word_pos) / 3;
        if (groups > room)
            groups = room;
        if (!s->locked || s->prev < 0 || s->skip_bits || s->skip_bytes || !groups) {
            bytes += feed_decision(s, ids[k++], out + bytes);
            continue;
        }
        /* Four six-bit labels produce three whole bytes and preserve the
         * carry width, even if acquisition dropped an odd number of bits. */
        unsigned acc = s->acc, bits = s->bits, mask = (1u << bits) - 1;
        unsigned prev = s->prev;
        byte *dst = s->word + s->word_pos;
        for (size_t j = 0; j < groups; j++, k += 4, dst += 3) {
            unsigned a = ids[k], b = ids[k + 1], c = ids[k + 2], d = ids[k + 3];
            uint32_t packed = (acc << 24) | (map_symbol(prev, a, s->conjugate) << 18) |
                              (map_symbol(a, b, s->conjugate) << 12) |
                              (map_symbol(b, c, s->conjugate) << 6) | map_symbol(c, d, s->conjugate);
            unsigned v = packed >> bits;
            dst[0] = v >> 16;
            dst[1] = v >> 8;
            dst[2] = v;
            acc = packed & mask;
            prev = d;
        }
        s->acc = acc;
        s->prev = prev;
        s->word_pos += 3 * groups;
        if (s->word_pos == 204)
            bytes += finish_word(s, out + bytes);
    }
    s->stats.symbols += n;
    s->stats.power += power;
    s->stats.error += error;
    return bytes;
}

size_t qam_decode(struct decoder *s, const float *z, size_t n, byte *out)
{
    size_t bytes = 0;
    const float scale = sqrtf(42.f);
    for (size_t k = 0; k < n; k++) {
        float i = z[2 * k], q = z[2 * k + 1];
        int a = lrintf((i * scale + 7) * .5f), b = lrintf((q * scale + 7) * .5f);
        a = a < 0 ? 0 : a > 7 ? 7 : a;
        b = b < 0 ? 0 : b > 7 ? 7 : b;
        float x = (2 * a - 7) / scale, y = (2 * b - 7) / scale;
        s->stats.symbols++;
        s->stats.power += x * x + y * y;
        s->stats.error += (x - i) * (x - i) + (y - q) * (y - q);
        bytes += feed_decision(s, a * 8 + b, out + bytes);
    }
    return bytes;
}
#endif
