"""Regression tests for the portrait HUD collapse toggle.

The toggle is wired in an inline bootstrap near the end of index.html. A
runtime error earlier in the bootstrap (an undeclared variable read during
applyCoop) used to abort the script before the listener was attached, so the
arrow did nothing. These tests guard both the declaration that caused it and
the collapse wiring itself.
"""

import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
INDEX = os.path.join(ROOT, "index.html")
SW = os.path.join(ROOT, "sw.js")


def read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().replace("\r\n", "\n")


class HudCollapseTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)

    def test_websocket_slot_state_is_declared_before_init(self):
        decl = "let playerSlot = null, slotFull = false, fullWarned = false;"
        self.assertIn(decl, self.html)
        apply_coop_init = self.html.find("\napplyCoop();\nlet savedPin")
        self.assertGreater(apply_coop_init, 0)
        self.assertLess(self.html.index(decl), apply_coop_init)

    def test_toggle_is_only_shown_in_narrow_portrait(self):
        self.assertIn("#bar #barToggle{display:none}", self.html)
        self.assertIn("@media (orientation:portrait) and (max-width:560px){", self.html)
        self.assertIn("#bar #barToggle{display:flex;order:0;flex:none;width:40px;height:40px;", self.html)
        self.assertIn("<button class=\"ibtn\" id=\"barToggle\" type=\"button\" aria-label=\"Hide controls\" aria-expanded=\"true\">", self.html)

    def test_collapsed_state_hides_other_actions_and_rotates_arrow(self):
        self.assertIn("body.hud-collapsed{--hud-h:54px}", self.html)
        self.assertIn("body.hud-collapsed #bar #barToggle .ic{transform:rotate(180deg)}", self.html)
        self.assertIn("body.hud-collapsed #bar .ibtn:not(#barToggle){display:none}", self.html)
        self.assertIn("body.hud-collapsed #bar::after{display:none}", self.html)

    def test_toggle_persists_state_and_updates_accessible_name(self):
        boot = self.html[self.html.find("// HUD: collapsible action row"):]
        self.assertIn("const t = $('barToggle');", boot)
        self.assertIn("localStorage.getItem('zynkHudCollapsed') === '1'", boot)
        self.assertIn("document.body.classList.toggle('hud-collapsed', c);", boot)
        self.assertIn("t.setAttribute('aria-expanded', String(!c));", boot)
        self.assertIn("localStorage.setItem('zynkHudCollapsed', c ? '1' : '0');", boot)

    def test_auth_frame_keeps_token_when_reconnecting_with_pin(self):
        self.assertIn("const msg = { t: 'auth' };", self.html)
        self.assertIn("if (pairingPin) msg.pin = String(pairingPin);", self.html)
        self.assertIn("if (deviceToken) msg.token = String(deviceToken);", self.html)
        self.assertNotIn("else if (deviceToken) msg.token", self.html)

    def test_shell_change_bumped_the_service_worker_cache(self):
        self.assertIn("const CACHE = 'zynk-v23';", read(SW))

    def test_no_undeclared_assignment_to_slot_state_remains(self):
        # The three slot variables are written in the hello handler; make sure
        # the only declaration is present and there are no stray re-declarations.
        self.assertEqual(len(re.findall(r"(?<![=!<>])playerSlot\s*=(?!=)", self.html)), 2)


if __name__ == "__main__":
    unittest.main()
