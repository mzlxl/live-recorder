"""使用临时服务、录音和模型替身验证知识库，不发送真实文稿。"""

import json
import os
import tempfile
import threading
import time
from datetime import date, timedelta
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

import config
from app import db, knowledge, worker as dispatcher
from test_e2e import PROFILE, isolated_service, pick, sign_in
from test_library_ui import add_record as add_audio

add_record = partial(add_audio, duration=10)


class ModelStub(BaseHTTPRequestHandler):
    fail_embedding = False
    fail_chat = False
    fail_tools = False
    tool_requests = 0
    stream_gate = threading.Event()

    def log_message(self, *_):
        pass

    def do_POST(self):
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        assert self.headers["Authorization"] == "Bearer test-key"
        if self.path == "/v1/embeddings":
            if self.fail_embedding:
                self.send_error(429)
                return
            result = {"data": [
                {"index": index, "embedding": [1, 0] if "胡编" in text or "幻觉" in text else [0, 1]}
                for index, text in enumerate(data["input"])
            ]}
        elif self.path == "/v1/chat/completions":
            if data.get("tools"):
                ModelStub.tool_requests += 1
                if self.fail_tools:
                    self.send_error(400)
                    return
                question = json.loads(data["messages"][-1]["content"])["问题"]
                message = {"content": "DIRECT"} if question == "讲个笑话" else {"tool_calls": [
                    {"function": {"name": "search_knowledge", "arguments": '{"query":"核对原始证据"}'}}
                ]}
                self.send_json({"choices": [{"message": message}]})
                return
            if self.fail_chat:
                self.send_error(429)
                return
            payload = json.loads(data["messages"][-1]["content"])
            if isinstance(payload, list):
                text = json.dumps({"summary": "该场包含可核查的细节。", "points": [
                    {"text": "有效候选条目", "segment_id": payload[0]["id"]},
                    {"text": "无效的引用", "segment_id": -1},
                ]}, ensure_ascii=False)
            else:
                text = "先核对来源。[1]" if payload["证据"] else "你好，可以继续提问。"
                if payload["对话历史"]:
                    text = "接着刚才的话题。[1]"
            if data.get("stream"):
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                def send(delta):
                    event = {"choices": [{"delta": delta}]}
                    self.wfile.write(("data: " + json.dumps(event, ensure_ascii=False) + "\n\n").encode())
                    self.wfile.flush()

                question = payload["问题"]
                send({"reasoning_content": "不应出现在页面"})
                send({"content": text[:3]})
                if question == "中断验收":
                    return
                if question in {"如何降低幻觉", "取消验收"}:
                    assert self.stream_gate.wait(10)
                send({"content": text[3:]})
                self.wfile.write(b"data: [DONE]\n\n")
                return
            result = {"choices": [{"message": {"content": text}}]}
        else:
            self.send_error(404)
            return
        self.send_json(result)

    def send_json(self, result):
        raw = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def publish_text(recording_id, text):
    paragraphs = json.dumps([[{"text": text, "start": 0.25, "end": 1}]], ensure_ascii=False)
    with db._conn() as conn:
        conn.execute("INSERT OR IGNORE INTO transcripts(recording_id) VALUES(?)", (recording_id,))
        conn.execute("""UPDATE transcripts SET status='completed',paragraphs=?,transcript_chars=?,transcript_size=?
                        WHERE recording_id=?""", (paragraphs, *db.transcript_metrics(paragraphs), recording_id))


def wait_for_source(call, library_id, recording_id, ready):
    until = time.monotonic() + 15
    while time.monotonic() < until:
        sources = call("GET", f"knowledge-bases/{library_id}/sources")
        match = next((item for item in sources if item["recording_id"] == recording_id), None)
        if match and ready(match):
            return match
        time.sleep(0.1)
    raise AssertionError(f"场次 {recording_id} 未达到预期状态")


