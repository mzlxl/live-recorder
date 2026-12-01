# -*- coding: utf-8 -*-
"""容器内执行：用独立测试凭据启动临时服务，对部署后的代码做浏览器验收。"""
import os
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import uvicorn

BASE_DIR = Path(__file__).resolve().parent
os.chdir(BASE_DIR)
sys.path.insert(0, str(BASE_DIR))

import config
from app import auth

TEST_USER = "ui-test-" + secrets.token_hex(4)
TEST_PASS = secrets.token_urlsafe(24)
AUTH_FILE = BASE_DIR / ".auth-ui-test.json"


def main():
    auth.save_credentials(AUTH_FILE, TEST_USER, TEST_PASS)
    config.AUTH_FILE = AUTH_FILE
    from app.main import app

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", log_level="warning"))
        thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        limit = time.monotonic() + 15
        while not server.started and time.monotonic() < limit:
            time.sleep(0.1)
        if not server.started:
            print("FAIL: 临时服务启动失败")
            return 1
        base = f"http://127.0.0.1:{port}"
        try:
            from playwright.sync_api import sync_playwright
            checks = []
            with sync_playwright() as p:
                browser = p.chromium.launch(
                    headless=True,
                    executable_path=config.BROWSER_EXECUTABLE,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                page = browser.new_page()
                resp = page.request.post(base + "/api/login", data={"username": TEST_USER, "password": TEST_PASS})
                checks.append(("登录 API", resp.status == 204, str(resp.status)))
                if resp.status == 204:
                    page.goto(base + "/", wait_until="domcontentloaded")
                    page.wait_for_timeout(800)
                    checks.append(("主页加载", "录制" in page.title(), page.title()))
                    eng = page.request.get(base + "/api/transcript-engine").json()
                    checks.append(("引擎默认硅基流动", eng.get("engine") == "siliconflow", str(eng)))
                    checks.append(("Key 就绪", eng.get("siliconflow_ready") is True, str(eng.get("siliconflow_ready"))))
                    checks.append(("模型正确", eng.get("model") == "FunAudioLLM/SenseVoiceSmall", str(eng.get("model"))))
                    page.goto(base + "/#recordings", wait_until="domcontentloaded")
                    page.wait_for_timeout(1200)
                    btn = page.locator("#transcript-engine")
                    checks.append(("引擎开关按钮存在", btn.count() == 1, str(btn.count())))
                    if btn.count():
                        checks.append(("开关显示硅基流动", "硅基流动" in btn.inner_text(), btn.inner_text()))
                    recs = page.request.get(base + "/api/recordings").json()
                    checks.append(("录音库 API", isinstance(recs, list), f"count={len(recs) if isinstance(recs,list) else 'N/A'}"))
                    if isinstance(recs, list) and recs:
                        rec = recs[0]
                        detail = page.request.get(base + f"/api/recordings/{rec['id']}").json()
                        checks.append(("录音详情含分片字段", "parts" in detail, str(detail.get("parts", [])[:1])[:60]))
                        tr = page.request.get(base + f"/api/recordings/{rec['id']}/transcript").json()
                        checks.append(("转录状态 API", tr.get("status") in ("queued", "running", "completed", "failed", "unavailable"), str(tr.get("status"))))
                        if tr.get("status") == "completed" and tr.get("paragraphs"):
                            first = tr["paragraphs"][0][0]
                            checks.append(("时间戳有效", isinstance(first.get("start"), (int, float)) and isinstance(first.get("end"), (int, float)), str(first)[:60]))
                browser.close()
            passed = 0
            for name, ok, detail in checks:
                print(("PASS" if ok else "FAIL"), name, "|", detail)
                passed += bool(ok)
            print(f"RESULT: {passed}/{len(checks)} passed")
            return 0 if passed == len(checks) else 1
        finally:
            server.should_exit = True
            thread.join(10)
            AUTH_FILE.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
