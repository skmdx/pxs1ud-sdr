/* SPDX-License-Identifier: Apache-2.0 OR MIT */
/* Standalone real-time ISDB-C (J.83 Annex C 64-QAM + TSMF) receiver for pxs1ud-rtl-tcp.
 * Connects to the native wire-I/Q endpoint, demodulates raw12, raw14, raw16, raw19,
 * or full12 (12 Msps, 12-bit), separates the requested TSMF TSID (JCTEA STD-007, PID 0x002F),
 * and writes 188B TS packets to stdout.
 */
#define _POSIX_C_SOURCE 200809L
#include <arpa/inet.h>
#include <ctype.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <math.h>
#include <netdb.h>
#include <poll.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/time.h>
#include <sys/types.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>
#if defined(__AVX2__) && defined(__FMA__)
#include "isdbc_xor24.h"  /* IWYU pragma: keep */
#endif

/* Shared J.83 Annex C core from isdbc_native.c (linked directly, single source of truth). */
struct qam_metrics_raw {
    uint64_t symbols, words, clean, corrected, corrected_bytes, failed, valid_ts;
    uint64_t cc_checked, cc_errors, scrambled, pid_classes[8];
    double power, error;
};
extern void unpack_xor24(const uint8_t *restrict input, uint8_t *restrict output, size_t size);
extern void unpack_paired(const uint8_t *restrict input, uint8_t *restrict output, size_t size, int format);
extern void *qam_create_slots(void *ctx, uint8_t *(*buffer)(void *, const uint8_t *),
                              void (*deliver)(void *, const uint8_t *));
extern void qam_destroy(void *s);
extern void qam_lose_lock(void *s);
extern void qam_metrics(const void *s, struct qam_metrics_raw *out);
extern size_t qam_decode_ids(void *s, const uint8_t *ids, size_t n,
                             double power, double error, uint8_t *out);

enum {
    SYMBOL_RATE = 5274000,
    RRC_ARMS = 128,
    RRC_PHASE_UNIT = 1u << 28,
    RRC_TAPS = 32,
    RRC_HALF = RRC_TAPS / 2,
    EQ_TAPS = 11,
    EQ_MID = EQ_TAPS / 2,
    CAL_FFT_N = 4096,
    CFO_FFT_N = 16384,
    IQ_IN_CHUNK = 16384,
    NCO_BLOCK = 32,
    DD_SETTLED = 8192,
    CLOCK_HANDOFF = 131072,
    OUT_BUF_PKTS = 256,
    OUT_RING_BYTES = (1u << 24) / 188 * 188, /* Keep card input packet-aligned across wrap. */
};

_Static_assert(ATOMIC_INT_LOCK_FREE == 2, "signal flag must be lock-free");
static atomic_int g_stop;
static volatile sig_atomic_t receiver_fd = -1;

static void on_signal(int sig)
{
    (void)sig;
    int saved_errno = errno;
    g_stop = 1;
    if (receiver_fd >= 0)
        shutdown(receiver_fd, SHUT_RDWR);
    errno = saved_errno;
}

static void close_receiver(int fd)
{
    receiver_fd = -1;
    if (fd >= 0)
        close(fd);
}