def verify(page, url):
    assert page.request.get(url + "/api/knowledge-bases").status == 401
    assert page.request.get(url + "/api/knowledge-model").status == 401
    sign_in(page, url)

    def call(method, route, data=None, status=200):
        response = page.request.fetch(url + "/api/" + route, method=method, data=data)
        assert response.status == status, (route, response.status, response.text())
        return response.json()

    page.goto(url + "/#knowledge")
    page.get_by_text("创建知识库", exact=True).first.click()
    page.locator("#knowledge-name").fill("AI")
    page.get_by_role("button", name="创建知识库").click()
    expect(page.locator("#knowledge-base")).to_have_attribute("value", "1")
    call("POST", "knowledge-bases", {"name": "AI"}, 409)
    other = call("POST", "knowledge-bases", {"name": "投资"}, 201)["id"]
    model = call("GET", "knowledge-model")
    assert model == {"chat_enabled": True, "embedding_enabled": True}
    assert page.locator("#knowledge-model-status").text_content() == "聊天模型已启用"
    assert page.locator('input[type="password"]').count() == 0
    call("PUT", "knowledge-model", {"api_key": "must-not-echo"}, 405)

    settings_file = config.MODEL_SETTINGS_FILE
    config_data = {
        "base_url": os.environ["RECORDER_AI_BASE_URL"],
        "api_key": "test-key",
        "chat_model": "test-chat",
    }
    settings_file.write_text("invalid JSON", encoding="utf-8")
    assert call("GET", "knowledge-model") == {"chat_enabled": False, "embedding_enabled": False}
    settings_file.write_text(json.dumps(config_data), encoding="utf-8")
    assert call("GET", "knowledge-model") == {"chat_enabled": True, "embedding_enabled": False}
    config_data["embedding_model"] = "test-embedding"
    settings_file.write_text(json.dumps(config_data), encoding="utf-8")
    assert call("GET", "knowledge-model") == model
    empty_answer = call("POST", f"knowledge-bases/{other}/ask", {"question": "你好"})
    assert empty_answer["answer"] == "你好，可以继续提问。" and not empty_answer["matches"]
    assert ModelStub.tool_requests == 0
    task_in = {"name": "语义测试", "anchor_home": PROFILE, "knowledge_base_id": 999}
    call("POST", "tasks", task_in, 422)

    page.locator("#btn-add").click()
    page.locator("#f-name").fill("语义测试")
    page.locator("#f-home").fill(PROFILE)
    pick(page, page.locator("#f-knowledge"), "AI")
    page.locator("#task-form button[type=submit]").click()
    expect(page.locator("#editor")).not_to_be_visible()
    task = next(item["id"] for item in call("GET", "tasks") if item["name"] == "语义测试")

    first, _ = add_record(task, transcript=False)
    call("PUT", f"tasks/{task}", {"knowledge_base_id": other})
    second, _ = add_record(task, transcript=False)
    empty, _ = add_record(task, transcript=False)
    call("PUT", f"tasks/{task}", {"knowledge_base_id": None})
    unbound, _ = add_record(task, transcript=False)
    publish_text(first, "减少模型胡编要核对原始证据。选品阈值是20.5%。")
    publish_text(second, "投资采用分层买入策略。")
    publish_text(empty, " ")
    publish_text(unbound, "未绑定录音。")

    first_source = wait_for_source(call, 1, first, lambda item: bool(item["summary"]))
    assert len(first_source["notes"][0]["points"]) == 1
    wait_for_source(call, other, empty, lambda item: item["status"] == "empty")
    assert {item["recording_id"] for item in call("GET", "knowledge-bases/1/sources")} == {first}

    def search(base, question, **filters):
        return call("POST", f"knowledge-bases/{base}/search", {"question": question, **filters})["matches"]

    assert search(1, "选品")[0]["recording_id"] == first
    assert search(1, "核对原始证据")[0]["recording_id"] == first
    assert search(1, "20.5%")[0]["start"] == 0.25
    assert search(1, "如何降低幻觉")[0]["recording_id"] == first
    assert all(item["recording_id"] != second for item in search(1, "分层买入"))
    assert not search(1, "选品", date_from="2099-01-01")
    with patch.object(knowledge, "search", wraps=knowledge.search) as lookup:
        call("POST", "knowledge-bases/1/ask", {"question": "哈喽！"})
        lookup.assert_not_called()
        call("POST", "knowledge-bases/1/ask", {"question": "讲个笑话"})
        lookup.assert_not_called()
        before = ModelStub.tool_requests
        call("POST", "knowledge-bases/1/ask", {"question": "这场直播说了什么"})
        assert ModelStub.tool_requests == before
        routed = call("POST", "knowledge-bases/1/ask", {"question": "那个限制呢？", "task_id": task})
        assert routed["matches"][0]["recording_id"] == first
        lookup.assert_called_with(1, "核对原始证据", previous_question="", task_id=task, date_from=None, date_to=None)
        ModelStub.fail_tools = True
        try:
            assert call("POST", "knowledge-bases/1/ask", {"question": "选品"})["matches"]
            lookup.assert_called_with(1, "选品", previous_question="", task_id=None, date_from=None, date_to=None)
        finally:
            ModelStub.fail_tools = False
        config_data["tool_calling"] = False
        settings_file.write_text(json.dumps(config_data), encoding="utf-8")
        before = ModelStub.tool_requests
        assert call("POST", "knowledge-bases/1/ask", {"question": "选品"})["matches"]
        assert ModelStub.tool_requests == before
        config_data.pop("tool_calling")
        settings_file.write_text(json.dumps(config_data), encoding="utf-8")
    call("POST", "knowledge-bases/1/search", {"question": "   "}, 422)
    call("POST", "knowledge-bases/1/search",
         {"question": "选品", "date_from": "2099-01-01", "date_to": "2000-01-01"}, 422)

    ModelStub.fail_embedding = ModelStub.fail_chat = True
    try:
        fallback = call("POST", "knowledge-bases/1/ask", {"question": "选品"})
        assert fallback["error"] and fallback["matches"][0]["recording_id"] == first
        third, _ = add_record(task, transcript=False)
        call("PUT", f"tasks/{task}", {"knowledge_base_id": 1})
        assert db.get_recording(third)["knowledge_base_id"] is None
        failed, _ = add_record(task, transcript=False)
        publish_text(failed, "新增候选。")
        wait_for_source(call, 1, failed, lambda item: item["status"] == "failed" and item["embedding_error"])
        assert search(1, "新增候选")[0]["recording_id"] == failed
    finally:
        ModelStub.fail_embedding = ModelStub.fail_chat = False
    call("DELETE", f"recordings/{failed}?keep_transcript=true")
    page.goto(url + "/#recordings")
    row = page.locator(f'#recording-list .row:has([data-action="read"][data-id="{failed}"])')
    expect(row).to_contain_text("已归档 · 沉淀失败")
    for width in (1440, 375, 320):
        page.set_viewport_size({"width": width, "height": 780})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    row.get_by_role("button", name="查看文稿").click()
    expect(page.locator("#processing-stages")).to_contain_text("沉淀失败")
    expect(page.locator("#audio-panel")).not_to_be_visible()
    page.get_by_role("button", name="重试沉淀").press("Enter")
    wait_for_source(call, 1, failed, lambda item: item["status"] == "completed")
    # 录音列表和详情每 10 秒轮询一次，等待后台完成后的下一轮刷新。
    expect(page.locator("#processing-stages")).to_contain_text("已沉淀", timeout=15000)
    expect(row).to_contain_text("已归档 · 已沉淀")
    page.keyboard.press("Escape")

    asr, _ = add_record(task, transcript=False)
    with db._conn() as conn:
        conn.execute("INSERT INTO transcripts(recording_id,status,error) VALUES(?,'failed','合成转写错误')", (asr,))
    page.goto(url + "/#tasks")
    expect(page.locator("#processing-stages")).to_contain_text("合成转写错误")
    page.get_by_role("button", name="重试转写").click()
    expect(page.locator("#processing-stages")).to_contain_text("等待转写")
    call("POST", f"recordings/{asr}/processing/transcript/retry", status=409)

    page.goto(url + "/#knowledge")
    for width in (320, 390, 1440):
        page.set_viewport_size({"width": width, "height": 780})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.locator("#knowledge-base").focus()
    page.keyboard.press("ArrowDown")
    expect(page.get_by_role("listbox")).to_be_visible()
    page.keyboard.press("Escape")
    expect(page.get_by_role("listbox")).not_to_be_visible()
    page.locator("#knowledge-question").fill("如何降低幻觉")
    page.get_by_role("button", name="发送", exact=True).click()
    expect(page.locator(".knowledge-answer").first).to_have_text("先核对")
    assert not page.get_by_text("不应出现在页面").count()
    ModelStub.stream_gate.set()
    expect(page.locator(".knowledge-answer").first).to_have_text("先核对来源。[1]")
    page.locator("#knowledge-question").fill("举个例子")
    page.locator("#knowledge-question").press("Enter")
    expect(page.locator(".knowledge-answer").last).to_have_text("接着刚才的话题。[1]")
    page.locator(".knowledge-answer button[data-reference]").first.click()
    expect(page.locator("#reader")).to_be_visible()
    expect(page.locator("#play-position")).to_have_value("0.3")  # 进度条步长 0.1 秒
    assert page.locator("#player").get_attribute("src") is None
    page.get_by_role("button", name="播放录音").click()
    page.wait_for_function("() => document.querySelector('#player').currentTime > 0.25")
    assert page.locator("#player").evaluate("(audio) => audio.duration === 10")
    page.keyboard.press("Escape")
    page.locator("#knowledge-question").fill("中断验收")
    page.locator("#knowledge-question").press("Enter")
    expect(page.locator(".knowledge-message-status").last).to_contain_text("未返回完整回答")
    ModelStub.stream_gate.clear()
    try:
        page.locator("#knowledge-question").fill("取消验收")
        page.locator("#knowledge-question").press("Enter")
        expect(page.locator(".knowledge-answer").last).to_have_text("接着刚")
        page.get_by_role("button", name="新会话").click()
        expect(page.locator("#knowledge-results")).to_be_empty()
    finally:
        ModelStub.stream_gate.set()

    publish_text(first, "修订正文内容。")
    wait_for_source(call, 1, first, lambda item: bool(item["summary"]))
    with patch.object(knowledge, "model_name", return_value=""):
        assert not search(1, "20.5%")
        assert search(1, "修订正文")[0]["recording_id"] == first
        assert call("POST", "knowledge-bases/1/ask", {"question": "修订正文"})["error"]
    call("DELETE", f"recordings/{first}?keep_transcript=true")
    assert call("GET", f"recordings/{first}")["file_url"] is None
    for stage in ("save", "transcript", "knowledge"):
        call("POST", f"recordings/{first}/processing/{stage}/retry", status=409)
    assert search(1, "修订正文")
    call("DELETE", f"recordings/{first}")
    assert all(item["recording_id"] != first for item in search(1, "修订正文"))

    # 两个边界外与两个边界内的场次使用相同正文，验证先按录音时间缩小范围。
    time_base = call("POST", "knowledge-bases", {"name": "时间验收"}, 201)["id"]
    time_task = db.create_task("时间验收", PROFILE, knowledge_base_id=time_base)
    today = date.today()
    yesterday = today - timedelta(days=1)
    expected = set()
    records = [db.create_recording(time_task) for _ in range(4)]
    with db._conn() as conn:
        for rec, (day, clock, included) in zip(records, (
            (yesterday, "17:59:59", False), (yesterday, "18:00:00", True),
            (today, "05:59:59", True), (today, "06:00:00", False),
        )):
            conn.execute("UPDATE recordings SET status='completed',start_time=? WHERE id=?", (f"{day} {clock}", rec))
            conn.execute("INSERT INTO knowledge_sources(recording_id,knowledge_base_id,version,status) "
                         "VALUES(?,?,?,'completed')", (rec, time_base, "test"))
            conn.execute("INSERT INTO knowledge_segments(recording_id,start,end,text) VALUES(?,?,?,?)",
                         (rec, 12, 15, "讨论了去年行情，蓝莓阈值是37。"))
            if included:
                expected.add(rec)
    route = f"knowledge-bases/{time_base}/ask"
    result = call("POST", route, {"question": "昨晚的直播讲了什么？"})
    assert {match["recording_id"] for match in result["matches"]} == expected
    day_result = call("POST", route, {"question": "昨天主播讲了什么？"})
    assert len(day_result["matches"]) == 2
    topic = call("POST", route, {"question": "主播提到去年行情时怎么说？"})
    assert len(topic["matches"]) == 4
    assert knowledge.recording_window("主播引用了「昨晚直播」这句话")[0] == {}
    intersection = call("POST", route, {"question": "昨晚直播讲了什么？", "date_from": str(today)})
    assert len(intersection["matches"]) == 1
    empty = call("POST", route, {"question": "昨晚直播讲了什么？", "date_from": str(today + timedelta(days=1))})
    assert not empty["matches"] and "没有找到相关文稿" in empty["answer"]
    page.reload()
    expect(page.locator("#knowledge-base")).to_have_text("AI")
    pick(page, page.locator("#knowledge-base"), "时间验收")
    page.locator("#knowledge-question").fill("昨晚主播讲了什么？")
    page.get_by_role("button", name="发送", exact=True).click()
    expect(page.get_by_text("从问题识别的录音时间：", exact=False)).to_contain_text(f"{yesterday} 18:00:00")


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), ModelStub) as model:
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            with tempfile.TemporaryDirectory() as tmp, patch.object(dispatcher, "POLL_INTERVAL", 0.1), (
                patch.object(db, "claim_transcript", return_value=None)
            ), patch.dict(os.environ, {
                "RECORDER_AI_BASE_URL": f"http://127.0.0.1:{model.server_port}/v1",
                "RECORDER_AI_API_KEY": "test-key",
                "RECORDER_AI_CHAT_MODEL": "test-chat",
                "RECORDER_AI_EMBEDDING_MODEL": "test-embedding",
            }), patch.object(config, "MODEL_SETTINGS_FILE", Path(tmp) / ".model-settings.json"), (
                isolated_service(Path(tmp))
            ) as url, sync_playwright() as pw:
                browser = pw.chromium.launch(executable_path=config.BROWSER_EXECUTABLE)
                try:
                    context = browser.new_context(viewport={"width": 390, "height": 780})
                    verify(context.new_page(), url)
                finally:
                    browser.close()
        finally:
            model.shutdown()
            worker.join()
    print("PASS 建库、任务归属、文稿归档和修订、混合检索、故障重试、问答和引用回听")
