#!/bin/sh
# SPDX-License-Identifier: Apache-2.0 OR MIT
# Use the receiver host's loader and libraries when running inside the tuner container.
set -eu
dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
bin="$dir/pxs1ud-isdbc"
[ ! -x "$bin.bin" ] || bin="$bin.bin"
# Caller options follow the default, so an explicit endpoint always wins.
set -- --endpoint auto "$@"
host=/opt/recisdb-host
libs="$host/usr/lib64"
loader="$libs/ld-linux-x86-64.so.2"
if [ -x "$loader" ]; then
    for conf in "$host"/ld.so.conf.d/*gcc*.conf; do
        [ -r "$conf" ] || continue
        while IFS= read -r libdir; do
            case "$libdir" in /usr/lib/gcc/*) libs="$libs:$host$libdir" ;; esac
        done < "$conf"
    done
    exec "$loader" --inhibit-cache --library-path "$libs" "$bin" --b25 "$@"
fi
exec "$bin" --b25 "$@"
