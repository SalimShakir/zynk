"""Failure isolation for the feature plane.

Every feature call is wrapped, so a feature that raises is counted and
reported instead of reaching the event loop, killing the feature executor
or affecting the real-time input path.

A handler that wants to tell the phone *why* it failed raises a
`FeatureError` with a short code. The code comes from the closed set
below - a handler cannot invent a vocabulary - and the message is a
fixed, server-written phrase: it never repeats anything the phone sent,
because it ends up in the audit log and on the console.
"""

from __future__ import annotations

import threading

# The failure codes a handler may report. These are the words the phone
# sees in a result frame; the detail behind them stays in the audit log.
#
#   stale_target - the object the phone named is gone or is not the same
#                  object any more (a recycled window handle);
#   unavailable  - this machine cannot do it at all;
#   refused      - the operating system said no (an elevated window, the
#                  foreground lock).
ERR_STALE_TARGET = "stale_target"
ERR_UNAVAILABLE = "unavailable"
ERR_REFUSED = "refused"


class FeatureError(Exception):
    """Raised by a feature handler to report a failure to its caller.

    The optional `code` is one of the codes above. The feature plane
    checks it against its own list before it puts it on the wire, so an
    unexpected value is reported as a plain failure instead of becoming
    a new word in the protocol.
    """

    def __init__(self, message="", code=None):
        super().__init__(message)
        self.code = code


class FailureLog:
    """A bounded failure counter.

    A feature that fails in a loop must not flood the console, so only the
    first `limit` failures are printed. The rest are counted and dropped.
    """

    def __init__(self, limit=100):
        self._lock = threading.Lock()
        self._limit = limit
        self._count = 0
        self._printed = 0

    def record(self, where, exc):
        """Count one failure and report it, unless the limit is reached."""
        with self._lock:
            self._count += 1
            count = self._count
            if self._printed < self._limit:
                self._printed += 1
                print(f"[!] feature failure in {where}: {exc!r}")
            elif self._printed == self._limit:
                self._printed += 1
                print(f"[!] feature failure in {where}: further failures suppressed")
        return count

    @property
    def count(self):
        """How many feature failures have been seen."""
        with self._lock:
            return self._count


def isolate(log, where, func, *args, **kwargs):
    """Run `func`, swallowing every failure.

    Returns the handler's result, or None when it raised. The caller cannot
    tell the difference except through the failure log, which is the point:
    a broken feature degrades, it does not propagate.
    """
    try:
        return func(*args, **kwargs)
    except Exception as exc:
        log.record(where, exc)
        return None
