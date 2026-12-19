"""Unit tests for the Now Playing (SMTC) server half.

These run without WinRT: a fake session and timeline cover the exact shapes
the projection returns (TimeSpan as datetime.timedelta, or raw 100-ns ticks)
plus the queued seek path consumed by the SMTC worker.
"""

import datetime
import unittest
from types import SimpleNamespace

import server
from tools.perf import stub as stub_mod

STUB = None


def setUpModule():
    global STUB
    STUB = stub_mod.install(server, require_env=False)


class SpanSecondsTest(unittest.TestCase):
    def test_timedelta_and_raw_ticks(self):
        self.assertEqual(server._span_seconds(datetime.timedelta(seconds=75.5)), 75.5)
        self.assertEqual(server._span_seconds(datetime.timedelta(minutes=3, seconds=2)), 182.0)
        self.assertEqual(server._span_seconds(125_000_000), 12.5)
        self.assertEqual(server._span_seconds(0), 0.0)
        self.assertEqual(server._span_seconds(None), 0.0)
        self.assertEqual(server._span_seconds(object()), 0.0)


class FakeEvent:
    def __init__(self):
        self.sets = 0

    def set(self):
        self.sets += 1


class FakeLoop:
    def __init__(self, closed=False):
        self.closed = closed
        self.scheduled = []

    def is_closed(self):
        return self.closed

    def call_soon_threadsafe(self, fn):
        self.scheduled.append(fn)
        fn()


class SeekQueueTest(unittest.TestCase):
    def test_seek_validates_bounds_and_only_queues_and_wakes_worker(self):
        np = server._NowPlaying()
        np._dirty = FakeEvent()
        loop = FakeLoop()
        np.smtc_loop = loop

        self.assertTrue(np.seek(12.34))
        self.assertEqual(np._seek_req, 12.34)
        self.assertEqual(np._dirty.sets, 1)
        self.assertEqual(len(loop.scheduled), 1)

        for bad in (-0.1, 86400.1, float("nan"), float("inf"),
                    float("-inf"), "nope", None):
            self.assertFalse(np.seek(bad), repr(bad))
            self.assertEqual(np._seek_req, 12.34)
        self.assertEqual(np._dirty.sets, 1)
        self.assertEqual(len(loop.scheduled), 1)

        self.assertTrue(np.seek(0))
        self.assertEqual(np._seek_req, 0.0)
        self.assertTrue(np.seek(86400.0))
        self.assertEqual(np._seek_req, 86400.0)

        closed = FakeLoop(closed=True)
        np.smtc_loop = closed
        self.assertFalse(np.seek(5))
        self.assertEqual(np._seek_req, 86400.0)
        self.assertEqual(closed.scheduled, [])

        np.smtc_loop = None
        self.assertFalse(np.seek(5))
        self.assertEqual(np._seek_req, 86400.0)

    def test_seek_without_a_dirty_event_still_queues_when_loop_exists(self):
        np = server._NowPlaying()
        loop = FakeLoop()
        np.smtc_loop = loop
        self.assertTrue(np.seek(3.5))
        self.assertEqual(np._seek_req, 3.5)
        self.assertEqual(loop.scheduled, [])


class FakeTimeline:
    def __init__(self, position, end_time, last_updated_time=None):
        self.position = position
        self.end_time = end_time
        self.last_updated_time = last_updated_time


class FakeProps:
    title = "Song"
    artist = "Artist"
    album_title = "Album"
    thumbnail = None


class FakeSession:
    def __init__(self, timeline, playing=True, props=None):
        self.timeline = timeline
        self._playing = playing
        self._props = props if props is not None else FakeProps()
        self.source_app_user_model_id = "C:\\Apps\\Spotify.exe"
        self.seeks = []
        self.event_added = []
        self.event_removed = []
        self._token = 0

    def get_playback_info(self):
        return SimpleNamespace(playback_status=4 if self._playing else 3)

    async def try_get_media_properties_async(self):
        return self._props

    def get_timeline_properties(self):
        return self.timeline

    async def try_change_playback_position_async(self, ticks):
        self.seeks.append(ticks)
        return True

    def _add(self, name, handler):
        self.event_added.append(name)
        self._token += 1
        return self._token

    def _remove(self, name, token):
        self.event_removed.append(name)

    def add_media_properties_changed(self, handler):
        return self._add("media_properties_changed", handler)

    def remove_media_properties_changed(self, token):
        return self._remove("media_properties_changed", token)

    def add_playback_info_changed(self, handler):
        return self._add("playback_info_changed", handler)

    def remove_playback_info_changed(self, token):
        return self._remove("playback_info_changed", token)

    def add_timeline_properties_changed(self, handler):
        return self._add("timeline_properties_changed", handler)

    def remove_timeline_properties_changed(self, token):
        return self._remove("timeline_properties_changed", token)


