/* SPDX-License-Identifier: Apache-2.0 OR MIT */
/* Drive the production receiver and callback with completed URBs in FIFO
   order. Resubmission immediately invalidates the borrowed DMA buffer. */
#define _POSIX_C_SOURCE 200809L
#include <sys/uio.h>

static unsigned writes;
static ssize_t fixture_writev(int fd, const struct iovec *vec, int count)
{
    ++writes;
    return writev(fd, vec, count);
}

unsigned fixture_writes(void) { return writes; }

#define writev fixture_writev
#define libusb_submit_transfer fixture_submit
#define libusb_handle_events_timeout fixture_events
#include "../src/isdbc_native.c"

int LIBUSB_CALL fixture_submit(struct libusb_transfer *t)
{
    memset(t->buffer, 0xa5, t->actual_length);
    free(t->buffer);
    libusb_free_transfer(t);
    return 0;
}

int LIBUSB_CALL fixture_events(libusb_context *ctx, struct timeval *tv)
{
    (void)ctx;
    (void)tv;
    return 0;
}

struct receiver *fixture_start(void)
{
    struct receiver *r = calloc(1, sizeof(*r));
    if (r) r->pending = DEPTH;
    return r;
}

int fixture_complete(struct receiver *r, const unsigned char *packet, int size)
{
    if (!r->pending || size < 8 || size > MAX_PACKET) return -1;
    struct libusb_transfer *t = libusb_alloc_transfer(0);
    if (!t) return -1;
    t->buffer = malloc(size);
    if (!t->buffer) {
        libusb_free_transfer(t);
        return -1;
    }
    memcpy(t->buffer, packet, size);
    t->actual_length = size;
    t->status = LIBUSB_TRANSFER_COMPLETED;
    t->user_data = r;
    completed(t);
    return 0;
}

int fixture_posted(struct receiver *r) { return r->pending; }

void fixture_finish(struct receiver *r)
{
    while (r->head != r->tail)
        fixture_submit(r->ready[r->head++ % DEPTH]);
    r->pending = 0;
    usb_finish(r);
}
