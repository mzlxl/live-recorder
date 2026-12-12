"""Run the server and a browser against an isolated knowledge history database."""
import json
import tempfile
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import expect, sync_playwright

import config
from app import db, knowledge
from test_e2e import isolated_service, pick, sign_in
from test_library_ui import add_record


def verify_history(page, url):
    def call(method, path, data=None, status=200):
        response = page.request.fetch(url + "/api/" + path, method=method, data=data)
        assert response.status == status, (path, response.status, response.text())
        return ([json.loads(line) for line in response.text().splitlines()]
                if path.endswith("/stream") and status == 200 else response.json())

    base = call("POST", "knowledge-bases", {"name": "直播历史"}, 201)["id"]
    other = call("POST", "knowledge-bases", {"name": "其他知识库"}, 201)["id"]
    task = db.create_task("知识助手验收", "https://www.douyin.com/user/history-fixture")
    recording, _ = add_record(task)
    assert recording == 1
    root = f"knowledge-bases/{base}"
    other_root = f"knowledge-bases/{other}"
    session = call("POST", root + "/conversations", status=201)["id"]
    turns = f"{root}/conversations/{session}/turns"
    assert call("GET", turns) == {"items": [], "next_before": None}
    assert call("GET", f"{other_root}/conversations/{session}/turns", status=404)
    assert call("GET", root + "/conversations")["items"] == []
    assert call("POST", other_root + "/ask/stream",
                {"question": "越界问题", "conversation_id": session}, status=404)

    body = {"question": "最早的问题", "conversation_id": session, "request_id": "a" * 32}
    assert call("POST", root + "/ask/stream", body)[-1]["answer"] == "回答：最早的问题 [1]"
    replay = call("POST", root + "/ask/stream", body)
    assert len(replay) == 1 and replay[0]["type"] == "complete"
    assert call("POST", root + "/ask", {**body, "question": "更换内容"}, status=409)
    failed = call("POST", root + "/ask/stream",
                  {"question": "模拟失败", "conversation_id": session})[-1]
    assert failed["error"] == "模拟上游断开"
    saved = call("GET", turns)["items"]
    assert [item["question"] for item in saved] == ["最早的问题"]
    assert saved[0]["result"]["matches"][0]["text"] == "引用测试原文"

    for n in range(31):
        assert call("POST", root + "/ask",
                    {"question": f"历史消息 {n}", "conversation_id": session})["answer"]
    recent = call("GET", turns)
    assert len(recent["items"]) == 30 and recent["items"][0]["question"] == "历史消息 1"
    older = call("GET", turns + f"?before={recent['next_before']}")
    assert [item["question"] for item in older["items"]] == ["最早的问题", "历史消息 0"]
    assert not knowledge.save_turn(session, None, "过期上下文", saved[0]["result"], saved[0]["id"])

    page.goto(url + "/#knowledge")
    questions = page.locator(".knowledge-user-message")
    expect(questions).to_have_count(30)
    page.get_by_role("button", name="加载更早消息").click()
    expect(questions).to_have_count(32)
    expect(questions.first).to_have_text("最早的问题")
    page.get_by_role("button", name="[1]").first.click()
    reader = page.locator("#reader")
    expect(reader).to_be_visible()
    reader.get_by_role("button", name="关闭").click()

    def ask(question):
        page.locator("#knowledge-question").fill(question)
        page.locator("#knowledge-send").click()
        expect(page.locator(".knowledge-response").last).to_contain_text("回答：" + question)

    page.get_by_role("button", name="新会话").click()
    expect(questions).to_have_count(0)
    ask("另一段会话")
    expect(questions).to_have_count(1)
    history = page.get_by_label("历史会话")
    history.select_option(str(session))
    expect(questions.last).to_have_text("历史消息 30")
    ask("接着问")
    assert OBSERVED["接着问"] == ["历史消息 27", "历史消息 28", "历史消息 29", "历史消息 30"]
    pick(page, page.locator("#knowledge-base"), "其他知识库")
    expect(questions).to_have_count(0)
    expect(history).to_be_disabled()
    ask("其他库的问题")
    assert OBSERVED["其他库的问题"] == []
    pick(page, page.locator("#knowledge-base"), "直播历史")
    expect(questions.last).to_have_text("另一段会话")

    with page.context.browser.new_context() as second:
        restored = second.new_page()
        sign_in(restored, url)
        restored.goto(url + "/#knowledge")
        selector = restored.get_by_label("历史会话")
        expect(selector).to_be_enabled()
        selector.select_option(str(session))
        expect(restored.locator(".knowledge-user-message").last).to_have_text("接着问")
        restored.reload()
        expect(selector).to_be_enabled()
        selector.select_option(str(session))
        expect(restored.locator(".knowledge-user-message").last).to_have_text("接着问")


OBSERVED = {}


def mock_ask(base_id, question, previous_question, history, **filters):
    OBSERVED[question] = [turn["question"] for turn in history]
    return {"answer": "回答：" + question + " [1]", "error": "",
            "matches": [{"recording_id": 1, "start": 3, "text": "引用测试原文"}]}


def mock_stream(*args, **filters):
    yield {"type": "routing"}
    result = mock_ask(*args, **filters)
    yield {"type": "delta", "text": "前半段"}
    if args[1] == "模拟失败":
        result.update(answer="前半段", error="模拟上游断开")
    yield {"type": "complete", **result}


if __name__ == "__main__":
    with (tempfile.TemporaryDirectory(prefix="knowledge-history-") as temp,
          patch.object(knowledge, "ask", side_effect=mock_ask),
          patch.object(knowledge, "stream_answer", side_effect=mock_stream),
          isolated_service(Path(temp)) as url, sync_playwright() as p):
        browser = p.chromium.launch(executable_path=config.BROWSER_EXECUTABLE)
        page = browser.new_page(viewport={"width": 375, "height": 850})
        sign_in(page, url)
        verify_history(page, url)
        browser.close()
        with db._conn() as conn:
            assert conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        print("PASS: knowledge chat persistence, pagination, retries, isolation, and reload")
