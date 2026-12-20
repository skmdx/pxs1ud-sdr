/* SPDX-License-Identifier: Apache-2.0 OR MIT */
#define _POSIX_C_SOURCE 200809L
#include "native_wire.h"
#include <ctype.h>
#include <errno.h>
#include <netdb.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>

static bool watch_fd(bool (*watch)(int), int fd)
{
    return !watch || watch(fd);
}

static int dial(const struct sockaddr *address, socklen_t len, bool (*watch)(int))
{
    int fd = socket(address->sa_family, SOCK_STREAM | SOCK_CLOEXEC, 0);
    if (fd < 0) return -1;
    struct timeval tv = {10, 0};
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));
    if (watch_fd(watch, fd) && !connect(fd, address, len)) return fd;
    watch_fd(watch, -1);
    close(fd);
    return -1;
}

static int connect_one(const char *endpoint, bool (*watch)(int))
{
    if (endpoint[0] == '/') {
        struct sockaddr_un addr = { .sun_family = AF_UNIX };
        if (strlen(endpoint) >= sizeof(addr.sun_path))
            return -1;
        strcpy(addr.sun_path, endpoint);
        return dial((struct sockaddr *)&addr, sizeof(addr), watch);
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
    for (struct addrinfo *ai = res; ai && watch_fd(watch, -1); ai = ai->ai_next) {
        fd = dial(ai->ai_addr, ai->ai_addrlen, watch);
        if (fd >= 0) break;
    }
    freeaddrinfo(res);
    return fd;
}

/* Enumeration and auto-connect use the same ordered local candidates. */
struct local_paths {
    char xdg[sizeof(((struct sockaddr_un *)0)->sun_path)], user[64];
    const char *paths[3];
};

static void local_paths(struct local_paths *p)
{
    const char *runtime = getenv("XDG_RUNTIME_DIR");
    int n = runtime && runtime[0] == '/' ?
        snprintf(p->xdg, sizeof(p->xdg), "%s/pxs1ud-iq.sock", runtime) : 0;
    snprintf(p->user, sizeof(p->user), "/run/user/%lu/pxs1ud-iq.sock", (unsigned long)getuid());
    p->paths[0] = n > 0 && (size_t)n < sizeof(p->xdg) ? p->xdg : NULL;
    p->paths[1] = "/run/pxs1ud/pxs1ud-iq.sock";
    p->paths[2] = p->user;
}

bool native_socket_present(void)
{
    struct local_paths p;
    struct stat st;
    local_paths(&p);
    for (size_t i = 0; i < 3; i++)
        if (p.paths[i] && !stat(p.paths[i], &st) && S_ISSOCK(st.st_mode))
            return true;
    return false;
}

int native_connect(const char *endpoint, bool (*watch)(int))
{
    if (!strcmp(endpoint, "auto")) {
        struct local_paths p;
        local_paths(&p);
        for (size_t i = 0; i < 3; i++) {
            if (!watch_fd(watch, -1)) return -1;
            if (!p.paths[i]) continue;
            int fd = connect_one(p.paths[i], watch);
            if (fd >= 0) return fd;
        }
        endpoint = "localhost:1235";
    }
    return connect_one(endpoint, watch);
}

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

bool parse_header(char *line, wire_header *h)
{
    static const char *const names[WIRE_FIELDS] = {
        "id", "hz", "tuned_hz", "rate_num", "rate_den", "format", "banks",
        "n", "received", "overrun", "code"
    };
    h->event = h->profile = h->cause = h->reason = NULL;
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
                                 !strcmp(key, "reason") ? &h->reason :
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
        if (*p == '}') {
            if (h->value[TUNED_HZ] < 0) h->value[TUNED_HZ] = h->value[HZ];
            return h->event && !*skip_space(p + 1);
        }
        if (*p++ != ',')
            return false;
    }
}
