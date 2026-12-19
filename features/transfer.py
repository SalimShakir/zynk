"""Phone <-> PC file transfer: a small shared folder, safely addressed.

The transfer path is deliberately not the input WebSocket. Files are
streamed over dedicated authenticated HTTP routes, so a large upload can
never interleave with, or delay, pad / touchpad / gyro frames.

The rules this module keeps:

  * **Names are never paths.** A phone sends a display name; the store
    sanitises it to one basename inside its own folder. There is no
    way to address another directory.
  * **Writes are atomic.** An upload lands in a hidden temp file in the
    same folder and is renamed into place only when complete, so the
    phone never lists or downloads a half-written file.
  * **Names never collide.** An existing file is never overwritten: a
    second `report.pdf` becomes `report (2).pdf`, and concurrent uploads
    reserve their names before writing.
  * **Bounded.** One upload is capped in bytes and the listing is capped
    in count. The HTTP layer streams request bodies off the event loop.
  * **Quiet.** File paths and contents are never logged or written to
    the feature audit log.

This module only contains the synchronous folder operations; all of
them are cheap except reads/writes, which the HTTP handlers run in an
executor.
"""

from __future__ import annotations

import os
import secrets
import threading
import time

# One upload limit. Large enough for photos, documents and short video
# clips without making a single request able to fill the disk.
MAX_TRANSFER_BYTES = 512 * 1024 * 1024
MAX_FILENAME = 120
MAX_LIST_ITEMS = 200
UPLOAD_CHUNK = 256 * 1024

# Characters that are invalid in a Windows file name (the strictest
# target, so a name created here is valid everywhere).
_BAD_NAME_CHARS = '<>:"|?*'
_RESERVED_STEMS = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{i}" for i in range(1, 10)]
    + [f"LPT{i}" for i in range(1, 10)]
)


class TransferError(Exception):
    """A transfer failure with a short, closed wire code.

    The message is the code itself: callers map it to a JSON error
    field and never echo user content or a path.
    """

    def __init__(self, code):
        self.code = str(code or "unavailable")
        super().__init__(self.code)


def sanitize_filename(value, limit=MAX_FILENAME):
    """Untrusted name -> one safe basename, or "" when unusable.

    Both slash styles are treated as path separators; only the last
    component survives. Control characters become spaces, Windows-
    illegal characters become underscores, and trailing dots/spaces are
    removed. Reserved device names are prefixed so they cannot name a
    device on Windows.
    """
    if not isinstance(value, str):
        return ""
    name = value.replace("\\", "/").rsplit("/", 1)[-1]
    chars = []
    for ch in name:
        code = ord(ch)
        if code < 32 or code == 127:
            chars.append(" ")
        elif ch in _BAD_NAME_CHARS:
            chars.append("_")
        else:
            chars.append(ch)
    name = "".join(chars).strip().rstrip(" .")
    if not name or name in (".", ".."):
        return ""
    stem = name.split(".", 1)[0].strip()
    if not stem:
        return ""
    if stem.upper() in _RESERVED_STEMS:
        name = "_" + name
    limit = max(1, int(limit or MAX_FILENAME))
    if len(name) > limit:
        base, ext = os.path.splitext(name)
        if len(ext) > 16:
            ext = ext[:16]
        room = max(1, limit - len(ext))
        name = (base[:room] + ext)[:limit].rstrip(" .")
    if not name or name in (".", ".."):
        return ""
    return name


# A shorter name for callers coming from the server's clipboard/transfer
# vocabulary.
safe_filename = sanitize_filename


def _clean_mtime(value):
    try:
        return int(value * 1000)
    except Exception:
        return 0


class Upload:
    """One in-progress atomic upload. Create it with `begin_upload`.

    `write` and `commit` are synchronous file operations; the HTTP
    handler runs them in an executor. `abort` is idempotent and removes
    the temp file without touching an existing destination.
    """

    def __init__(self, store, fh, temp_path, original_name, reserved_name,
                 limit=None):
        self._store = store
        self._fh = fh
        self._temp_path = temp_path
        self._original = original_name
        self._reserved_name = reserved_name
        self.limit = store.max_bytes if limit is None else max(1, int(limit))
        self._lock = threading.Lock()
        self._size = 0
        self._closed = False
        self._committed = False
        self._name = reserved_name

    @property
    def name(self):
        return self._name

    @property
    def size(self):
        return self._size

    def write(self, chunk):
        """Append `chunk` (bytes-like), enforcing the size cap."""
        if not isinstance(chunk, (bytes, bytearray, memoryview)):
            raise TransferError("unavailable")
        if not chunk:
            return
        with self._lock:
            if self._closed or self._fh is None:
                raise TransferError("unavailable")
            new_size = self._size + len(chunk)
            if new_size > self.limit:
                raise TransferError("too_large")
            try:
                self._fh.write(chunk)
            except Exception:
                raise TransferError("unavailable")
            self._size = new_size

    def commit(self):
        """Close, flush and atomically move into the shared folder."""
        with self._lock:
            if self._closed:
                raise TransferError("unavailable")
            self._closed = True
            fh = self._fh
            self._fh = None
            if fh is not None:
                try:
                    fh.flush()
                    fh.close()
                except Exception:
                    self._unlink_temp_locked()
                    self._release_locked()
                    raise TransferError("unavailable")
            store = self._store
            try:
                with store._lock:
                    name = self._reserved_name
                    if not name or os.path.exists(
                        os.path.join(store.root, name)
                    ):
                        name = store._unique_name_locked(self._original)
                        if self._reserved_name:
                            store._reserved.discard(self._reserved_name)
                        store._reserved.add(name)
                        self._reserved_name = name
                    dest = os.path.join(store.root, name)
                    os.replace(self._temp_path, dest)
                    self._name = name
                    self._committed = True
                    store._reserved.discard(name)
                    self._reserved_name = None
            except Exception:
                self._unlink_temp_locked()
                with store._lock:
                    if self._reserved_name:
                        store._reserved.discard(self._reserved_name)
                        self._reserved_name = None
                raise TransferError("unavailable")
            try:
                st = os.stat(dest)
                size = int(st.st_size)
                mtime = _clean_mtime(st.st_mtime)
            except OSError:
                size = int(self._size)
                mtime = int(time.time() * 1000)
            return {"name": name, "size": size, "mtime": mtime}

    def abort(self):
        """Discard the upload and its temp file. Safe to call twice."""
        with self._lock:
            if self._committed:
                return False
            self._closed = True
            fh = self._fh
            self._fh = None
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
            self._unlink_temp_locked()
            self._release_locked()
            return True

    def _unlink_temp_locked(self):
        path = self._temp_path
        if not path:
            return
        try:
            os.unlink(path)
        except OSError:
            pass

    def _release_locked(self):
        store = self._store
        with store._lock:
            if self._reserved_name:
                store._reserved.discard(self._reserved_name)
                self._reserved_name = None


