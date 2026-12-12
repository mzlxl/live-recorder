"""验证录音处理的限次补偿、失联标记、归档限制和音频重封装。"""
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import config
from app import cleanup, db, executor, knowledge, processing, transcription, worker
from app.recorder import detect_ffmpeg
from verify_recording import probe_audio


class ProcessingTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.audio = root / "recordings"
        self.raw = root / "capture_raw"
        self.audio.mkdir()
        self.raw.mkdir()
        for replacement in (
            patch.object(config, "STORAGE_DIR", str(self.audio)),
            patch.object(db, "DB_PATH", str(root / "test.db")),
            patch.object(knowledge, "model_settings", return_value={
                "base_url": "https://example.invalid/v1", "api_key": "synthetic",
                "chat_model": "synthetic", "embedding_model": "",
            }),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)
        db.init_db()
        knowledge.init()
        self.base = knowledge.create_base("验收")
        self.task = db.create_task("验收", "https://www.douyin.com/user/test", knowledge_base_id=self.base)
        self.now = datetime(2026, 11, 29, 2, tzinfo=processing.BEIJING)

    def failed_transcript(self, when):
        rec_id = db.create_recording(self.task)
        audio = self.audio / f"{rec_id}.m4a"
        audio.write_bytes(b"fixture")
        db.finish_recording(rec_id, str(audio), 30, audio.stat().st_size)
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET end_time=? WHERE id=?", (processing.local_text(when), rec_id))
            conn.execute("UPDATE transcripts SET status='failed',error='验收错误' WHERE recording_id=?", (rec_id,))
        return rec_id

    def test_nightly_window_isolation_and_cap(self):
        floor, ceiling = processing.recovery_window(self.now)
        first = self.failed_transcript(self.now - timedelta(days=2, hours=2))
        second = self.failed_transcript(self.now - timedelta(days=3, hours=2))
        today = self.failed_transcript(self.now - timedelta(hours=2))
        too_old = self.failed_transcript(self.now - timedelta(days=3, hours=2, seconds=1))
        retry = processing.retry

        def unavailable(rec_id, *args, **kwargs):
            if rec_id == second:
                raise sqlite3.OperationalError("验收注入")
            return retry(rec_id, *args, **kwargs)

        with patch.object(processing, "retry", side_effect=unavailable), patch.object(db, "now_str", return_value=ceiling):
            with self.assertLogs(level="ERROR"):
                self.assertEqual(processing.nightly_retries(self.now), 1)
            with self.assertLogs(level="ERROR"):
                self.assertEqual(processing.nightly_retries(self.now), 0)
        self.assertEqual(db.get_transcript(first)["status"], "queued")
        for rec_id in (second, today, too_old):
            self.assertEqual(db.get_transcript(rec_id)["status"], "failed")
        self.assertEqual(db.get_recording(second)["end_time"], floor)
        with db._conn() as conn:
            conn.execute("UPDATE transcripts SET status='failed' WHERE recording_id=?", (first,))
            conn.execute("UPDATE processing_attempts SET status='failed' WHERE recording_id=?", (first,))
            for suffix in ("00:01:00", "00:02:00"):
                conn.execute("""INSERT INTO processing_attempts(recording_id,stage,trigger,status,queued_at)
                                VALUES(?,'transcript','auto','failed',?)""", (first, ceiling[:11] + suffix))
        self.assertFalse(processing.retry(first, "transcript", trigger="auto", now=self.now))
        self.assertTrue(processing.retry(first, "transcript"))

    def test_expired_attempt_cannot_publish_and_active_is_kept(self):
        healthy = self.failed_transcript(self.now - timedelta(days=1))
        stuck = self.failed_transcript(self.now - timedelta(days=1))
        self.assertTrue(processing.retry(healthy, "transcript"))
        self.assertTrue(processing.retry(stuck, "transcript"))
        now = datetime.now(processing.BEIJING)
        live = db.claim_transcript()
        dead = db.claim_transcript()
        with db._conn() as conn:
            conn.execute("UPDATE processing_attempts SET heartbeat_at=? WHERE id=?",
                         (processing.local_text(now - timedelta(minutes=6)), dead["attempt"]))
        self.assertEqual(processing.expire_attempts(now), 1)
        self.assertEqual(db.get_transcript(healthy)["status"], "running")
        self.assertEqual(db.get_transcript(stuck)["status"], "failed")
        self.assertTrue(processing.retry(stuck, "transcript"))
        newer = db.claim_transcript()
        self.assertFalse(db.checkpoint(stuck, 2, "[]", attempt=dead["attempt"]))
        db.set_transcript_result(stuck, "completed", "[]", attempt=dead["attempt"])
        self.assertEqual(db.get_transcript(stuck)["status"], "running")
        db.set_transcript_result(stuck, "completed", "[]", attempt=newer["attempt"])
        db.set_transcript_result(healthy, "completed", "[]", attempt=live["attempt"])
        self.assertEqual(db.get_transcript(stuck)["status"], "completed")

    def test_archived_record_cannot_retry_failed_knowledge(self):
        rec_id = self.failed_transcript(self.now - timedelta(days=1))
        self.assertTrue(processing.retry(rec_id, "transcript"))
        job = db.claim_transcript()
        db.set_transcript_result(rec_id, "completed", '[[{"start":0,"end":1,"text":"验收文稿"}]]', attempt=job["attempt"])
        self.assertTrue(knowledge.ingest())
        with db._conn() as conn:
            conn.execute("UPDATE knowledge_sources SET status='failed',error='验收错误' WHERE recording_id=?", (rec_id,))
        cleanup.remove(rec_id, keep_transcript=True)
        self.assertEqual(db.get_recording(rec_id)["status"], "transcript_only")
        self.assertFalse(processing.retry(rec_id, "knowledge"))
        self.assertFalse(processing.retry(rec_id, "transcript"))
        self.assertFalse(processing.attach([db.get_recording(rec_id)], detail=True)[0]["processing"]["knowledge"]["can_retry"])

    def test_old_stuck_knowledge_is_failed_without_auto_retry(self):
        now = datetime.now(processing.BEIJING)
        rec_id = self.failed_transcript(now - timedelta(days=5))
        self.assertTrue(processing.retry(rec_id, "transcript"))
        job = db.claim_transcript()
        db.set_transcript_result(rec_id, "completed", '[[{"start":0,"end":1,"text":"验收文稿"}]]', attempt=job["attempt"])
        self.assertTrue(knowledge.ingest())
        with db._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = db.begin_attempt(conn, rec_id, "knowledge")
            conn.execute("UPDATE processing_attempts SET heartbeat_at=? WHERE id=?",
                         (processing.local_text(now - timedelta(minutes=6)), attempt))
        self.assertEqual(processing.expire_attempts(now), 1)
        self.assertEqual(processing.nightly_retries(now), 0)
        stage = processing.attach([db.get_recording(rec_id)])[0]["processing"]["knowledge"]
        self.assertEqual(stage["status"], "failed")
        self.assertTrue(stage["auto_exhausted"])
        self.assertTrue(stage["can_retry"])

    def test_stop_acknowledgement_is_visible_before_save(self):
        rec_id = db.create_recording(self.task)
        with patch.dict(executor._run_state, {self.task: {"rec_id": rec_id, "stop": False, "paused": False}}):
            self.assertTrue(executor.stop_task(self.task))
            stages = processing.attach([db.get_recording(rec_id)])[0]["processing"]
        self.assertEqual(stages["save"]["status"], "stopping")
        self.assertFalse(stages["save"]["can_retry"])

    def test_failed_save_retries_with_real_audio(self):
        ffmpeg = detect_ffmpeg()
        self.assertIsNotNone(ffmpeg)
        rec_id = db.create_recording(self.task)
        source = self.raw / "fixture.webm"
        target = self.audio / "fixture.m4a"
        subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
                        "-i", "sine=frequency=440:duration=2", str(source)], check=True, timeout=15)
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET raw_path=? WHERE id=?", (str(source), rec_id))
        db.finish_recording(rec_id, str(target), 2, 0, "failed", "验收失败")
        self.assertTrue(processing.retry(rec_id, "save"))
        self.assertFalse(processing.retry(rec_id, "save"))
        run = subprocess.run
        probes = []

        def probe_timeout_once(cmd, **kwargs):
            if cmd[:3] == [ffmpeg, "-hide_banner", "-i"]:
                probes.append(Path(cmd[3]))
                if len(probes) == 1:
                    raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return run(cmd, **kwargs)

        with patch.object(subprocess, "run", side_effect=probe_timeout_once):
            self.assertTrue(processing.save_retry())
        self.assertEqual(len(probes), 2)
        self.assertEqual(probes[0], probes[1])
        self.assertEqual(db.get_recording(rec_id)["status"], "completed")
        self.assertEqual(db.get_transcript(rec_id)["status"], "unavailable")
        self.assertFalse(source.exists())
        self.assertGreaterEqual(probe_audio(ffmpeg, target)["duration"], 1.9)

    def test_silent_raw_is_retained_without_automatic_retry(self):
        rec_id = db.create_recording(self.task)
        source = self.raw / "silence.webm"
        target = self.audio / "silence.m4a"
        subprocess.run([detect_ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "anullsrc",
                        "-t", "2", str(source)], check=True, timeout=15)
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET raw_path=? WHERE id=?", (str(source), rec_id))
        db.finish_recording(rec_id, str(target), 2, 0, "failed", "验收触发")
        self.assertTrue(processing.retry(rec_id, "save"))
        self.assertTrue(processing.save_retry())
        row = db.get_recording(rec_id)
        now = datetime.now(processing.BEIJING) + timedelta(days=1)
        self.assertIn("全程静音", row["error"])
        self.assertEqual((row["status"], source.exists(), target.exists()), ("failed", True, False))
        self.assertFalse(processing.retry(rec_id, "save", trigger="auto", now=now))

    def test_save_probe_timeout_finishes_attempt_and_preserves_raw(self):
        rec_id = db.create_recording(self.task)
        source = self.raw / "probe.webm"
        source.write_bytes(b"fixture")
        target = self.audio / "probe.m4a"
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET raw_path=? WHERE id=?", (str(source), rec_id))
        db.finish_recording(rec_id, str(target), 2, 0, "failed", "验收触发")
        self.assertTrue(processing.retry(rec_id, "save"))
        with patch.object(processing, "convert_audio", side_effect=subprocess.TimeoutExpired("ffmpeg", 15)):
            self.assertTrue(processing.save_retry())
        self.assertEqual(db.get_recording(rec_id)["status"], "failed")
        self.assertTrue(source.exists())
        self.assertTrue(processing.retry(rec_id, "save"))

    def test_save_worker_wakes_on_enqueue_and_resource_release_and_drains(self):
        ffmpeg = detect_ffmpeg()
        self.assertIsNotNone(ffmpeg)
        fixture = self.raw / "fixture.webm"
        subprocess.run([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                        str(fixture)], check=True, timeout=15)
        ids = []
        for index in range(2):
            rec_id = db.create_recording(self.task)
            raw = self.raw / f"queued{index}.webm"
            target = self.audio / f"queued{index}.m4a"
            raw.write_bytes(fixture.read_bytes())
            with db._conn() as conn:
                conn.execute("UPDATE recordings SET raw_path=?,file_path=? WHERE id=?",
                             (str(raw), str(target), rec_id))
            if index == 0:
                db.finish_recording(rec_id, str(target), 2, 0, "failed", "验收")
            ids.append(rec_id)

        stopping = threading.Event()
        idle = threading.Event()
        occupied = threading.Event()
        blocked = threading.Event()
        release = threading.Event()
        dispatch = processing.dispatch

        def check_save(event):
            result = dispatch(event)
            if not idle.is_set():
                idle.set()
            elif occupied.is_set() and not release.is_set():
                blocked.set()
            return result

        def transcribe(*args):
            occupied.set()
            release.wait(8)

        with (
            patch.object(worker, "_shutdown", stopping),
            patch.object(worker, "_save_ready", threading.Event()),
            patch.object(worker, "POLL_INTERVAL", 60),
            patch.object(executor, "low_memory_slot", executor._LowMemoryGate()),
            patch.object(executor, "recording_requested", threading.Event()),
            patch.object(processing, "dispatch", check_save),
            patch.object(config, "transcript_backend", return_value=("whisper_cpp", "fixture")),
            patch.object(transcription, "engine_settings", return_value=("local", "")),
            patch.object(transcription, "process", transcribe),
            patch.object(db, "claim_transcript", return_value={"recording_id": 99}),
        ):
            save_thread = threading.Thread(target=worker._save_loop, daemon=True)
            transcript_thread = threading.Thread(target=transcription.dispatch, args=(stopping,), daemon=True)
            save_thread.start()
            transcript_thread.start()
            try:
                self.assertTrue(idle.wait(3))
                self.assertTrue(occupied.wait(3))
                self.assertTrue(processing.retry(ids[0], "save"))
                self.assertTrue(blocked.wait(3))
                self.assertTrue(processing.interrupt_recording(self.task, ids[1], "测试中断"))
                self.assertEqual([db.get_recording(r)["status"] for r in ids], ["failed", "failed"])
                release.set()
                deadline = time.monotonic() + 6
                while time.monotonic() < deadline:
                    if all(db.get_recording(r)["status"] == "completed" for r in ids):
                        break
                    time.sleep(.02)
                self.assertEqual([db.get_recording(r)["status"] for r in ids], ["completed", "completed"])
                with db._conn() as conn:
                    saved = conn.execute("""SELECT recording_id FROM processing_attempts
                                             WHERE stage='save' AND status='completed' ORDER BY id""").fetchall()
                self.assertEqual([row[0] for row in saved], ids)
            finally:
                release.set()
                stopping.set()
                worker.wake_save()
                save_thread.join(3)
                transcript_thread.join(3)
            self.assertFalse(save_thread.is_alive())

    def test_short_recording_skips_processing_and_keeps_history(self):
        from app.main import api_request_transcript, api_transcript
        from fastapi import HTTPException

        audio = self.audio / "short.m4a"
        audio.write_bytes(b"fixture")
        rec_id = db.create_recording(self.task)
        db.finish_recording(rec_id, str(audio), 9.99, audio.stat().st_size)
        self.assertIsNone(db.claim_transcript())
        self.assertFalse(db.request_transcript(rec_id))
        with self.assertRaises(HTTPException) as error:
            api_request_transcript(rec_id)
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(api_transcript(rec_id)["status"], "skipped")
        stages = processing.attach([db.get_recording(rec_id)])[0]["processing"]
        self.assertEqual([stages[s]["status"] for s in ("save", "transcript", "knowledge")],
                         ["completed", "skipped", "skipped"])
        with db._conn() as conn:
            conn.execute("INSERT INTO transcripts(recording_id,status,paragraphs,processed) VALUES(?,'completed',?,9.99)",
                         (rec_id, '[[{"text":"历史文稿","start":0,"end":2}]]'))
        self.assertEqual(api_transcript(rec_id)["status"], "completed")
        self.assertFalse(knowledge.ingest())
        with db._conn() as conn:
            conn.execute("""INSERT INTO knowledge_sources(recording_id,knowledge_base_id,status,version)
                            VALUES(?,?,'queued','fixture')""",
                         (rec_id, self.base))
        with patch.object(knowledge, "chat") as chat:
            self.assertFalse(knowledge.enrich())
            chat.assert_not_called()
        self.assertFalse(processing.retry(rec_id, "knowledge"))

    def test_exact_boundary_queues_whole_recording_and_live_parts(self):
        live = db.create_recording(self.task)
        db.upsert_part(live, 0, "first.m4a", 0, 9.99, 100)
        self.assertFalse(db.queue_part_transcript(live))
        db.upsert_part(live, 1, "second.m4a", 9.99, 0.01, 100)
        self.assertTrue(db.queue_part_transcript(live))
        self.assertFalse(db.queue_part_transcript(live))
        self.assertIsNotNone(db.get_part_transcript(live, 0))
        self.assertIsNotNone(db.get_part_transcript(live, 1))
        whole = db.create_recording(self.task)
        db.finish_recording(whole, "whole.m4a", 10, 100)
        self.assertEqual(db.get_transcript(whole)["status"], "queued")


if __name__ == "__main__":
    unittest.main()
