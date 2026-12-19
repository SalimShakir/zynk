"""Static checks for the one-tap clipboard icon on the Desk side panel.

The icon used to open a Clipboard sheet with a second "Send to PC" tap. It now
reads this phone's clipboard and sends it straight to the PC, so the only
interruption left is the browser's own clipboard permission prompt.
"""

import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
INDEX = os.path.join(ROOT, "index.html")


def read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().replace("\r\n", "\n")


def section(text, start, end):
    a = text.find(start)
    b = text.find(end, a + len(start))
    if a < 0 or b < 0:
        raise AssertionError("missing section: %r .. %r" % (start, end))
    return text[a:b]


class QuickClipboardTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.js = section(cls.html, "async function clipSendTap()",
                         "/* ================================================================\n"
                         "   System control panel")

    def test_clipboard_icon_is_one_tap_and_does_not_open_the_sheet(self):
        self.assertIn('id="clipOpen" aria-label="Send phone clipboard to the PC"', self.html)
        self.assertIn("$('clipOpen').addEventListener('click', clipQuickSend);", self.js)
        self.assertNotIn("$('clipOpen').addEventListener('click', () => { openClip();", self.js)

    def test_quick_send_reads_the_phone_clipboard_and_sends_it_directly(self):
        start = self.js.find("async function clipQuickSend()")
        end = self.js.find("\n}", start) + 2
        fn = self.js[start:end]
        self.assertIn("navigator.clipboard.readText()", fn)
        self.assertIn("sendClipText(txt);", fn)
        self.assertIn("toast('Sending clipboard…', 900);", fn)
        self.assertNotIn("openClip(", fn)
        self.assertNotIn("uiOpen", fn)

    def test_quick_send_keeps_the_existing_guards_and_feedback(self):
        start = self.js.find("async function clipQuickSend()")
        end = self.js.find("\n}", start) + 2
        fn = self.js[start:end]
        self.assertIn("if (S.coop)", fn)
        self.assertIn("if (wsState !== 'live')", fn)
        self.assertIn("Phone clipboard is empty", fn)
        self.assertIn("Clipboard read ", fn)

    def test_settings_action_uses_the_same_one_tap_path(self):
        self.assertIn("a: () => { closeSettings(); clipQuickSend(); }", self.html)
        self.assertNotIn("a: () => { closeSettings(); openClip(); }", self.html)

    def test_pc_payload_is_still_the_clipboard_message(self):
        self.assertIn("ws.send(JSON.stringify({ t: 'clip', s: out }));", self.html)
        self.assertIn("const CLIP_MAX_CHARS = 100000;", self.html)


if __name__ == "__main__":
    unittest.main()
