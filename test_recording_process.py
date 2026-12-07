"""录制子进程失联时回收进程、释放槽位并恢复已落盘音频。"""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import config
from app import db, executor, processing, recording_process
from app.recorder import detect_ffmpeg
from verify_recording import probe_audio


def _unresponsive_child(task, force_browser, settings, command, events):
    if os.name != "nt":
        os.setsid()
    db.DB_PATH, _ = settings
    subprocess_child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                        start_new_session=os.name != "nt")
    Path(task["marker"]).write_text(str(subprocess_child.pid), encoding="utf-8")
    events.send(("progress", (task["phase"], task.get("rec_id"))))
    time.sleep(60)


class RecordingProcessTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.audio = self.root / "recordings"
        self.raw = self.root / "capture_raw"
        self.audio.mkdir()
        self.raw.mkdir()
        for mock in (
            patch.object(db, "DB_PATH", str(self.root / "test.db")),
            patch.object(config, "STORAGE_DIR", str(self.audio)),
            patch.object(recording_process, "_record_child", _unresponsive_child),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        db.init_db()
        self.task_id = db.create_task("超时测试", "https://www.douyin.com/user/test")
        self.marker = self.root / "pid"
        self.task = dict(db.get_task(self.task_id), marker=str(self.marker))

    def _wait(self, condition):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            if condition():
                return
            time.sleep(.05)
        self.fail("等待进程状态超时")

    def _assert_tree_reaped(self):
        pid = self.marker.read_text(encoding="utf-8")
        if os.name != "nt":
            def exited():
                state = subprocess.run(["ps", "-p", pid, "-o", "stat="],
                                       capture_output=True, text=True).stdout.strip()
                return not state or state.startswith("Z")

            self._wait(exited)

    def _tone(self, path, seconds):
        subprocess.run([detect_ffmpeg(), "-v", "error", "-f", "lavfi",
                        "-i", f"sine=frequency=440:duration={seconds}", str(path)],
                       check=True, timeout=15)

    def test_check_timeout_releases_slot_and_kills_descendants(self):
        sibling = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        self.addCleanup(sibling.wait, 5)
        self.addCleanup(sibling.kill)
        with patch.object(recording_process, "CHECK_TIMEOUT", 2):
            self.assertEqual(executor.run_recording(dict(self.task, phase="checking")), "开播检查超时")
        self.assertFalse(executor.is_running(self.task_id))
        self._assert_tree_reaped()
        self.assertIsNone(sibling.poll())

    def test_supervisor_delay_gives_recording_one_chance_to_resume(self):
        for resumes, expected in ((True, "saved"), (False, "录制进程失去响应")):
            with self.subTest(resumes=resumes):
                clock = [0]
                moments = iter([(1, True), (51, False), (52 if resumes else 101, resumes)])

                def poll(_timeout):
                    clock[0], ready = next(moments)
                    return ready

                ctx, events, process = Mock(), Mock(), Mock()
                ctx.Pipe.return_value = (events, Mock())
                ctx.Process.return_value = process
                events.poll.side_effect = poll
                events.recv.side_effect = [("progress", ("recording", None)), ("result", "saved")]
                process.is_alive.side_effect = [True, True, False] if resumes else [True, True, True, False]
                state = {"rec_id": None}
                with patch.object(recording_process.multiprocessing, "get_context", return_value=ctx), \
                     patch.object(recording_process.time, "monotonic", side_effect=lambda: clock[0]), \
                     patch.object(recording_process, "_kill_tree") as kill:
                    self.assertEqual(recording_process.supervise(self.task, False, state), expected)
                    self.assertEqual(kill.call_count, 0 if resumes else 1)

    def test_stop_timeout_preserves_raw_and_recovers_previous_segment(self):
        rec_id = db.create_recording(self.task_id)
        target = self.audio / "fixture.m4a"
        first = self.audio / "fixture_segment000.m4a"
        raw = self.raw / "fixture_segment001.webm"
        self._tone(first, 8)
        self._tone(raw, 4)
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET file_path=?,raw_path=? WHERE id=?", (str(target), str(raw), rec_id))
        db.upsert_part(rec_id, 0, str(first), 0, 8, first.stat().st_size)
        with patch.object(recording_process, "STOP_TIMEOUT", .5):
            self.assertIsNone(executor.start_recording(dict(self.task, phase="recording", rec_id=rec_id)))
            self._wait(lambda: executor.is_capturing(self.task_id))
            self.assertTrue(executor.stop_task(self.task_id))
            self._wait(lambda: not executor.is_running(self.task_id))
        self._assert_tree_reaped()
        self.assertTrue(raw.exists())
        self.assertFalse(executor.recording_requested.is_set())
        self.assertIn("停止超时", db.get_recording(rec_id)["error"])
        self.assertTrue(processing.save_retry())
        saved = db.get_recording(rec_id)
        self.assertEqual(saved["status"], "completed")
        self.assertEqual(Path(saved["file_path"]).resolve(), target.resolve())
        self.assertIn("停止超时", saved["error"])
        self.assertGreaterEqual(probe_audio(detect_ffmpeg(), target)["duration"], 11.9)
        self.assertEqual([p["part_index"] for p in db.list_parts(rec_id)], [0, 1])
        self.assertFalse(raw.exists())

    def test_saving_timeout_expires_old_attempt_and_skips_empty_recording(self):
        rec_id = db.create_recording(self.task_id)
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET status='saving', file_path=? WHERE id=?",
                         (str(self.audio / "empty.m4a"), rec_id))
            attempt = db.begin_attempt(conn, rec_id, "save")
        with patch.object(recording_process, "SAVE_TIMEOUT", .5):
            self.assertEqual(executor.run_recording(dict(self.task, phase="saving", rec_id=rec_id)),
                             "保存进程失去响应")
        self._assert_tree_reaped()
        self.assertEqual(db.get_recording(rec_id)["status"], "failed")
        self.assertEqual(db.get_recording(rec_id)["duration"], 0)
        self.assertFalse(db.heartbeat(attempt))
        self.assertFalse(processing.save_retry())

    def test_restart_recovers_an_interrupted_raw_file_only_once(self):
        rec_id = db.create_recording(self.task_id)
        target = self.audio / "restart.m4a"
        raw = self.raw / "restart.webm"
        self._tone(raw, 2)
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET file_path=?,raw_path=? WHERE id=?",
                         (str(target), str(raw), rec_id))
        processing.recover_interrupted_recordings()
        processing.recover_interrupted_recordings()
        self.assertEqual(db.get_recording(rec_id)["status"], "failed")
        self.assertTrue(processing.save_retry())
        self.assertFalse(processing.save_retry())
        self.assertEqual(db.get_recording(rec_id)["status"], "completed")
        self.assertEqual(db.get_transcript(rec_id)["status"], "unavailable")
        self.assertGreaterEqual(probe_audio(detect_ffmpeg(), target)["duration"], 1.9)


if __name__ == "__main__":
    unittest.main()
