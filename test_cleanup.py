"""在临时录音库验证清理边界、文稿保留、文件失败及重试。"""

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from apscheduler.schedulers.background import BackgroundScheduler

import config
from app import cleanup, db, scheduler


class CleanupTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = Path(tmp.name) / "recordings"
        self.store.mkdir()
        for target, key, value in [
            (db, "DB_PATH", str(Path(tmp.name) / "db")),
            (config, "STORAGE_DIR", str(self.store)),
        ]:
            setting = patch.object(target, key, value)
            setting.start()
            self.addCleanup(setting.stop)
        db.init_db()
        self.task = db.create_task("清理验收", "https://www.douyin.com/user/example")

    def record(self, end="2026-10-01 03:00:00", transcript="completed"):
        rec = db.create_recording(self.task)
        path = self.store / f"{rec}.m4a"
        path.write_bytes(b"audio")
        db.finish_recording(rec, str(path), 2, path.stat().st_size)
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET end_time=? WHERE id=?", (end, rec))
            conn.execute(
                "UPDATE transcripts SET status=?, paragraphs=? WHERE recording_id=?",
                (transcript, json.dumps([[{"text": "文稿", "start": 0, "end": 2}]]), rec),
            )
        return rec, path

    def test_dashboard_counts_audio_kept_after_task_deletion(self):
        from app.main import api_dashboard

        _, path = self.record()
        audio_size = path.stat().st_size
        db.delete_recordings_by_task(self.task)
        db.delete_task(self.task)
        db.init_db()
        stats = api_dashboard()
        self.assertEqual((stats["lifetime_count"], stats["lifetime_duration"], stats["lifetime_audio_size"]),
                         (1, 2, audio_size))
        self.assertEqual(stats["remaining_audio_size"], audio_size)
        path.unlink()
        self.assertEqual(api_dashboard()["remaining_audio_size"], 0)

    def test_default_persistence_and_exact_boundary(self):
        settings = cleanup.policy()
        self.assertEqual(
            (
                settings["enabled"],
                settings["retention_days"],
                settings["run_at"],
                settings["keep_transcript"],
            ),
            (True, 30, "03:00", False),
        )
        old, audio = self.record("2026-10-01 02:59:59")
        edge, edge_path = self.record("2026-10-01 03:00:00")
        recent, recent_path = self.record("2026-10-30 01:00:00")
        with patch.object(cleanup, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 10, 31, 3, 0)
            self.assertEqual(cleanup.run_scheduled("03:00")["deleted"], [old])
        self.assertFalse(audio.exists())
        self.assertIsNone(db.get_recording(old))
        self.assertEqual(db.get_transcript(old)["status"], "unavailable")
        self.assertTrue(edge_path.exists() and recent_path.exists())
        cleanup.save_policy(False, "17:28", 7, True)
        db.init_db()
        self.assertEqual(cleanup.policy()["run_at"], "17:28")
        self.assertIsNone(cleanup.run_scheduled("17:28"))

    def test_preserve_then_change_policy(self):
        kept, path = self.record()
        saved = db.get_transcript(kept)
        cleanup.save_policy(True, "06:00", 1, True)
        self.assertIsNone(cleanup.run_scheduled("03:00"))
        self.assertTrue(path.exists())
        with patch.object(cleanup, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 10, 31, 6, 0)
            self.assertEqual(cleanup.run_scheduled("06:00")["deleted"], [kept])
            cleanup.save_policy(True, "06:00", 1, False)
            self.assertEqual(cleanup.run_scheduled("06:00")["deleted"], [])
        self.assertEqual(db.get_recording(kept)["status"], "transcript_only")
        self.assertEqual(db.get_recording(kept)["file_size"], 0)
        self.assertEqual(db.get_transcript(kept), saved)
        self.assertFalse(path.exists())
        cleanup.remove(kept)
        self.assertIsNone(db.get_recording(kept))

    def test_mixed_batch_and_retries(self):
        good, path = self.record()
        queued, queued_path = self.record(transcript="queued")
        running, running_path = self.record(transcript="running")
        live = db.create_recording(self.task)
        result = cleanup.remove_many([good, good, running, queued, live, 999], True)
        self.assertEqual(result["deleted"], [good])
        self.assertEqual([r["id"] for r in result["skipped"]], [running, queued, live, 999])
        self.assertFalse(path.exists())
        self.assertTrue(queued_path.exists() and running_path.exists())
        with patch.object(Path, "unlink", side_effect=PermissionError):
            self.assertTrue(cleanup.remove_many([queued])["skipped"])
        self.assertIsNotNone(db.get_recording(queued))
        self.assertTrue(queued_path.exists())
        cleanup.remove(queued)
        self.assertFalse(queued_path.exists())
        db.request_transcript(queued)
        self.assertEqual(db.get_transcript(queued)["status"], "unavailable")

    def test_recording_schedule_independent_of_cleanup(self):
        jobs = BackgroundScheduler(timezone="Asia/Shanghai")
        jobs.start(paused=True)
        self.addCleanup(jobs.shutdown)
        with patch.object(scheduler, "scheduler", jobs):
            scheduler.reload_cleanup_job()
            cleaning = jobs.get_job("library_cleanup").next_run_time
            scheduler.reload_jobs()
            self.assertEqual(jobs.get_job("library_cleanup").next_run_time, cleaning)
            recording = jobs.get_job(f"task_{self.task}").next_run_time
            cleanup.save_policy(False, "23:30", 7, True)
            scheduler.reload_cleanup_job()
            self.assertIsNone(jobs.get_job("library_cleanup"))
            self.assertEqual(jobs.get_job(f"task_{self.task}").next_run_time, recording)

    def test_missing_audio_and_external_path(self):
        rec, path = self.record()
        path.unlink()
        cleanup.remove(rec, True)
        self.assertEqual(db.get_transcript(rec)["status"], "completed")
        rec, path = self.record()
        outside = self.store.parent / "external.m4a"
        path.rename(outside)
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET file_path=? WHERE id=?", (str(outside), rec))
        self.assertTrue(cleanup.remove_many([rec])["skipped"])
        self.assertTrue(outside.exists())
        self.assertIsNotNone(db.get_recording(rec))
