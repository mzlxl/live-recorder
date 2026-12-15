"""日报日期归属、字数、来源和发布幂等回归。"""

import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app import db, digest, digest_publish, knowledge


class DigestTests(unittest.TestCase):
    day = date(2026, 12, 9)
    model_config = {"base_url": "https://example.test", "api_key": "test", "chat_model": "test"}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(db, "DB_PATH", str(Path(temp.name) / "db.sqlite3")))
        db.init_db()
        digest.init()
        self.task = db.create_task("研发直播", "https://example.test/live", anchor_name="老周 <测试>")

    def add_recording(self, start, lines, transcript_status="completed"):
        now = start.astimezone().replace(tzinfo=None)
        end = (start + timedelta(minutes=10)).astimezone().replace(tzinfo=None)
        with db._conn() as conn:
            rec_id = conn.execute("""INSERT INTO recordings(task_id,start_time,end_time,status,duration)
                                     VALUES (?,?,?,'completed',600)""",
                                  (self.task, str(now), str(end))).lastrowid
            conn.execute("INSERT INTO transcripts(recording_id,status,paragraphs) VALUES (?,?,?)",
                         (rec_id, transcript_status, json.dumps([[{"start": seconds, "text": text}
                                                                 for seconds, text in lines]])))
        return rec_id

    def test_cross_midnight_sources_and_pending(self):
        start = datetime(2026, 12, 8, 23, 59, tzinfo=digest.BEIJING)
        rec = self.add_recording(start, [(59, "前一天"), (60, "当天零点"), (100, "当天零点后")])
        start = datetime(2026, 12, 9, 23, 59, tzinfo=digest.BEIJING)
        self.add_recording(start, [(59, "当天末尾"), (60, "后一天")])
        self.add_recording(start, [], transcript_status="running")
        sources, batches, covered, waiting = digest.source_chunks(self.day)
        self.assertEqual((covered, waiting), (2, 1))
        self.assertEqual(sources["1"][1:], (rec, datetime(2026, 12, 9, 0, 0, tzinfo=digest.BEIJING)))
        texts = [row["text"] for batch in batches for row in batch]
        self.assertEqual(texts, ["当天零点 当天零点后", "当天末尾"])

    def test_model_retries_overlong_response_and_rejects_unknown_source(self):
        good = {"source": "1", "title": "整理直播", "summary": "转成文稿再提取要点", "detail": "把直播按主题整理。"}
        def response(row):
            return {"choices": [{"message": {"content": json.dumps([row])}}]}

        with patch.object(knowledge, "model_request", side_effect=[response({**good, "summary": "字" * 51}), response(good)]) as request:
            self.assertEqual(digest.model_items(digest.EXTRACT, [{"source": "1"}], self.model_config), [good])
            self.assertEqual(request.call_count, 2)
        with patch.object(knowledge, "model_request", return_value=response({**good, "source": "2"})):
            with self.assertRaises(knowledge.ModelError):
                digest.model_items(digest.EXTRACT, [{"source": "1"}], self.model_config)

    def test_generation_and_publish_only_retry(self):
        self.add_recording(datetime(2026, 12, 9, 9, 0, tzinfo=digest.BEIJING), [(0, "试着用 AI 生成脚本")])
        item = {"source": "1", "title": "<试验>", "summary": "用 AI 写一份脚本", "detail": "从日志整理素材。"}
        with (patch.object(knowledge, "model_settings", return_value=self.model_config),
              patch.object(digest, "summarize", return_value=[item]) as summarize,
              patch.object(digest_publish, "target", return_value=("test", "test", "test")),
              patch.object(digest_publish, "publish", side_effect=[digest_publish.PublishError("网络超时"), "https://alidocs.dingtalk.com/i/nodes/test"])):
            self.assertTrue(digest.enqueue(self.day))
            digest.run_pending()
            self.assertEqual(digest.runs()[0]["status"], "publish_failed")
            report = digest.path_for(self.day)
            self.assertIn("&lt;试验&gt;", report.read_text())
            self.assertIn("老周 &lt;测试&gt; · 09:00:00", report.read_text())
            self.assertTrue(digest.enqueue(self.day))
            digest.run_pending()
            self.assertEqual(digest.runs()[0]["status"], "published")
            self.assertFalse(digest.enqueue(self.day))
            summarize.assert_called_once()

    def test_empty_day_and_duplicate_scheduled_run(self):
        self.assertTrue(digest.enqueue(self.day, scheduled=True))
        self.assertFalse(digest.enqueue(self.day, scheduled=True))
        digest.run_pending()
        self.assertEqual(digest.runs()[0]["status"], "empty")
        self.assertFalse(digest.enqueue(self.day, scheduled=True))
        self.assertFalse(digest.path_for(self.day).exists())

    def test_publish_checks_readback_and_skips_existing_identical_file(self):
        path = digest.path_for(self.day)
        path.parent.mkdir()
        path.write_text("日报", encoding="utf-8")
        target = ("https://alidocs.dingtalk.com/i/nodes/folder", "folder", "workspace")
        listed = {"nodes": [], "complete": True, "hasMore": False, "failures": []}

        def dws(args, cwd, action):
            if args[1] == "+list":
                return listed
            if args[1] == "+upload":
                self.assertEqual(args[2:], ["--file", path.name, "--workspace", "workspace", "--folder", "folder", "--yes"])
                listed["nodes"].append({"name": path.stem, "extension": "html", "nodeId": "saved"})
                return {"data": {"nodeId": "saved"}}
            (Path(cwd) / args[-1]).write_bytes(path.read_bytes())
            return {}

        with patch.object(digest_publish, "command", side_effect=dws) as call:
            self.assertEqual(digest_publish.publish(path, target), "https://alidocs.dingtalk.com/i/nodes/saved")
            self.assertEqual(digest_publish.publish(path, target), "https://alidocs.dingtalk.com/i/nodes/saved")
            self.assertEqual(sum(args[0][1] == "+upload" for args, _ in call.call_args_list), 1)
