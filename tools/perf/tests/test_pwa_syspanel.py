"""Tests for the System panel's per-app volume and Windows cards.

The Power section used to live in the System sheet; it has been removed
completely (no button, no flyout, no action wiring). These tests cover the
remaining full-width cards and assert the power UI stays gone.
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
    return text[a + len(start):b]


class PowerRemovedTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)

    def test_no_power_controls_remain(self):
        for probe in (
            "sysPowerBtn", "sysPowerMenu", "sys-power-row", "sys-power-btn",
            "sys-power-menu", "sys-power-item", "sysLock", "sysSleep",
            "sysRestart", "sysShutdown", "sysAbort",
            "power.lock", "power.sleep", "power.restart",
            "power.shutdown", "power.abort",
            "SYSPOWER-START", "SYSPOWER-END",
        ):
            self.assertNotIn(probe, self.html, probe)

    def test_power_only_icons_are_gone(self):
        for name in ("i-power", "i-moon", "i-restart"):
            self.assertNotIn('<symbol id="%s"' % name, self.html, name)


class ListCardsMarkupTest(unittest.TestCase):
    """Per-app volume and Windows are full-width cards with icon refresh."""

    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.panel = section(cls.html, 'id="sysPanel"', "</aside>")

    def test_both_sections_are_full_width_cards(self):
        apps = section(self.panel, 'id="sysAppsCard"', "</section>")
        wins = section(self.panel, 'id="sysWinCard"', "</section>")
        for block, list_id, btn_id, label in (
            (apps, "sysAppsList", "sysAppsRefreshBtn", "Refresh apps"),
            (wins, "sysWindowsList", "sysWinRefreshBtn", "Refresh windows"),
        ):
            self.assertIn('class="sys-card"', self.panel)
            self.assertIn('class="sys-card-head"', block)
            self.assertIn('class="sys-list" id="%s"' % list_id, block, list_id)
            self.assertNotIn("quick-toggles", block)
            self.assertRegex(
                block,
                r'<button class="sys-refresh-btn" id="%s" type="button" '
                r'aria-label="%s" title="%s"><svg class="ic"><use href="#i-refresh"/></svg></button>'
                % (btn_id, label, label),
            )
            self.assertNotIn(">Refresh</button>", block)
        self.assertIn(".sys-card{", self.html)
        self.assertIn(".sys-refresh-btn{", self.html)
        self.assertIn(".sysAppRow,.sysWinRow{", self.html)
        self.assertNotIn("#sysAppRow{", self.html)
        self.assertNotIn("#sysWinRow{", self.html)

    def test_old_refresh_rows_and_text_chips_are_gone(self):
        self.assertIn('id="sysAppsSub"', self.panel)
        self.assertIn('id="sysWinSub"', self.panel)
        self.assertNotIn('id="sysAppsRefresh"', self.panel)
        self.assertNotIn('id="sysWinRefresh"', self.panel)
        self.assertNotIn(">Refresh</button>", self.panel)

    def test_reduced_motion_and_transparency_cover_the_new_controls(self):
        self.assertIn("#sysPanel .sys-refresh-btn.spin .ic{animation:none !important}", self.html)
        self.assertIn(".sys-card{background:#14181e !important;", self.html)
        self.assertIn('<symbol id="i-refresh"', self.html)

    def test_panel_open_auto_loads_both_lists_once(self):
        start = self.html.find("function openSysPanel()")
        end = self.html.find("\n}", start) + 2
        body = self.html[start:end]
        self.assertIn("sysLoadList('apps', true);", body)
        self.assertIn("sysLoadList('windows', true);", body)
        self.assertIn("sysPollT = setInterval(sysRefresh, SYS_POLL_MS);", body)
        self.assertNotIn("setInterval(sysLoadList", self.html)

    def test_refresh_buttons_are_icon_only_and_reuse_the_action_ids(self):
        self.assertIn(
            "$('sysAppsRefreshBtn').addEventListener('click', () => { sysLoadList('apps', false); });",
            self.html,
        )
        self.assertIn(
            "$('sysWinRefreshBtn').addEventListener('click', () => { sysLoadList('windows', false); });",
            self.html,
        )
        load = section(self.html, "function sysLoadList(", "\n}\n")
        self.assertIn("'audio.apps_list'", load)
        self.assertIn("'windows.list'", load)
        self.assertIn("send({ t: 'act'", load)

    def test_list_loading_is_reset_on_close_and_renders_still_work(self):
        start = self.html.find("function closeSysPanel()")
        end = self.html.find("\n}", start) + 2
        self.assertIn("sysResetLists();", self.html[start:end])
        for probe in (
            "sysRenderApps(v.apps)",
            "sysRenderWindows(v.windows)",
            "id: 'audio.app_volume_set'",
            "if (w.minimized) addAct('REST', 'windows.restore');",
            "else addAct('MIN', 'windows.minimize');",
            "addAct('MAX', 'windows.maximize');",
            "addAct('CLOSE', 'windows.close', 'close');",
            "send({ t: 'act', id: 'windows.focus', args: { id: w.id } });",
            "empty.className = 'sys-empty'",
        ):
            self.assertIn(probe, self.html, probe)
        self.assertIn("ico.className = 'win-ico' + (w.active ? ' active' : '');", self.html)
        self.assertIn(".sysWinRow .win-ico.active{", self.html)
        self.assertNotIn("addAct('Switch'", self.html)

    def test_app_volume_payload_uses_level_argument(self):
        # The audio.app_volume_set action schema names the value `level`,
        # not `v`; sending `v` is rejected as unknown_arg.
        self.assertIn(
            "send({ t: 'act', id: 'audio.app_volume_set', "
            "args: { id: app.id, level: v } });",
            self.html,
        )
        self.assertNotIn(
            "send({ t: 'act', id: 'audio.app_volume_set', "
            "args: { id: app.id, v } });",
            self.html,
        )

    def test_unsupported_brightness_does_not_show_failure_toast(self):
        result = section(self.html, "function sysApplyActResult(", "\n}\n")
        self.assertIn("m.id === 'display.brightness_get'", result)
        self.assertIn("m.e === 'unavailable'", result)
        self.assertIn("sysBriBad = true", result)
        self.assertIn("if (m.id === 'display.brightness_get' && typeof v.pct === 'number'", result)


if __name__ == "__main__":
    unittest.main()
