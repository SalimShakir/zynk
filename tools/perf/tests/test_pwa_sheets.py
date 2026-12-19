"""Focused tests for the phone PWA sheet polish.

Covers the sheet motion/drag-to-dismiss rules and the Settings bottom-sheet
layout added in the UI polish pass. Static checks only: they read the shipped
`index.html` and fail if a safety rule or wiring is removed.
"""

import json
import os
import re
import shutil
import subprocess
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
INDEX = os.path.join(ROOT, "index.html")
HARNESS = os.path.join(ROOT, "tools", "perf", "tests", "pwa_sheets_harness.js")
NODE = shutil.which("node") or shutil.which("nodejs")


def read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().replace("\r\n", "\n")


def section(html, start, end):
    a = html.find(start)
    b = html.find(end, a + len(start))
    if a < 0 or b < 0:
        raise AssertionError("missing section: %r .. %r" % (start, end))
    return html[a:b]


class SheetCssTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)

    def test_drag_and_motion_states_exist(self):
        self.assertIn(".sheet--dragging{transition:none !important}", self.html)
        self.assertIn(".sheet--animating{transition:opacity .2s linear !important}", self.html)

    def test_headers_own_touch_gestures(self):
        self.assertIn(".sheet-h{touch-action:none", self.html)

    def test_settings_is_flush_with_the_bottom_edge_in_portrait(self):
        tail = self.html[self.html.rfind("SHEET POLISH"):]
        self.assertIn("@media (orientation:portrait){", tail)
        self.assertIn("#settings{left:0;right:0;bottom:0;", tail)
        self.assertIn("border-radius:28px 28px 0 0", tail)
        self.assertIn("border-bottom:0", tail)
        self.assertIn("padding-bottom:calc(24px + var(--sab))", tail)

    def test_settings_is_flush_with_the_bottom_edge_in_landscape(self):
        tail = self.html[self.html.rfind("SHEET POLISH"):]
        self.assertIn("@media (orientation:landscape){", tail)
        self.assertIn("border-bottom-left-radius:0;border-bottom-right-radius:0", tail)

    def test_reduced_transparency_uses_solid_surfaces(self):
        block = section(self.html, "@media (prefers-reduced-transparency:reduce){", "}\n\n/* =====")
        self.assertIn(".sheet{background:#14181e !important", block)
        self.assertIn("-webkit-backdrop-filter:none !important", block)
        self.assertIn("backdrop-filter:none !important", block)


class SheetDragTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.drag = section(cls.html, "function makeSheetDragger(", "makeSheetDragger('ocPanel'")
        cls.head = cls.html[cls.html.find("makeSheetDragger('ocPanel'"):]

    def test_every_panel_is_wired_for_drag_to_dismiss(self):
        self.assertIn("makeSheetDragger('ocPanel', 'ocOverlay', () => closeOcPanel());", self.head)
        self.assertIn("makeSheetDragger('settings', null, () => closeSettings());", self.head)
        self.assertIn("makeSheetDragger('editor', null, () => closeEditor());", self.head)
        self.assertIn("makeSheetDragger('sysPanel', 'sysOverlay', () => closeSysPanel());", self.html)

    def test_drag_never_starts_on_scroll_or_controls(self):
        self.assertIn("if (target.closest('.scroll')) return false;", self.drag)
        for token in ("input", "button", "select", "textarea", "label",
                      ".sw", ".sysbtn", ".chip", ".ibtn"):
            self.assertIn(token, self.drag)
        self.assertIn("const hit = target.closest(interactiveSel);", self.drag)
        self.assertIn("if (!safeStart(e.target)) return;", self.drag)
        self.assertIn("touch-action:none", self.html)

    def test_pointer_lifecycle_is_complete(self):
        for ev in ("pointerdown", "pointermove", "pointerup", "pointercancel", "lostpointercapture"):
            self.assertIn(ev, self.drag)
        self.assertIn("setPointerCapture", self.drag)
        self.assertIn("releasePointerCapture", self.drag)
        self.assertIn("if (pid === null || e.pointerId !== pid) return;", self.drag)
        self.assertIn("resetGesture(true)", self.drag)       # rotation/pointer interruption
        self.assertIn("snapBack()", self.drag)               # cancellation never leaves it stuck

    def test_portrait_is_down_and_landscape_is_right(self):
        self.assertIn("const land = isLand();", self.drag)
        self.assertIn("const raw = land ? dx : dy;", self.drag)
        self.assertIn("const tx = land ? view + 80 : 0;", self.drag)
        self.assertIn("const ty = land ? 0 : view + 80;", self.drag)
        self.assertIn("landQuery.addEventListener('change'", self.drag)

    def test_small_drags_snap_back_and_flicks_dismiss_fully(self):
        self.assertIn("const distThreshold = Math.max(72, Math.min(180, dim * 0.34));", self.drag)
        self.assertIn("const dismiss = !cancelled && off > 0 &&", self.drag)
        self.assertIn("(off > distThreshold || (vel > 550 && off > flickDist))", self.drag)
        # Dismiss animates all the way off screen, then calls onDismiss.
        self.assertIn("sheetSpring(sheet, dragX, dragY, tx, ty, vx, vy, 0.26, true, () => {", self.drag)
        self.assertIn("if (onDismiss) onDismiss();", self.drag)
        self.assertNotIn("sheet--dismissing", self.drag)
        self.assertNotIn("setTimeout(", self.drag)

    def test_reduced_motion_and_spring_start_from_live_position(self):
        self.assertIn("prefers-reduced-motion: reduce", self.html)
        self.assertIn("if (reducedMotion.matches || total < 0.5) { finish(); return; }", self.html)
        self.assertIn("const prev = el.__sheetMotion;", self.html)
        self.assertIn("el.style.translate = x.toFixed(2) + 'px ' + y.toFixed(2) + 'px';", self.html)


class SheetLifecycleTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)

    def _fn(self, name):
        start = self.html.find("function " + name + "(")
        self.assertGreaterEqual(start, 0, name)
        end = self.html.find("\n}", start)
        self.assertGreater(end, start, name)
        return self.html[start:end + 2]

    def test_ui_open_balances_on_oc_and_sys_panels(self):
        for opener, closer in (("openOcPanel", "closeOcPanel"), ("openSysPanel", "closeSysPanel")):
            o = self._fn(opener)
            c = self._fn(closer)
            self.assertEqual(o.count("uiOpen++"), 1, opener)
            self.assertEqual(c.count("uiOpen = Math.max(0, uiOpen - 1)"), 1, opener)
            # The early return guards keep double-close from decrementing twice.
            self.assertIn("if (!", c)
            self.assertIn(") return;", c)

    def test_closing_paths_stop_motion_and_hide_synchronously(self):
        for name in ("closeOcPanel", "closeSysPanel", "closeSettings"):
            fn = self._fn(name)
            self.assertIn("sheetStopMotion(", fn, name)
            self.assertNotIn("setTimeout(", fn, name)
        self.assertIn("sheetStopMotion(ed.sheet)", self._fn("closeEditor"))
        self.assertIn("sheetOpen(sysSheet, 40, 0.34);", self._fn("openSysPanel"))
        self.assertIn("sheetOpen(ocSheet, 40, 0.34);", self._fn("openOcPanel"))

    def test_sheet_stop_clears_inline_motion_and_classes(self):
        fn = self._fn("sheetStopMotion")
        self.assertIn("sheet--animating", fn)
        self.assertIn("sheet--dragging", fn)
        self.assertIn("el.style.translate = ''", fn)
        self.assertIn("el.style.opacity = ''", fn)


@unittest.skipUnless(NODE, "Node.js is not installed")
class SheetDragBehaviourTest(unittest.TestCase):
    """Runs the real lifted recognizer against a small DOM/pointer shim."""

    @classmethod
    def setUpClass(cls):
        proc = subprocess.run([NODE, HARNESS, INDEX], capture_output=True,
                              text=True, timeout=60)
        if proc.returncode != 0:
            raise AssertionError("harness failed:\n" + proc.stdout + "\n" + proc.stderr)
        cls.out = json.loads(proc.stdout)

    def test_slider_scroll_and_buttons_never_start_a_panel_drag(self):
        self.assertTrue(self.out["sliderNoDrag"])
        self.assertTrue(self.out["scrollNoDrag"])
        self.assertTrue(self.out["buttonNoDrag"])

    def test_small_drag_follows_finger_then_springs_back(self):
        self.assertTrue(self.out["followsFinger"])
        self.assertTrue(self.out["snapBackAnimates"])
        self.assertTrue(self.out["snapBackCleared"])

    def test_flick_animates_fully_off_screen_before_closing(self):
        self.assertTrue(self.out["dismissAnimating"])
        self.assertTrue(self.out["dismissUsesFrames"])
        self.assertTrue(self.out["dismissedAfterAnimation"])

    def test_pointer_cancel_and_lost_capture_never_leave_it_stuck(self):
        self.assertTrue(self.out["cancelHadMoved"])
        self.assertTrue(self.out["cancelSnapsBack"])
        self.assertTrue(self.out["lostCaptureCleans"])

    def test_portrait_down_and_landscape_right(self):
        self.assertTrue(self.out["landscapeFollowsX"])
        self.assertTrue(self.out["landscapeSmallSnapsBack"])
        self.assertTrue(self.out["landscapeRejectsVertical"])
        self.assertTrue(self.out["rotationCancelsDrag"])

    def test_reduced_motion_tracks_directly_without_springs(self):
        self.assertTrue(self.out["reducedMotionFollows"])
        self.assertTrue(self.out["reducedMotionNoAnim"])

    def test_overlay_hosted_panels_dismiss_the_same_way(self):
        self.assertTrue(self.out["overlayFollows"])
        self.assertTrue(self.out["overlayDismisses"])


if __name__ == "__main__":
    unittest.main()
