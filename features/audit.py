"""The feature audit log: append-only JSONL, written on its own thread.

Every feature request leaves a record: which device asked, which action
it asked for, what came of it, how long it took and - for a refusal -
why. The log is what makes "the phone tried that" answerable after the
fact instead of a guess.

Two rules govern its contents:

  * **No secrets.** The device *token* is a bearer credential and is never
    written. The device *id* - a fingerprint of the token - is, because
    that is what identifies the phone to the owner without handing
    anyone the key to it.
  * **No content.** Notification text, clipboard text, file paths and
    anything a handler might have produced are never written. Only the
    shape of the request is recorded: device, action, result, reason and
    duration.

The writer runs on its own daemon thread with a bounded queue, so
auditing can never block the event loop, and a slow disk can never grow
the queue without limit.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
# How many records may wait to be written. A full queue drops the newest
# record: an audit trail that grows without bound is a denial of service
# waiting to happen, and the older records are the more interesting ones.
DEFAULT_MAX_QUEUE = 256

# How large the audit file may grow before it is rolled over. A paired
# phone can send invalid feature frames at a high rate, and each one
# leaves a record; without a cap the log would grow until the disk is
# full. One previous generation is kept.
MAX_AUDIT_BYTES = 16 * 1024 * 1024

# The result values a record may carry.
RESULT_OK = "ok"
RESULT_REFUSED = "refused"
RESULT_FAILED = "failed"
RESULT_TIMEOUT = "timeout"


class AuditLog:
    """A bounded, off-loop, append-only JSONL audit trail."""

    def __init__(self, path=None, max_queue=DEFAULT_MAX_QUEUE, name="zynk-audit"):
        self._lock = threading.Lock()
        self._path = path
        self._name = name
        self._queue = queue.Queue(maxsize=int(max_queue))
        self._thread = None
        self._running = False
        self._dropped = 0
        self._written = 0

    # -- storage ---------------------------------------------------------
    def set_path(self, path):
        """Point the log at another file."""
        with self._lock:
            self._path = path

    @property
    def path(self):
        with self._lock:
            return self._path

    # -- lifecycle -------------------------------------------------------
    def start(self):
        """Start the writer thread. Idempotent."""
        with self._lock:
            if self._running:
                return False
            # A fresh queue per run. The writer captures it locally, so a
            # restart can never hand the old thread the new queue.
            pending = queue.Queue(maxsize=self._queue.maxsize)
            self._queue = pending
            self._running = True
            thread = threading.Thread(
                target=self._writer,
                args=(pending,),
                name=self._name,
                daemon=True,
            )
            self._thread = thread
        thread.start()
        return True

    def stop(self):
        """Stop the writer thread. Never waits for it."""
        with self._lock:
            if not self._running:
                return False
            self._running = False
            thread = self._thread
            self._thread = None
        if thread is not None and thread.is_alive():
            # A sentinel wakes the writer up. If the queue is full the
            # record is simply dropped - shutdown must never block.
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass
        return True

    @property
    def running(self):
        with self._lock:
            return self._running

    # -- writing ---------------------------------------------------------
    def record(self, device_id, action_id, result, duration_ms, reason=None):
        """Queue one audit record. Never blocks, never raises."""
        # The device id and the action id are both bounded: the action id
        # comes from the phone, and an audit log is not a place to let a
        # caller write an arbitrary amount of text.
        entry = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime()),
            "device": str(device_id or "")[:64],
            "action": str(action_id or "")[:64],
            "result": str(result or "")[:32],
            "duration_ms": round(float(duration_ms or 0.0), 3),
        }
        if reason:
            entry["reason"] = str(reason)[:200]
        try:
            self._queue.put_nowait(entry)
            return True
        except queue.Full:
            with self._lock:
                self._dropped += 1
            return False

    def flush(self, timeout=2.0):
        """Wait for the queue to drain. Used by the tests."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._queue.unfinished_tasks == 0:
                return True
            time.sleep(0.01)
        return False

    @property
    def stats(self):
        with self._lock:
            return {
                "written": self._written,
                "dropped": self._dropped,
                "pending": self._queue.qsize(),
            }

    # -- internals -------------------------------------------------------
    def _writer(self, pending):
        """The writer loop. One file handle, one line per record.

        `pending` is the queue this run owns. It is passed in rather than
        read from `self._queue` so that a restart cannot make this thread
        consume the next run's records.
        """
        handle = None
        path = None
        try:
            while True:
                try:
                    entry = pending.get(timeout=0.5)
                except queue.Empty:
                    if not self.running:
                        break
                    continue
                try:
                    if entry is None:
                        break
                    try:
                        with self._lock:
                            current = self._path
                        if current != path:
                            if handle is not None:
                                handle.close()
                            handle = None
                            path = current
                        if not path:
                            continue
                        if handle is None:
                            folder = os.path.dirname(path)
                            if folder:
                                os.makedirs(folder, exist_ok=True)
                            handle = open(path, "a", encoding="utf-8")
                        # Roll the log over when the current file has
                        # grown past its cap: it becomes `<path>.1` and a
                        # fresh one takes its place. One generation of
                        # history is kept; within a file the log is still
                        # append-only.
                        try:
                            if handle.tell() > MAX_AUDIT_BYTES:
                                handle.close()
                                try:
                                    os.replace(path, path + ".1")
                                except Exception:
                                    pass
                                handle = open(path, "a", encoding="utf-8")
                        except Exception:
                            pass
                        handle.write(
                            json.dumps(entry, separators=(",", ":"), ensure_ascii=False)
                            + "\n"
                        )
                        handle.flush()
                        with self._lock:
                            self._written += 1
                    except Exception as exc:
                        print(f"[!] audit write failed: {exc!r}")
                        if handle is not None:
                            try:
                                handle.close()
                            except Exception:
                                pass
                            handle = None
                finally:
                    pending.task_done()
        finally:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
            with self._lock:
                # Only the *current* writer may clear the running flag.
                # An old thread that is still winding down after a
                # stop/start cycle must not switch off the new one, or
                # auditing would silently stop.
                if self._thread is threading.current_thread():
                    self._running = False
