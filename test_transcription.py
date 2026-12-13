"""以临时 SQLite 库验证录音完成、转写队列和时间戳。"""
import json
import os
import tempfile
import threading
import types
import unittest
from pathlib import Path
from ssl import SSLEOFError
from urllib.error import HTTPError, URLError
from unittest.mock import patch

from app import db, knowledge, processing, siliconflow, transcription


class TranscriptTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(setattr, db, "DB_PATH", db.DB_PATH)
        db.DB_PATH = str(Path(directory.name) / "recorder.db")
        db.init_db()
        self.task = db.create_task("测试", "https://www.douyin.com/user/example")
        self.rec = db.create_recording(self.task)
        pending = patch.object(transcription, "_pending_fallback", None)
        pending.start()
        self.addCleanup(pending.stop)

    def test_fallback_resumes_same_part_when_resources_free(self):
        knowledge.init()
        path = Path(db.DB_PATH).with_name("sample.m4a")
        path.write_bytes(b"audio")
        db.finish_recording(self.rec, str(path), 620, path.stat().st_size)
        db.upsert_part(self.rec, 0, str(path), 0, 620, path.stat().st_size)
        db.queue_part_transcript(self.rec)
        settings = {"api_key": "test", "base_url": "https://example.com", "model": "test"}
        stopping = threading.Event()
        requested = threading.Event()
        requested.set()

        def run_local(command, **options):
            self.assertEqual(db.get_part_transcript(self.rec, 0)["processed"], 300)
            state = db.get_part_transcript(self.rec, 0)
            result = json.loads(state["paragraphs"]) + [[{"start": 300, "end": 620, "text": "备用"}]]
            db.set_part_transcript_result(self.rec, 0, "completed", json.dumps(result), attempt=int(command[6]))
            proc = unittest.mock.MagicMock()
            proc.__enter__.return_value.poll.return_value = 0
            proc.__enter__.return_value.returncode = 0
            return proc

        with patch.object(transcription.executor, "recording_requested", requested), \
             patch.object(transcription.config, "transcript_backend", return_value=("sensevoice", "fixture")), \
             patch.object(transcription.config, "siliconflow_settings", return_value=settings), \
             patch.object(siliconflow, "_slice_part"), \
             patch.object(siliconflow, "transcribe_file", side_effect=["主路", ValueError("云端中断")]) as cloud, \
             patch.object(transcription.subprocess, "Popen", side_effect=run_local) as local, \
             self.assertLogs(level="ERROR"):
            transcription.dispatch(stopping)
            local.assert_not_called()
            self.assertEqual(db.get_part_transcript(self.rec, 0)["status"], "running")
            requested.clear()
            transcription.dispatch(stopping)
            local.assert_called_once()
            self.assertEqual(cloud.call_count, 2)
            self.assertTrue(all(call.kwargs["retry"] is False for call in cloud.call_args_list))
        final = db.get_transcript(self.rec)
        self.assertEqual(final["status"], "completed")
        self.assertEqual([g[0]["text"] for g in json.loads(final["paragraphs"])], ["主路", "备用"])
        with db._conn() as c:
            self.assertEqual([row[0] for row in c.execute("SELECT status FROM processing_attempts")], ["completed"])

    def test_both_engines_fail_once_and_keep_existing_retry(self):
        knowledge.init()
        audio = Path(db.DB_PATH).with_name("sample.m4a")
        audio.write_bytes(b"audio")
        db.finish_recording(self.rec, str(audio), 20, audio.stat().st_size)
        stopping = threading.Event()
        with patch.object(transcription.config, "transcript_backend", return_value=("desktop", None)), \
             patch.object(siliconflow, "recognize", side_effect=ValueError("云端中断")) as cloud, \
             patch.object(transcription, "recognize", side_effect=ValueError("本地中断")) as local, \
             self.assertLogs(level="ERROR"):
            transcription.dispatch(stopping)
            cloud.assert_called_once()
            local.assert_called_once()
        final = db.get_transcript(self.rec)
        self.assertEqual(final["status"], "failed")
        self.assertIn("硅基流动：云端中断；自研本地：本地中断", final["error"])
        self.assertTrue(processing.retry(self.rec, "transcript"))

    def test_local_primary_falls_back_to_cloud_and_empty_backup_stops(self):
        db.finish_recording(self.rec, "sample.m4a", 20, 40)
        db.set_settings({"transcription_engine": "local", "transcription_fallback": "siliconflow"})
        stopping = threading.Event()

        def complete_cloud(rec_id, stopping, check, attempt, retry, provider):
            db.set_transcript_result(rec_id, "completed", "[]", attempt=attempt)

        with patch.object(transcription.config, "transcript_backend", return_value=("desktop", None)), \
             patch.object(transcription, "recognize", side_effect=ValueError("本地中断")), \
             patch.object(siliconflow, "recognize", side_effect=complete_cloud) as cloud, \
             self.assertLogs(level="ERROR"):
            transcription.dispatch(stopping)
            self.assertEqual(db.get_transcript(self.rec)["status"], "completed")
            cloud.assert_called_once()

            other = db.create_recording(self.task)
            db.finish_recording(other, "sample.m4a", 20, 40)
            db.set_setting("transcription_fallback", "")
            transcription.dispatch(stopping)
            self.assertEqual(db.get_transcript(other)["status"], "failed")
            cloud.assert_called_once()

    def test_groq_backup_reuses_cloud_checkpoint(self):
        path = Path(db.DB_PATH).with_name("sample.m4a")
        path.write_bytes(b"audio")
        db.finish_recording(self.rec, str(path), 620, path.stat().st_size)
        db.upsert_part(self.rec, 0, str(path), 0, 620, path.stat().st_size)
        db.queue_part_transcript(self.rec)
        db.set_settings({"transcription_engine": "siliconflow", "transcription_fallback": "groq"})
        requests = []

        def upload(req, timeout):
            groq = req.full_url.startswith("https://api.groq.com/")
            requests.append(groq)
            if not groq and len(requests) == 2:
                raise HTTPError(req.full_url, 403, "denied", {}, None)
            if groq:
                self.assertEqual(req.full_url, "https://api.groq.com/openai/v1/audio/transcriptions")
                self.assertEqual(req.get_header("Authorization"), "Bearer groq-fixture")
                self.assertIn(b"whisper-large-v3-turbo", req.data)
            response = unittest.mock.MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps(
                {"text": "备用" if groq else "主路"}).encode()
            return response

        with patch.dict(os.environ, {"RECORDER_GROQ_API_KEY": "groq-fixture"}), \
             patch.object(transcription.config, "siliconflow_settings",
                          return_value={"api_key": "sf-fixture", "base_url": "https://example.com", "model": "test"}), \
             patch.object(siliconflow, "_slice_part", side_effect=lambda *args: Path(args[-1]).write_bytes(b"audio")) as cuts, \
             patch("urllib.request.urlopen", side_effect=upload), self.assertLogs(level="ERROR"):
            transcription.dispatch(threading.Event())
        self.assertEqual(requests, [False, False, True, True])
        self.assertEqual([call.args[1:3] for call in cuts.call_args_list], [(0, 300), (300, 300), (300, 300), (600, 20)])
        final = db.get_transcript(self.rec)
        self.assertEqual(final["status"], "completed")
        self.assertEqual([g[0]["text"] for g in json.loads(final["paragraphs"])], ["主路", "备用", "备用"])
        self.assertEqual(db.get_recording(self.rec)["transcript_engine"], "groq")

    def test_groq_cannot_be_selected_without_a_key(self):
        from fastapi import HTTPException
        from app.main import TranscriptEngineIn, api_save_transcript_engine

        body = TranscriptEngineIn(engine="siliconflow", fallback="groq")
        with patch.dict(os.environ, {"RECORDER_GROQ_API_KEY": "", "GROQ_API_KEY": ""}):
            with self.assertRaises(HTTPException) as error:
                api_save_transcript_engine(body)
        self.assertEqual(error.exception.status_code, 422)
        self.assertEqual(transcription.engine_settings(), ("siliconflow", "local"))

    def test_cloudflare_backup_reuses_checkpoint_and_provider_timestamps(self):
        path = Path(db.DB_PATH).with_name("sample.m4a")
        path.write_bytes(b"audio")
        db.finish_recording(self.rec, str(path), 130, path.stat().st_size)
        db.upsert_part(self.rec, 0, str(path), 0, 130, path.stat().st_size)
        db.queue_part_transcript(self.rec)
        db.set_settings({"transcription_engine": "siliconflow", "transcription_fallback": "cloudflare"})
        account = "a" * 32

        def fake_upload(req, timeout):
            if req.full_url.startswith("https://example.com/"):
                raise HTTPError(req.full_url, 403, "denied", {}, None)
            self.assertEqual(req.full_url,
                             f"https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/@cf/openai/whisper-large-v3-turbo")
            self.assertEqual(req.get_header("Authorization"), "Bearer cf-fixture")
            self.assertEqual(json.loads(req.data), {"audio": "YXVkaW8=", "language": "zh", "task": "transcribe"})
            response = unittest.mock.MagicMock()
            response.__enter__.return_value.read.return_value = json.dumps({
                "success": True, "result": {"text": "备用", "segments": [{"start": 1, "end": 2, "text": "备用"}]},
            }).encode()
            return response

        def slice_audio(source, offset, duration, target):
            Path(target).write_bytes(b"audio")

        with patch.dict(os.environ, {"RECORDER_CLOUDFLARE_ACCOUNT_ID": account,
                                     "RECORDER_CLOUDFLARE_API_TOKEN": "cf-fixture"}), \
             patch.object(transcription.config, "siliconflow_settings",
                          return_value={"api_key": "sf-fixture", "base_url": "https://example.com", "model": "test"}), \
             patch.object(siliconflow, "_slice_part", side_effect=slice_audio) as slices, \
             patch("urllib.request.urlopen", side_effect=fake_upload), self.assertLogs(level="ERROR"):
            job = db.claim_transcript("siliconflow")
            prior = [[{"start": 0, "end": 30, "text": "主路"}]]
            self.assertTrue(db.checkpoint_part(self.rec, 0, 30, json.dumps(prior), job["attempt"]))
            # Dispatch uses the same claim, as if the first slice of this part already succeeded.
            with patch.object(db, "claim_transcript", return_value={**job, "processed": 30,
                                                                   "paragraphs": json.dumps(prior)}):
                transcription.dispatch(threading.Event())
        self.assertEqual([(call.args[1], call.args[2], Path(call.args[3]).suffix) for call in slices.call_args_list],
                         [(30, 100, ".m4a"), (30, 60, ".mp3"), (90, 40, ".mp3")])
        final = db.get_transcript(self.rec)
        self.assertEqual(final["status"], "completed")
        self.assertEqual(json.loads(final["paragraphs"]), prior + [
            [{"start": 31, "end": 32, "text": "备用"}], [{"start": 91, "end": 92, "text": "备用"}],
        ])
        self.assertEqual(db.get_recording(self.rec)["transcript_engine"], "cloudflare")

    def test_cloudflare_requires_credentials_and_does_not_expose_them(self):
        from fastapi import HTTPException
        from app.main import TranscriptEngineIn, api_save_transcript_engine, api_transcript_engine

        with patch.dict(os.environ, {"RECORDER_CLOUDFLARE_ACCOUNT_ID": "invalid",
                                     "RECORDER_CLOUDFLARE_API_TOKEN": "cf-fixture"}):
            self.assertFalse(api_transcript_engine()["cloudflare_ready"])
            with self.assertRaises(HTTPException) as error:
                api_save_transcript_engine(TranscriptEngineIn(engine="siliconflow", fallback="cloudflare"))
            self.assertEqual(error.exception.status_code, 422)
        with patch.dict(os.environ, {"RECORDER_CLOUDFLARE_ACCOUNT_ID": "a" * 32,
                                     "RECORDER_CLOUDFLARE_API_TOKEN": "cf-fixture"}):
            data = api_transcript_engine()
            self.assertTrue(data["cloudflare_ready"])
            self.assertNotIn("cf-fixture", str(data))

    def test_cloud_retries_tls_eof_but_not_rejected_credentials(self):
        path = Path(db.DB_PATH).with_name("sample.m4a")
        path.write_bytes(b"audio")
        settings = {"api_key": "test", "base_url": "https://example.com", "model": "test"}
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"text":"ok"}'
        with patch("urllib.request.urlopen", side_effect=[URLError(SSLEOFError()), response]) as upload, \
             patch("app.siliconflow.time.sleep"):
            self.assertEqual(siliconflow.transcribe_file(path, settings), "ok")
            self.assertEqual(upload.call_count, 2)
        denied = HTTPError(settings["base_url"], 401, "denied", {}, None)
        with patch("urllib.request.urlopen", side_effect=denied) as upload:
            with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
                siliconflow.transcribe_file(path, settings)
            upload.assert_called_once()

    def test_cloud_part_resumes_and_preserves_already_completed_later_part(self):
        knowledge.init()
        path = Path(db.DB_PATH).with_name("sample.m4a")
        path.write_bytes(b"audio")
        db.finish_recording(self.rec, str(path), 920, path.stat().st_size)
        db.upsert_part(self.rec, 0, str(path), 0, 620, path.stat().st_size)
        db.upsert_part(self.rec, 1, str(path), 620, 300, path.stat().st_size)
        db.queue_part_transcript(self.rec)
        settings = {"api_key": "test", "base_url": "https://example.com", "model": "test"}
        stopping = threading.Event()
        with patch.object(transcription.config, "siliconflow_settings", return_value=settings), \
             patch.object(siliconflow, "_slice_part") as cut, \
             patch.object(siliconflow, "transcribe_file", side_effect=["第一段", ValueError("中断")]), \
             self.assertLogs(level="ERROR"):
            transcription.process(db.claim_transcript(), None, stopping, "siliconflow")
            self.assertEqual([args.args[1:3] for args in cut.call_args_list], [(0, 300), (300, 300)])
        self.assertEqual(db.get_part_transcript(self.rec, 0)["processed"], 300)
        later = db.claim_transcript()
        self.assertEqual(later["part_index"], 1)
        paragraphs = json.dumps([[{"start": 0, "end": 300, "text": "后段"}]])
        db.set_part_transcript_result(self.rec, 1, "completed", paragraphs, attempt=later["attempt"])
        self.assertEqual(db.get_transcript(self.rec)["error"], "中断")
        self.assertTrue(processing.retry(self.rec, "transcript"))
        with patch.object(transcription.config, "siliconflow_settings", return_value=settings), \
             patch.object(siliconflow, "_slice_part") as cut, \
             patch.object(siliconflow, "transcribe_file", side_effect=["第二段", "第三段"]):
            transcription.process(db.claim_transcript(), None, stopping, "siliconflow")
            self.assertEqual([args.args[1:3] for args in cut.call_args_list], [(300, 300), (600, 20)])
        final = db.get_transcript(self.rec)
        self.assertEqual((final["status"], final["processed"], final["error"]), ("completed", 920, ""))
        self.assertEqual([(g[0]["start"], g[0]["text"]) for g in json.loads(final["paragraphs"])],
                         [(0, "第一段"), (300, "第二段"), (600, "第三段"), (620, "后段")])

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
        with patch.object(transcription, "engine_settings", return_value=("local", "")), \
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
