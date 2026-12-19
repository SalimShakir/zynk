"""Capability grants: what a paired phone is allowed to ask for.

Every feature action names the capability it needs. A phone may only run
an action whose capability the *owner* has granted to that phone, and the
default for every capability and every device is "not granted".

The grants live in their own file, next to the other per-user state, and
are keyed by a stable, non-secret device id - never by the device token,
which is a bearer credential and must not be written to a second file or
to the audit log.

Only the PC changes grants. The phone-facing path can read them (to answer
"not granted") but there is no phone-reachable way to add one.

The real-time input path is deliberately not part of this. It is not
routed through the action registry and it is not affected by grants: it
keeps working exactly as it did, which is the whole point of the frozen
input path.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading

# The capability ids. A feature action names exactly one of these, and an
# action whose capability is not in this set cannot be registered at all.
CAP_MONITOR = "monitor"
CAP_PC = "pc"
CAP_AUDIO = "audio"
CAP_AUTOMATION = "automation"
CAP_NOTIFY = "notify"
CAP_DISPLAY = "display"
# File transfer: the phone may list, upload and download files in the PC's
# shared transfer folder. Separate from every inspection/control grant, so
# trusting a phone with the pad does not implicitly expose a folder.
CAP_TRANSFER = "transfer"
# Developer activity - the M5 capability. It is deliberately its own
# capability and not a widening of `notify`: `notify` mirrors operating
# system notifications, while this one carries *developer* content -
# session titles, project paths, progress and errors. A phone that was
# trusted with the former has not been trusted with the latter.
CAP_DEVACTIVITY = "devactivity"

CAPABILITIES = {
    CAP_MONITOR: "Read machine telemetry (CPU, RAM, disk, network).",
    CAP_PC: "Inspect the PC (window list, focus, processes).",
    CAP_AUDIO: "Control audio devices and per-app mixers.",
    CAP_AUTOMATION: "Create and edit automation rules.",
    CAP_NOTIFY: "Mirror PC notifications to the phone.",
    CAP_DISPLAY: "Change display settings (brightness).",
    CAP_DEVACTIVITY: "Receive developer activity events (sessions, projects, progress).",
    CAP_TRANSFER: "Transfer files between the phone and the PC's shared folder.",
}

# How a capability is described to the owner in the desktop app.
CAPABILITY_LABELS = {
    CAP_MONITOR: "Monitoring",
    CAP_PC: "PC inspection",
    CAP_AUDIO: "Audio control",
    CAP_AUTOMATION: "Automations",
    CAP_NOTIFY: "PC notifications",
    CAP_DISPLAY: "Display control",
    CAP_DEVACTIVITY: "Developer activity",
    CAP_TRANSFER: "File transfer",
}

# The shape of a device fingerprint: 16 lowercase hex characters.
DEVICE_ID_LENGTH = 16


def is_device_id(value):
    """True when `value` looks like a device fingerprint.

    The owner-facing API only ever accepts fingerprints. That is what
    keeps a raw device token out of the capability store: a caller that
    passes a token by mistake is refused rather than persisting a bearer
    credential to disk.
    """
    text = str(value or "")
    if len(text) != DEVICE_ID_LENGTH:
        return False
    return all(char in "0123456789abcdef" for char in text)


def device_id(token):
    """A stable, non-secret id for a paired device.

    The device token is a bearer credential: whoever holds it may use the
    phone's slot. It must never be written to the capability store or the
    audit log, so grants and audit entries are keyed by this fingerprint
    instead. It is stable for the life of the pairing, safe to show the
    owner, and useless to anyone who does not already hold the token.

    An empty token has no fingerprint at all: it returns "", which can
    never match a grant. A caller that forgets to identify the device
    therefore gets default-deny rather than a shared identity.
    """
    value = str(token or "").strip()
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


class CapabilityStore:
    """Per-device capability grants. Owner-controlled, default-deny.

    The store is the only place a grant can be created, and the only
    callers of `grant` / `revoke` are on the PC side of the product.
    """

    def __init__(self, path=None):
        self._lock = threading.RLock()
        self._path = path
        self._grants = {}          # device id -> set of capability ids
        self._load()

    # -- storage ----------------------------------------------------------
    def set_path(self, path):
        """Point the store at another file and reload it."""
        with self._lock:
            self._path = path
            self._grants = {}
            self._load()

    @property
    def path(self):
        with self._lock:
            return self._path

    def _load(self):
        if not self._path:
            return
        try:
            with open(self._path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            devices = data.get("devices") if isinstance(data, dict) else None
            if not isinstance(devices, dict):
                return
            clean = {}
            for dev, caps in devices.items():
                # Only a fingerprint may live in this file. A key that is
                # not one is dropped rather than carried forward: if an
                # older version ever wrote a raw token here, it is
                # scrubbed instead of being kept alive.
                if not is_device_id(dev):
                    continue
                if not isinstance(caps, dict):
                    continue
                granted = {
                    cap for cap, on in caps.items()
                    if on and cap in CAPABILITIES
                }
                if granted:
                    clean[str(dev)] = granted
            self._grants = clean
        except FileNotFoundError:
            pass
        except Exception as exc:
            print(f"[!] Could not read the capability store: {exc!r}")

    def _save(self):
        if not self._path:
            return
        try:
            payload = {
                "version": 1,
                "devices": {
                    dev: {cap: True for cap in sorted(caps)}
                    for dev, caps in self._grants.items()
                },
            }
            blob = json.dumps(payload, indent=2).encode("utf-8")
            folder = os.path.dirname(self._path)
            if folder:
                os.makedirs(folder, exist_ok=True)
            tmp = self._path + ".tmp"
            with open(tmp, "wb") as fh:
                fh.write(blob)
            os.replace(tmp, self._path)
        except Exception as exc:
            print(f"[!] Could not save the capability store: {exc!r}")

    # -- reading ----------------------------------------------------------
    def grants(self, device):
        """The capabilities granted to one device."""
        with self._lock:
            return set(self._grants.get(str(device), ()))

    def has(self, device, capability):
        """True when the owner granted `capability` to `device`."""
        if not device or capability not in CAPABILITIES:
            return False
        with self._lock:
            return capability in self._grants.get(str(device), ())

    def devices(self):
        """Every device that holds at least one grant."""
        with self._lock:
            return sorted(self._grants)

    # -- writing (PC side only) -------------------------------------------
    def grant(self, device, capability):
        """Grant one capability to one device.

        Only a device *fingerprint* is accepted. That is the invariant
        that keeps a bearer credential out of this file: a caller that
        passes a raw device token by mistake is refused rather than
        persisted.
        """
        if not is_device_id(device) or capability not in CAPABILITIES:
            return False
        with self._lock:
            self._grants.setdefault(str(device), set()).add(capability)
            self._save()
            return True

    def revoke(self, device, capability):
        """Withdraw one capability from one device."""
        if not is_device_id(device):
            return False
        with self._lock:
            caps = self._grants.get(str(device))
            if not caps or capability not in caps:
                return False
            caps.discard(capability)
            if not caps:
                self._grants.pop(str(device), None)
            self._save()
            return True

    def revoke_all(self, device):
        """Withdraw every capability from one device."""
        if not is_device_id(device):
            return False
        with self._lock:
            if str(device) not in self._grants:
                return False
            self._grants.pop(str(device), None)
            self._save()
            return True
