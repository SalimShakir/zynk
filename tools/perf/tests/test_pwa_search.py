"""Static checks for the Search / Type pill in the phone PWA.

Two versions of the same pill live in `index.html`:
  * the full pill inside the Type sheet (#kb: search / slash / paste);
  * a compact pill-only overlay (#qpill) on the Pad and Desk touchpads,
    shown at the top or bottom (or turned off) in Settings -> Touchpad.

These tests read the shipped file and guard markup, placement, focus timing,
the shared live-typing path, and the PC-facing actions.
"""

import os
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
INDEX = os.path.join(ROOT, "index.html")


def read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().replace("\r\n", "\n")


def section(html, start, end):
    a = html.find(start)
    b = html.find(end, a + len(start))
    if a < 0 or b < 0:
        raise AssertionError("missing section: %r .. %r" % (start, end))
    return html[a:b]


class SearchPillMarkupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.sheet = section(cls.html, '<aside class="sheet" id="kb"', "</aside>")

    def test_search_icon_exists_in_the_sprite(self):
        self.assertIn('<symbol id="i-search" viewBox="0 0 24 24">', self.html)

    def test_pill_contains_the_three_actions_and_the_input(self):
        pill = section(self.sheet, '<div class="kb-pill"', "</div>")
        for ident in ("kbSearch", "kbInput", "kbSlash", "kbPaste"):
            self.assertIn('id="%s"' % ident, pill, ident)
        self.assertEqual(pill.count("<button"), 3)
        self.assertEqual(pill.count("<textarea"), 1)
        self.assertIn('role="group"', pill)
        self.assertIn('aria-label="Text to type on the PC"', pill)

    def test_actions_are_labelled_for_their_pc_effect(self):
        self.assertIn('id="kbSearch" aria-label="Press Enter on the PC', self.sheet)
        self.assertIn('id="kbSlash" aria-label="Send slash — focus YouTube search', self.sheet)
        self.assertIn('id="kbPaste" aria-label="Paste phone clipboard and send', self.sheet)

    def test_paste_id_is_not_duplicated_in_the_header(self):
        self.assertEqual(self.sheet.count('id="kbPaste"'), 1)
        self.assertIn('id="kbClear"', self.sheet)
        self.assertIn('id="kbClose"', self.sheet)

    def test_pill_has_cylinder_shape_and_inline_action_styles(self):
        self.assertIn("#kb .kb-pill{display:flex", self.html)
        self.assertIn("border-radius:26px", self.html)
        self.assertIn("#kb .kb-pill:focus-within", self.html)
        self.assertIn("#kb .kb-search{background:var(--accent)", self.html)
        self.assertIn("#kb .kb-input{", self.html)


class CompactSearchPillMarkupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.pill = section(cls.html, '<div id="qpill"', "</div>")

    def test_compact_pill_contains_only_the_three_actions_and_input(self):
        for ident in ("qSearch", "qInput", "qSlash", "qPaste"):
            self.assertIn('id="%s"' % ident, self.pill, ident)
        self.assertEqual(self.pill.count("<button"), 3)
        self.assertEqual(self.pill.count("<input"), 1)
        self.assertNotIn("<textarea", self.pill)
        self.assertIn('role="group"', self.pill)
        self.assertIn('placeholder="Search or type on PC…"', self.pill)
        self.assertIn('type="text"', self.pill)
        self.assertIn('enterkeyhint="search"', self.pill)

    def test_compact_actions_are_labelled_for_their_pc_effect(self):
        self.assertIn('id="qSearch" aria-label="Press Enter on the PC', self.pill)
        self.assertIn('id="qSlash" aria-label="Send slash — focus YouTube search', self.pill)
        self.assertIn('id="qPaste" aria-label="Paste phone clipboard and send', self.pill)

    def test_compact_pill_is_a_long_cylinder_that_can_sit_top_or_bottom(self):
        self.assertIn("#qpill{position:fixed;z-index:35;left:50%;transform:translateX(-50%)", self.html)
        self.assertIn("border-radius:999px", self.html)
        self.assertIn("width:min(400px,calc(100vw - 28px))", self.html)
        self.assertIn("#qpill:focus-within", self.html)
        self.assertIn("#qpill .q-search{background:var(--accent)", self.html)
        self.assertIn("#qpill .q-input{", self.html)
        self.assertIn("#qpill[data-pos=top]{top:calc(var(--sat) + var(--hud-h) + 10px);bottom:auto}", self.html)
        self.assertIn("#qpill[data-pos=bottom]{bottom:calc(var(--iy) + 10px);top:auto}", self.html)

    def test_compact_pill_adapts_inside_the_desk_touchpad(self):
        self.assertIn("#deskPad #qpill{position:absolute;z-index:5;width:min(420px,calc(100% - 20px))}", self.html)
        self.assertIn("#deskPad #qpill[data-pos=top]{top:10px;bottom:auto}", self.html)
        self.assertIn("#deskPad #qpill[data-pos=bottom]{bottom:10px;top:auto}", self.html)

    def test_compact_pill_is_only_shown_on_pad_and_desk_when_not_covered(self):
        self.assertIn("body:not([data-mode=pad]):not([data-mode=desk]) #qpill,", self.html)
        self.assertIn("body.kb-open #qpill,body.coop #qpill,body.editing #qpill,body.macro-rec #qpill,", self.html)
        self.assertIn("#qpill[data-pos=off],#qpill[data-pos=none]{display:none}", self.html)
        self.assertIn("pointer-events:auto", section(self.html, "#qpill{position:fixed", "body:not"))
        self.assertIn("#qpill{background:#14181e !important", self.html)


class SearchPillBehaviourTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.js = section(cls.html, "const kbSheet = $('kb'), kbInput = $('kbInput'), qInput = $('qInput');",
                         "// Hold-to-repeat quick keys")

    def _fn(self, name):
        start = self.js.find("function " + name + "(")
        self.assertGreaterEqual(start, 0, name)
        end = self.js.find("\n}", start)
        self.assertGreater(end, start, name)
        return self.js[start:end + 2]

    def test_open_focuses_synchronously_without_a_timer(self):
        fn = self._fn("openKb")
        self.assertNotIn("setTimeout", fn)
        self.assertIn("kbFocus();", fn)
        self.assertIn("inp.focus({ preventScroll: true })", self._fn("focusInput"))
        # Focus comes after the sheet becomes visible so iOS opens the keyboard.
        self.assertLess(fn.index("classList.add('open')"), fn.rindex("kbFocus()"))

    def test_search_button_sends_enter_on_both_pills(self):
        self.assertIn("kbInstant($('kbSearch'), () => combo([0x0D]), kbFocus);", self.js)
        self.assertIn("kbInstant($('qSearch'), () => combo([0x0D]));", self.js)

    def test_slash_button_sends_slash_on_both_pills(self):
        self.assertIn("kbInstant($('kbSlash'), () => combo([0xBF]), kbFocus);", self.js)
        self.assertIn("kbInstant($('qSlash'), () => combo([0xBF]));", self.js)

    def test_instant_actions_keep_the_phone_keyboard_open(self):
        self.assertIn("btn.addEventListener('pointerdown'", self.js)
        self.assertIn("btn.addEventListener('click'", self.js)
        self.assertIn("e.preventDefault(); e.stopPropagation();", self.js)
        self.assertIn("fire(e);", self.js)
        self.assertIn("if (suppressClick) { suppressClick = false; clearTimeout(resetT); return; }", self.js)
        self.assertIn("btn.addEventListener('pointercancel'", self.js)

    def test_paste_still_sends_phone_clipboard_to_the_pc_input_path(self):
        self.assertIn("navigator.clipboard.readText()", self.js)
        self.assertIn("send({ t: 'txt', s: chars.slice(i, i + 1800).join('') });", self.js)
        self.assertIn("inp.value += txt;", self.js)
        self.assertIn("bindPastePill($('kbPaste'), kbInput, kbFit);", self.js)
        self.assertIn("bindPastePill($('qPaste'), qInput);", self.js)
        self.assertIn("btn.addEventListener('pointerdown', e => { e.preventDefault(); e.stopPropagation(); });", self.js)

    def test_typing_paths_are_shared_by_both_inputs(self):
        self.assertIn("function bindTyping(inp, afterInput, singleLine)", self.js)
        self.assertIn("send({ t: 'txt', s: is.slice(i).join('') });", self.js)
        self.assertIn("inp.addEventListener('beforeinput'", self.js)
        self.assertIn("inp.addEventListener('keydown'", self.js)
        self.assertIn("bindTyping(kbInput, kbFit, false);", self.js)
        self.assertIn("bindTyping(qInput, null, true);", self.js)
        self.assertIn("singleLine && (e.key === 'Enter' || e.keyCode === 13)", self.js)
        self.assertIn("$('kbClear').addEventListener('click', () => { kbInput.value = ''; kbFit(); kbFocus(); haptic(); });", self.js)
        self.assertIn("uiOpen = Math.max(0, uiOpen - 1)", self._fn("closeKb"))

    def test_single_line_placeholder_and_auto_grow_exist(self):
        self.assertIn('placeholder="Type or search on PC…"', self.html)
        self.assertIn("inp.addEventListener('input', onEdit);", self.js)
        fit = self._fn("kbFit")
        self.assertIn("Math.min(128, Math.max(36, h))", fit)

    def test_compact_pill_does_not_trigger_touchpad_gestures(self):
        self.assertIn("e.target.closest('#winBtns, #qpill')", self.html)
        self.assertIn(".desk-modal, #qpill')", self.html)


class CompactSearchPillPlacementTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)

    def test_setting_defaults_to_top_and_offers_off_top_bottom(self):
        self.assertIn("searchPillPos: 'top',", self.html)
        self.assertIn("{ t: 'seg', k: 'searchPillPos', l: 'Search pill', o: [['off', 'Off'], ['top', 'Top'], ['bottom', 'Bottom']]", self.html)
        self.assertIn("after: applySearchPill", self.html)

    def test_placement_moves_pill_between_pad_desk_and_app(self):
        start = self.html.find("function applySearchPill()")
        end = self.html.find("\n}", start) + 2
        fn = self.html[start:end]
        self.assertIn("const host = (mode === 'desk') ? $('deskPad') : (mode === 'pad') ? $('padSurf') : $('app');", fn)
        self.assertIn("p.dataset.pos = pos;", fn)
        self.assertIn("S.searchPillPos = pos;", fn)

    def test_placement_is_applied_on_mode_switch_init_reset_and_import(self):
        self.assertIn("document.body.dataset.mode = m;\n  applyWinBtns();\n  applySearchPill();", self.html)
        self.assertIn("applyWinBtns(); applySearchPill();", self.html)
        self.assertIn("applyWinBtns(); applySearchPill(); applyOc(); applyCoop();", self.html)


if __name__ == "__main__":
    unittest.main()
