"""以临时 SQLite 库验证录音完成、转写队列和时间戳。"""
import json
import os
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from app import db, transcription


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, db, "DB_PATH", db.DB_PATH)
        db.DB_PATH = str(Path(directory.name) / "recorder.db")
        db.init_db()
        self.task = db.create_task("测试", "https://www.douyin.com/user/example")
        self.rec = db.create_recording(self.task)

    def test_finalize_and_resume(self):
        db.finish_recording(self.rec, "sample.m4a", 10, 40)
        db.finish_recording(self.rec, "sample.m4a", 10, 40)
        self.assertEqual(self.rec, db.claim_transcript()["recording_id"])
        self.assertIsNone(db.claim_transcript())
        self.assertTrue(db.checkpoint(self.rec, 5, "[[]]"))
        db.init_db()
        db.recover_transcripts()
        resumed = db.claim_transcript()
        self.assertEqual((resumed["processed"], resumed["paragraphs"]), (5, "[[]]"))
        db.set_transcript_result(self.rec, "completed", "[]")
        db.request_transcript(self.rec)
        self.assertIsNone(db.claim_transcript())

    def test_failed_retry_and_delete(self):
        db.finish_recording(self.rec, "", 0, 0, "failed", "设备缺失")
        self.assertIsNone(db.claim_transcript())
        db.finish_recording(self.rec, "missing.m4a", 10, 2)
        stopping = threading.Event()
        job = db.claim_transcript()
        with patch.object(transcription, "current_engine", return_value="local"), \
             patch.object(transcription.config, "transcript_backend", return_value=("desktop", None)), \
             patch.object(db, "claim_transcript", return_value=job), \
             self.assertLogs(level="ERROR"):
            transcription.dispatch(stopping)
        self.assertEqual(db.get_transcript(self.rec)["status"], "failed")
        self.assertIn("缺失", db.get_transcript(self.rec)["error"])
        db.request_transcript(self.rec)
        self.assertEqual(self.rec, db.claim_transcript()["recording_id"])
        db.delete_recording(self.rec)
        self.assertFalse(db.checkpoint(self.rec, 1, "[]"))
        self.assertEqual(db.get_transcript(self.rec)["status"], "unavailable")

    def test_old_recording_and_empty_result(self):
        with db._conn() as c:
            c.execute("UPDATE recordings SET status='completed',duration=10,file_size=4 WHERE id=?", (self.rec,))
        db.init_db()
        db.request_transcript(self.rec)
        self.assertEqual(db.claim_transcript()["recording_id"], self.rec)
        db.set_transcript_result(self.rec, "completed", "[]")
        self.assertEqual(db.get_transcript(self.rec)["paragraphs"], "[]")

    def test_metrics_migration_checkpoint_and_retry(self):
        saved = json.dumps([[{"start": 0, "end": 1, "text": "中文 A。"}]], ensure_ascii=False)
        db.finish_recording(self.rec, "sample.m4a", 10, 40)
        with db._conn() as c:
            c.execute("DROP TABLE transcripts")
            c.execute("""CREATE TABLE transcripts (
                         recording_id INTEGER PRIMARY KEY REFERENCES recordings(id) ON DELETE CASCADE,
                         status TEXT, paragraphs TEXT, error TEXT)""")
            c.execute("INSERT INTO transcripts VALUES(?,'running',?,'')", (self.rec, saved))
        db.init_db()
        db.init_db()
        record, = db.list_recordings()
        self.assertEqual((record["transcript_chars"], record["transcript_size"]), (4, len(saved.encode("utf-8"))))
        self.assertTrue(db.checkpoint(self.rec, 1, "[]"))
        db.set_transcript_result(self.rec, "failed", error="测试失败")
        self.assertEqual(db.dashboard_stats()["transcript_size"], 2)
        db.request_transcript(self.rec)
        stats = db.dashboard_stats()
        self.assertEqual((stats["transcript_chars"], stats["transcript_size"]), (0, 0))

    def test_simplified_new_and_historical_transcripts(self):
        from app.main import api_transcript

        original = "我們研發的成本、利潤跟乾隆時期不同。OpenAI 22.5%"
        simplified = "我们研发的成本、利润跟乾隆时期不同。OpenAI 22.5%"
        segment = {"start": 2.35, "end": 6.71, "text": original}
        expected = [[dict(segment, text=simplified)]]
        self.assertEqual(transcription.paragraphs([segment]), expected)
        self.assertEqual(transcription.paragraphs([dict(segment, text=simplified)]), expected)
        self.assertEqual(transcription.paragraphs([]), [])

        self.assertEqual(api_transcript(self.rec)["paragraphs"], [])
        self.assertIsNone(db.get_transcript(self.rec)["paragraphs"])
        db.finish_recording(self.rec, "sample.m4a", 10, 40)
        db.claim_transcript()
        saved = json.dumps([[segment]], ensure_ascii=False)
        db.set_transcript_result(self.rec, "completed", saved)
        self.assertEqual(api_transcript(self.rec)["paragraphs"], expected)
        self.assertEqual(db.get_transcript(self.rec)["paragraphs"], saved)

    def test_sentence_times_and_paragraphs(self):
        parts = transcription.paragraphs([{"words":[
            {"word":"开始。","start":0,"end":1}, {"word":"继续","start":1,"end":2},
            {"word":"。","start":2,"end":2.1}, {"word":"下一段","start":6,"end":8}]}])
        self.assertEqual([len(group) for group in parts], [2, 1])
        self.assertEqual(parts[1][0], {"start":6, "end":8, "text":"下一段"})

    def test_sensevoice_backend_and_words(self):
        import config
        from app import sensevoice

        with tempfile.TemporaryDirectory() as directory:
            model_dir = Path(directory) / "model"
            model_dir.mkdir()
            (model_dir / sensevoice.MODEL_FILE).write_bytes(b"x")
            (model_dir / sensevoice.TOKENS_FILE).write_bytes(b"x")
            with patch("platform.system", return_value="Linux"), patch.dict(
                os.environ, {"RECORDER_SENSEVOICE_DIR": str(model_dir), "RECORDER_WHISPER_CPP_MODEL": "/models/ggml.bin"}
            ):
                self.assertEqual(config.transcript_backend(), ("sensevoice", str(model_dir)))
            with patch("platform.system", return_value="Linux"), patch.dict(
                os.environ, {"RECORDER_SENSEVOICE_DIR": "", "RECORDER_WHISPER_CPP_MODEL": "/models/ggml.bin"}
            ):
                self.assertEqual(config.transcript_backend(), ("whisper_cpp", "/models/ggml.bin"))

        result = types.SimpleNamespace(
            tokens=["<|zh|>", "你", "好", "。"], timestamps=[0.0, 0.0, 0.4, 0.8], text="你好。"
        )
        self.assertEqual(sensevoice._words(result, 10.0, 1.0), [
            {"word": "你", "start": 10.0, "end": 10.4},
            {"word": "好", "start": 10.4, "end": 10.8},
            {"word": "。", "start": 10.8, "end": 11.0},
        ])
        fallback = types.SimpleNamespace(tokens=[], timestamps=[], text="你好。")
        self.assertEqual(sensevoice._words(fallback, 0, 1), [{"word": "你好。", "start": 0, "end": 1}])


if __name__ == "__main__":
    unittest.main()