static double now_mono(void)
{
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

#include "isdbc_fft.h"

/* ---------- Buffered TCP reader for native wire-I/Q (:1235) ---------- */
typedef struct {
    int fd;
    uint8_t buf[262144];
    size_t pos, len;
} sock_reader;

static int sr_fill(sock_reader *r)
{
    r->pos = r->len = 0;
    while (!g_stop) {
        ssize_t n = read(r->fd, r->buf, sizeof(r->buf));
        if (n > 0) {
            r->len = (size_t)n;
            return 1;
        }
        if (n == 0)
            return 0;
        if (errno == EINTR)
            continue;
        return -1;
    }
    return 0;
}

static int sr_readline(sock_reader *r, char *out, size_t cap)
{
    size_t k = 0;
    while (k + 1 < cap && !g_stop) {
        if (r->pos == r->len) {
            int rc = sr_fill(r);
            if (rc <= 0)
                return rc;
        }
        const uint8_t *start = r->buf + r->pos;
        size_t bytes = r->len - r->pos;
        const uint8_t *end = memchr(start, '\n', bytes);
        if (end)
            bytes = (size_t)(end - start) + 1;
        if (bytes >= cap - k || memchr(start, 0, bytes))
            return -1;
        memcpy(out + k, start, bytes);
        k += bytes;
        r->pos += bytes;
        if (end) {
            out[k] = '\0';
            return (int)k;
        }
    }
    return -1;
}

static int sr_read_exact(sock_reader *r, uint8_t *dst, size_t n)
{
    size_t got = 0;
    while (got < n) {
        if (r->pos == r->len) {
            int rc = sr_fill(r);
            if (rc <= 0)
                return rc;
        }
        size_t take = r->len - r->pos;
        if (take > n - got)
            take = n - got;
        if (dst)
            memcpy(dst + got, r->buf + r->pos, take);
        r->pos += take;
        got += take;
    }
    return 1;
}

static int write_all(int fd, const void *buf, size_t n)
{
    const uint8_t *p = (const uint8_t *)buf;
    size_t sent = 0;
    while (sent < n) {
        ssize_t w = write(fd, p + sent, n - sent);
        if (w > 0) {
            sent += (size_t)w;
            continue;
        }
        if (w < 0 && errno == EINTR) {
            if (g_stop)
                return -1;
            continue;
        }
        return -1;
    }
    return 0;
}

static int connect_endpoint(const char *endpoint)
{
    if (!strcmp(endpoint, "auto")) {
        char user_sock[64];
        snprintf(user_sock, sizeof(user_sock), "/run/user/%lu/pxs1ud-iq.sock", (unsigned long)getuid());
        char xdg_sock[sizeof(((struct sockaddr_un *)0)->sun_path)];
        const char *runtime = getenv("XDG_RUNTIME_DIR");
        int xn = runtime && *runtime == '/'
                     ? snprintf(xdg_sock, sizeof(xdg_sock), "%s/pxs1ud-iq.sock", runtime)
                     : 0;
        const char *candidates[] = {
            (xn > 0 && (size_t)xn < sizeof(xdg_sock)) ? xdg_sock : NULL,
            "/run/pxs1ud/pxs1ud-iq.sock",
            user_sock,
        };
        for (size_t i = 0; i < sizeof(candidates) / sizeof(candidates[0]); i++) {
            if (!candidates[i])
                continue;
            int fd = connect_endpoint(candidates[i]);
            if (fd >= 0 || g_stop)
                return fd;
        }
        endpoint = "127.0.0.1:1235";
    }
    if (endpoint[0] == '/') {
        struct sockaddr_un addr = { .sun_family = AF_UNIX };
        if (strlen(endpoint) >= sizeof(addr.sun_path))
            return -1;
        strcpy(addr.sun_path, endpoint);
        int fd = socket(AF_UNIX, SOCK_STREAM, 0);
        if (fd < 0)
            return -1;
        receiver_fd = fd;
        struct timeval tv = {10, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        if (!g_stop && !connect(fd, (struct sockaddr *)&addr, sizeof(addr)))
            return fd;
        close_receiver(fd);
        return -1;
    }
    const char *colon = strrchr(endpoint, ':');
    if (!colon || colon == endpoint)
        return -1;
    char host[256];
    size_t hlen = (size_t)(colon - endpoint);
    if (hlen >= sizeof(host))
        return -1;
    memcpy(host, endpoint, hlen);
    host[hlen] = '\0';
    if (host[0] == '[' && hlen >= 2 && host[hlen - 1] == ']') {
        memmove(host, host + 1, hlen - 2);
        host[hlen - 2] = '\0';
    }
    const char *port = colon + 1;

    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof(hints));
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    if (getaddrinfo(host, port, &hints, &res) != 0)
        return -1;

    int fd = -1;
    for (struct addrinfo *ai = res; ai && !g_stop; ai = ai->ai_next) {
        fd = socket(ai->ai_family, ai->ai_socktype, ai->ai_protocol);
        if (fd < 0)
            continue;
        receiver_fd = fd;
        struct timeval tv = {10, 0};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
        if (!g_stop && connect(fd, ai->ai_addr, ai->ai_addrlen) == 0)
            break;
        close_receiver(fd);
        fd = -1;
    }
    freeaddrinfo(res);
    return fd;
}

/* The native server emits a flat JSON object of strings and nonnegative
 * integers. Parse one complete header before interpreting any payload bytes. */
enum wire_field { ID, HZ, RATE_NUM, RATE_DEN, FORMAT, BANKS, DECIM, SHIFT, LENGTH,
                  RECEIVED, OVERRUN, CODE, WIRE_FIELDS };
typedef struct {
    const char *event, *profile, *cause;
    long long value[WIRE_FIELDS];
} wire_header;

static char *skip_space(char *p)
{
    while (isspace((unsigned char)*p))
        p++;
    return p;
}

static char *wire_string(char **cursor)
{
    char *p = *cursor;
    if (*p++ != '"')
        return NULL;
    char *start = p;
    while ((unsigned char)*p >= 0x20 && *p != '"') {
        if (*p++ == '\\') {
            if (*p == 'u') {
                p++;
                for (int i = 0; i < 4; i++)
                    if (!isxdigit((unsigned char)*p++))
                        return NULL;
            } else if (!*p || !strchr("\"\\/bfnrt", *p++)) {
                return NULL;
            }
        }
    }
    if (*p != '"')
        return NULL;
    *p++ = '\0';
    *cursor = p;
    return start;
}

static bool parse_header(char *line, wire_header *h)
{
    static const char *const names[WIRE_FIELDS] = {
        "id", "hz", "rate_num", "rate_den", "format", "banks", "decim", "shift",
        "n", "received", "overrun", "code"
    };
    h->event = h->profile = h->cause = NULL;
    for (int i = 0; i < WIRE_FIELDS; i++)
        h->value[i] = -1;
    char *p = skip_space(line);
    if (*p++ != '{')
        return false;
    for (;;) {
        p = skip_space(p);
        char *key = wire_string(&p);
        p = skip_space(p);
        if (!key || *p++ != ':')
            return false;
        p = skip_space(p);
        if (*p == '"') {
            char *s = wire_string(&p);
            if (!s)
                return false;
            const char **field = !strcmp(key, "event") ? &h->event :
                                 !strcmp(key, "profile") ? &h->profile :
                                 !strcmp(key, "cause") ? &h->cause : NULL;
            if (field) {
                if (*field)
                    return false;
                *field = s;
            }
        } else {
            if (!isdigit((unsigned char)*p) || (*p == '0' && isdigit((unsigned char)p[1])))
                return false;
            errno = 0;
            long long n = strtoll(p, &p, 10);
            if (errno)
                return false;
            for (int i = 0; i < WIRE_FIELDS; i++) {
                if (!strcmp(key, names[i])) {
                    if (h->value[i] >= 0)
                        return false;
                    h->value[i] = n;
                    break;
                }
            }
        }
        p = skip_space(p);
        if (*p == '}')
            return h->event && !*skip_space(p + 1);
        if (*p++ != ',')
            return false;
    }
}

/* Public method-table prefixes in libaribb25.so.0, loaded only for --b25. */
typedef struct {
    void *private_data;
    void (*release)(void *);
    int (*init)(void *);
} bcas_card;

typedef struct { uint8_t *data; uint32_t size; } b25_buffer;

typedef struct {
    void *private_data;
    void (*release)(void *);
    int (*rounds)(void *, int32_t), (*strip)(void *, int32_t), (*emm)(void *, int32_t);
    int (*simd)(void *, int32_t);
    int32_t (*get_simd)(void *);
    int (*attach)(void *, bcas_card *), (*unit)(void *, int);
    int (*reset)(void *), (*flush)(void *);
    int (*put)(void *, b25_buffer *), (*get)(void *, b25_buffer *);
} b25_decoder;

typedef struct { void *lib; bcas_card *card; b25_decoder *decoder; } b25_session;

static void b25_close(b25_session *b)
{
    if (b->decoder) b->decoder->release(b->decoder);
    if (b->card) b->card->release(b->card);
    if (b->lib) dlclose(b->lib);
}

static bool b25_init(b25_session *b)
{
    b->lib = dlopen("libaribb25.so.0", RTLD_NOW | RTLD_LOCAL);
    if (!b->lib)
        return false;
    bcas_card *(*make_card)(void) = dlsym(b->lib, "create_b_cas_card");
    b25_decoder *(*make_decoder)(void) = dlsym(b->lib, "create_arib_std_b25");
    if (!make_card || !make_decoder || !(b->card = make_card()) ||
        b->card->init(b->card) < 0 || !(b->decoder = make_decoder()))
        return false;
    b25_decoder *d = b->decoder;
    return d->rounds(d, 4) >= 0 && d->strip(d, 1) >= 0 && d->emm(d, 0) >= 0 &&
           d->simd(d, 2) >= 0 && d->unit(d, 188) >= 0 && d->attach(d, b->card) >= 0;
}

/* ---------- TSMF (JCTEA STD-007, PID 0x002F) Demultiplexer + Async Out Ring ---------- */
typedef struct {
    uint16_t want_tsid; /* 0 = auto-select primary TS (or passthrough if non-TSMF) */
    bool seen_tsmf;
    bool passthrough;
    uint32_t pkts_before_tsmf;
    int target_rel;      /* 1..15 when TSMF matched, 0 otherwise */
    uint8_t slot_rel[52];
    int slot_pos;        /* 0..51 active frame slots, >=52 awaiting header */
    uint64_t frames_ok;
    uint64_t frames_crc_err;
    uint64_t pkts_emitted;
    uint64_t pkts_dropped;
    uint64_t ring_overflows;
    uint32_t crc_tab[256];
    uint8_t out_buf[OUT_BUF_PKTS * 188];
    size_t out_len;
    int out_fd;
    int out_flags;
    atomic_int write_err;
    uint8_t *ring;
    size_t r_head, r_tail;
    atomic_size_t r_used;
    uint64_t direct_bytes;
    bool decode_b25, direct_output;
    bool eof;
    pthread_mutex_t mu;
    pthread_cond_t cv;
    pthread_t writer_th;
} tsmf_demux;

static void write_batch(tsmf_demux *t, uint8_t *data, size_t size)
{
    while (size && !g_stop) {
        ssize_t n = write(t->out_fd, data, size);
        if (n > 0) {
            data += n;
            size -= (size_t)n;
            t->pkts_emitted += (size_t)n;
        } else if (n < 0 && (errno == EAGAIN || errno == EWOULDBLOCK)) {
            struct pollfd pfd = {.fd = t->out_fd, .events = POLLOUT};
            if (poll(&pfd, 1, 50) >= 0 || errno == EINTR) continue;
            t->write_err = errno;
            break;
        } else if (!n || errno != EINTR) {
            t->write_err = n ? errno : EIO;
            break;
        }
    }
}

/* Card transactions can block for hundreds of milliseconds on the first ECM.
   Keep all decoder and output-buffer ownership on the existing writer thread. */
static void decode_batch(tsmf_demux *t, b25_decoder *decoder, uint8_t *data, size_t size)
{
    b25_buffer in = {data, (uint32_t)size}, out = {0};
    int rc = size ? decoder->put(decoder, &in) : decoder->flush(decoder);
    if (rc < 0 || decoder->get(decoder, &out) < 0)
        t->write_err = EIO;
    else
        write_batch(t, out.data, out.size);
}

static void *tsmf_writer_main(void *arg)
{
    tsmf_demux *t = (tsmf_demux *)arg;
    b25_session card = {0};
    if (t->decode_b25 && !b25_init(&card)) {
        fprintf(stderr, "pxs1ud-isdbc: B25 library or card initialization failed\n");
        t->write_err = ENODEV;
    }
    while (!t->write_err && !g_stop) {
        pthread_mutex_lock(&t->mu);
        while (!t->r_used && !t->eof)
            pthread_cond_wait(&t->cv, &t->mu);
        size_t take = OUT_RING_BYTES - t->r_head;
        if (take > t->r_used)
            take = t->r_used;
        pthread_mutex_unlock(&t->mu);
        if (!take || t->write_err || g_stop)
            break;
        if (card.decoder)
            decode_batch(t, card.decoder, t->ring + t->r_head, take);
        else
            write_batch(t, t->ring + t->r_head, take);
        pthread_mutex_lock(&t->mu);
        t->r_head = (t->r_head + take) % OUT_RING_BYTES;
        t->r_used -= take;
        pthread_mutex_unlock(&t->mu);
    }
    if (card.decoder && !g_stop && !t->write_err)
        decode_batch(t, card.decoder, NULL, 0);
    b25_close(&card);
    return NULL;
}

static bool tsmf_init(tsmf_demux *t, uint16_t want_tsid, int out_fd, bool decode_b25)
{
    memset(t, 0, sizeof(*t));
    t->want_tsid = want_tsid;
    t->decode_b25 = decode_b25;
    struct stat st;
    if (fstat(out_fd, &st) < 0) return false;
    t->direct_output = !decode_b25 && (S_ISFIFO(st.st_mode) || S_ISSOCK(st.st_mode));
    t->slot_pos = 52;
    t->out_fd = out_fd;
    atomic_init(&t->write_err, 0);
    atomic_init(&t->r_used, 0);
    for (uint32_t i = 0; i < 256; i++) {
        uint32_t c = i << 24;
        for (int b = 0; b < 8; b++)
            c = (c & 0x80000000u) ? ((c << 1) ^ 0x04c11db7u) : (c << 1);
        t->crc_tab[i] = c;
    }
    t->ring = (uint8_t *)malloc(OUT_RING_BYTES);
    if (!t->ring)
        return false;
    if (pthread_mutex_init(&t->mu, NULL))
        goto free_ring;
    if (pthread_cond_init(&t->cv, NULL))
        goto destroy_mu;
    t->out_flags = fcntl(out_fd, F_GETFL);
    if (t->out_flags < 0 || fcntl(out_fd, F_SETFL, t->out_flags | O_NONBLOCK) < 0)
        goto destroy_cv;
    /* Deliver termination to the receiver so it wakes from a blocking read. */
    sigset_t block, old;
    sigemptyset(&block);
    sigaddset(&block, SIGINT);
    sigaddset(&block, SIGTERM);
    if (!pthread_sigmask(SIG_BLOCK, &block, &old)) {
        int err = pthread_create(&t->writer_th, NULL, tsmf_writer_main, t);
        pthread_sigmask(SIG_SETMASK, &old, NULL);
        if (!err)
            return true;
    }
    fcntl(out_fd, F_SETFL, t->out_flags);
destroy_cv:
    pthread_cond_destroy(&t->cv);
destroy_mu:
    pthread_mutex_destroy(&t->mu);
free_ring:
    free(t->ring);
    return false;
}

static uint32_t tsmf_crc32(const tsmf_demux *t, const uint8_t *data, size_t len)
{
    uint32_t crc = 0xffffffffu;
    for (size_t i = 0; i < len; i++)
        crc = (crc << 8) ^ t->crc_tab[((crc >> 24) ^ data[i]) & 0xffu];
    return crc;
}

static void tsmf_flush(tsmf_demux *t)
{
    uint8_t *data = t->out_buf;
    size_t n = t->out_len;
    t->out_len = 0;
    if (!n || t->write_err || g_stop) return;
    if (t->direct_output && !atomic_load(&t->r_used)) {
        ssize_t written;
        do { written = write(t->out_fd, data, n); } while (written < 0 && errno == EINTR && !g_stop);
        if (written > 0) {
            t->direct_bytes += (size_t)written;
            data += written;
            n -= (size_t)written;
        } else if (written == 0 || (errno != EAGAIN && errno != EWOULDBLOCK)) {
            t->write_err = written ? errno : EIO;
            return;
        }
    }
    if (!n) return;
    pthread_mutex_lock(&t->mu);
    size_t free_space = OUT_RING_BYTES - t->r_used;
    if (free_space >= n) {
        size_t first = OUT_RING_BYTES - t->r_tail;
        if (first > n) first = n;
        memcpy(t->ring + t->r_tail, data, first);
        if (n > first) memcpy(t->ring, data + first, n - first);
        t->r_tail = (t->r_tail + n) % OUT_RING_BYTES;
        t->r_used += n;
        pthread_cond_signal(&t->cv);
    } else {
        t->ring_overflows++;
        t->write_err = ENOBUFS;
    }
    pthread_mutex_unlock(&t->mu);
}

static void tsmf_close(tsmf_demux *t)
{
    tsmf_flush(t);
    pthread_mutex_lock(&t->mu);
    t->eof = true;
    pthread_cond_signal(&t->cv);
    pthread_mutex_unlock(&t->mu);
    pthread_join(t->writer_th, NULL);
    t->pkts_emitted = (t->pkts_emitted + t->direct_bytes) / 188;
    fcntl(t->out_fd, F_SETFL, t->out_flags);
    pthread_mutex_destroy(&t->mu);
    pthread_cond_destroy(&t->cv);
    free(t->ring);
    t->ring = NULL;
}

static void tsmf_emit_pkt(tsmf_demux *t)
{
    if (t->write_err)
        return;
    t->out_len += 188;
    if (t->out_len >= sizeof(t->out_buf))
        tsmf_flush(t);
}

static uint8_t *tsmf_slot_buffer(void *ctx, const uint8_t *hdr)
{
    tsmf_demux *t = ctx;
    bool inspect = !t->seen_tsmf || t->slot_pos >= 52 ||
           ((hdr[1] & 31) == 0 && hdr[2] == 0x2f) ||
           (t->target_rel && t->slot_rel[t->slot_pos] == t->target_rel);
    return inspect ? t->out_buf + t->out_len : NULL;
}

static void tsmf_feed(void *ctx, const uint8_t *pkt)
{
    tsmf_demux *t = ctx;
    if (!pkt) {
        /* A rejected RS word or TS header still occupies one physical slot. */
        if (t->slot_pos < 52)
            t->slot_pos++;
        t->pkts_dropped++;
        return;
    }
    uint16_t pid = (uint16_t)(((pkt[1] & 0x1fu) << 8) | pkt[2]);

    if (pid == 0x002fu && pkt[1] == 0 && (pkt[3] & 0xf0u) == 0x10) {
        uint16_t sync13 = (uint16_t)(((pkt[4] << 8) | pkt[5]) & 0x1fffu);
        if (sync13 == 0x1a86u || sync13 == 0x0579u) {
            if (tsmf_crc32(t, pkt + 4, 184) != 0) {
                t->frames_crc_err++;
                t->slot_pos = 52;
                return;
            }
            t->seen_tsmf = true;
            t->passthrough = false;
            t->frames_ok++;
            uint16_t status = (uint16_t)((pkt[7] << 8) | pkt[8]);
            int found = 0;
            int first_active = 0;
            for (int r = 1; r <= 15; r++) {
                if (!((status >> (16 - r)) & 1u))
                    continue;
                if (!first_active)
                    first_active = r;
                size_t o = 9 + (size_t)(r - 1) * 4;
                uint16_t tsid = (uint16_t)((pkt[o] << 8) | pkt[o + 1]);
                if (t->want_tsid && tsid == t->want_tsid) {
                    found = r;
                    break;
                }
            }
            t->target_rel = t->want_tsid ? found : first_active;
            for (int i = 0; i < 26; i++) {
                uint8_t b = pkt[73 + i];
                t->slot_rel[2 * i] = (b >> 4) & 0x0fu;
                t->slot_rel[2 * i + 1] = b & 0x0fu;
            }
            t->slot_pos = 0;
            return;
        }
    }

    if (t->seen_tsmf) {
        if (t->slot_pos < 52) {
            uint8_t rel = t->slot_rel[t->slot_pos++];
            if (t->target_rel > 0 && rel == (uint8_t)t->target_rel)
                tsmf_emit_pkt(t);
            else
                t->pkts_dropped++;
        } else {
            t->pkts_dropped++;
        }
        return;
    }

    /* Non-TSMF fallback when no TSID filter was requested. */
    if (!t->want_tsid && !t->passthrough && ++t->pkts_before_tsmf > 200)
        t->passthrough = true;
    if (t->passthrough)
        tsmf_emit_pkt(t);
}

/* ---------- Pure-C 64-QAM Demodulator (RRC + Gardner + Costas + 11-tap LMS) ---------- */
typedef struct {
    double fs;
    /* I/Q calibration */
    float dc_i, dc_q;
    float beta_re, beta_im;
    float inv_rms;
    /* NCO rotator */
    double cfo_hz;
    double nco_re, nco_im;
    double nco_angle, nco_step_re, nco_step_im;
    _Alignas(32) float nco_cos[NCO_BLOCK], nco_sin[NCO_BLOCK];
    /* Polyphase RRC filterbank (RRC_ARMS+1 arms x RRC_TAPS taps) */
    _Alignas(32) float rrc[RRC_ARMS + 1][RRC_TAPS];
    /* Sliding baseband buffer for polyphase timing */
    float *in_i, *in_q;
    size_t in_cap, in_len;
    /* Gardner timing loop */
    double nom_omega;   /* nominal samples per symbol = fs / SYMBOL_RATE */
    double omega;       /* tracked samples per symbol */
    double pos;         /* current fractional sample index in [in_i, in_q] */
    float prev_re, prev_im;
    struct timing_observation {
        unsigned block_pos, acquired_symbols;
        double power_cos, power_sin, acquired_samples;
    } clock;
    /* AGC, 11-tap complex equalizer and carrier tracking */
    float agc_gain;
    float eq_w_re[EQ_TAPS], eq_w_im[EQ_TAPS];
    float costas_cp, costas_sp;
    float costas_freq;
    float evm_ema;
    bool dd_mode;
    uint64_t sym_count, dd_start;
    /* J.83 Annex C core */
    void *qam;
    /* Scratch symbol & TS buffers */
    uint8_t decisions[IQ_IN_CHUNK];
    float strobe_re[EQ_TAPS - 1 + IQ_IN_CHUNK], strobe_im[EQ_TAPS - 1 + IQ_IN_CHUNK];
} demod_ctx;

static void build_rrc_bank(demod_ctx *d, double fs)
{
    const double alpha = 0.13;
    const double pi = 3.14159265358979323846;
    const double T = fs / (double)SYMBOL_RATE;
    const double mid = 0.5 * (double)(RRC_TAPS - 1);
    for (int arm = 0; arm <= RRC_ARMS; arm++) {
        double frac = (double)arm / (double)RRC_ARMS;
        double sum = 0.0;
        double tmp[RRC_TAPS];
        for (int k = 0; k < RRC_TAPS; k++) {
            double u = ((double)k - mid - frac) / T;
            double v;
            if (fabs(u) < 1e-8) {
                v = 1.0 - alpha + 4.0 * alpha / pi;
            } else {
                double d4 = 4.0 * alpha * u;
                double denom = 1.0 - d4 * d4;
                if (fabs(denom) < 1e-6) {
                    v = (alpha / sqrt(2.0)) *
                        ((1.0 + 2.0 / pi) * sin(pi / (4.0 * alpha)) +
                         (1.0 - 2.0 / pi) * cos(pi / (4.0 * alpha)));
                } else {
                    v = (sin(pi * u * (1.0 - alpha)) + d4 * cos(pi * u * (1.0 + alpha))) /
                        (pi * u * denom);
                }
            }
            tmp[k] = v;
            sum += v;
        }
        double inv = 1.0 / sum;
        for (int k = 0; k < RRC_TAPS; k++)
            d->rrc[arm][k] = (float)(tmp[k] * inv);
    }
}

static inline void eval_rrc(const demod_ctx *restrict d, double pos, float *out_re, float *out_im)
{
    int idx = (int)pos;
    int arm = (int)((pos - (double)idx) * (double)RRC_ARMS + 0.5);
    const float *restrict tap = d->rrc[arm];
    const float *restrict pi = d->in_i + (idx - RRC_HALF);
    const float *restrict pq = d->in_q + (idx - RRC_HALF);
    float r = 0.0f, q = 0.0f;
    for (int k = 0; k < RRC_TAPS; k++) {
        r += tap[k] * pi[k];
        q += tap[k] * pq[k];
    }
    *out_re = r;
    *out_im = q;
}

#if defined(__AVX2__) && defined(__FMA__)
/* Fixed point selects the two polyphase arms within one timing-loop block.
 * The clock accumulator and its feedback remain double precision. */
static inline void rrc_partial(const demod_ctx *d, uint64_t phase, __m128 *real, __m128 *imag)
{
    const unsigned arm_unit = RRC_PHASE_UNIT / RRC_ARMS;
    const unsigned fraction = phase % RRC_PHASE_UNIT;
    const float *tap = d->rrc[(fraction + arm_unit / 2) / arm_unit];
    int start = (int)(phase / RRC_PHASE_UNIT) - RRC_HALF;
    __m256 re = _mm256_setzero_ps(), im = _mm256_setzero_ps();
    for (int k = 0; k < RRC_TAPS; k += 8) {
        __m256 coeff = _mm256_loadu_ps(tap + k);
        re = _mm256_fmadd_ps(coeff, _mm256_loadu_ps(d->in_i + start + k), re);
        im = _mm256_fmadd_ps(coeff, _mm256_loadu_ps(d->in_q + start + k), im);
    }
    *real = _mm_add_ps(_mm256_castps256_ps128(re), _mm256_extractf128_ps(re, 1));
    *imag = _mm_add_ps(_mm256_castps256_ps128(im), _mm256_extractf128_ps(im, 1));
}

static inline void rrc_pair(const demod_ctx *d, uint64_t phase, uint64_t spacing, float iq[4])
{
    __m128 a, b, c, e;
    rrc_partial(d, phase, &a, &b);
    rrc_partial(d, phase + spacing, &c, &e);
    _MM_TRANSPOSE4_PS(a, b, c, e);
    _mm_storeu_ps(iq, (a + b) + (c + e));
}

#else
static inline void rrc_pair(const demod_ctx *d, uint64_t phase, uint64_t spacing, float iq[4])
{
    eval_rrc(d, (double)phase / RRC_PHASE_UNIT, &iq[0], &iq[1]);
    eval_rrc(d, (double)(phase + spacing) / RRC_PHASE_UNIT, &iq[2], &iq[3]);
}
#endif

/* After acquisition, estimate symbol phase from the first cyclic component
 * of matched-filter power. Only the observation window needs four phases. */
static inline void observe_symbol_clock(demod_ctx *d, uint64_t phase, uint64_t step, const float iq[4])
{
    float quarter[4], half[4], three_quarters[4];
    uint64_t q = step / 4;
    rrc_pair(d, phase + q, step, quarter);
    rrc_pair(d, phase + 2 * q, step, half);
    rrc_pair(d, phase + 3 * q, step, three_quarters);
    for (int j = 0; j < 4; j++) {
        d->clock.power_cos += iq[j] * iq[j] - half[j] * half[j];
        d->clock.power_sin += quarter[j] * quarter[j] - three_quarters[j] * three_quarters[j];
    }
}

static size_t track_symbol_clock(demod_ctx *d, double limit)
{
    enum { WINDOW = 256, PERIOD = 16384 };
    _Static_assert(WINDOW > 0 && WINDOW < PERIOD && !(WINDOW % 2) && !(PERIOD % 2),
                   "observation and coast intervals must hold complete symbol pairs");
    size_t count = 0;
    /* The furthest observation is the second strobe plus three quarters. */
    while (d->pos + 2.25 * d->omega < limit) {
        const double omega = d->omega;
        uint64_t phase = (uint64_t)((d->pos + .5 * omega) * RRC_PHASE_UNIT);
        const uint64_t step = (uint64_t)(omega * RRC_PHASE_UNIT + .5);
        bool measuring = d->clock.block_pos < WINDOW;
        unsigned boundary = measuring ? WINDOW : PERIOD;
        unsigned pairs = (boundary - d->clock.block_pos) / 2;
        unsigned available = (unsigned)ceil((limit - d->pos - 2.25 * omega) / (2 * omega));
        if (pairs > available)
            pairs = available;
        if (!pairs)
            break;
        for (unsigned i = 0; i < pairs; i++, phase += 2 * step) {
            float iq[4];
            rrc_pair(d, phase, step, iq);
            if (measuring)
                observe_symbol_clock(d, phase, step, iq);
            size_t k = EQ_TAPS - 1 + count;
            d->strobe_re[k] = iq[0];
            d->strobe_im[k] = iq[1];
            d->strobe_re[k + 1] = iq[2];
            d->strobe_im[k + 1] = iq[3];
            count += 2;
        }
        d->pos += 2 * pairs * omega;
        d->clock.block_pos += 2 * pairs;
        if (d->clock.block_pos == WINDOW) {
            double error = atan2(d->clock.power_sin, d->clock.power_cos) / 6.28318530717958647692;
            d->pos += .12 * omega * error;
            double next = omega * (1 + .012 * error / PERIOD);
            d->omega = fmin(d->nom_omega * 1.005, fmax(d->nom_omega * .995, next));
            d->clock.power_cos = d->clock.power_sin = 0;
        }
        if (d->clock.block_pos == PERIOD)
            d->clock.block_pos = 0;
    }
    if (count) {
        d->prev_re = d->strobe_re[EQ_TAPS - 2 + count];
        d->prev_im = d->strobe_im[EQ_TAPS - 2 + count];
    }
    return count;
}

static void demod_set_cfo(demod_ctx *d, double cfo_hz)
{
    d->cfo_hz = cfo_hz;
    double ang = -6.28318530717958647692 * cfo_hz / d->fs;
    d->nco_re = 1.0;
    d->nco_im = 0.0;
    d->nco_angle = ang;
    d->nco_step_re = cos(NCO_BLOCK * ang);
    d->nco_step_im = sin(NCO_BLOCK * ang);
    for (int k = 0; k < NCO_BLOCK; k++) {
        d->nco_cos[k] = (float)cos(k * ang);
        d->nco_sin[k] = (float)sin(k * ang);
    }
}

static void demod_reset_loops(demod_ctx *d)
{
    d->nom_omega = d->fs / (double)SYMBOL_RATE;
    d->omega = d->nom_omega;
    d->pos = (double)RRC_HALF;
    d->in_len = 0;
    d->prev_re = d->prev_im = 0.0f;
    d->agc_gain = 1.0f;
    memset(d->strobe_re, 0, (EQ_TAPS - 1) * sizeof(float));
    memset(d->strobe_im, 0, (EQ_TAPS - 1) * sizeof(float));
    memset(d->eq_w_re, 0, sizeof(d->eq_w_re));
    memset(d->eq_w_im, 0, sizeof(d->eq_w_im));
    d->eq_w_re[EQ_MID] = 1.0f;
    d->costas_cp = 1.0f;
    d->costas_sp = 0.0f;
    d->costas_freq = 0.0f;
    d->evm_ema = 0.25f;
    d->dd_mode = false;
    d->sym_count = 0;
}

static bool demod_init(demod_ctx *d, double fs, tsmf_demux *tsmf)
{
    memset(d, 0, sizeof(*d));
    d->fs = fs;
    d->in_cap = IQ_IN_CHUNK + RRC_TAPS + 256;
    d->in_i = (float *)calloc(d->in_cap, sizeof(float));
    d->in_q = (float *)calloc(d->in_cap, sizeof(float));
    d->qam = qam_create_slots(tsmf, tsmf_slot_buffer, tsmf_feed);
    if (!d->in_i || !d->in_q || !d->qam)
        return false;
    build_rrc_bank(d, fs);
    demod_reset_loops(d);
    return true;
}

static void demod_free(demod_ctx *d)
{
    free(d->in_i);
    free(d->in_q);
    if (d->qam)
        qam_destroy(d->qam);
}

/* Stage 1 + 2 Calibration:
 *  - DC removal + IQ imbalance compensation (beta) + RMS normalization
 *  - Coarse spectral template search (+/-600 kHz) to overcome stock LO offset
 *  - Fine 4th-power symbol-spaced FFT (16384 pts) for <20 Hz carrier acquisition
 */
static float coarse_hann[CAL_FFT_N], fine_hann[CFO_FFT_N];

static void make_hann(float *window, int n)
{
    double angle = 6.28318530717958647692 / (n - 1);
    double c = 1, s = 0, dc = cos(angle), ds = sin(angle);
    for (int i = 0; i < n; i++) {
        window[i] = (float)(.5 - .5*c);
        double next_c = c*dc - s*ds;
        s = s*dc + c*ds;
        c = next_c;
    }
}

static void calibration_windows(void)
{
    make_hann(coarse_hann, CAL_FFT_N);
    make_hann(fine_hann, CFO_FFT_N);
}

static bool demod_calibrate(demod_ctx *d, const float *raw_iq, size_t n_samples, double *out_p4_snr)
{
    if (n_samples < 120000)
        return false;

    double si = 0.0, sq = 0.0;
    for (size_t k = 0; k < n_samples; k++) {
        si += raw_iq[2 * k];
        sq += raw_iq[2 * k + 1];
    }
    d->dc_i = (float)(si / (double)n_samples);
    d->dc_q = (float)(sq / (double)n_samples);

    double pwr = 0.0, z2_re = 0.0, z2_im = 0.0;
    for (size_t k = 0; k < n_samples; k++) {
        double i = raw_iq[2 * k] - d->dc_i;
        double q = raw_iq[2 * k + 1] - d->dc_q;
        pwr += i * i + q * q;
        z2_re += i * i - q * q;
        z2_im += 2.0 * i * q;
    }
    if (pwr <= 0.0)
        return false;
    double rho_re = z2_re / pwr;
    double rho_im = z2_im / pwr;
    double rho_abs2 = rho_re * rho_re + rho_im * rho_im;
    double denom = 1.0 + sqrt(rho_abs2 < 1.0 ? 1.0 - rho_abs2 : 0.0);
    d->beta_re = (float)(rho_re / denom);
    d->beta_im = (float)(rho_im / denom);

    float *cal_i = (float *)malloc(n_samples * sizeof(float));
    float *cal_q = (float *)malloc(n_samples * sizeof(float));
    if (!cal_i || !cal_q) {
        free(cal_i);
        free(cal_q);
        return false;
    }
    double p2 = 0.0;
    for (size_t k = 0; k < n_samples; k++) {
        float i = raw_iq[2 * k] - d->dc_i;
        float q = raw_iq[2 * k + 1] - d->dc_q;
        /* z -= beta * conj(z) */
        float ci = i - (d->beta_re * i + d->beta_im * q);
        float cq = q - (d->beta_im * i - d->beta_re * q);
        cal_i[k] = ci;
        cal_q[k] = cq;
        p2 += (double)ci * ci + (double)cq * cq;
    }
    double rms = sqrt(p2 / (double)n_samples);
    if (rms <= 0.0) {
        free(cal_i);
        free(cal_q);
        return false;
    }
    d->inv_rms = (float)(1.0 / rms);
    for (size_t k = 0; k < n_samples; k++) {
        cal_i[k] *= d->inv_rms;
        cal_q[k] *= d->inv_rms;
    }

    /* Stage 1: Coarse carrier center via averaged 4096-pt PSD + channel/notch matched score. */
    c32 *fft_buf = (c32 *)malloc(CFO_FFT_N * sizeof(c32));
    double *psd = (double *)calloc(CAL_FFT_N, sizeof(double));
    if (!fft_buf || !psd) {
        free(cal_i);
        free(cal_q);
        free(fft_buf);
        free(psd);
        return false;
    }
    int n_blocks = (int)(n_samples / CAL_FFT_N);
    if (n_blocks > 32)
        n_blocks = 32;
    static pthread_once_t once = PTHREAD_ONCE_INIT;
    pthread_once(&once, calibration_windows);
    for (int b = 0; b < n_blocks; b++) {
        size_t off = (size_t)b * CAL_FFT_N;
        for (int k = 0; k < CAL_FFT_N; k++) {
            float w = coarse_hann[k];
            fft_buf[k].re = cal_i[off + (size_t)k] * w;
            fft_buf[k].im = cal_q[off + (size_t)k] * w;
        }
        fft_c32(fft_buf, CAL_FFT_N);
        for (int k = 0; k < CAL_FFT_N; k++)
            psd[k] += (double)fft_buf[k].re * fft_buf[k].re + (double)fft_buf[k].im * fft_buf[k].im;
    }
    /* Convert to log-PSD shifted so bin CAL_FFT_N/2 = 0 Hz. */
    double logp[CAL_FFT_N + 1] = {0};
    for (int k = 0; k < CAL_FFT_N; k++) {
        int src = (k + CAL_FFT_N / 2) & (CAL_FFT_N - 1);
        logp[k + 1] = logp[k] + log(psd[src] + 1e-12);
    }
    double bin_hz = d->fs / (double)CAL_FFT_N;
    int max_shift_bins = (int)(650000.0 / bin_hz);
    int in_half = (int)(2550000.0 / bin_hz);
    int notch_lo = (int)(2850000.0 / bin_hz);
    int notch_hi = (int)(3150000.0 / bin_hz);
    double best_score = -1e30;
    int best_shift = 0;
    for (int sh = -max_shift_bins; sh <= max_shift_bins; sh++) {
        int c = CAL_FFT_N / 2 + sh;
        double in_sum = logp[c + in_half + 1] - logp[c - in_half];
        double edge_sum = (logp[c + notch_hi + 1] - logp[c + notch_lo]) +
                          (logp[c - notch_lo + 1] - logp[c - notch_hi]);
        double score = in_sum / (double)(2 * in_half + 1) -
                       edge_sum / (double)(2 * (notch_hi - notch_lo + 1));
        if (score > best_score) {
            best_score = score;
            best_shift = sh;
        }
    }
    double cfo_coarse = (double)best_shift * bin_hz;

    /* Stage 2: Rotate by -cfo_coarse, run RRC + Gardner timing to collect 16384 symbols,
     * then run 4th-power FFT for fine CFO (< 20 Hz). */
    double step_ang = -6.28318530717958647692 * cfo_coarse / d->fs;
    double nre = 1.0, nim = 0.0, sre = cos(step_ang), sim = sin(step_ang);
    const int skip_syms = 2000;
    /* Includes the maximum Gardner increment and the matched-filter lookahead. */
    size_t fine_samples = (size_t)ceil((skip_syms + CFO_FFT_N) *
                           (1.005 * d->fs / SYMBOL_RATE + .008)) + RRC_TAPS + 4;
    if (fine_samples > n_samples) fine_samples = n_samples;
    for (size_t k = 0; k < fine_samples; k++) {
        float xi = cal_i[k], xq = cal_q[k];
        cal_i[k] = (float)(xi * nre - xq * nim);
        cal_q[k] = (float)(xi * nim + xq * nre);
        double t = nre * sre - nim * sim;
        nim = nre * sim + nim * sre;
        nre = t;
        if ((k & 1023u) == 0u) {
            double inv = 1.0 / sqrt(nre * nre + nim * nim);
            nre *= inv;
            nim *= inv;
        }
    }

    /* Temporarily point d->in_i/in_q at cal_i/cal_q to run RRC+Gardner training. */
    float *save_i = d->in_i, *save_q = d->in_q;
    d->in_i = cal_i;
    d->in_q = cal_q;
    double omega = d->fs / (double)SYMBOL_RATE;
    double om_min = omega * 0.995, om_max = omega * 1.005;
    double pos = (double)RRC_HALF;
    float prev_re = 0.0f, prev_im = 0.0f, mid_re = 0.0f, mid_im = 0.0f;
    int half_phase = 0;
    int sym_idx = 0;
    double sym_pwr = 0.0;
    while (pos + (double)RRC_HALF + 2.0 < (double)fine_samples && sym_idx < skip_syms + CFO_FFT_N) {
        float yre, yim;
        eval_rrc(d, pos, &yre, &yim);
        if (half_phase == 0) {
            mid_re = yre;
            mid_im = yim;
            pos += 0.5 * omega;
            half_phase = 1;
        } else {
            float err = (prev_re - yre) * mid_re + (prev_im - yim) * mid_im;
            if (err > 1.5f) err = 1.5f;
            if (err < -1.5f) err = -1.5f;
            omega += 0.000015 * (double)err;
            if (omega < om_min) omega = om_min;
            if (omega > om_max) omega = om_max;
            pos += 0.5 * omega + 0.005 * (double)err;
            prev_re = yre;
            prev_im = yim;
            half_phase = 0;
            if (sym_idx >= skip_syms) {
                int k = sym_idx - skip_syms;
                float w = fine_hann[k];
                /* y^4 */
                float r2 = yre * yre - yim * yim;
                float i2 = 2.0f * yre * yim;
                fft_buf[k].re = (r2 * r2 - i2 * i2) * w;
                fft_buf[k].im = (2.0f * r2 * i2) * w;
                sym_pwr += (double)yre * yre + (double)yim * yim;
            }
            sym_idx++;
        }
    }
    d->in_i = save_i;
    d->in_q = save_q;
    free(cal_i);
    free(cal_q);
    free(psd);

    if (sym_idx < skip_syms + CFO_FFT_N || sym_pwr <= 0.0) {
        free(fft_buf);
        return false;
    }

    fft_c32(fft_buf, CFO_FFT_N);
    double total = 0.0, best_p = 0.0;
    int peak = 0;
    for (int k = 0; k < CFO_FFT_N; k++) {
        double p = (double)fft_buf[k].re * fft_buf[k].re + (double)fft_buf[k].im * fft_buf[k].im;
        total += p;
        if (p > best_p) {
            best_p = p;
            peak = k;
        }
    }
    double p4_snr = best_p / (total / (double)CFO_FFT_N + 1e-30);
    if (out_p4_snr)
        *out_p4_snr = p4_snr;

    int pm = (peak - 1 + CFO_FFT_N) & (CFO_FFT_N - 1);
    int pp = (peak + 1) & (CFO_FFT_N - 1);
    double la = log((double)fft_buf[pm].re * fft_buf[pm].re + (double)fft_buf[pm].im * fft_buf[pm].im + 1e-30);
    double lb = log(best_p + 1e-30);
    double lc = log((double)fft_buf[pp].re * fft_buf[pp].re + (double)fft_buf[pp].im * fft_buf[pp].im + 1e-30);
    double denom_p = la - 2.0 * lb + lc;
    double frac = denom_p ? 0.5 * (la - lc) / denom_p : 0.0;
    double signed_bin = (peak < CFO_FFT_N / 2 ? (double)peak : (double)(peak - CFO_FFT_N)) + frac;
    double cfo_fine = signed_bin * ((double)SYMBOL_RATE / (4.0 * (double)CFO_FFT_N));
    free(fft_buf);

    if (p4_snr < 40.0)
        return false;

    demod_reset_loops(d);
    demod_set_cfo(d, cfo_coarse + cfo_fine);
    d->agc_gain = (float)(1.0 / sqrt(sym_pwr / (double)CFO_FFT_N));
    return true;
}

static void emit_decisions(demod_ctx *d, size_t n, double power, double error)
{
    uint8_t packet[188];
    qam_decode_ids(d->qam, d->decisions, n, power, error, packet);
}

static inline float clampf(float x, float low, float high)
{
    return x < low ? low : x > high ? high : x;
}

#if defined(__AVX2__) && defined(__FMA__)
static inline __m256i qam_axis(__m256 x)
{
    __m256 index = x * (sqrtf(42.f) * .5f) + 4.f;
    return _mm256_cvttps_epi32(_mm256_min_ps(_mm256_set1_ps(7.f), _mm256_max_ps(_mm256_setzero_ps(), index)));
}

/* Locked symbols share a carrier phase. Slice them once and accumulate the
 * same power, error and phase detector values used by the scalar loop. */
static inline float sum8(__m256 x)
{
    __m128 s = _mm_add_ps(_mm256_castps256_ps128(x), _mm256_extractf128_ps(x, 1));
    s += _mm_movehl_ps(s, s);
    return _mm_cvtss_f32(_mm_add_ss(s, _mm_shuffle_ps(s,s,0x55)));
}
static inline void decide_eight(__m256 re, __m256 im, float cp, float sp, uint8_t *ids,
                                float *det, __m256 *power, __m256 *error, float *grad_r, float *grad_i)
{
    __m256 x = re * cp + im * sp, y = im * cp - re * sp;
    __m256i a = qam_axis(x), b = qam_axis(y);
    __m256i labels = _mm256_or_si256(_mm256_slli_epi32(a, 3), b);
    __m128i words = _mm_packus_epi32(_mm256_castsi256_si128(labels), _mm256_extracti128_si256(labels, 1));
    _mm_storel_epi64((__m128i *)ids, _mm_packus_epi16(words, words));

    const float unit = 1.f / sqrtf(42.f);
    __m256 sx = (_mm256_cvtepi32_ps(a) * 2.f - 7.f) * unit;
    __m256 sy = (_mm256_cvtepi32_ps(b) * 2.f - 7.f) * unit;
    __m256 dx = sx - x, dy = sy - y;
    __m256 phase = _mm256_max_ps(_mm256_set1_ps(-1.f), _mm256_min_ps(_mm256_set1_ps(1.f), y * sx - x * sy));
    *error = dx * dx + dy * dy;
    *power = sx * sx + sy * sy;
    *det = sum8(phase);
    *grad_r = dx[7] * .00035f;
    *grad_i = dy[7] * .00035f;
}
static inline void equalize_vectors(const demod_ctx *d, const float *re, const float *im,
                                    __m256 *yr, __m256 *yi, int groups)
{
    __m256 rr[2] = {0}, ii[2] = {0}, ri[2] = {0}, ir[2] = {0};
    for (int k = 0; k < EQ_TAPS; k++) {
        __m256 wr = _mm256_set1_ps(d->eq_w_re[k]), wi = _mm256_set1_ps(d->eq_w_im[k]);
        for (int g = 0; g < groups; g++) {
            __m256 x = _mm256_loadu_ps(re + 8*g - k), y = _mm256_loadu_ps(im + 8*g - k);
            rr[g] = _mm256_fmadd_ps(wr, x, rr[g]);
            ii[g] = _mm256_fmadd_ps(wi, y, ii[g]);
            ri[g] = _mm256_fmadd_ps(wr, y, ri[g]);
            ir[g] = _mm256_fmadd_ps(wi, x, ir[g]);
        }
    }
    for (int g = 0; g < groups; g++) {
        yr[g] = rr[g] - ii[g];
        yi[g] = ri[g] + ir[g];
    }
}
#endif
static inline void equalize(const demod_ctx *d, const float *re, const float *im,
                            float *yr, float *yi, int n)
{
    for (int k = 0; k < EQ_TAPS; k++) {
        float wr = d->eq_w_re[k], wi = d->eq_w_im[k];
        for (int i = 0; i < n; i++) {
            yr[i] += wr * re[i - k] - wi * im[i - k];
            yi[i] += wr * im[i - k] + wi * re[i - k];
        }
    }
}

static inline void apply_agc(demod_ctx *d, float *re, float *im, int n)
{
    float energy = 0;
#if defined(__AVX2__) && defined(__FMA__)
    if (!(n % 8)) {
        __m256 acc = _mm256_setzero_ps();
        for (int i = 0; i < n; i += 8) {
            __m256 x = _mm256_loadu_ps(re+i) * d->agc_gain, y = _mm256_loadu_ps(im+i) * d->agc_gain;
            _mm256_storeu_ps(re+i, x);
            _mm256_storeu_ps(im+i, y);
            acc += x*x + y*y;
        }
        energy = sum8(acc);
    } else
#endif
    for (int i = 0; i < n; i++) {
        re[i] *= d->agc_gain;
        im[i] *= d->agc_gain;
        energy += re[i]*re[i] + im[i]*im[i];
    }
    d->agc_gain = clampf(d->agc_gain * (1.f + .00025f * (n - energy)), .2f, 5.f);
}

/* Train the decision-directed loop at full rate for its first 8192 symbols
 * (1.55 ms) before handing decisions to the Annex C frame synchronizer.
 * Once locked, eight adjacent symbols share equalizer taps and carrier
 * phase (1.5 us at the channel baud rate). */
static void track_symbols(demod_ctx *d, tsmf_demux *tsmf, size_t count)
{
    enum { BLOCK = 8 };
    const float scale = sqrtf(42.f);
    size_t n_ids = 0;
    double power = 0, error = 0;
    /* Accumulate gain error over 64 strobes after acquisition. */
    bool prescaled = d->dd_mode && d->sym_count - d->dd_start >= DD_SETTLED;
    if (prescaled) {
        float *re = d->strobe_re + EQ_TAPS - 1, *im = d->strobe_im + EQ_TAPS - 1;
        for (size_t j = 0; j < count;) {
            unsigned n = count-j >= 64 ? 64 : count-j >= BLOCK ? BLOCK : 1;
            apply_agc(d, re+j, im+j, (int)n);
            j += n;
        }
    }
#if defined(__AVX2__) && defined(__FMA__)
    __m256 block_power = _mm256_setzero_ps();
    __m256 block_error = _mm256_setzero_ps(), ema = _mm256_set1_ps(d->evm_ema);
    __m256 yr_vec[2], yi_vec[2];
    bool second = false;
#endif
    for (size_t j = 0; j < count;) {
        bool settled = d->dd_mode && d->sym_count - d->dd_start >= DD_SETTLED;
        int n = settled && count - j >= BLOCK ? BLOCK : 1;
        float *re = d->strobe_re + EQ_TAPS - 1 + j;
        float *im = d->strobe_im + EQ_TAPS - 1 + j;
        if (!prescaled) apply_agc(d, re, im, n);
        float cp = d->costas_cp, sp = d->costas_sp;
        float det = 0, p = 0, e = 0, grad_r = 0, grad_i = 0;
#if defined(__AVX2__) && defined(__FMA__)
        __m256 pv = _mm256_setzero_ps(), ev = _mm256_setzero_ps();
        if (n == 8) {
            int lane = second ? 1 : 0;
            if (second) {
                second = false;
            } else if (prescaled && count-j >= 16 && d->sym_count - d->dd_start >= CLOCK_HANDOFF &&
                       (d->sym_count & 31) >= 8) {
                /* Taps will not change between these vectors. Carrier decisions
                   and loss detection still advance in their original order. */
                equalize_vectors(d, re, im, yr_vec, yi_vec, 2);
                second = true;
            } else {
                equalize_vectors(d, re, im, yr_vec, yi_vec, 1);
            }
            decide_eight(yr_vec[lane], yi_vec[lane], cp, sp, d->decisions + n_ids,
                         &det, &pv, &ev, &grad_r, &grad_i);
        } else
#endif
        {
            float yr[BLOCK] = {0}, yi[BLOCK] = {0};
            equalize(d, re, im, yr, yi, n);
            for (int i = 0; i < n; i++) {
                float x = yr[i] * cp + yi[i] * sp, y = yi[i] * cp - yr[i] * sp;
                int a = (int)clampf(x * (scale * .5f) + 4.f, 0.f, 7.f);
                int b = (int)clampf(y * (scale * .5f) + 4.f, 0.f, 7.f);
                float sx = (2 * a - 7) * (1.f / scale), sy = (2 * b - 7) * (1.f / scale);
                float dx = sx - x, dy = sy - y;
                d->decisions[n_ids + i] = (uint8_t)(8 * a + b);
                p += sx * sx + sy * sy;
                e += dx * dx + dy * dy;
                if (d->dd_mode) {
                    det += clampf(y * sx - x * sy, -1.f, 1.f);
                    float gain = n == 1 ? .00018f : .00035f;
                    grad_r = dx * gain;
                    grad_i = dy * gain;
                } else {
                    det = clampf((x >= 0 ? y : -y) - (y >= 0 ? x : -x), -1.f, 1.f);
                    float cma = (.00020f) * (58.f / 42.f - (x * x + y * y));
                    grad_r = cma * x;
                    grad_i = cma * y;
                }
            }
        }
        bool sparse_lms = settled && d->sym_count - d->dd_start >= CLOCK_HANDOFF;
        if (!sparse_lms || (d->sym_count & 31) < (unsigned)n) {
            if (sparse_lms) {
                grad_r *= 4.f;
                grad_i *= 4.f;
            }
            float er = grad_r * cp - grad_i * sp, ei = grad_r * sp + grad_i * cp;
            int k = 0;
#if defined(__AVX2__) && defined(__FMA__)
            __m256i reverse = _mm256_setr_epi32(7,6,5,4,3,2,1,0);
            __m256 vx = _mm256_permutevar8x32_ps(_mm256_loadu_ps(re + n - 8), reverse);
            __m256 vy = _mm256_permutevar8x32_ps(_mm256_loadu_ps(im + n - 8), reverse);
            _mm256_storeu_ps(d->eq_w_re, _mm256_loadu_ps(d->eq_w_re) + er * vx + ei * vy);
            _mm256_storeu_ps(d->eq_w_im, _mm256_loadu_ps(d->eq_w_im) + ei * vx - er * vy);
            k = 8;
#endif
            for (; k < EQ_TAPS; k++) {
                float x = re[n - 1 - k], y = im[n - 1 - k];
                d->eq_w_re[k] += er * x + ei * y;
                d->eq_w_im[k] += ei * x - er * y;
            }
        }
        float kp = d->dd_mode ? .0030f : .0016f, ki = d->dd_mode ? .000004f : .0000015f;
        d->costas_freq = clampf(d->costas_freq + ki * det, -.001f, .001f);
        float phase = n * d->costas_freq + kp * det;
        float dc = 1.f - .5f * phase * phase;
        float next_cp = cp * dc - sp * phase, next_sp = sp * dc + cp * phase;
        float norm = 1.5f - .5f * (next_cp * next_cp + next_sp * next_sp);
        d->costas_cp = next_cp * norm;
        d->costas_sp = next_sp * norm;
        bool lost;
#if defined(__AVX2__) && defined(__FMA__)
        if (n == 8) {
            ema += .032f * (ev - ema);
            /* The mean cannot cross the loss threshold while every lane is below it. */
            lost = _mm256_movemask_ps(_mm256_cmp_ps(ema, _mm256_set1_ps(.016f), _CMP_GT_OQ)) &&
                   sum8(ema) * .125f > .016f;
        } else {
            d->evm_ema = sum8(ema) * .125f;
            d->evm_ema += .004f * (e - n * d->evm_ema);
            ema = _mm256_set1_ps(d->evm_ema);
            lost = d->dd_mode && d->evm_ema > .016f;
        }
#else
        d->evm_ema += .004f * (e - n * d->evm_ema);
        lost = d->dd_mode && d->evm_ema > .016f;
#endif
        d->sym_count += n;
        if (lost) {
#if defined(__AVX2__) && defined(__FMA__)
            second = false;
            power += sum8(block_power);
            error += sum8(block_error);
            block_power = _mm256_setzero_ps();
            block_error = _mm256_setzero_ps();
#endif
            emit_decisions(d, n_ids, power, error);
            n_ids = 0;
            power = error = 0;
            qam_lose_lock(d->qam);
            tsmf->slot_pos = 52;
            d->dd_mode = false;
            d->costas_freq = 0;
            memset(d->eq_w_re, 0, sizeof(d->eq_w_re));
            memset(d->eq_w_im, 0, sizeof(d->eq_w_im));
            d->eq_w_re[EQ_MID] = 1.f;
        } else if (!d->dd_mode) {
            if (d->sym_count >= 5000 && d->evm_ema < .008f) {
                d->dd_mode = true;
                d->dd_start = d->sym_count;
                d->clock = (struct timing_observation){0};
            } else if (!(d->sym_count & 16383u)) {
                /* Escape a 45-degree saddle during blind acquisition. */
                cp = d->costas_cp;
                sp = d->costas_sp;
                d->costas_cp = cp * .92387953f - sp * .38268343f;
                d->costas_sp = sp * .92387953f + cp * .38268343f;
                d->costas_freq = 0;
            }
        }
        if (settled && d->dd_mode) {
            n_ids += n;
#if defined(__AVX2__) && defined(__FMA__)
            block_power += pv;
            block_error += ev;
#endif
            power += p;
            error += e;
        }
        j += n;
    }
#if defined(__AVX2__) && defined(__FMA__)
    power += sum8(block_power);
    error += sum8(block_error);
    d->evm_ema = sum8(ema) * .125f;
#endif
    emit_decisions(d, n_ids, power, error);
    memmove(d->strobe_re, d->strobe_re + count, (EQ_TAPS - 1) * sizeof(float));
    memmove(d->strobe_im, d->strobe_im + count, (EQ_TAPS - 1) * sizeof(float));
}

/* Mix a contiguous chunk into the planar matched-filter input. Rotated wire
 * input always starts on a two-sample pair. Keep the ADC values at float
 * precision after I/Q correction, including the calibration replay path. */
enum input_format { ROTATED = 2, XOR24 = 3, FLOAT_IQ = 2*sizeof(float) };

static void mix_input(demod_ctx *d, const void *input, enum input_format format, size_t take)
{
    double nre = d->nco_re, nim = d->nco_im;
    const float a11 = (1.0f - d->beta_re) * d->inv_rms;
    const float a12 = -d->beta_im * d->inv_rms;
    const float a22 = (1.0f + d->beta_re) * d->inv_rms;
    float *restrict dst_i = d->in_i + d->in_len;
    float *restrict dst_q = d->in_q + d->in_len;
    for (size_t b = 0; b < take; b += NCO_BLOCK) {
        size_t count = take - b < NCO_BLOCK ? take - b : NCO_BLOCK;
        float base_re = (float)nre, base_im = (float)nim;
        float g11 = base_re * a11 - base_im * a12, g12 = base_re * a12 - base_im * a22;
        float g21 = base_im * a11 + base_re * a12, g22 = base_im * a12 + base_re * a22;
        float off_i = -(g11 * d->dc_i + g12 * d->dc_q);
        float off_q = -(g21 * d->dc_i + g22 * d->dc_q);
        size_t j = 0;
#if defined(__AVX2__) && defined(__FMA__)
        if (format != FLOAT_IQ) {
            const __m128i lanes = _mm_setr_epi8(0, 1, 4, 5, 8, 9, 12, 13,
                                                2, 3, 6, 7, 10, 11, 14, 15);
            for (; j + 8 <= count; j += 8) {
                size_t k = b + j;
                __m256 i, q;
                if (format == XOR24) {
                    __m256i w = xor24_eight((const uint8_t *)input + 3*k);
                    i = _mm256_cvtepi32_ps(_mm256_srai_epi32(_mm256_slli_epi32(w,20),20));
                    q = _mm256_cvtepi32_ps(_mm256_srai_epi32(_mm256_slli_epi32(w,4),20));
                } else {
                    __m128i w = _mm_loadu_si128((const __m128i *)((const uint8_t *)input + 2*k));
                    w = _mm_shuffle_epi8(_mm_or_si128(_mm_srli_epi32(w,4), _mm_slli_epi32(w,28)), lanes);
                    i = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(w));
                    q = _mm256_cvtepi32_ps(_mm256_cvtepi8_epi32(_mm_srli_si128(w,8)));
                }
                __m256 ci = (i * g11 + off_i) + q * g12, cq = (i * g21 + off_q) + q * g22;
                __m256 cs = _mm256_loadu_ps(d->nco_cos + j), sn = _mm256_loadu_ps(d->nco_sin + j);
                _mm256_storeu_ps(dst_i + k, ci * cs - cq * sn);
                _mm256_storeu_ps(dst_q + k, ci * sn + cq * cs);
            }
        }
#endif
        if (j < count) {
            int8_t iq[2 * NCO_BLOCK];
            uint8_t wide[4 * NCO_BLOCK];
            if (format == XOR24)
                unpack_xor24((const uint8_t *)input + 3*(b+j), (uint8_t *)wide, 3*(count-j));
            if (format == ROTATED)
                unpack_paired((const uint8_t *)input + 2 * (b + j), (uint8_t *)iq, 2 * (count - j), 3);
            size_t first = j;
            for (; j < count; j++) {
                size_t k = b + j;
                size_t l = 2*(j-first);
                float i, q;
                if (format == FLOAT_IQ) {
                    i = ((const float *)input)[2*k]; q = ((const float *)input)[2*k+1];
                } else if (format == ROTATED) {
                    i = iq[l]; q = iq[l+1];
                } else {
                    i = wide[l*2] + 256 * (int8_t)wide[l*2+1];
                    q = wide[l*2+2] + 256 * (int8_t)wide[l*2+3];
                }
                float ci = (i * g11 + off_i) + q * g12, cq = (i * g21 + off_q) + q * g22;
                float re = d->nco_cos[j], im = d->nco_sin[j];
                dst_i[k] = ci * re - cq * im;
                dst_q[k] = ci * im + cq * re;
            }
        }
        double re = d->nco_step_re, im = d->nco_step_im;
        if (count != NCO_BLOCK) {
            re = cos(count * d->nco_angle);
            im = sin(count * d->nco_angle);
        }
        double next_re = nre * re - nim * im;
        nim = nim * re + nre * im;
        nre = next_re;
    }
    double norm = 1.5 - 0.5 * (nre * nre + nim * nim);
    d->nco_re = nre * norm;
    d->nco_im = nim * norm;
}

