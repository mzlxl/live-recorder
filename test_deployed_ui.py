# -*- coding: utf-8 -*-
"""部署后浏览器自动化验收：登录、引擎开关、录音库、转录状态、逐句回听。"""
import os
import sys

from playwright.sync_api import sync_playwright

BASE = os.environ.get("TEST_BASE_URL", "http://127.0.0.1:8000")
USERNAME = os.environ.get("TEST_USERNAME", "")
PASSWORD = os.environ.get("TEST_PASSWORD", "")


def main():
    if not USERNAME or not PASSWORD:
        print("FAIL: 需要 TEST_USERNAME 和 TEST_PASSWORD")
        return 1
    checks = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page()
        # 登录
        resp = page.request.post(BASE + "/api/login", data={"username": USERNAME, "password": PASSWORD})
        checks.append(("登录 API", resp.status == 204, str(resp.status)))
        if resp.status != 204:
            print("FAIL: 登录失败", resp.status, resp.text()[:200])
            browser.close()
            return 1
        # 页面加载
        page.goto(BASE + "/", wait_until="domcontentloaded")
        page.wait_for_timeout(1000)
        checks.append(("主页标题", "录制" in page.title(), page.title()))
        # 转录引擎 API
        eng = page.request.get(BASE + "/api/transcript-engine").json()
        checks.append(("引擎默认硅基流动", eng.get("engine") == "siliconflow", str(eng)))
        checks.append(("硅基流动 Key 就绪", eng.get("siliconflow_ready") is True, str(eng.get("siliconflow_ready"))))
        # 录音库页面 + 开关按钮
        page.goto(BASE + "/#recordings", wait_until="domcontentloaded")
        page.wait_for_timeout(1500)
        btn = page.locator("#transcript-engine")
        checks.append(("引擎开关按钮存在", btn.count() == 1, str(btn.count())))
        if btn.count():
            checks.append(("开关显示硅基流动", "硅基流动" in btn.inner_text(), btn.inner_text()))
        # 录音库列表加载
        recs = page.request.get(BASE + "/api/recordings").json()
        checks.append(("录音库 API", isinstance(recs, list), f"count={len(recs) if isinstance(recs,list) else 'N/A'}"))
        if isinstance(recs, list) and recs:
            rec = recs[0]
            tr = page.request.get(BASE + f"/api/recordings/{rec['id']}/transcript").json()
            checks.append(("转录状态 API", tr.get("status") in ("queued", "running", "completed", "failed", "unavailable"), str(tr.get("status"))))
            if tr.get("status") == "completed" and tr.get("paragraphs"):
                first = tr["paragraphs"][0][0]
                checks.append(("时间戳有效", isinstance(first.get("start"), (int, float)) and isinstance(first.get("end"), (int, float)), str(first)[:80]))
        browser.close()

    passed = 0
    for name, ok, detail in checks:
        print(("PASS" if ok else "FAIL"), name, "|", detail)
        passed += ok
    print(f"RESULT: {passed}/{len(checks)} passed")
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    sys.exit(main())
