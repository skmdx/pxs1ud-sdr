# SPDX-License-Identifier: Apache-2.0 OR MIT
"""Native receiver ownership and finite sweep retries."""
import time

from . import wire

MAX_RETRIES = 2


def _open_receiver(endpoint):
    sock = wire.connect(endpoint)
    reader = sock.makefile("rb")
    try:
        greeting = wire.record(reader)
        if greeting["event"] != "ready":
            raise RuntimeError(f"receiver not ready: {greeting}")
        return sock, reader
    except BaseException:
        reader.close()
        sock.close()
        raise


class ReceiverSession:
    """Single persistent native I/Q connection kept alive across LO steps and band segments."""

    def __init__(self, endpoint):
        self.endpoint = endpoint
        self.sock, self.reader = _open_receiver(endpoint)

    def sweep(self, index, hz, **settings):
        # A one-point sweep reports an unlocked LO as a skip, keeping the session usable.
        for attempt in range(MAX_RETRIES + 1):
            req = dict(op="sweep", id=index * 10 + attempt, start_hz=hz, stop_hz=hz,
                       step_hz=1_000_000, **settings)
            try:
                self.sock.sendall(wire.line(req))
                while True:
                    msg = wire.record(self.reader)
                    if msg["event"] == "end":
                        return
                    if msg["event"] == "error":
                        reason = msg["reason"]
                        if "overrun" in reason and attempt < MAX_RETRIES:
                            break
                        raise RuntimeError(f"receiver error at {hz / 1e6:.3f} MHz: {reason}")
                    yield msg
            except EOFError:
                if attempt == MAX_RETRIES:
                    raise
            self.reopen()

    def reopen(self):
        self.close()
        time.sleep(0.25)
        self.sock, self.reader = _open_receiver(self.endpoint)

    def close(self):
        self.reader.close()
        self.sock.close()