static size_t sample_symbols(demod_ctx *d)
{
    const double limit = (double)d->in_len - RRC_HALF - 2.0;
    const uint64_t locked_symbols = d->dd_mode ? d->sym_count - d->dd_start : 0;
    if (locked_symbols >= CLOCK_HANDOFF) {
        /* Seed the slower block loop from travel over the settled Gardner interval. */
        if (d->clock.acquired_symbols) {
            d->omega = d->clock.acquired_samples / d->clock.acquired_symbols;
            d->clock.acquired_symbols = 0;
        }
        return track_symbol_clock(d, limit);
    }

    const double start_pos = d->pos;
    const double om_min = d->nom_omega * 0.995, om_max = d->nom_omega * 1.005;
    size_t strobes = 0;
    /* Measure every midpoint. Hold the timing NCO increment for eight
     * symbols so adjacent matched-filter reads can execute independently. */
    while (d->pos + 0.5 * d->omega < limit) {
        double omega = d->omega, mid = d->pos;
        uint64_t phase = (uint64_t)(mid * RRC_PHASE_UNIT);
        uint64_t half = (uint64_t)(omega * (RRC_PHASE_UNIT * 0.5) + 0.5);
        float timing_error = 0;
        unsigned count = 0;
        for (; count < 8 && mid + 0.5 * omega < limit; count++, mid += omega) {
            float iq[4];
            rrc_pair(d, phase, half, iq);
            phase += 2 * half;
            float mid_re = iq[0], mid_im = iq[1], yre = iq[2], yim = iq[3];
            float err = (d->prev_re - yre) * mid_re + (d->prev_im - yim) * mid_im;
            timing_error += clampf(err, -1.5f, 1.5f);
            d->prev_re = d->strobe_re[EQ_TAPS - 1 + strobes] = yre;
            d->prev_im = d->strobe_im[EQ_TAPS - 1 + strobes++] = yim;
        }
        d->omega += 0.000012 * timing_error;
        if (d->omega < om_min) d->omega = om_min;
        if (d->omega > om_max) d->omega = om_max;
        d->pos = mid + 0.004 * timing_error + 0.5 * count * (d->omega - omega);
    }
    if (locked_symbols >= DD_SETTLED) {
        d->clock.acquired_samples += d->pos - start_pos;
        d->clock.acquired_symbols += (unsigned)strobes;
    }
    return strobes;
}

