import ast
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from astro_launch_tracking import ProcessHandoff, image_key, runtime_for_launch


class HandoffTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "VI-Runtime").mkdir()
        self.entry = str(self.root / "GTA-VI.exe")
        self.runtime = runtime_for_launch(self.entry)
        self.handoff = ProcessHandoff(self.entry, self.runtime, last_activity=0)
        self.entry = self.handoff.entry_path
        self.runtime = self.handoff.runtime_path

    def observe(self, seconds, starter=(), engine=()):
        return self.handoff.observe(
            {self.entry: set(starter), self.runtime: set(engine)}, now=seconds
        )

    def test_known_layout_and_staged_engine(self):
        self.assertEqual(self.runtime, image_key(self.root / "VI-Runtime" / "VI-Engine.exe"))
        self.assertIsNone(runtime_for_launch(str(self.root / "OtherGame.exe")))
        self.assertIsNone(runtime_for_launch(str(self.root / "other" / "GTA-VI.exe")))

    def test_preload_is_not_game(self):
        self.assertEqual(self.observe(1, starter=[10], engine=[20]), "waiting")
        self.assertEqual(self.observe(500, starter=[10], engine=[21]), "waiting")
        self.assertFalse(self.handoff.runtime_seen)
        self.assertIsNone(self.handoff.runtime_pid)

    def test_starter_exit_is_not_game_exit(self):
        self.assertEqual(self.observe(1, starter=[10]), "waiting")
        self.assertEqual(self.observe(2), "waiting")
        self.assertEqual(self.observe(3, engine=[22]), "running")
        self.assertEqual(self.handoff.runtime_pid, 22)
        self.assertEqual(self.observe(100, engine=[22]), "running")

    def test_engine_restart(self):
        self.assertEqual(self.observe(2, engine=[30]), "running")
        self.assertEqual(self.observe(3), "waiting")
        self.assertEqual(self.observe(4, engine=[31]), "running")
        self.assertEqual(self.handoff.runtime_pid, 31)
        self.assertEqual(self.observe(6), "waiting")
        self.assertEqual(self.observe(8), "ended")

    def test_failed_start_ends_without_retry(self):
        self.assertEqual(self.observe(2, starter=[10]), "waiting")
        self.assertEqual(self.observe(16), "waiting")
        self.assertEqual(self.observe(18), "ended")
        self.assertFalse(self.handoff.runtime_seen)

    def test_unrelated_same_name_is_not_game(self):
        other = image_key(self.root / "OtherInstall" / "VI-Engine.exe")
        self.assertEqual(self.handoff.observe({other: {999}}, now=2), "waiting")
        self.assertFalse(self.handoff.runtime_seen)
        self.assertEqual(self.handoff.observe({other: {999}}, now=16), "ended")

    def test_snapshot_failure_is_not_exit(self):
        self.assertEqual(self.observe(1, engine=[30]), "running")
        self.assertEqual(self.handoff.observe(None, now=20), "waiting")
        self.assertEqual(self.observe(21, engine=[30]), "running")


class LauncherPollTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = Path(__file__).resolve().parents[1] / "ps5_launcher.py"
        tree = ast.parse(source.read_text(encoding="utf-8-sig"))
        owner = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "PS5Launcher")
        names = {"_poll_game_fullscreen", "_poll_game_alive", "_poll_handoff_launch", "_should_auto_relaunch"}
        methods = [n for n in owner.body if isinstance(n, ast.FunctionDef) and n.name in names]
        assert len(methods) == len(names)
        cls.namespace = {
            "time": time,
            "_find_fullscreen_window_for_exe": lambda *a, **k: False,
            "_find_any_visible_window_for_exe": lambda *a, **k: k.get("target_pid") == 123,
        }
        exec(compile(ast.Module(body=methods,type_ignores=[]), str(source), "exec"),cls.namespace)

    def test_pollers_track_runtime_and_do_not_relaunch(self):
        from types import SimpleNamespace
        tracker = ProcessHandoff("GTA-VI.exe","VI-Runtime/VI-Engine.exe")
        obj = SimpleNamespace(
            _launch_handoff=tracker, _restore_pending=True,
            _launch_overlay=object(), _launch_started=time.time(),
            _launch_real_pid=None, _launch_window_seen=False,
            _launch_handoff_window_pid=None, _launch_watch_exe="VI-Engine.exe",
            _windowed_seen_streak=0, _launch_app_obj={},
            _active_process_record={}, _LAUNCH_FULLSCREEN_TIMEOUT_SEC=90,
        )
        events = []
        obj._note_play_session_alive = lambda **kw: events.append("alive")
        obj._handle_launch_handoff = lambda name,pid: events.append(("window",pid))
        obj._hide_launch_overlay = lambda: events.append("hide")
        obj._restore_after_game = lambda: events.append("restore")
        obj._show_slide_toast = lambda *a,**k: events.append("notice")
        obj._force_game_foreground_retries = lambda *a: events.append("focus")
        for name in ("_poll_game_fullscreen","_poll_game_alive","_poll_handoff_launch","_should_auto_relaunch"):
            setattr(obj,name,self.namespace[name].__get__(obj))
        tracker.poll = lambda: tracker.observe({tracker.entry_path:{9}},now=1)
        obj._poll_game_fullscreen()
        self.assertFalse(obj._should_auto_relaunch())
        self.assertEqual(events,[])
        tracker.poll = lambda: tracker.observe({tracker.runtime_path:{123}},now=2)
        obj._poll_game_fullscreen()
        obj._poll_game_fullscreen()
        self.assertIn(("window",123),events)
        self.assertNotIn("restore",events)
        self.assertEqual(obj._active_process_record["pid"],123)
        tracker.poll = lambda: tracker.observe({},now=3)
        obj._poll_game_alive()
        self.assertNotIn("restore",events)
        tracker.poll = lambda: tracker.observe({},now=6)
        obj._poll_game_alive()
        self.assertEqual(events.count("restore"),1)

    def test_normal_early_relaunch_policy_unchanged(self):
        from types import SimpleNamespace
        obj = SimpleNamespace(
            _launch_handoff=None,_launch_overlay=object(),_launch_app_obj={},
            _launch_started=time.time(),_launch_auto_relaunch_count=0,
            _AUTO_RELAUNCH_WINDOW_SEC=8,_AUTO_RELAUNCH_MAX_ATTEMPTS=3,
        )
        self.assertTrue(self.namespace["_should_auto_relaunch"](obj))
        obj._launch_auto_relaunch_count=3
        self.assertFalse(self.namespace["_should_auto_relaunch"](obj))


if __name__ == "__main__":
    unittest.main()
