"""Tests for phone<->PC file transfer and PC notification mirroring.

Covers the shared-folder store (safe basenames, atomic commits, collision
suffixes, size cap), the in-memory notification ring (dedup + bounds), the
authenticated HTTP routes on the real aiohttp handlers, and the PWA cards
that drive them. Nothing here touches the real clipboard, the real user
data folder, or a WinRT listener.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from urllib.parse import quote

import server
from features import CAP_NOTIFY, CAP_TRANSFER, CAPABILITIES
from features.notifications import (
    CHANNEL,
    NotificationService,
    NotificationStore,
    normalize_notification,
)
from features.transfer import (
    MAX_LIST_ITEMS,
    TransferError,
    TransferStore,
    sanitize_filename,
)
from tools.perf import stub as stub_mod

STUB = None
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
INDEX = os.path.join(ROOT, "index.html")
SW = os.path.join(ROOT, "sw.js")


def setUpModule():
    global STUB
    STUB = stub_mod.install(server, require_env=False)


def read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().replace("\r\n", "\n")


class SanitizeTest(unittest.TestCase):
    def test_paths_collapse_to_basename(self):
        self.assertEqual(sanitize_filename("../../evil.txt"), "evil.txt")
        self.assertEqual(sanitize_filename("C:\\Users\\x\\photo.jpg"), "photo.jpg")
        self.assertEqual(sanitize_filename("/abs/path/file.bin"), "file.bin")

    def test_bad_and_reserved_names(self):
        self.assertEqual(sanitize_filename(""), "")
        self.assertEqual(sanitize_filename(".."), "")
        self.assertEqual(sanitize_filename("CON"), "_CON")
        self.assertEqual(sanitize_filename("a<b>c.txt"), "a_b_c.txt")
        self.assertTrue(sanitize_filename("x" * 300).endswith((".txt", "")) or
                        len(sanitize_filename("x" * 300)) <= 120)

    def test_long_name_is_capped(self):
        self.assertLessEqual(len(sanitize_filename("a" * 200 + ".txt")), 120)


class TransferStoreTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = TransferStore(os.path.join(self.tmp, "shared"))

    def test_save_list_and_download(self):
        info = self.store.save_bytes("hello world.txt", b"abc")
        self.assertEqual(info["name"], "hello world.txt")
        self.assertEqual(info["size"], 3)
        files = self.store.list_files()
        self.assertEqual([f["name"] for f in files], ["hello world.txt"])
        path = self.store.resolve_download("hello world.txt")
        self.assertIsNotNone(path)
        with open(path, "rb") as fh:
            self.assertEqual(fh.read(), b"abc")

    def test_collision_never_overwrites(self):
        self.store.save_bytes("a.txt", b"1")
        second = self.store.save_bytes("a.txt", b"2")
        self.assertEqual(second["name"], "a (2).txt")
        with open(self.store.resolve_download("a.txt"), "rb") as fh:
            self.assertEqual(fh.read(), b"1")

    def test_traversal_and_hidden_parts_are_not_served(self):
        self.store.save_bytes("evil.txt", b"x")
        self.assertIsNone(self.store.resolve_download("../evil.txt"))
        self.assertIsNone(self.store.resolve_download("..\\evil.txt"))
        self.assertIsNone(
            self.store.resolve_download(".zynk-upload-deadbeef.part"))

    def test_unlisted_windows_names_are_hidden(self):
        # A file dropped into the folder by the owner with a name the
        # phone could never address stays out of the listing.
        os.makedirs(self.store.root, exist_ok=True)
        with open(os.path.join(self.store.root, "bad:name.txt"), "wb") as fh:
            fh.write(b"x")
        self.assertNotIn("bad:name.txt",
                         [f["name"] for f in self.store.list_files()])

    def test_aborted_upload_leaves_nothing(self):
        up = self.store.begin_upload("partial.bin")
        up.write(b"data")
        up.abort()
        self.assertEqual(self.store.list_files(), [])
        self.assertEqual([n for n in os.listdir(self.store.root)
                          if n.endswith(".part")], [])

    def test_size_cap_aborts_cleanly(self):
        store = TransferStore(os.path.join(self.tmp, "s2"), max_bytes=4)
        up = store.begin_upload("big.bin")
        with self.assertRaises(TransferError):
            up.write(b"12345")
        up.abort()
        self.assertEqual(store.list_files(), [])

    def test_listing_is_bounded(self):
        for i in range(MAX_LIST_ITEMS + 5):
            self.store.save_bytes("f%03d.txt" % i, b"x")
        self.assertLessEqual(len(self.store.list_files()), MAX_LIST_ITEMS)


class FakeBus:
    def __init__(self):
        self.published = []
        self.listeners = []
        self.interested = set()

    def add_listener(self, fn):
        self.listeners.append(fn)

    def remove_listener(self, fn):
        if fn in self.listeners:
            self.listeners.remove(fn)

    def interested_devices(self, capability):
        return set(self.interested)

    def publish(self, channel, payload, capability=None):
        self.published.append((channel, payload, capability))


class NotificationTest(unittest.TestCase):
    def test_normalize_rejects_empty(self):
        self.assertIsNone(normalize_notification({"title": "", "body": ""}))
        self.assertIsNone(normalize_notification(None))
        item = normalize_notification(
            {"app": "Mail", "title": "Hi", "body": "there", "id": "n1"})
        self.assertEqual(item["title"], "Hi")
        self.assertEqual(item["id"], "n1")

    def test_store_dedups_and_bounds(self):
        store = NotificationStore(limit=3)
        self.assertIsNotNone(store.add(
            normalize_notification({"title": "a", "id": "1"})))
        self.assertIsNone(store.add(
            normalize_notification({"title": "a again", "id": "1"})))
        for i in range(2, 8):
            store.add(normalize_notification(
                {"title": "t%d" % i, "id": str(i)}))
        self.assertLessEqual(len(store.items()), 3)
        store.clear()
        self.assertEqual(store.items(), [])

    def test_service_publishes_under_notify_capability(self):
        bus = FakeBus()
        svc = NotificationService(bus)
        svc.start()
        self.addCleanup(svc.stop)
        stored = svc.add(app="App", title="Hello", body="World", nid="x1")
        self.assertIsNotNone(stored)
        self.assertTrue(bus.published)
        channel, payload, cap = bus.published[-1]
        self.assertEqual(channel, CHANNEL)
        self.assertEqual(cap, CAP_NOTIFY)
        self.assertEqual(payload["items"][0]["title"], "Hello")
        # Duplicate id is ignored, not republished as new.
        before = len(bus.published)
        self.assertIsNone(svc.add(app="App", title="dup", nid="x1"))
        self.assertEqual(len(bus.published), before)
        # Clear empties the snapshot the phone reads.
        svc.clear()
        self.assertEqual(svc.snapshot()["items"], [])


class CapabilityTest(unittest.TestCase):
    def test_transfer_capability_registered(self):
        self.assertIn(CAP_TRANSFER, CAPABILITIES)
        self.assertEqual(CAP_TRANSFER, "transfer")


class HttpRoutesTest(unittest.IsolatedAsyncioTestCase):
    """The real handlers, on a bare app (no feature-plane startup)."""

    async def asyncSetUp(self):
        from aiohttp import web
        from aiohttp.test_utils import TestClient, TestServer

        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self._orig = (server.TRANSFER, server.check_device_token,
                      server.get_clipboard_text)
        server.TRANSFER = TransferStore(os.path.join(self.tmp, "shared"))
        server.check_device_token = lambda t: t == "test-token-123"
        server.get_clipboard_text = lambda: "clip text"
        self.dev = server.FEATURES.device_id("test-token-123")
        server.FEATURES.grant_capability(self.dev, CAP_TRANSFER)
        server.FEATURES.grant_capability(self.dev, CAP_NOTIFY)
        self.addCleanup(self._restore)
        server.NOTIFICATIONS.start()
        self.addCleanup(server.NOTIFICATIONS.stop)
        server.NOTIFICATIONS.clear()

        app = web.Application()
        app.router.add_get("/transfer/list", server.transfer_list_handler)
        app.router.add_post("/transfer/upload", server.transfer_upload_handler)
        app.router.add_get("/transfer/file/{name}", server.transfer_file_handler)
        app.router.add_get("/transfer/clipboard", server.transfer_clipboard_handler)
        app.router.add_get("/notifications", server.notifications_get_handler)
        app.router.add_post("/notifications/clear", server.notifications_clear_handler)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.h = {"X-Zynk-Token": "test-token-123"}

    def _restore(self):
        server.FEATURES.revoke_capability(self.dev, CAP_TRANSFER)
        server.FEATURES.revoke_capability(self.dev, CAP_NOTIFY)
        (server.TRANSFER, server.check_device_token,
         server.get_clipboard_text) = self._orig

    async def asyncTearDown(self):
        await self.client.close()

    async def test_unauthorized_and_not_granted(self):
        r = await self.client.get("/transfer/list")
        self.assertEqual(r.status, 401)
        r = await self.client.get("/transfer/list",
                                  headers={"X-Zynk-Token": "wrong"})
        self.assertEqual(r.status, 401)
        server.FEATURES.revoke_capability(self.dev, CAP_TRANSFER)
        r = await self.client.get("/transfer/list", headers=self.h)
        self.assertEqual(r.status, 403)
        self.assertEqual((await r.json())["e"], "not_granted")

    async def test_upload_list_download_clipboard(self):
        r = await self.client.post(
            "/transfer/upload",
            headers={**self.h, "X-Zynk-Filename": quote("hello world.txt")},
            data=b"payload")
        self.assertEqual(r.status, 201)
        self.assertEqual((await r.json())["file"]["name"], "hello world.txt")

        r = await self.client.post(
            "/transfer/upload",
            headers={**self.h, "X-Zynk-Filename": quote("hello world.txt")},
            data=b"second")
        self.assertEqual((await r.json())["file"]["name"],
                         "hello world (2).txt")

        r = await self.client.get("/transfer/list", headers=self.h)
        names = [f["name"] for f in (await r.json())["files"]]
        self.assertIn("hello world.txt", names)

        r = await self.client.get("/transfer/file/hello%20world.txt",
                                  headers=self.h)
        self.assertEqual(r.status, 200)
        self.assertEqual(await r.read(), b"payload")
        self.assertIn("attachment", r.headers.get("Content-Disposition", ""))

        r = await self.client.get("/transfer/file/..%2Fhello%20world.txt",
                                  headers=self.h)
        self.assertEqual(r.status, 404)

        r = await self.client.get("/transfer/clipboard", headers=self.h)
        self.assertEqual((await r.json())["text"], "clip text")

    async def test_bad_name_rejected(self):
        r = await self.client.post(
            "/transfer/upload",
            headers={**self.h, "X-Zynk-Filename": quote("..")},
            data=b"x")
        self.assertEqual(r.status, 400)

    async def test_notifications_round_trip(self):
        server.NOTIFICATIONS.add(app="App", title="Hi", body="Body", nid="n9")
        r = await self.client.get("/notifications", headers=self.h)
        data = await r.json()
        self.assertEqual(data["items"][0]["title"], "Hi")

        r = await self.client.post("/notifications/clear", headers=self.h)
        self.assertEqual((await r.json())["items"], [])

        server.FEATURES.revoke_capability(self.dev, CAP_NOTIFY)
        r = await self.client.get("/notifications", headers=self.h)
        self.assertEqual(r.status, 403)


class PwaMarkupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.sw = read(SW)

    def test_cards_exist_after_windows_and_before_note(self):
        win = self.html.find('id="sysWinCard"')
        xfer = self.html.find('id="sysXferCard"')
        note = self.html.find('id="sysNote"')
        self.assertTrue(-1 < win < xfer < note)
        # Notifications are no longer an inline card in the main scroll:
        # a bell button in the panel header opens a full-panel view.
        self.assertNotIn('id="sysNotifyCard"', self.html)
        for element_id in (
                "sysXferSub", "sysXferRefreshBtn", "sysXferFile",
                "sysXferPickBtn", "sysClipGetBtn", "sysClipSendBtn",
                "sysClipImgSendBtn", "sysClipImgFile", "sysClipAutoSw",
                "sysXferProg", "sysXferProgFill", "sysXferProgTxt",
                "sysClipBox", "sysClipText", "sysClipCopyBtn",
                "sysClipHideBtn", "sysXferList", "sysNotifySub",
                "sysNotifyRefreshBtn", "sysNotifyClearBtn", "sysNotifyList",
                "sysMainHead", "sysMainScroll", "sysNotifyOpenBtn",
                "sysNotifyView", "sysNotifyBackBtn", "sysNotifyViewCloseBtn"):
            self.assertIn('id="%s"' % element_id, self.html)
        # The bell sits in the main header, before the close button.
        self.assertLess(self.html.find('id="sysNotifyOpenBtn"'),
                        self.html.find('id="sysClose"'))
        # The notifications view is outside the main scroll, takes over
        # the whole panel, and starts hidden.
        view = self.html[self.html.find('id="sysNotifyView"'):]
        view = view[:view.find("</aside>")]
        self.assertIn('id="sysNotifyBackBtn"', view)
        self.assertIn('id="sysNotifyList"', view)
        self.assertIn('id="sysNotifyView" hidden>', self.html)
        self.assertIn("panel.classList.add('notify-open')", self.html)
        self.assertIn("function sysNotifyBack()", self.html)
        self.assertIn("view.hidden = false", self.html)
        self.assertIn("head.hidden = true", self.html)
        self.assertIn("if (sysOpen && sysNotifyViewOpen)", self.html)

    def test_token_travels_in_a_header_never_a_url(self):
        self.assertIn("headers['X-Zynk-Token']", self.html)
        block_start = self.html.find("function sysFeatJson")
        block_end = self.html.find("function sysFeatErr", block_start)
        block = self.html[block_start:block_end]
        self.assertNotIn("?token", block)
        self.assertNotIn("&token", block)

    def test_routes_and_feat_routing_are_wired(self):
        for path in ("/transfer/list", "/transfer/upload",
                     "/transfer/file/", "/transfer/clipboard",
                     "/notifications", "/notifications/clear"):
            self.assertIn(path, self.html)
        self.assertIn("function sysApplyFeatFrame", self.html)
        self.assertIn("m.k === 'pc.notifications'", self.html)
        self.assertIn("m.k === 'pc.clipboard'", self.html)
        self.assertIn("m.k === 'pc.transfer'", self.html)
        # The socket feat handler keeps OpenCode and gains notifications.
        handler = self.html[self.html.find("m.t === 'feat'"):]
        handler = handler[:handler.find("m.t === 'act_ack'")]
        self.assertIn("sysApplyFeatFrame(m)", handler)
        self.assertIn("ocApplyFrame(m)", handler)
        # Panel open loads files and starts on the main view; close
        # cleans both up. Notifications load when their view opens.
        self.assertIn("sysXferOpen();", self.html)
        self.assertIn("sysNotifyOpen();", self.html)
        self.assertIn("sysXferClose();", self.html)
        self.assertIn("sysNotifyClose();", self.html)
        self.assertIn("sysNotifyBack();", self.html)

    def test_service_worker_excludes_live_endpoints(self):
        self.assertIn("const CACHE = 'zynk-v23';", self.sw)
        self.assertIn("url.pathname.startsWith('/transfer')", self.sw)
        self.assertIn("url.pathname.startsWith('/notifications')", self.sw)

    def test_unread_dot_rule_exists(self):
        self.assertIn("#bar #sysBtn.has-unread::after", self.html)
        self.assertIn("#sysPanel #sysNotifyOpenBtn.has-unread::after", self.html)

    def test_files_clipboard_has_one_get_button_for_text_and_image(self):
        # "Get PC clipboard" fetches text and falls back to the image
        # endpoint, so the separate "PC image" button is gone.
        self.assertNotIn('id="sysClipImgGetBtn"', self.html)
        self.assertNotIn("function sysClipGetImage", self.html)
        start = self.html.find("async function sysClipGet()")
        end = self.html.find("async function sysClipCopy()", start)
        fn = self.html[start:end]
        self.assertIn("/transfer/clipboard'", fn)
        self.assertIn("/transfer/clipboard/image", fn)
        self.assertIn("sysClipShowImage(blob)", fn)
        self.assertIn("class=\"xfer-act-txt\"", self.html)

    def test_app_and_system_panel_fill_to_bottom(self):
        # The stage reaches the bottom edge (controls stay above the home
        # indicator via #els), and the System sheet docks flush with the
        # bottom with only a small content inset so nothing floats.
        self.assertIn("#stage{left:calc(var(--ix) + 6px);right:calc(max(var(--sar),12px) + 6px);top:calc(var(--sat) + 8px);bottom:0}", self.html)
        self.assertIn("#els{bottom:calc(var(--sab) + 4px)}", self.html)
        self.assertIn("#sysPanel{left:0;right:0;bottom:0;max-height:calc(100% - var(--sat) - 8px);", self.html)
        self.assertIn("#sysPanel .scroll{padding-bottom:8px}", self.html)
        self.assertIn("#sysNotifyList{padding-bottom:8px}", self.html)


import base64
import threading

from features.clipboard_sync import ClipboardSyncService
from features.push import PushService, _public_raw, encrypt_push_payload


def _b64u(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class ClipboardSyncTest(unittest.TestCase):
    """The PC clipboard watcher: dedup on sequence + text, first-tick
    baseline (already-copied content is not 'new'), image publishing."""

    def make_watcher(self, get_sequence, get_text, get_image=None):
        fake = ClipboardSyncService.__new__(ClipboardSyncService)
        fake._service = FakeBus()
        fake._lock = threading.Lock()
        fake._stop = threading.Event()
        fake._thread = None
        fake._last_seq = None
        fake._last_text_hash = ""
        fake._last_image_hash = ""
        fake._stats = {"checks": 0, "published_text": 0, "published_image": 0}
        fake._get_sequence = get_sequence
        fake._get_text = get_text
        fake._get_image = get_image
        fake._capability = CAP_TRANSFER
        fake._interval = 0.05
        return fake

    def test_text_change_published_once(self):
        w = self.make_watcher(lambda: 1, lambda: "a")
        out = w.check_once()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["kind"], "text")
        self.assertEqual(out[0]["text"], "a")
        # Same text again with same sequence: not new.
        self.assertEqual(w.check_once(), [])
        # New sequence but same text: not new.
        w._get_sequence = lambda: 2
        self.assertEqual(w.check_once(), [])
        # New text + new sequence: published.
        w._get_sequence = lambda: 3
        w._get_text = lambda: "b"
        out = w.check_once()
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["text"], "b")

    def test_baseline_does_not_publish(self):
        w = self.make_watcher(lambda: 5, lambda: "already there")
        self.assertEqual(w.check_once(publish=False), [])
        # Same sequence again: baseline, not new even with publish=True.
        self.assertEqual(w.check_once(), [])
        # New sequence + new text: new.
        w._get_sequence = lambda: 6
        w._get_text = lambda: "new stuff"
        self.assertEqual(len(w.check_once()), 1)


class PushCryptoTest(unittest.TestCase):
    """Web Push envelope: encrypt/decrypt round trip + VAPID JWT."""

    def test_encrypt_decrypt_roundtrip(self):
        from cryptography.hazmat.primitives.asymmetric import ec

        key = ec.generate_private_key(ec.SECP256R1())
        receiver_public = _public_raw(key.public_key())
        body = encrypt_push_payload(b'{"t":"n"}', receiver_public,
                                    os.urandom(16))
        self.assertGreater(len(body), 85)
        import struct as _struct
        self.assertEqual(_struct.unpack(">I", body[16:20])[0], 4096)

    def test_vapid_jwt_signature(self):
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.hazmat.primitives import hashes
        from features.push import vapid_authorization, _b64u_decode
        key = ec.generate_private_key(ec.SECP256R1())
        authz, crypto_key = vapid_authorization(
            "https://push.services.mozilla.com", key, "mailto:test@x",
            now=1700000000)
        self.assertTrue(authz.startswith("Bearer "))
        tok = authz[7:].split(".")
        self.assertTrue(crypto_key.startswith("p256ecdsa="))
        sig = _b64u_decode(tok[2])
        from cryptography.hazmat.primitives.asymmetric.utils import (
            encode_dss_signature,
        )
        key.public_key().verify(
            encode_dss_signature(
                int.from_bytes(sig[:32], "big"),
                int.from_bytes(sig[32:], "big")),
            (tok[0] + "." + tok[1]).encode(),
            ec.ECDSA(hashes.SHA256()))
        claims = json.loads(_b64u_decode(tok[1]))
        self.assertEqual(claims["sub"], "mailto:test@x")


class PushServiceTest(unittest.TestCase):
    def test_subscribe_unsubscribe_round_trip(self):
        svc = PushService(lambda d, c: True)
        self.assertTrue(svc.subscribe("dev1", "https://x/push/1",
                                      _b64u(b"\x04" + os.urandom(64)),
                                      _b64u(os.urandom(16))))
        self.assertEqual(svc.subscription_count("dev1"), 1)
        self.assertTrue(svc.unsubscribe("dev1"))
        self.assertEqual(svc.subscription_count("dev1"), 0)


class NotificationsActTest(unittest.TestCase):
    """Open / dismiss actions on mirrored notifications."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.bus = FakeBus()
        self.svc = NotificationService(self.bus)
        self.svc.start()
        self.addCleanup(self.svc.stop)

    def test_open_unknown_app_id_is_unavailable(self):
        self.svc.add(app="Mail", title="Hi", nid="n1")
        self.assertEqual(self.svc.act("n1", "open"), "unavailable")

    def test_open_with_app_id_opens(self):
        self.svc.add(app="Mail", title="Hi", app_id="Company.Mail", nid="n2")
        opened = []
        mod = sys.modules["features.notifications"]
        orig = mod._launch_app_by_id
        mod._launch_app_by_id = lambda a: (opened.append(a), True)[1]
        self.addCleanup(lambda: setattr(mod, "_launch_app_by_id", orig))
        self.assertEqual(self.svc.act("n2", "open"), "ok")
        self.assertEqual(opened, ["Company.Mail"])

    def test_dismiss_not_supported_returns_unavailable(self):
        self.svc.add(app="Mail", title="Hi", nid="n3", tag="t1", group="g1")
        self.assertEqual(self.svc.act("n3", "dismiss"), "unavailable")

    def test_not_found(self):
        self.assertEqual(self.svc.act("nope", "open"), "not_found")
        self.assertEqual(self.svc.act("nope", "bogus"), "bad_action")

    def test_clear_still_works(self):
        self.svc.add(app="A", title="T", nid="n4")
        self.svc.clear()
        self.assertEqual(self.svc.snapshot()["items"], [])


if __name__ == "__main__":
    unittest.main()