/* Process wire or interleaved float I/Q through NCO -> symbol timing ->
 * AGC -> 11-tap CMA/DD Equalizer + zero-delay Costas -> J.83C decoder -> TSMF demux. */
static void demod_process(demod_ctx *d, const void *input, enum input_format format, size_t n_samples, tsmf_demux *tsmf)
{
    size_t offset = 0;
    while (offset < n_samples && !g_stop && !tsmf->write_err) {
        size_t take = n_samples - offset;
        /* All wire splits must preserve four-sample XOR24 groups. */
        size_t space = (d->in_cap - d->in_len) & ~(size_t)3;
        if (take > space)
            take = space;

        mix_input(d, (const uint8_t *)input + offset * format, format, take);
        d->in_len += take;
        offset += take;

        size_t strobes = sample_symbols(d);
        track_symbols(d, tsmf, strobes);

        /* Slide remaining tail samples to start of buffer */
        int consume = (int)d->pos - RRC_HALF;
        if (consume > 0 && (size_t)consume <= d->in_len) {
            size_t rem = d->in_len - (size_t)consume;
            memmove(d->in_i, d->in_i + consume, rem * sizeof(float));
            memmove(d->in_q, d->in_q + consume, rem * sizeof(float));
            d->in_len = rem;
            d->pos -= (double)consume;
        }
    }
}

