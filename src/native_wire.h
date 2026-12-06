/* SPDX-License-Identifier: Apache-2.0 OR MIT */
#pragma once
#include <stdbool.h>

#ifdef __cplusplus
extern "C" {
#endif

enum wire_field { ID, HZ, RATE_NUM, RATE_DEN, FORMAT, BANKS, DECIM, SHIFT, LENGTH,
                  RECEIVED, OVERRUN, CODE, EFFECTIVE_NUM, EFFECTIVE_DEN, WIRE_FIELDS };
typedef struct {
    const char *event, *profile, *cause, *reason;
    long long value[WIRE_FIELDS];
} wire_header;

/* Header strings borrow storage from the mutable input line. */
bool parse_header(char *line, wire_header *header);
bool native_socket_present(void);
/* Optional signal-handler hook publishes the in-flight fd; false cancels. */
int native_connect(const char *endpoint, bool (*watch)(int));

#ifdef __cplusplus
}
#endif
