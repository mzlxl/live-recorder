"""使用临时服务、录音和模型替身验证知识库，不发送真实文稿。"""

import json
import os
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

import config
from app import db, knowledge
from test_e2e import PROFILE, isolated_service, pick, sign_in
from test_library_ui import add_record


class ModelStub(BaseHTTPRequestHandler):
    fail_embedding = False
    fail_chat = False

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
            result = {"choices": [{"message": {"content": text}}]}
        else:
            self.send_error(404)
            return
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
        conn.execute("UPDATE transcripts SET status='completed',paragraphs=? WHERE recording_id=?",
                     (paragraphs, recording_id))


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
    assert model["chat_enabled"] and model["has_api_key"] and "api_key" not in model
    invalid = page.request.put(url + "/api/knowledge-model", data={"api_key": "must-not-echo"})
    assert invalid.status == 422 and "must-not-echo" not in invalid.text()
    page.get_by_role("button", name="模型配置").click()
    expect(page.locator("#knowledge-model-key")).to_have_value("")
    page.locator("#knowledge-model-url").fill("invalid")
    page.get_by_role("button", name="保存配置").click()
    expect(page.locator("#knowledge-model-error")).to_contain_text("请填写完整的模型 API 地址")
    page.locator("#knowledge-model-url").fill(model["base_url"])
    page.locator("#knowledge-model-key").fill("test-key")
    page.get_by_role("button", name="保存配置").click()
    expect(page.locator("#knowledge-model-dialog")).not_to_be_visible()
    assert "api_key" not in call("GET", "knowledge-model")
    assert Path(db.DB_PATH).with_name(".model-settings.json").is_file()
    insecure = page.context.new_page()
    insecure.add_init_script("Object.defineProperty(window, 'isSecureContext', {value: false})")
    insecure.goto(url + "/#knowledge")
    insecure.get_by_role("button", name="模型配置").click()
    expect(insecure.locator("#knowledge-model-transport")).to_be_visible()
    expect(insecure.locator("#knowledge-model-save")).to_be_disabled()
    insecure.close()
    call("PUT", "knowledge-model", {"base_url": "https://another.example/v1", "chat_model": "test-chat"}, 422)
    empty_answer = call("POST", f"knowledge-bases/{other}/ask", {"question": "你好"})
    assert empty_answer["answer"] == "你好，可以继续提问。" and not empty_answer["matches"]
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
    call("POST", f"knowledge-bases/1/sources/{failed}/retry")
    wait_for_source(call, 1, failed, lambda item: item["status"] == "completed")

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
    expect(page.locator(".knowledge-answer").first).to_have_text("先核对来源。[1]")
    page.locator("#knowledge-question").fill("举个例子")
    page.locator("#knowledge-question").press("Enter")
    expect(page.locator(".knowledge-answer").last).to_have_text("接着刚才的话题。[1]")
    page.locator(".knowledge-answer button[data-reference]").first.click()
    expect(page.locator("#reader")).to_be_visible()
    page.wait_for_function("() => Math.abs(document.querySelector('#player').currentTime - 0.25) < 0.02")
    assert page.locator("#player").evaluate("(audio) => audio.duration === 1")
    page.locator("#player").evaluate("(audio) => audio.play()")
    page.wait_for_function("() => document.querySelector('#player').currentTime > 0.25")

    publish_text(first, "修订正文内容。")
    wait_for_source(call, 1, first, lambda item: bool(item["summary"]))
    with patch.object(knowledge, "model_name", return_value=""):
        assert not search(1, "20.5%")
        assert search(1, "修订正文")[0]["recording_id"] == first
        assert call("POST", "knowledge-bases/1/ask", {"question": "修订正文"})["error"]
    call("DELETE", f"recordings/{first}?keep_transcript=true")
    assert call("GET", f"recordings/{first}")["file_url"] is None
    assert search(1, "修订正文")
    call("DELETE", f"recordings/{first}")
    assert all(item["recording_id"] != first for item in search(1, "修订正文"))


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 0), ModelStub) as model:
        worker = threading.Thread(target=model.serve_forever, daemon=True)
        worker.start()
        try:
            with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {
                "RECORDER_AI_BASE_URL": f"http://127.0.0.1:{model.server_port}/v1",
                "RECORDER_AI_API_KEY": "test-key",
                "RECORDER_AI_CHAT_MODEL": "test-chat",
                "RECORDER_AI_EMBEDDING_MODEL": "test-embedding",
            }), isolated_service(Path(tmp)) as url, sync_playwright() as pw:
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