/* Parse channel spec: "<MHz>[:<tsid>]", "<Hz>[:<tsid>]", or "C<13..63>[:<tsid>]" */
static bool parse_tsid(const char *text, uint16_t *out)
{
    if (!isdigit((unsigned char)*text))
        return false;
    char *end;
    unsigned long id = strtoul(text, &end, 0);
    if (*end || id > UINT16_MAX)
        return false;
    *out = (uint16_t)id;
    return true;
}

static bool parse_channel(const char *spec, uint64_t *hz_out, uint16_t *tsid_out)
{
    char buf[128];
    if (strlen(spec) >= sizeof(buf))
        return false;
    strcpy(buf, spec);
    char *colon = strchr(buf, ':');
    if (colon) {
        *colon = '\0';
        if (!parse_tsid(colon + 1, tsid_out))
            return false;
    }
    if ((buf[0] == 'C' || buf[0] == 'c') && buf[1] != '\0') {
        char *end = NULL;
        long ch = strtol(buf + 1, &end, 10);
        if (end == buf + 1 || *end != '\0' || ch < 13 || ch > 63)
            return false;
        /* C22 and C23 start at different offsets from the lower cable band. */
        if (ch >= 23)
            *hz_out = (uint64_t)(225 + 6 * (ch - 23)) * 1000000ull;
        else if (ch == 22)
            *hz_out = 167000000ull;
        else
            *hz_out = (uint64_t)(111 + 6 * (ch - 13)) * 1000000ull;
        return true;
    }
    char *end = NULL;
    double val = strtod(buf, &end);
    if (end == buf || *end != '\0')
        return false;
    if (val < 10000.0)
        val *= 1e6;
    if (!(val >= 32050000.0 && val <= 1255500000.0))
        return false;
    *hz_out = (uint64_t)llround(val);
    return true;
}

