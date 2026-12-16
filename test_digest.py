"""日报日期归属、字数、来源和发布幂等回归。"""

import gzip
import json
import tempfile
import unittest
from datetime import date, datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from app import db, digest, digest_publish, digest_sources, knowledge


class DigestTests(unittest.TestCase):
    day = date(2026, 12, 9)
    model_config = {"base_url": "https://example.test", "api_key": "test", "chat_model": "test"}

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(patch.object(db, "DB_PATH", str(Path(temp.name) / "db.sqlite3")))
        self.collect = self.enterContext(patch.object(digest_sources, "collect", return_value=([], [])))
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
            self.collect.assert_called_once()

    def test_empty_day_and_duplicate_scheduled_run(self):
        self.assertTrue(digest.enqueue(self.day, scheduled=True))
        self.assertFalse(digest.enqueue(self.day, scheduled=True))
        digest.run_pending()
        self.assertEqual(digest.runs()[0]["status"], "empty")
        self.assertFalse(digest.enqueue(self.day, scheduled=True))
        self.assertFalse(digest.path_for(self.day).exists())

    def test_external_only_report_keeps_verified_url_and_partial_failure(self):
        stamp = datetime(2026, 12, 9, 9, tzinfo=digest.BEIJING)
        entry = digest_sources.Entry("Hacker News", "https://example.test/?a=1&b=2", stamp, "新工具", "开源工作流")
        title_only = digest_sources.Entry("Hacker News", "https://example.test/news", stamp, "产品发布", "")
        self.collect.return_value = ([entry, title_only], ["Product Hunt"])
        item = {"source": "1", "category": "AI 玩法", "title": "<试验>", "summary": "整理笔记",
                "detail": "给已有文档添加标签。"}
        news = {"source": "2", "category": "核心新闻", "title": "产品发布", "summary": "有产品上线",
                "detail": "模型自行补写的操作。"}
        response = {"choices": [{"message": {"content": json.dumps([item, news])}}]}
        invalid = {"choices": [{"message": {"content": json.dumps([{**item, "category": "无效分类"}])}}]}
        with (patch.object(knowledge, "model_settings", return_value=self.model_config),
              patch.object(knowledge, "model_request", side_effect=[invalid, response]),
              patch.object(digest_publish, "target", return_value=None)):
            self.assertEqual(digest.process(self.day)[0], "ready")
        report = digest.path_for(self.day).read_text(encoding="utf-8")
        for text in ("AI 外部精选", "本期暂无可用直播精选", "AI 玩法", "&lt;试验&gt;",
                     "href=\"https://example.test/?a=1&amp;b=2\"", "未能读取来源 · Product Hunt", "12-09 09:00",
                     "来源仅提供标题，详见原文。"):
            self.assertIn(text, report)
        self.assertNotIn(news["detail"], report)

    def test_reconsiders_empty_external_selection(self):
        row = {"source": "1", "category": "核心新闻", "title": "发布新工具", "summary": "工具已上线", "detail": "面向编辑。"}
        empty = {"choices": [{"message": {"content": "[]"}}]}
        selected = {"choices": [{"message": {"content": json.dumps([row])}}]}
        with patch.object(knowledge, "model_request", side_effect=[empty, selected]) as request:
            self.assertEqual(digest.model_items(digest.EXTERNAL, [{"source": "1"}], self.model_config,
                                                digest.EXTERNAL_CATEGORIES), [row])
        self.assertEqual(request.call_count, 2)

    def test_no_data_after_source_failure_can_be_retried(self):
        self.collect.return_value = ([], ["OpenAI"])
        self.assertTrue(digest.enqueue(self.day))
        digest.run_pending()
        self.assertEqual(digest.runs()[0]["status"], "failed")
        self.assertIn("OpenAI", digest.runs()[0]["error"])
        self.assertTrue(digest.enqueue(self.day))
        self.assertFalse(digest.path_for(self.day).exists())

    def test_source_publication_day_links_and_decode_retry(self):
        start = datetime(2026, 12, 9, tzinfo=digest.BEIJING)
        end = start + timedelta(days=1)
        feed = b'''<feed xmlns="http://www.w3.org/2005/Atom">
          <entry><published>2026-12-08T16:00:00Z</published><title>Tools</title><summary>&lt;b&gt;Workflow&lt;/b&gt;</summary>
                 <link rel="alternate" href="https://example.test/tool#more"/></entry>
          <entry><published>2026-12-08T15:59:59Z</published><updated>2026-12-09T00:00:00Z</updated>
                 <title>Old</title><link rel="alternate" href="https://example.test/old"/></entry>
          <entry><published>2026-12-09T16:00:00Z</published><title>Tomorrow</title>
                 <link rel="alternate" href="https://example.test/tomorrow"/></entry>
          <entry><published>2026-12-09T01:00:00Z</published><title>Bad URL</title>
                 <link rel="alternate" href="javascript:alert(1)"/></entry>
        </feed>'''
        broken = BytesIO(b"<broken>")
        broken.headers = {}
        compressed = BytesIO(gzip.compress(feed))
        compressed.headers = {"Content-Encoding": "gzip"}
        with (patch.object(digest_sources, "urlopen", side_effect=[broken, compressed]) as read,
              self.assertLogs(digest_sources.__name__, "WARNING")):
            entries = digest_sources.load_source("Feed", "https://example.test", digest_sources.rss_entries, start, end)
        self.assertEqual(read.call_count, 2)
        self.assertEqual(entries, [digest_sources.Entry("Feed", "https://example.test/tool", start, "Tools", "Workflow")])
        found = {"hits": [{"objectID": "123", "title": "A discussion", "created_at_i": int(start.timestamp())}]}
        entries = digest_sources.hn_entries(json.dumps(found), "HN", start, end)
        self.assertEqual(entries[0].url, "https://news.ycombinator.com/item?id=123")

    def test_publish_checks_readback_and_skips_existing_identical_file(self):
        path = digest.path_for(self.day)
        path.parent.mkdir()
        path.write_text("日报", encoding="utf-8")
        target = ("https://alidocs.dingtalk.com/i/nodes/folder", "folder", "workspace")
        listed = {"nodes": [], "complete": True, "hasMore": False, "failures": []}

        def dws(args, cwd, action):
            if args[1] == "+list":
                return listed
            if args[1] == "+info":
                return {"data": {"extension": "html"}}
            if args[1] == "+upload":
                self.assertEqual(args[2:], ["--file", path.name, "--workspace", "workspace", "--folder", "folder", "--yes"])
                listed["nodes"].append({"name": path.stem, "nodeType": "file", "nodeId": "saved"})
                return {"ok": True}
            (Path(cwd) / args[-1]).write_bytes(path.read_bytes())
            return {}

        with patch.object(digest_publish, "command", side_effect=dws) as call:
            self.assertEqual(digest_publish.publish(path, target), "https://alidocs.dingtalk.com/i/nodes/saved")
            self.assertEqual(digest_publish.publish(path, target), "https://alidocs.dingtalk.com/i/nodes/saved")
            self.assertEqual(sum(args[0][1] == "+upload" for args, _ in call.call_args_list), 1)
