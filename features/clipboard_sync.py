"""PC -> phone clipboard watcher: publishes changes, never stores them.

A small daemon thread watches the PC clipboard using the cheapest change
signal the platform offers (the Win32 clipboard sequence number when
available, otherwise a hash of the text it just read). When the sequence
changes it reads the new text and, if present, the new image, hashes both,
and publishes a `pc.clipboard` frame through the feature bus under the
`transfer` capability. Phones without that grant never receive the frame,
and - like every other feature here - no clipboard content is ever logged
or written to disk by this module.

Loop safety lives on both ends:

  * This watcher only publishes *changes*: a value identical to the last
    one it published is dropped.
  * The phone remembers what it last pushed to the PC and ignores the
    echo of its own text coming back.

The watcher never reads the clipboard on the server's event loop: it has
its own thread, started and stopped with the feature plane.
"""

from __future__ import annotations

import hashlib
import threading
import time

from .capabilities import CAP_TRANSFER

CHANNEL = "pc.clipboard"

DEFAULT_INTERVAL = 1.0


def _hash_text(text):
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:16]


def _hash_bytes(data):
    return hashlib.sha256(data or b"").hexdigest()[:16]


class ClipboardSyncService:
    """Watches the PC clipboard and publishes changes to granted phones."""

    def __init__(self, service, get_text, get_image=None, get_sequence=None,
                 interval=DEFAULT_INTERVAL, capability=CAP_TRANSFER):
        self._service = service
        self._get_text = get_text
        self._get_image = get_image
        self._get_sequence = get_sequence
        self._interval = max(0.2, float(interval or DEFAULT_INTERVAL))
        self._capability = capability
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._last_seq = None
        self._last_text_hash = ""
        self._last_image_hash = ""
        self._stats = {"published_text": 0, "published_image": 0, "checks": 0}

    # -- lifecycle ---------------------------------------------------------
    def start(self):
        """Start the watcher thread once. Returns False if already up."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return False
            self._stop.clear()
            thread = threading.Thread(
                target=self._run, name="zynk-clipwatch", daemon=True)
            self._thread = thread
            thread.start()
        return True

    def stop(self, timeout=2.0):
        """Signal the watcher to finish and join it briefly."""
        self._stop.set()
        with self._lock:
            thread = self._thread
        if (thread is not None and thread.is_alive()
                and thread is not threading.current_thread()):
            thread.join(timeout=float(timeout))
        with self._lock:
            if self._thread is thread:
                self._thread = None
        return True

    def stats(self):
        with self._lock:
            data = dict(self._stats)
            data["running"] = bool(
                self._thread is not None and self._thread.is_alive())
            data["last_text_hash"] = self._last_text_hash
            data["last_image_hash"] = self._last_image_hash
        return data

    # -- one watcher tick (also used directly by tests) --------------------
    def check_once(self, publish=True):
        """Read the clipboard once; publish anything new.

        With publish=False this only primes the baseline hashes (used at
        startup so whatever is already copied is not treated as new).
        Returns a list of the payloads published (also handy in tests).
        Never raises: a clipboard that cannot be read this tick is simply
        skipped until the next one.
        """
        published = []
        seq = None
        if self._get_sequence is not None:
            try:
                seq = self._get_sequence()
            except Exception:
                seq = None
        first = False
        with self._lock:
            self._stats["checks"] += 1
            if self._last_seq is None and seq is not None:
                # First sighting of a sequence number: remember it, but do
                # not skip reading - the initial hash baseline is missing.
                first = True
            unchanged = (
                seq is not None and not first and seq == self._last_seq)
            if not unchanged:
                self._last_seq = seq
        if unchanged:
            return published

        text = ""
        try:
            text = self._get_text() or ""
        except Exception:
            text = ""
        if not isinstance(text, str):
            text = ""
        text_hash = _hash_text(text) if text else ""
        with self._lock:
            text_changed = bool(text) and text_hash != self._last_text_hash
            if text:
                self._last_text_hash = text_hash
        if text_changed and publish:
            payload = {"kind": "text", "text": text, "hash": text_hash}
            if self._publish(payload):
                with self._lock:
                    self._stats["published_text"] += 1
                published.append(payload)

        if self._get_image is not None:
            image = None
            try:
                image = self._get_image()
            except Exception:
                image = None
            if isinstance(image, (bytes, bytearray)) and image:
                image_hash = _hash_bytes(bytes(image))
                with self._lock:
                    image_changed = image_hash != self._last_image_hash
                    self._last_image_hash = image_hash
                if image_changed and publish:
                    payload = {"kind": "image", "hash": image_hash}
                    if self._publish(payload):
                        with self._lock:
                            self._stats["published_image"] += 1
                        published.append(payload)
        return published

    def _publish(self, payload):
        try:
            self._service.publish(
                CHANNEL, payload, capability=self._capability)
        except Exception:
            return False
        return True

    # -- worker -------------------------------------------------------------
    def _run(self):
        # Baseline first, without publishing: whatever is already on the
        # PC clipboard when Zynk starts is not "new".
        try:
            self.check_once(publish=False)
        except Exception:
            pass
        while not self._stop.wait(self._interval):
            try:
                self.check_once()
            except Exception:
                pass
        with self._lock:
            self._thread = None


# Short alias for callers/tests.
ClipboardSync = ClipboardSyncService