static void usage(const char *argv0)
{
    fprintf(stderr,
            "Usage: %s --channel <MHz|Hz|Cnn>[:<tsid>] [options]\n"
            "  --endpoint <host:port|/path|auto> native receiver (auto: local socket, then TCP)\n"
            "  --b25                    decode selected TS using the local B-CAS card\n"
            "  --profile <raw12|raw14|raw16|raw19|full12> wire profile (default: raw12)\n"
            "  --tsid <hex|dec>         override TSMF TSID filter (0 = auto)\n"
            "  --seconds <sec>          stop after N seconds (default: 0 = indefinite)\n"
            "  --stats                  print summary metrics to stderr on exit\n",
            argv0);
}

static const char *read_receiver_header(sock_reader *sr, char *line, size_t size, wire_header *h)
{
    if (sr_readline(sr, line, size) <= 0 || !parse_header(line, h))
        return "incomplete or invalid receiver header";
    if (!strcmp(h->event, "error") && h->cause && !strcmp(h->cause, "preempted"))
        return "receiver taken over by a newer connection";
    return NULL;
}

typedef struct {
    const char *name;
    unsigned bank_words;
    int rate_num, rate_den, format;
} capture_profile;

static const capture_profile capture_profiles[] = {
    {"raw12", 204, 12000000, 1, 3},
    {"raw14", 156, 14800000, 1, 3},
    {"raw16", 156, 48800000, 3, 3},
    {"raw19", 120, 58400000, 3, 3},
    {"full12", 340, 12000000, 1, 4},
};

