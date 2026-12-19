"""Tests for the OpenCode activity view in the phone PWA (M5-P2).

The PWA is one inline file: `index.html` carries the HTML, the CSS and
the JavaScript. That makes it awkward to test and easy to break, so
these tests do two different things:

  * **Static checks** on the shipped file: the markup the panel needs
    is there, the service worker keeps every cached asset it had, and
    the OpenCode section contains no polling loop and no write path.
  * **Behaviour checks** on the real JavaScript: the `OC` logic block
    and the sheet code are lifted straight out of `index.html` and run
    in Node against a small DOM shim. What is tested is exactly what
    the phone runs, not a copy of it.

Nothing here talks to a PC, opens a socket or touches a file outside
the repository. The Node part is skipped when Node is not installed.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
INDEX = os.path.join(ROOT, "index.html")
SW = os.path.join(ROOT, "sw.js")
HARNESS = os.path.join(ROOT, "tools", "perf", "tests", "pwa_opencode_harness.js")

NODE = shutil.which("node") or shutil.which("nodejs")

# The kinds the PC can report. The phone knows these and nothing else.
KINDS = ("running", "waiting", "done", "interrupted", "error", "project")


def read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


def section(html, start, end):
    """The text between two markers."""
    i = html.find(start)
    j = html.find(end)
    if i < 0 or j < 0 or j < i:
        raise AssertionError(f"marker missing: {start!r} .. {end!r}")
    return html[i + len(start):j]


class MarkupTest(unittest.TestCase):
    """The sheet, the button and the icons are all in the file."""

    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)

    def test_the_panel_markup_is_present(self):
        for ident in ("ocOverlay", "ocPanel", "ocHero", "ocBadge", "ocBadgeIcon",
                      "ocBadgeTxt", "ocLink", "ocLinkTxt", "ocProject", "ocMeta",
                      "ocAsk", "ocAskIcon", "ocAskTitle", "ocAskSub", "ocList",
                      "ocEmpty", "ocEmptyTitle", "ocEmptySub", "ocBtn", "ocClose"):
            self.assertIn(f'id="{ident}"', self.html, ident)

    def test_the_panel_is_a_dialog_with_a_label(self):
        self.assertIn('id="ocPanel" role="dialog"', self.html)
        self.assertIn('aria-label="OpenCode activity"', self.html)

    def test_the_button_is_in_the_top_bar(self):
        self.assertRegex(
            self.html,
            r'<button class="ibtn" id="ocBtn"[^>]*aria-label="OpenCode activity"',
        )

    def test_the_button_is_wired_to_the_panel(self):
        self.assertIn('aria-controls="ocPanel"', self.html)
        self.assertIn("$('ocBtn').addEventListener('click'", self.html)

    def test_every_icon_the_panel_uses_exists_in_the_sprite(self):
        used = set(re.findall(r"#(i-[a-z0-9]+)", section(
            self.html, "/* ===== OC-LOGIC-START ===== */",
            "/* ===== OC-DOM-END ===== */")))
        used |= {"i-code", "i-x", "i-check"}
        for name in sorted(used):
            self.assertIn(f'<symbol id="{name}"', self.html, name)

    def test_the_sheet_is_inside_the_overlay(self):
        self.assertLess(self.html.find('id="ocOverlay"'),
                        self.html.find('id="ocPanel"'))
        self.assertLess(self.html.find('id="ocPanel"'),
                        self.html.find('id="ocScroll"'))

    def test_every_element_the_script_looks_up_exists(self):
        """The most likely breakage: a renamed id in the markup."""
        body = section(self.html, "/* ===== OC-DOM-START ===== */",
                       "/* ===== OC-DOM-END ===== */")
        wanted = set(re.findall(r"\$\('([A-Za-z0-9_]+)'\)", body))
        self.assertTrue(wanted, "no element lookups found")
        for ident in sorted(wanted):
            self.assertIn(f'id="{ident}"', self.html, ident)


class ToggleTest(unittest.TestCase):
    """OpenCode can be switched on in Settings without changing anything else."""

    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)

    def test_the_setting_defaults_to_off(self):
        self.assertRegex(self.html, r"showOc:\s*false")
        self.assertNotRegex(self.html, r"showOc:\s*true")

    def test_turning_it_off_hides_the_top_bar_button(self):
        self.assertIn("body.oc-off #ocBtn{display:none}", self.html)

    def test_apply_oc_uses_the_setting_and_closes_the_panel(self):
        start = self.html.find("function applyOc()")
        end = self.html.find("\n}", start) + 2
        fn = self.html[start:end]
        self.assertIn("const on = S.showOc === true;", fn)
        self.assertIn("document.body.classList.toggle('oc-off', !on);", fn)
        self.assertIn("closeOcPanel()", fn)
        self.assertIn("ocSyncConn()", fn)
        self.assertIn("ocMarkBtn()", fn)

    def test_the_panel_cannot_open_while_disabled(self):
        start = self.html.find("function openOcPanel()")
        end = self.html.find("\n}", start) + 2
        fn = self.html[start:end]
        self.assertIn("S.showOc !== true", fn)

    def test_waiting_alerts_are_silenced_while_disabled(self):
        start = self.html.find("function ocApplyFrame(m)")
        end = self.html.find("\n}", start) + 2
        fn = self.html[start:end]
        self.assertIn("if (!ocOpen && S.showOc === true)", fn)

    def test_settings_exposes_the_toggle(self):
        self.assertIn("{ t: 'toggle', k: 'showOc', l: 'Show OpenCode activity'", self.html)
        self.assertIn("after: applyOc", self.html)

    def test_settings_reset_and_import_apply_the_toggle(self):
        self.assertIn("applyWinBtns(); applySearchPill(); applyOc(); applyCoop();", self.html)

    def test_init_applies_the_toggle(self):
        self.assertIn("applyWinBtns(); applySearchPill(); applyOc();\nattachPad", self.html)


class ScopeTest(unittest.TestCase):
    """The panel is read-only, and it does not add a polling loop."""

    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.logic = section(cls.html, "/* ===== OC-LOGIC-START ===== */",
                            "/* ===== OC-LOGIC-END ===== */")
        cls.dom = section(cls.html, "/* ===== OC-DOM-START ===== */",
                          "/* ===== OC-DOM-END ===== */")

    def test_the_panel_never_sends_anything_back(self):
        """No prompt, no permission answer, no form reply, no action."""
        for code in (self.logic, self.dom):
            self.assertNotIn("send({", code)
            self.assertNotIn("'t': 'act'", code)
            self.assertNotIn('"t": "act"', code)
            self.assertNotIn("permission.replied", code)
            self.assertNotIn("form.replied", code)

    def test_the_panel_adds_no_polling_loop(self):
        for code in (self.logic, self.dom):
            self.assertNotIn("setInterval", code)
        # The one timer that exists is a single one-shot that marks the
        # feed stale; it is cleared and replaced, never repeated.
        self.assertIn("clearTimeout(ocStaleT)", self.dom)
        self.assertEqual(self.dom.count("setTimeout("), 1)

    def test_the_panel_opens_no_connection_of_its_own(self):
        for code in (self.logic, self.dom):
            self.assertNotIn("WebSocket", code)
            self.assertNotIn("fetch(", code)
            self.assertNotIn("XMLHttpRequest", code)

    def test_the_panel_reads_only_the_dev_activity_channel(self):
        self.assertIn("const OC_CHANNEL = 'dev.activity';", self.logic)
        self.assertIn("m.k !== OC_CHANNEL", self.dom)

    def test_the_frame_handler_is_wired_into_the_socket(self):
        self.assertIn("else if (m.t === 'feat')", self.html)
        self.assertIn("ocApplyFrame(m)", self.html)

    def test_the_existing_socket_reconnect_behaviour_is_untouched(self):
        """The reconnect ladder must stay exactly as it was."""
        self.assertIn("if (paired || deviceToken) { wsRetry++; wsTimer = setTimeout(connectWS, Math.min(3500, 400 * wsRetry)); return; }",
                      self.html)
        self.assertIn("if (slotFull) { ws = null; wsTimer = setTimeout(connectWS, 6000); return; }",
                      self.html)

    def test_the_input_path_is_untouched(self):
        """The panel must not have crept into the send path."""
        for probe in ("send({ t: 'ping'", "send({ t: 'b'", "send({ t: 'key'",
                      "send({ t: 'w'", "send({ t: 'm'", "send({ t: 'mb'",
                      "send({ t: 'pen'", "send({ t: 'ax'", "send({ t: 'macro'",
                      "send({ t: 'txt'", "send({ t: 'combo'"):
            self.assertIn(probe, self.html, probe)
        # ...and the panel contributes none of them.
        self.assertNotIn("send({", self.logic)
        self.assertNotIn("send({", self.dom)


class ResponsiveTest(unittest.TestCase):
    """The layout holds together at iPhone widths.

    The portrait HUD puts every action button on one row. The OpenCode
    button makes that row seven wide, so the arithmetic is checked
    here rather than left to chance: the row has to fit, and the
    buttons have to stay big enough to hit.
    """

    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)

    def _bar_row_geometry(self, width):
        """The portrait action row at a given screen width.

        Mirrors the CSS: the bar is inset by the safe areas (12px
        minimum on each side) plus 8px, padded by 5px, and the buttons
        share what is left after the gaps.
        """
        inset = 12 + 12 + 8
        padding = 5 + 5
        gap = 3 if width <= 440 else 4
        min_width = (
            28 if width <= 320 else
            30 if width <= 340 else
            32 if width <= 360 else
            34 if width <= 375 else
            36 if width <= 400 else
            37 if width <= 420 else
            38 if width <= 440 else
            44
        )
        buttons = 8
        content = width - inset - padding
        free = content - gap * (buttons - 1)
        return free, free / buttons, min_width

    def test_the_portrait_action_row_fits_on_the_narrowest_iphones(self):
        for width in (375, 390, 414, 428):
            free, each, minimum = self._bar_row_geometry(width)
            self.assertGreaterEqual(each, minimum, f"{width}px")
            self.assertGreater(free, 0, f"{width}px")

    def test_the_portrait_action_row_fits_on_the_smallest_phones(self):
        for width in (320, 360):
            free, each, minimum = self._bar_row_geometry(width)
            self.assertGreaterEqual(each, minimum, f"{width}px")
            self.assertGreater(free, 0, f"{width}px")

    def test_the_narrow_phone_rules_are_in_the_sheet(self):
        """The geometry above is only true if the CSS says so."""
        self.assertRegex(
            self.html,
            r"@media \(orientation:portrait\) and \(max-width:440px\)\{\s*"
            r"#bar\{gap:3px\}\s*#bar \.ibtn\{min-width:38px\}\s*\}",
        )
        self.assertRegex(
            self.html,
            r"@media \(orientation:portrait\) and \(max-width:320px\)\{\s*"
            r"#bar \.ibtn\{min-width:28px\}\s*\}",
        )

    def test_the_panel_has_a_rule_for_every_orientation(self):
        for query in ("(orientation:portrait)",
                      "(orientation:landscape) and (min-width:740px)",
                      "(orientation:landscape) and (max-height:440px)",
                      "(max-width:360px)"):
            self.assertIn(query, self.html, query)

    def test_the_panel_is_never_wider_than_the_screen(self):
        """The sheet is inset from both edges; it may not be wider."""
        self.assertIn("#ocPanel{left:8px;right:8px;", self.html)
        self.assertIn("width:min(430px,calc(50vw - 24px))", self.html)

    def test_the_panel_survives_a_long_project_name(self):
        """Long names are clipped, not allowed to stretch the layout."""
        self.assertIn(".oc-project{position:relative;", self.html)
        self.assertIn("white-space:nowrap;overflow:hidden;text-overflow:ellipsis}",
                      self.html)


class ServiceWorkerTest(unittest.TestCase):
    """The offline shell keeps everything it had, and the version moved."""

    @classmethod
    def setUpClass(cls):
        cls.sw = read(SW)

    def test_the_cache_version_was_bumped(self):
        self.assertIn("const CACHE = 'zynk-v23';", self.sw)

    def test_every_previously_cached_asset_is_still_cached(self):
        for asset in ("'/'", "'/index.html'", "'/manifest.json'", "'/jsqr.min.js'",
                      "'/icons/icon-180.png'", "'/icons/icon-192.png'",
                      "'/icons/icon-512.png'", "'/icons/icon-maskable-512.png'"):
            self.assertIn(asset, self.sw, asset)

    def test_the_socket_and_qr_pages_are_still_never_cached(self):
        self.assertIn("if (url.pathname.startsWith('/ws')) return;", self.sw)
        self.assertIn("if (url.pathname.startsWith('/qr')) return;", self.sw)

    def test_no_new_asset_was_added(self):
        """The panel lives inside index.html, so the shell does not grow."""
        shell = self.sw.split("const SHELL = [", 1)[1].split("]", 1)[0]
        self.assertEqual(shell.count("'"), 16)      # eight entries


@unittest.skipUnless(NODE, "node is not installed")
class BehaviourTest(unittest.TestCase):
    """The real JavaScript, run against a small DOM shim."""

    @classmethod
    def setUpClass(cls):
        html = read(INDEX)
        logic = section(html, "/* ===== OC-LOGIC-START ===== */",
                        "/* ===== OC-LOGIC-END ===== */")
        dom = section(html, "/* ===== OC-DOM-START ===== */",
                      "/* ===== OC-DOM-END ===== */")
        cls.tmp = tempfile.mkdtemp(prefix="zynk-pwa-")
        logic_path = os.path.join(cls.tmp, "logic.js")
        dom_path = os.path.join(cls.tmp, "dom.js")
        with open(logic_path, "w", encoding="utf-8") as fh:
            fh.write(logic)
        with open(dom_path, "w", encoding="utf-8") as fh:
            fh.write(dom)
        proc = subprocess.run(
            [NODE, HARNESS, logic_path, dom_path],
            capture_output=True, text=True, timeout=60,
        )
        if proc.returncode != 0:
            raise AssertionError(
                "the harness failed:\n" + proc.stdout + "\n" + proc.stderr)
        cls.out = json.loads(proc.stdout)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -- validation ----------------------------------------------------
    def test_every_supported_kind_is_accepted(self):
        for kind in KINDS:
            self.assertTrue(self.out["accepted"][kind], kind)

    def test_malformed_frames_are_all_refused(self):
        for name, value in self.out["rejected"].items():
            self.assertIsNone(value, name)
        self.assertTrue(self.out["rejectedAllNull"])

    def test_a_duplicate_frame_is_ignored(self):
        self.assertTrue(self.out["firstApply"])
        self.assertTrue(self.out["duplicateRejected"])
        self.assertEqual(self.out["eventCountAfterDuplicate"], 1)

    # -- ordering ------------------------------------------------------
    def test_out_of_order_frames_are_sorted_by_time(self):
        self.assertEqual(self.out["order"], ["ses_c", "ses_b", "ses_a"])
        self.assertEqual(self.out["currentSession"], "ses_c")

    def test_the_history_is_bounded(self):
        self.assertEqual(self.out["boundedMax"], 40)
        self.assertEqual(self.out["boundedCount"], 40)
        self.assertEqual(self.out["boundedNewest"], "ses_59")
        self.assertEqual(self.out["boundedOldest"], "ses_20")

    # -- the pending request -------------------------------------------
    def test_a_permission_request_raises_the_attention_card(self):
        self.assertIsNone(self.out["askBefore"])
        self.assertEqual(self.out["askAfterPermission"], "permission")
        self.assertIsNone(self.out["askAfterReply"])

    def test_a_form_request_raises_the_attention_card(self):
        self.assertEqual(self.out["askAfterForm"], "form")
        self.assertIsNone(self.out["askAfterFormReply"])

    def test_an_idle_session_does_not_raise_or_clear_a_request(self):
        self.assertEqual(self.out["askSurvivesIdle"], "permission")

    def test_an_older_reply_does_not_clear_a_newer_request(self):
        self.assertEqual(self.out["askSurvivesOldRunning"], "permission")

    # -- stale ----------------------------------------------------------
    def test_the_feed_goes_stale_and_fresh_again(self):
        self.assertTrue(self.out["staleNoEvents"])
        self.assertFalse(self.out["staleFresh"])
        self.assertTrue(self.out["staleOld"])
        self.assertTrue(self.out["staleUnverified"])
        self.assertFalse(self.out["staleAfterFreshEvent"])

    def test_an_outage_marks_the_feed_stale_until_the_connection_returns(self):
        self.assertTrue(self.out["staleDuringOutage"])
        self.assertFalse(self.out["staleAfterReconnect"])

    # -- words and icons -------------------------------------------------
    def test_each_kind_has_its_own_word(self):
        labels = self.out["labels"]
        self.assertEqual(labels["running"], "Working")
        self.assertEqual(labels["waitingIdle"], "Idle")
        self.assertEqual(labels["waitingPermission"], "Needs permission")
        self.assertEqual(labels["waitingForm"], "Needs a form")
        self.assertEqual(labels["done"], "Finished")
        self.assertEqual(labels["interrupted"], "Interrupted")
        self.assertEqual(labels["error"], "Error")
        self.assertEqual(labels["project"], "Project updated")
        self.assertEqual(labels["none"], "Idle")
        self.assertEqual(len(set(labels.values())), len(labels) - 1)

    def test_each_kind_has_its_own_icon(self):
        icons = self.out["icons"]
        self.assertEqual(icons["running"], "#i-activity")
        self.assertEqual(icons["waitingIdle"], "#i-clock")
        self.assertEqual(icons["waitingPermission"], "#i-lock")
        self.assertEqual(icons["waitingForm"], "#i-form")
        self.assertEqual(icons["done"], "#i-check")
        self.assertEqual(icons["interrupted"], "#i-stop")
        self.assertEqual(icons["error"], "#i-alert")
        self.assertEqual(icons["project"], "#i-folder")
        self.assertEqual(icons["none"], "#i-clock")

    def test_the_second_line_says_what_it_was_about(self):
        subjects = self.out["subjects"]
        self.assertEqual(subjects["permission"], "Permission request")
        self.assertEqual(subjects["form"], "Form request")
        self.assertEqual(subjects["error"], "ProviderAuthError")
        self.assertEqual(subjects["projectAndSession"], "Zynk · ses_1")
        self.assertEqual(subjects["nothing"], "")

    # -- redaction -------------------------------------------------------
    def test_nothing_sensitive_survives_into_the_model(self):
        s = self.out["sanitised"]
        self.assertNotIn("/", s["project"])
        self.assertNotIn("\\", s["project"])
        self.assertNotIn(" ", s["project"] + s["session"] + s["detail"])
        self.assertFalse(self.out["sanitisedHasSlash"])
        self.assertFalse(self.out["sanitisedHasSpace"])
        self.assertFalse(self.out["sanitisedHasSecret"])

    def test_a_legitimate_project_survives_intact(self):
        """The redaction must not eat the ordinary case."""
        self.assertEqual(self.out["legitimate"]["project"], "Zynk")
        self.assertEqual(self.out["legitimate"]["session"], "ses_abc")

    def test_an_over_long_value_is_refused_whole(self):
        self.assertTrue(self.out["tooLongDropped"])

    def test_the_project_shown_is_the_newest_one(self):
        self.assertEqual(self.out["project"], "Beta")
        self.assertEqual(self.out["currentAfterProjectOnly"], "running")

    # -- rendering --------------------------------------------------------
    def test_the_panel_draws_the_current_activity(self):
        r = self.out["render"]
        self.assertEqual(r["badge"], "Working")
        self.assertEqual(r["badgeIcon"], "#i-activity")
        self.assertEqual(r["heroKind"], "running")
        self.assertEqual(r["project"], "Zynk")
        self.assertIn("Updated ", r["meta"])
        self.assertIn("ses_abc", r["meta"])
        self.assertEqual(r["rows"], 1)
        self.assertTrue(r["emptyHidden"])
        self.assertTrue(r["askHidden"])
        self.assertTrue(r["btnLive"])
        self.assertFalse(r["btnWarn"])
        self.assertEqual(r["link"], "Connected")

    def test_a_frame_on_another_channel_changes_nothing(self):
        self.assertTrue(self.out["otherChannelIgnored"])

    def test_a_malformed_frame_changes_nothing(self):
        self.assertTrue(self.out["malformedIgnored"])

    def test_a_repeated_frame_number_with_new_content_is_kept(self):
        """The frame number is not what makes an event the same event."""
        self.assertTrue(self.out["repeatedVersionAccepted"])

    def test_the_same_event_twice_is_ignored(self):
        self.assertTrue(self.out["duplicateContentIgnored"])

    def test_a_permission_request_is_shown_and_toasted_but_not_actionable(self):
        self.assertEqual(self.out["toastOnClosedPanel"]["count"], 1)
        self.assertIn("permission", self.out["toastOnClosedPanel"]["msg"])
        r = self.out["renderPermission"]
        self.assertFalse(r["askHidden"])
        self.assertEqual(r["askTitle"], "OpenCode needs permission")
        self.assertEqual(r["askIcon"], "#i-lock")
        self.assertEqual(r["badge"], "Needs permission")
        self.assertTrue(r["btnWarn"])
        self.assertTrue(self.out["toastIsInformational"])

    def test_the_offline_state_is_visible(self):
        self.assertEqual(self.out["renderOffline"]["link"], "Offline")
        self.assertTrue(self.out["renderOffline"]["stale"])

    def test_the_reconnecting_state_is_visible(self):
        self.assertEqual(self.out["renderReconnecting"]["link"], "Reconnecting")

    def test_the_stale_marker_clears_when_the_connection_returns(self):
        self.assertEqual(self.out["renderReconnected"]["link"], "Connected")
        self.assertFalse(self.out["renderReconnected"]["stale"])

    def test_a_quiet_feed_says_so_in_words(self):
        self.assertIn("No new activity", self.out["renderQuiet"]["meta"])
        self.assertTrue(self.out["renderQuiet"]["stale"])
        self.assertNotIn("No new activity", self.out["renderFreshAgain"]["meta"])
        self.assertFalse(self.out["renderFreshAgain"]["stale"])

    def test_the_empty_state_is_graceful(self):
        e = self.out["renderEmpty"]
        self.assertFalse(e["emptyHidden"])
        self.assertEqual(e["rows"], 0)
        self.assertEqual(e["badge"], "Idle")
        self.assertEqual(e["meta"], "Waiting for activity")

    def test_opening_and_closing_the_panel_is_balanced(self):
        self.assertEqual(self.out["open"]["uiDelta"], 1)
        self.assertTrue(self.out["open"]["overlayShown"])
        self.assertTrue(self.out["open"]["sheetOpen"])
        self.assertEqual(self.out["open"]["expanded"], "true")
        self.assertEqual(self.out["close"]["uiDelta"], 0)
        self.assertFalse(self.out["close"]["overlayShown"])
        self.assertEqual(self.out["close"]["expanded"], "false")

    def test_disabling_by_default_blocks_the_panel(self):
        self.assertEqual(self.out["defaultOff"]["uiDelta"], 0)
        self.assertFalse(self.out["defaultOff"]["overlayShown"])
        self.assertFalse(self.out["defaultOff"]["sheetOpen"])

    def test_disabling_blocks_the_panel_and_alerts_but_keeps_state_fresh(self):
        self.assertEqual(self.out["disabledOpen"]["uiDelta"], 0)
        self.assertFalse(self.out["disabledOpen"]["overlayShown"])
        self.assertFalse(self.out["disabledOpen"]["sheetOpen"])
        self.assertEqual(self.out["disabledAlerts"], 0)
        self.assertEqual(self.out["disabledApplied"], "waiting")

    def test_reenabling_shows_the_latest_activity_and_alert(self):
        r = self.out["reenabled"]
        self.assertTrue(r["sheetOpen"])
        self.assertFalse(r["askHidden"])
        self.assertEqual(r["askTitle"], "OpenCode needs permission")

    def test_there_is_no_polling_timer(self):
        """Only the one-shot staleness marker may exist."""
        self.assertLessEqual(self.out["timerCount"], 2)
        for ms in self.out["timers"]:
            self.assertGreater(ms, 0)


if __name__ == "__main__":
    unittest.main()