class TransferStore:
    """The PC's shared folder for phone transfers."""

    def __init__(self, root, max_bytes=MAX_TRANSFER_BYTES):
        self.root = os.path.abspath(str(root))
        self.max_bytes = max(1, int(max_bytes))
        self._lock = threading.Lock()
        self._reserved = set()

    def _ensure_root(self):
        try:
            os.makedirs(self.root, exist_ok=True)
        except Exception:
            raise TransferError("unavailable")

    def _unique_name_locked(self, name):
        """A free name in `self.root`, considering reserved uploads."""
        def taken(candidate):
            if candidate in self._reserved:
                return True
            try:
                return os.path.exists(os.path.join(self.root, candidate))
            except OSError:
                return True

        if not taken(name):
            return name
        base, ext = os.path.splitext(name)
        for index in range(2, 1000):
            candidate = f"{base} ({index}){ext}"
            if len(candidate) > MAX_FILENAME:
                room = max(1, MAX_FILENAME - len(ext) - 8)
                candidate = f"{base[:room]} ({index}){ext}"[:MAX_FILENAME]
            if not taken(candidate):
                return candidate
        candidate = f"{base[:48]}-{secrets.token_hex(4)}{ext}"[:MAX_FILENAME]
        return candidate

    def begin_upload(self, name, max_bytes=None):
        """Reserve a unique name and open a hidden temp file."""
        original = sanitize_filename(name)
        if not original:
            raise TransferError("bad_name")
        limit = self.max_bytes if max_bytes is None else max(1, int(max_bytes))
        with self._lock:
            self._ensure_root()
            reserved = self._unique_name_locked(original)
            temp_name = f".zynk-upload-{secrets.token_hex(8)}.part"
            temp_path = os.path.join(self.root, temp_name)
            try:
                fh = open(temp_path, "xb")
            except Exception:
                raise TransferError("unavailable")
            self._reserved.add(reserved)
        return Upload(self, fh, temp_path, original, reserved, limit=limit)

    def save_bytes(self, name, data):
        """Synchronous convenience for small writes and tests."""
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise TransferError("unavailable")
        upload = self.begin_upload(name)
        try:
            upload.write(data)
            return upload.commit()
        except Exception:
            upload.abort()
            raise

    def list_files(self):
        """Newest-first listing of downloadable files, bounded."""
        files = []
        try:
            with os.scandir(self.root) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        name = entry.name
                        if name.startswith(".zynk-upload-"):
                            continue
                        if sanitize_filename(name) != name:
                            continue
                        st = entry.stat(follow_symlinks=False)
                        files.append({
                            "name": name,
                            "size": int(st.st_size),
                            "mtime": _clean_mtime(st.st_mtime),
                        })
                    except OSError:
                        continue
                    if len(files) >= MAX_LIST_ITEMS * 4:
                        break
        except FileNotFoundError:
            return []
        except OSError:
            raise TransferError("unavailable")
        files.sort(key=lambda item: (-item["mtime"], item["name"].lower()))
        return files[:MAX_LIST_ITEMS]

    def resolve_download(self, name):
        """Absolute path for one listed file, or None.

        Only a name that already is its own sanitised basename can be
        resolved. The resolved path is checked to sit directly in the
        shared folder, and symlinks are never served.
        """
        if not isinstance(name, str) or not name:
            return None
        if sanitize_filename(name) != name:
            return None
        path = os.path.join(self.root, name)
        try:
            if os.path.dirname(os.path.abspath(path)) != self.root:
                return None
            if os.path.islink(path) or not os.path.isfile(path):
                return None
        except OSError:
            return None
        return path


# Convenience names used by the server and tests.
safe_name = sanitize_filename
TransferUpload = Upload