static const char *request_stream(sock_reader *sr, int id, uint64_t hz,
                                  const capture_profile *profile, uint64_t banks)
{
    char req[256], line[4097];
    snprintf(req, sizeof(req),
             "{\"op\":\"stream\",\"id\":%d,\"hz\":%llu,\"profile\":\"%s\",\"decim\":1,\"shift\":4,\"banks\":%llu}\n",
             id, (unsigned long long)hz, profile->name, (unsigned long long)banks);
    if (write_all(sr->fd, req, strlen(req)))
        return "failed to request receiver stream";
    wire_header h;
    for (;;) {
        const char *error = read_receiver_header(sr, line, sizeof(line), &h);
        if (error)
            return error;
        if (id == 1 || h.value[ID] != id - 1)
            break;
        /* The previous capture can still have complete records in the socket. */
        if (!strcmp(h.event, "data")) {
            long long n = h.value[LENGTH];
            if (n <= 0 || n > 65536 || sr_read_exact(sr, NULL, (size_t)n) <= 0)
                return "invalid data while draining previous stream";
        } else if (strcmp(h.event, "terminal") && strcmp(h.event, "end") && strcmp(h.event, "error"))
            return "unexpected event while draining previous stream";
    }
    if (!strcmp(h.event, "start") && h.value[ID] == id && h.profile &&
        !strcmp(h.profile, profile->name) && h.value[HZ] == (long long)hz &&
        h.value[BANKS] == (long long)banks && h.value[DECIM] == 1 && h.value[SHIFT] == 4 &&
        h.value[RATE_NUM] == profile->rate_num && h.value[RATE_DEN] == profile->rate_den &&
        h.value[FORMAT] == profile->format)
        return NULL;
    return "receiver did not start the requested stream";
}

static int open_stream(const char *endpoint, uint64_t hz, const capture_profile *profile,
                       uint64_t banks, sock_reader *sr)
{
    const int max_busy_retries = 200; /* Older servers can reply busy. */
    char line[4097];

    for (int attempt = 0; attempt <= max_busy_retries && !g_stop; attempt++) {
        int fd = connect_endpoint(endpoint);
        if (fd < 0) {
            fprintf(stderr, "pxs1ud-isdbc: failed to connect to %s: %s\n", endpoint, strerror(errno));
            return -1;
        }
        sr->pos = sr->len = 0;
        sr->fd = fd;
        wire_header h;
        const char *error = read_receiver_header(sr, line, sizeof(line), &h);
        if (error) {
            close_receiver(fd);
            fprintf(stderr, "pxs1ud-isdbc: %s\n", error);
            return -1;
        }
        if (!strcmp(h.event, "busy")) {
            close_receiver(fd);
            if (attempt == max_busy_retries) {
                fprintf(stderr, "pxs1ud-isdbc: receiver busy after %d retries\n", max_busy_retries);
                return -1;
            }
            struct timespec ts = {0, 15000000L};
            nanosleep(&ts, NULL);
            continue;
        }
        error = !strcmp(h.event, "ready") ? request_stream(sr, 1, hz, profile, banks)
                                          : "unexpected receiver greeting";
        if (!error)
            return fd;
        fprintf(stderr, "pxs1ud-isdbc: %s\n", error);
        close_receiver(fd);
        return -1;
    }
    return -1;
}

