"""Tests for the Now Playing card's live progress and seek interaction.

The server's SMTC timeline is tested in test_now_playing.py; these tests cover
the PWA half: static markup/CSS/wiring plus a Node harness that runs the real
Now Playing JavaScript block against a small DOM/clock shim.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__)))))
INDEX = os.path.join(ROOT, "index.html")
HARNESS = os.path.join(ROOT, "tools", "perf", "tests", "pwa_media_harness.js")
NODE = shutil.which("node") or shutil.which("nodejs")


def read(path):
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read().replace("\r\n", "\n")


def section(text, start, end):
    a = text.find(start)
    b = text.find(end, a + len(start))
    if a < 0 or b < 0:
        raise AssertionError("missing section: %r .. %r" % (start, end))
    return text[a:b]


def function_body(text, name):
    start = text.find("function %s(" % name)
    if start < 0:
        raise AssertionError("missing function: %s" % name)
    end = text.find("\n}", start)
    if end < 0:
        raise AssertionError("unterminated function: %s" % name)
    return text[start:end + 2]


class NowPlayingStaticTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.html = read(INDEX)
        cls.block = section(cls.html, "/* Now Playing card:",
                            "// ---- feature-plane act_ack / act_result for sys-panel controls ----")

    def test_progress_bar_is_an_accessible_slider(self):
        self.assertRegex(
            self.html,
            r'<div class="np-bar" id="npBar" role="slider" tabindex="0" '
            r'aria-label="Seek" aria-valuemin="0" aria-valuemax="0" '
            r'aria-valuenow="0" aria-valuetext="No media timeline" '
            r'aria-disabled="true">',
        )
        self.assertIn('id="npBarFill"', self.html)
        self.assertIn('id="npBarDot"', self.html)
        self.assertIn('id="npPos"', self.html)
        self.assertIn('id="npRem"', self.html)

    def test_slider_css_expands_the_hit_area_and_respects_motion_preferences(self):
        self.assertIn(".np-bar{position:relative;height:4px;", self.html)
        self.assertIn("touch-action:none;outline:none}", self.html)
        self.assertIn(".np-bar::before{content:\"\";position:absolute;left:-6px;right:-6px;top:-12px;bottom:-12px;", self.html)
        self.assertIn(".np-bar:not(.seekable)::before{pointer-events:none}", self.html)
        self.assertIn(".np-bar.seekable:hover,.np-bar.seeking{", self.html)
        self.assertIn(".np-bar:focus-visible{box-shadow:", self.html)
        self.assertIn(".np-bar.seeking .np-bar-dot,.np-bar.seekable:active .np-bar-dot{", self.html)
        self.assertIn("@media (prefers-reduced-motion:reduce){", self.html)

    def test_old_set_progress_helper_is_gone(self):
        self.assertNotIn("npSetProgress", self.html)
        for fn in ("npCurrentPos", "npClock", "npPaintProgress", "npTick",
                   "npStartTicker", "npStopTicker", "npCommitSeek", "sysApplyMedia"):
            self.assertIn("function %s(" % fn, self.block, fn)

    def test_local_clock_extrapolates_and_paints_the_fill(self):
        pos_fn = function_body(self.html, "npCurrentPos")
        self.assertIn("npPlaying && !npDragging", pos_fn)
        self.assertIn("(npClock() - npStamp) / 1000", pos_fn)
        self.assertIn("return clamp(p, 0, npDur);", pos_fn)
        paint = function_body(self.html, "npPaintProgress")
        self.assertIn("prog.style.setProperty('--prog'", paint)
        self.assertIn("bar.setAttribute('aria-valuenow'", paint)
        self.assertIn("bar.setAttribute('aria-valuetext'", paint)
        self.assertIn("bar.classList.add('seekable')", paint)
        self.assertIn("bar.setAttribute('aria-disabled', 'true')", paint)

    def test_ticker_runs_only_while_open_playing_and_not_dragging(self):
        tick = function_body(self.html, "npTick")
        self.assertIn("if (!sysOpen || !npPlaying || !(npDur > 0) || npDragging) return;", tick)
        self.assertIn("requestAnimationFrame(npTick)", tick)
        start = function_body(self.html, "npStartTicker")
        self.assertIn("if (npTickRaf || !sysOpen || !npPlaying || !(npDur > 0)) return;", start)
        stop = function_body(self.html, "npStopTicker")
        self.assertIn("cancelAnimationFrame(npTickRaf)", stop)

    def test_open_starts_the_ticker_and_close_stops_it(self):
        open_body = function_body(self.html, "openSysPanel")
        close_body = function_body(self.html, "closeSysPanel")
        self.assertIn("npPaintProgress(npCurrentPos());", open_body)
        self.assertIn("npStartTicker();", open_body)
        self.assertIn("npStopTicker();", close_body)
        self.assertIn("npDragging = false;", close_body)
        self.assertIn("classList.remove('seeking')", close_body)

    def test_scrub_commits_one_absolute_seek_frame_on_release(self):
        commit = function_body(self.html, "npCommitSeek")
        self.assertIn("send({ t: 'media_seek', v: Math.round(pos * 10) / 10 });", commit)
        self.assertIn("npSeekHoldUntil = now + 1200;", commit)
        bind = self.block[self.block.find("function bindNpSeek")
                          if "function bindNpSeek" in self.block
                          else self.block.find("(function bindNpSeek"):]
        self.assertIn("setPointerCapture", bind)
        self.assertIn("releasePointerCapture", bind)
        for ev in ("'pointerdown'", "'pointermove'", "'pointerup'",
                   "'pointercancel'", "'lostpointercapture'"):
            self.assertIn(ev, bind, ev)
        for key in ("ArrowLeft", "ArrowRight", "PageUp", "PageDown", "Home", "End"):
            self.assertIn(key, bind, key)
        self.assertIn("e.key === 'ArrowLeft'", bind)
        self.assertIn("cur - 5", bind)
        self.assertIn("cur + 5", bind)
        self.assertIn("cur - 15", bind)
        self.assertIn("cur + 15", bind)

    def test_media_frame_still_drives_the_card_and_legacy_fields(self):
        self.assertIn("else if (m.t === 'media') { if (typeof sysApplyMedia === 'function') sysApplyMedia(m); }",
                      self.html)
        apply = function_body(self.html, "sysApplyMedia")
        self.assertIn("if (m.active === false)", apply)
        self.assertIn("m.position", apply)
        self.assertIn("m.duration", apply)
        self.assertIn("npSeekHoldUntil", apply)
        self.assertIn("if (npDragging) return;", apply)
        self.assertIn("card.classList.toggle('playing', npPlaying);", apply)

    def test_service_worker_cache_was_bumped_for_the_shell_change(self):
        sw = read(os.path.join(ROOT, "sw.js"))
        self.assertIn("const CACHE = 'zynk-v23';", sw)


@unittest.skipUnless(NODE, "node is not installed")
class NowPlayingBehaviourTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        html = read(INDEX)
        block = section(html, "/* Now Playing card:",
                        "// ---- feature-plane act_ack / act_result for sys-panel controls ----")
        cls.tmp = tempfile.mkdtemp(prefix="zynk-media-")
        src = os.path.join(cls.tmp, "media.js")
        with open(src, "w", encoding="utf-8") as fh:
            fh.write(block)
        proc = subprocess.run(
            [NODE, HARNESS, src],
            cwd=ROOT, capture_output=True, text=True, timeout=30,
        )
        if proc.returncode != 0:
            raise AssertionError(
                "node harness failed (exit %s)\nstdout:\n%s\nstderr:\n%s"
                % (proc.returncode, proc.stdout, proc.stderr)
            )
        cls.out = json.loads(proc.stdout)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def progress_fraction(self, snap):
        self.assertTrue(snap["prog"].endswith("%"), snap["prog"])
        return float(snap["prog"][:-1])

    def test_playing_track_paints_and_ticker_advances_without_new_frames(self):
        s = self.out["playStart"]
        self.assertEqual(s["title"], "Song")
        self.assertEqual(s["sub"], "Artist · Spotify")
        self.assertEqual(s["pos"], "0:30")
        self.assertEqual(s["rem"], "2:00")
        self.assertAlmostEqual(self.progress_fraction(s), 25.0, places=3)
        self.assertEqual(s["now"], "30")
        self.assertEqual(s["max"], "120")
        self.assertEqual(s["text"], "0:30 of 2:00")
        self.assertEqual(s["disabled"], "false")
        self.assertTrue(s["seekable"])
        self.assertTrue(s["playing"])
        self.assertEqual(s["icon"], "#i-pause")
        self.assertEqual(s["raf"], 1)
        self.assertEqual(s["frames"], [])

        s = self.out["play2500"]
        self.assertEqual(s["pos"], "0:32")
        self.assertEqual(s["rem"], "2:00")
        self.assertAlmostEqual(self.progress_fraction(s), 32.5 / 120 * 100, places=5)
        self.assertEqual(s["now"], "32.5")
        self.assertEqual(s["text"], "0:32 of 2:00")
        self.assertEqual(s["raf"], 1)
        self.assertEqual(s["frames"], [])

        s = self.out["play12500"]
        self.assertEqual(s["pos"], "0:42")
        self.assertEqual(s["rem"], "2:00")
        self.assertAlmostEqual(self.progress_fraction(s), 42.5 / 120 * 100, places=5)
        self.assertEqual(s["now"], "42.5")
        self.assertEqual(s["raf"], 1)
        self.assertEqual(s["frames"], [])

    def test_pause_stops_the_ticker_and_resume_restarts_it(self):
        p = self.out["paused"]
        self.assertEqual(p["pos"], "0:40")
        self.assertEqual(p["rem"], "2:00")
        self.assertEqual(p["icon"], "#i-play")
        self.assertFalse(p["playing"])
        self.assertEqual(p["raf"], 0)
        self.assertEqual(self.out["pausedAfter"]["pos"], "0:40")
        self.assertEqual(self.out["pausedAfter"]["raf"], 0)

        r = self.out["resumed"]
        self.assertEqual(r["pos"], "0:41")
        self.assertEqual(r["rem"], "2:00")
        self.assertEqual(r["icon"], "#i-pause")
        self.assertTrue(r["playing"])
        self.assertEqual(r["raf"], 1)

    def test_end_clamps_and_stops_ticking(self):
        n = self.out["nearEnd"]
        self.assertEqual(n["now"], "119.5")
        self.assertEqual(n["raf"], 1)
        e = self.out["atEnd"]
        self.assertEqual(e["pos"], "2:00")
        self.assertEqual(e["now"], "120")
        self.assertAlmostEqual(self.progress_fraction(e), 100.0, places=5)
        self.assertEqual(e["raf"], 0)

    def test_drag_previews_smoothly_commits_once_and_resists_stale_poll(self):
        start = self.out["dragStart"]
        self.assertTrue(start["seeking"])
        self.assertTrue(start["seekable"])
        self.assertEqual(start["raf"], 0)
        self.assertEqual(start["captured"], [7])
        self.assertEqual(start["pos"], "0:25")
        self.assertEqual(start["rem"], "1:40")
        self.assertAlmostEqual(self.progress_fraction(start), 25.0, places=5)
        self.assertEqual(start["now"], "25")
        self.assertEqual(start["frames"], [])
        self.assertEqual(start["haptics"], 0)

        held = self.out["dragHeld"]
        self.assertEqual(held["pos"], "0:25")
        self.assertEqual(held["frames"], [])
        self.assertEqual(held["raf"], 0)

        move = self.out["dragMove"]
        self.assertEqual(move["pos"], "1:15")
        self.assertEqual(move["rem"], "1:40")
        self.assertAlmostEqual(self.progress_fraction(move), 75.0, places=5)
        self.assertEqual(move["now"], "75")
        self.assertEqual(move["frames"], [])

        commit = self.out["seekCommit"]
        self.assertFalse(commit["seeking"])
        self.assertEqual(commit["captured"], [])
        self.assertEqual(commit["frames"], [{"t": "media_seek", "v": 75}])
        self.assertEqual(commit["haptics"], 1)
        self.assertEqual(commit["pos"], "1:15")
        self.assertEqual(commit["now"], "75")
        self.assertEqual(commit["raf"], 1)
        self.assertFalse(commit["state"]["dragging"])

        tick = self.out["afterSeekTick"]
        self.assertEqual(tick["pos"], "1:16")
        self.assertEqual(tick["now"], "76")
        self.assertEqual(tick["raf"], 1)
        self.assertEqual(tick["frames"], [{"t": "media_seek", "v": 75}])

        stale = self.out["stalePoll"]
        self.assertEqual(stale["pos"], "1:16")
        self.assertEqual(stale["now"], "76")
        self.assertEqual(stale["raf"], 1)
        self.assertEqual(stale["frames"], [{"t": "media_seek", "v": 75}])

        post = self.out["postHoldPoll"]
        self.assertEqual(post["pos"], "0:20")
        self.assertEqual(post["now"], "20")
        self.assertEqual(post["raf"], 1)

    def test_pointercancel_aborts_without_seeking(self):
        s = self.out["cancelStart"]
        self.assertTrue(s["seeking"])
        self.assertEqual(s["pos"], "0:50")
        self.assertEqual(s["raf"], 0)
        self.assertEqual(s["frames"], [])
        self.assertEqual(self.out["cancelMove"]["pos"], "1:00")
        e = self.out["cancelEnd"]
        self.assertFalse(e["seeking"])
        self.assertEqual(e["captured"], [])
        self.assertEqual(e["frames"], [])
        self.assertEqual(e["haptics"], 0)
        self.assertEqual(e["pos"], "0:31")
        self.assertEqual(e["raf"], 1)

    def test_keyboard_seek_steps_and_ignores_other_keys(self):
        keys = self.out["keys"]
        self.assertEqual([k["key"] for k in keys],
                         ["ArrowRight", "ArrowLeft", "PageUp", "PageDown", "Home", "End", "x"])
        self.assertEqual([k["sent"] for k in keys], [55, 50, 65, 50, 0, 100, None])
        self.assertEqual([k["prevented"] for k in keys],
                         [True, True, True, True, True, True, False])
        self.assertEqual([k["pos"] for k in keys],
                         ["0:55", "0:50", "1:05", "0:50", "0:00", "1:40", "1:40"])
        self.assertEqual(keys[0]["rem"], "1:40")
        self.assertEqual(keys[2]["rem"], "1:40")
        self.assertEqual(keys[4]["prog"], "0%")
        self.assertEqual(keys[5]["prog"], "100%")
        totals = self.out["keyTotals"]
        self.assertEqual(totals["frames"], [
            {"t": "media_seek", "v": 55}, {"t": "media_seek", "v": 50},
            {"t": "media_seek", "v": 65}, {"t": "media_seek", "v": 50},
            {"t": "media_seek", "v": 0}, {"t": "media_seek", "v": 100},
        ])
        self.assertEqual(totals["haptics"], 6)
        self.assertEqual(totals["toasts"], [])

    def test_offline_inputs_refuse_and_dropping_offline_mid_drag_cancels(self):
        off = self.out["offlineKey"]
        self.assertTrue(off["prevented"])
        self.assertEqual(off["toasts"], ["Not connected to PC"])
        self.assertEqual(off["frames"], [])
        self.assertEqual(off["pos"], "0:12")
        self.assertEqual(off["raf"], 0)
        poff = self.out["offlinePointer"]
        self.assertEqual(poff["lastToast"], "Not connected to PC")
        self.assertEqual(poff["newToasts"], 1)
        self.assertEqual(poff["frames"], [])
        self.assertFalse(poff["seeking"])
        self.assertEqual(poff["raf"], 0)
        self.assertFalse(poff["state"]["dragging"])

        drop = self.out["dropRelease"]
        self.assertFalse(drop["seeking"])
        self.assertEqual(drop["captured"], [])
        self.assertEqual(drop["frames"], [])
        self.assertEqual(drop["haptics"], 0)
        self.assertEqual(drop["toasts"], ["Not connected to PC"])
        self.assertEqual(drop["pos"], "0:21")
        self.assertEqual(drop["raf"], 0)
        self.assertFalse(drop["state"]["dragging"])
        self.assertTrue(drop["state"]["playing"])

    def test_ticker_is_tied_to_the_panel_being_open(self):
        c = self.out["panelClosed"]
        self.assertEqual(c["pos"], "0:10")
        self.assertEqual(c["raf"], 0)
        o = self.out["panelOpened"]
        self.assertEqual(o["pos"], "0:11")
        self.assertEqual(o["raf"], 1)
        s = self.out["panelStopped"]
        self.assertEqual(s["raf"], 0)
        self.assertEqual(s["pos"], "0:11")
        after = self.out["afterStopTime"]
        self.assertEqual(after["raf"], 0)
        self.assertEqual(after["pos"], "0:11")

    def test_inactive_snapshot_resets_the_card_and_disables_the_slider(self):
        s = self.out["inactive"]
        self.assertFalse(s["playing"])
        self.assertEqual(s["icon"], "#i-play")
        self.assertEqual(s["title"], "Nothing playing")
        self.assertEqual(s["sub"], "Play something on your PC")
        self.assertEqual(s["pos"], "0:00")
        self.assertEqual(s["rem"], "--:--")
        self.assertEqual(s["prog"], "0%")
        self.assertEqual(s["now"], "0")
        self.assertEqual(s["max"], "0")
        self.assertEqual(s["text"], "No media timeline")
        self.assertEqual(s["disabled"], "true")
        self.assertFalse(s["seekable"])
        self.assertFalse(s["seeking"])
        self.assertEqual(s["raf"], 0)
        self.assertFalse(s["state"]["active"])
        self.assertEqual(s["state"]["dur"], 0)

    def test_legacy_fields_and_streams_without_duration(self):
        leg = self.out["legacy"]
        self.assertEqual(leg["title"], "Legacy")
        self.assertEqual(leg["sub"], "Media from your PC")
        self.assertEqual(leg["pos"], "0:12")
        self.assertEqual(leg["rem"], "1:00")
        self.assertAlmostEqual(self.progress_fraction(leg), 12.5 / 60 * 100, places=5)
        self.assertEqual(leg["now"], "12.5")
        self.assertEqual(leg["max"], "60")
        self.assertEqual(leg["text"], "0:12 of 1:00")
        self.assertEqual(leg["icon"], "#i-play")
        self.assertEqual(leg["raf"], 0)

        stream = self.out["stream"]
        self.assertEqual(stream["title"], "Radio")
        self.assertTrue(stream["playing"])
        self.assertEqual(stream["icon"], "#i-pause")
        self.assertEqual(stream["pos"], "0:00")
        self.assertEqual(stream["rem"], "--:--")
        self.assertEqual(stream["disabled"], "true")
        self.assertEqual(stream["text"], "No media timeline")
        self.assertFalse(stream["seekable"])
        self.assertEqual(stream["raf"], 0)


if __name__ == "__main__":
    unittest.main()