class FakeManager:
    def __init__(self, session):
        self.session = session

    def get_current_session(self):
        return self.session


def make_now_playing(session):
    np = server._NowPlaying()
    np._playing_status = 4
    np._session = session
    np._manager = FakeManager(session)
    return np


class RefreshTest(unittest.IsolatedAsyncioTestCase):
    async def test_timedelta_timeline_is_parsed_and_extrapolated_while_playing(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        tl = FakeTimeline(
            datetime.timedelta(seconds=30),
            datetime.timedelta(seconds=120),
            now - datetime.timedelta(seconds=10),
        )
        session = FakeSession(tl, playing=True)
        np = make_now_playing(session)
        await np._refresh()

        state = np.snapshot()
        self.assertTrue(state["active"])
        self.assertEqual(state["title"], "Song")
        self.assertEqual(state["artist"], "Artist")
        self.assertEqual(state["app"], "Spotify")
        self.assertTrue(state["playing"])
        self.assertEqual(state["dur"], 120.0)
        self.assertGreaterEqual(state["pos"], 39.5)
        self.assertLessEqual(state["pos"], 40.6)

    async def test_paused_timeline_is_not_extrapolated(self):
        now = datetime.datetime.now(datetime.timezone.utc)
        tl = FakeTimeline(
            datetime.timedelta(seconds=30),
            datetime.timedelta(seconds=120),
            now - datetime.timedelta(seconds=10),
        )
        session = FakeSession(tl, playing=False)
        np = make_now_playing(session)
        await np._refresh()

        state = np.snapshot()
        self.assertFalse(state["playing"])
        self.assertEqual(state["pos"], 30.0)
        self.assertEqual(state["dur"], 120.0)

    async def test_raw_tick_timeline_values_are_still_supported(self):
        tl = FakeTimeline(125_000_000, 600_000_000, None)
        session = FakeSession(tl, playing=True)
        np = make_now_playing(session)
        await np._refresh()

        state = np.snapshot()
        self.assertEqual(state["pos"], 12.5)
        self.assertEqual(state["dur"], 60.0)

    async def test_refresh_consumes_one_queued_seek_and_then_reads_new_position(self):
        tl = FakeTimeline(
            datetime.timedelta(seconds=5),
            datetime.timedelta(seconds=60),
            None,
        )
        session = FakeSession(tl, playing=True)
        np = make_now_playing(session)
        np._seek_req = 42.5
        await np._refresh()

        self.assertEqual(session.seeks, [425_000_000])
        self.assertIsNone(np._seek_req)
        # The WinRT timeline can still report the pre-seek spot this pass;
        # the phone holds its optimistic target until the next snapshot.
        self.assertEqual(np.snapshot()["pos"], 5.0)

        session.timeline = FakeTimeline(
            datetime.timedelta(seconds=42.5),
            datetime.timedelta(seconds=60),
            None,
        )
        await np._refresh()
        self.assertEqual(session.seeks, [425_000_000])
        self.assertEqual(np.snapshot()["pos"], 42.5)

    async def test_absurd_or_missing_timeline_omits_pos_and_dur(self):
        for tl in (
            FakeTimeline(datetime.timedelta(days=2), datetime.timedelta(days=2)),
            FakeTimeline(None, None),
            FakeTimeline(datetime.timedelta(seconds=5), datetime.timedelta(0)),
        ):
            session = FakeSession(tl, playing=False)
            np = make_now_playing(session)
            await np._refresh()
            state = np.snapshot()
            self.assertTrue(state["active"])
            self.assertNotIn("pos", state)
            self.assertNotIn("dur", state)

    async def test_bind_session_hooks_timeline_and_clears_stale_seek(self):
        old = FakeSession(FakeTimeline(None, None), playing=True)
        new = FakeSession(FakeTimeline(None, None), playing=True)
        np = server._NowPlaying()
        np._session = None
        np._manager = FakeManager(old)

        await np._bind_session()
        self.assertEqual(old.event_added, [
            "media_properties_changed", "playback_info_changed",
            "timeline_properties_changed",
        ])

        np._seek_req = 15.0
        np._manager.session = new
        await np._bind_session()
        self.assertEqual(old.event_removed, [
            "media_properties_changed", "playback_info_changed",
            "timeline_properties_changed",
        ])
        self.assertEqual(new.event_added, [
            "media_properties_changed", "playback_info_changed",
            "timeline_properties_changed",
        ])
        self.assertIsNone(np._seek_req)

        # Same session: no duplicate hooks and a pending seek stays queued
        # for the next _refresh pass.
        np._seek_req = 7.0
        await np._bind_session()
        self.assertEqual(len(new.event_added), 3)
        self.assertEqual(np._seek_req, 7.0)


if __name__ == "__main__":
    unittest.main()