int main(int argc, char **argv)
{
    const char *endpoint = "127.0.0.1:1235";
    const char *profile_name = "raw12";
    const char *channel = NULL;
    uint64_t hz = 0;
    uint16_t tsid = 0;
    bool tsid_override = false;
    double max_seconds = 0.0;
    bool show_stats = false, decode_b25 = false;

    for (int i = 1; i < argc; i++) {
        if (!strcmp(argv[i], "--endpoint") && i + 1 < argc)
            endpoint = argv[++i];
        else if (!strcmp(argv[i], "--profile") && i + 1 < argc)
            profile_name = argv[++i];
        else if ((!strcmp(argv[i], "--channel") || !strcmp(argv[i], "-c")) && i + 1 < argc)
            channel = argv[++i];
        else if (!strcmp(argv[i], "--tsid") && i + 1 < argc) {
            if (!parse_tsid(argv[++i], &tsid)) {
                fprintf(stderr, "pxs1ud-isdbc: invalid TSID\n");
                return 2;
            }
            tsid_override = true;
        } else if (!strcmp(argv[i], "--seconds") && i + 1 < argc) {
            char *end;
            const char *s = argv[++i];
            errno = 0;
            max_seconds = strtod(s, &end);
            if (errno || end == s || *end || !(max_seconds >= 0 && max_seconds <= 340)) {
                fprintf(stderr, "pxs1ud-isdbc: --seconds requires a duration from 0 to 340\n");
                return 2;
            }
        } else if (!strcmp(argv[i], "--b25"))
            decode_b25 = true;
        else if (!strcmp(argv[i], "--stats"))
            show_stats = true;
        else if (!strcmp(argv[i], "-h") || !strcmp(argv[i], "--help")) {
            usage(argv[0]);
            return 0;
        } else {
            fprintf(stderr, "pxs1ud-isdbc: unknown option: %s\n", argv[i]);
            usage(argv[0]);
            return 2;
        }
    }

    if (!channel) {
        usage(argv[0]);
        return 2;
    }
    uint16_t ch_tsid = 0;
    if (!parse_channel(channel, &hz, &ch_tsid) || hz < 32050000ull || hz > 1255500000ull) {
        fprintf(stderr, "pxs1ud-isdbc: invalid channel: %s\n", channel);
        return 2;
    }
    if (!tsid_override)
        tsid = ch_tsid;

    const capture_profile *profile = NULL;
    for (size_t i = 0; i < sizeof(capture_profiles) / sizeof(capture_profiles[0]); i++)
        if (!strcmp(profile_name, capture_profiles[i].name))
            profile = &capture_profiles[i];
    if (!profile) {
        fprintf(stderr, "pxs1ud-isdbc: unsupported profile: %s\n", profile_name);
        return 2;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_handler = on_signal;
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);

    /* Finite banks only if requested AND non-zero, otherwise 0 = indefinite streaming. */
    bool is_full12 = profile->format == 4;
    unsigned bank_words = profile->bank_words;
    const double fs = (double)profile->rate_num / profile->rate_den;
    uint64_t banks = (uint64_t)ceil(max_seconds * fs / bank_words);

    sock_reader sr;
    tsmf_demux tsmf;
    if (!tsmf_init(&tsmf, tsid, STDOUT_FILENO, decode_b25)) {
        fprintf(stderr, "pxs1ud-isdbc: output initialization failed\n");
        return 1;
    }
    int fd = open_stream(endpoint, hz, profile, banks, &sr);
    if (fd < 0) {
        tsmf_close(&tsmf);
        return g_stop ? 0 : 1;
    }

    demod_ctx dem;
    if (!demod_init(&dem, fs, &tsmf)) {
        fprintf(stderr, "pxs1ud-isdbc: out of memory\n");
        tsmf_close(&tsmf);
        demod_free(&dem);
        close_receiver(fd);
        return 1;
    }

    const size_t cal_samples = CAL_FFT_N * 32;
    float *cal_buf = (float *)malloc(cal_samples * 2 * sizeof(float));
    uint8_t *wire_buf = (uint8_t *)malloc(65536 + 16);
    uint8_t *unp_buf = (uint8_t *)malloc(131072);
    float *flt_buf = (float *)malloc(65536 * 2 * sizeof(float));
    if (!cal_buf || !wire_buf || !unp_buf || !flt_buf) {
        fprintf(stderr, "pxs1ud-isdbc: buffer allocation failed\n");
        free(cal_buf); free(wire_buf); free(unp_buf); free(flt_buf);
        tsmf_close(&tsmf);
        demod_free(&dem);
        close_receiver(fd);
        return 1;
    }

    bool calibrated = false;
    int cal_retries = 0;
    size_t cal_have = 0;
    uint8_t rem_bytes[12];
    size_t rem_len = 0;
    const size_t align = is_full12 ? 12 : 4;
    double t_start = now_mono();
    double t_cal = 0.0;
    double p4_snr = 0.0;
    uint64_t total_samples = 0;
    int exit_code = 0;
    bool terminal_seen = false;
    char line[4097];

    while (!g_stop && !tsmf.write_err) {
        wire_header h;
        const char *error = read_receiver_header(&sr, line, sizeof(line), &h);
        if (error || h.value[ID] != 1 + cal_retries) {
            if (!g_stop) {
                fprintf(stderr, "pxs1ud-isdbc: %s\n", error ? error : "unexpected receiver stream ID");
                exit_code = 1;
            }
            break;
        }
        if (!strcmp(h.event, "data") && !terminal_seen) {
            long long n_ll = h.value[LENGTH];
            if (n_ll <= 0 || n_ll > 65536) {
                fprintf(stderr, "pxs1ud-isdbc: invalid data length\n");
                exit_code = 1;
                break;
            }
            size_t n = (size_t)n_ll;
            const uint8_t *wire = wire_buf;
            if (!rem_len && n % align == 0 && sr.len - sr.pos >= n) {
                wire = sr.buf + sr.pos;
                sr.pos += n;
            } else if (sr_read_exact(&sr, wire_buf + rem_len, n) <= 0) {
                if (!g_stop) {
                    fprintf(stderr, "pxs1ud-isdbc: truncated receiver payload\n");
                    exit_code = 1;
                }
                break;
            }

            /* Assemble aligned wire chunk */
            size_t tot = rem_len + n;
            size_t use = tot - (tot % align);
            if (rem_len)
                memcpy(wire_buf, rem_bytes, rem_len);
            rem_len = tot - use;
            if (rem_len)
                memcpy(rem_bytes, wire_buf + use, rem_len);
            if (!use)
                continue;

            size_t ns = 0;
            if (is_full12) {
                ns = use / 3;
                if (!calibrated) {
                    unpack_xor24(wire, unp_buf, use);
                    for (size_t k = 0; k < 2 * ns; k++)
                        flt_buf[k] = unp_buf[2 * k] + 256 * (int8_t)unp_buf[2 * k + 1];
                }
            } else {
                ns = use / 2;
                if (!calibrated) {
                    unpack_paired(wire, unp_buf, use, 3);
                    const int8_t *p = (const int8_t *)unp_buf;
                    for (size_t k = 0; k < 2 * ns; k++)
                        flt_buf[k] = (float)p[k];
                }
            }
            total_samples += ns;

            if (!calibrated) {
                size_t need = cal_samples - cal_have;
                size_t copy = ns < need ? ns : need;
                memcpy(cal_buf + 2 * cal_have, flt_buf, copy * 2 * sizeof(float));
                cal_have += copy;
                if (cal_have == cal_samples) {
                    if (!demod_calibrate(&dem, cal_buf, cal_samples, &p4_snr)) {
                        if (cal_retries < 2 && !g_stop) {
                            cal_retries++;
                            error = request_stream(&sr, 1 + cal_retries, hz, profile, banks);
                            if (error) {
                                if (!g_stop)
                                    fprintf(stderr, "pxs1ud-isdbc: %s\n", error);
                                exit_code = g_stop ? 0 : 1;
                                break;
                            }
                            cal_have = 0;
                            rem_len = 0;
                            total_samples = 0;
                            continue;
                        }
                        fprintf(stderr, "pxs1ud-isdbc: QAM carrier lock failed (p4_snr=%.1f)\n", p4_snr);
                        exit_code = 1;
                        break;
                    }
                    calibrated = true;
                    t_cal = now_mono() - t_start;
                    /* Replay calibration buffer + tail of current chunk */
                    demod_process(&dem, cal_buf, FLOAT_IQ, cal_samples, &tsmf);
                    if (ns > copy)
                        demod_process(&dem, flt_buf + 2 * copy, FLOAT_IQ, ns - copy, &tsmf);
                    free(cal_buf);
                    cal_buf = NULL;
                }
            } else {
                demod_process(&dem, wire, is_full12 ? XOR24 : ROTATED, ns, &tsmf);
            }
        } else if (!strcmp(h.event, "terminal") && !terminal_seen) {
            if (!banks || h.value[HZ] != (long long)hz || h.value[CODE] != 0 ||
                h.value[OVERRUN] != 0 || h.value[RECEIVED] != (long long)banks ||
                rem_len || total_samples != banks * bank_words || !calibrated) {
                fprintf(stderr, "pxs1ud-isdbc: incomplete capture (code=%lld, received=%lld, overrun=%lld)\n",
                        h.value[CODE], h.value[RECEIVED], h.value[OVERRUN]);
                exit_code = 1;
                break;
            }
            terminal_seen = true;
        } else if (!strcmp(h.event, "end") && terminal_seen) {
            break;
        } else {
            fprintf(stderr, "pxs1ud-isdbc: unexpected receiver event: %s\n", h.event);
            exit_code = 1;
            break;
        }
    }

    /* Release receiver immediately before draining final buffered output. */
    close_receiver(fd);
    tsmf_close(&tsmf);
    if (tsmf.write_err && !g_stop) {
        fprintf(stderr, "pxs1ud-isdbc: output failed: %s\n", strerror(tsmf.write_err));
        exit_code = 1;
    }
    if (banks && !g_stop && !exit_code && !tsmf.pkts_emitted) {
        fprintf(stderr, "pxs1ud-isdbc: no packets for the requested transport stream\n");
        exit_code = 1;
    }

    if (show_stats) {
        double elapsed = now_mono() - t_start;
        struct qam_metrics_raw m;
        qam_metrics(dem.qam, &m);
        double mer = (m.power > 0.0 && m.error > 0.0) ? 10.0 * log10(m.power / m.error) : 0.0;
        double rs_pct = m.words ? 100.0 * (1.0 - (double)m.failed / (double)m.words) : 0.0;
        double in_sec = (double)total_samples / fs;
        fprintf(stderr,
                "{\"hz\":%llu,\"tsid\":\"0x%04x\",\"profile\":\"%s\",\"cfo_hz\":%.1f,"
                "\"p4_snr\":%.1f,\"cal_retries\":%d,\"cal_sec\":%.3f,\"in_sec\":%.3f,\"wall_sec\":%.3f,"
                "\"mer_db\":%.2f,\"rs_words\":%llu,\"rs_clean\":%llu,\"rs_corrected\":%llu,"
                "\"rs_corrected_bytes\":%llu,\"rs_failed\":%llu,\"rs_pass_pct\":%.3f,"
                "\"valid_ts\":%llu,\"tsmf_frames\":%llu,\"tsmf_crc_err\":%llu,"
                "\"emitted_pkts\":%llu,\"dropped_pkts\":%llu,\"ring_overflows\":%llu}\n",
                (unsigned long long)hz, (unsigned)tsid, profile->name, dem.cfo_hz,
                p4_snr, cal_retries, t_cal, in_sec, elapsed,
                mer, (unsigned long long)m.words, (unsigned long long)m.clean,
                (unsigned long long)m.corrected, (unsigned long long)m.corrected_bytes,
                (unsigned long long)m.failed, rs_pct,
                (unsigned long long)m.valid_ts, (unsigned long long)tsmf.frames_ok,
                (unsigned long long)tsmf.frames_crc_err,
                (unsigned long long)tsmf.pkts_emitted, (unsigned long long)tsmf.pkts_dropped,
                (unsigned long long)tsmf.ring_overflows);
    }

    free(cal_buf);
    free(wire_buf);
    free(unp_buf);
    free(flt_buf);
    demod_free(&dem);
    return exit_code;
}
