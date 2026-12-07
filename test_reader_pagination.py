"""在隔离服务验证文稿分页、引用定位和音频按需加载。"""
import json
import subprocess
import tempfile
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

import config
from app import db
from app.recorder import detect_ffmpeg
from test_e2e import PROFILE, isolated_service, sign_in
from verify_recording import _system_browser


def main():
    with tempfile.TemporaryDirectory() as folder, isolated_service(Path(folder)) as url:
        task = db.create_task("文稿分页验收", PROFILE)
        rec = db.create_recording(task)
        path = Path(config.STORAGE_DIR) / "paged.m4a"
        subprocess.run([detect_ffmpeg(), "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=42",
                        "-c:a", "aac", "-movflags", "+faststart", str(path)], check=True, timeout=30)
        db.finish_recording(rec, str(path), 42, path.stat().st_size)
        job = db.claim_transcript()
        groups = [[{"start": i / 2, "end": (i + 1) / 2, "text": f"第 {i + 1} 段測試文稿"}]
                  for i in range(67)]
        db.set_transcript_result(rec, "completed", json.dumps(groups), attempt=job["attempt"])
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=_system_browser(),
                                                 args=config.BROWSER_ARGS)
            try:
                page = browser.new_page(permissions=["clipboard-read", "clipboard-write"])
                sign_in(page, url)
                verify_reader(page, url, rec, path)
            finally:
                browser.close()


def verify_reader(page, url, rec, path):
    audio_path = "/recordings/" + path.name
    endpoint = f"/api/recordings/{rec}/transcript"
    requests = []
    page.on("request", lambda req: requests.append(req))
    with page.expect_response(lambda res: endpoint + "?" in res.url) as first:
        page.goto(url)
    first_page = first.value.json()
    assert first_page["pagination"]["total"] == 67 and len(first_page["paragraphs"]) == 30
    assert not any(audio_path in req.url or req.url.endswith(endpoint + "/text") for req in requests)
    expect(page.locator("#transcript-body .passage")).to_have_count(30)
    expect(page.locator("#transcript-page")).to_have_text("第 1 / 3 页")
    page.get_by_role("button", name="下一页").click()
    expect(page.locator("#transcript-page")).to_have_text("第 2 / 3 页")
    expect(page.locator("#transcript-body .passage").first).to_contain_text("第 31 段测试文稿")
    page.get_by_role("button", name="上一页").click()
    expect(page.locator("#transcript-page")).to_have_text("第 1 / 3 页")
    assert sum(endpoint + "?page=1" in req.url for req in requests) == 1
    assert page.locator("#player").get_attribute("src") is None
    page.locator("#play-position").evaluate("slider => {"
                                           "for (const value of [4, 6, 8]) {"
                                           "slider.value = value; slider.dispatchEvent(new Event('input'));"
                                           "} slider.dispatchEvent(new Event('change')); }")
    assert not any(audio_path in req.url for req in requests)

    with page.expect_response(lambda res: audio_path in res.url and res.status == 206):
        page.get_by_role("button", name="播放录音").click()
    page.wait_for_function("() => player.currentTime >= 8 && !player.paused")
    page.get_by_role("button", name="暂停回听").click()
    assert page.locator("#player").get_attribute("src") is None
    detail = page.request.get(url + f"/api/recordings/{rec}").json()
    page.evaluate("({rec}) => openReader(rec, false, 32)", {"rec": detail})
    expect(page.locator("#transcript-page")).to_have_text("第 3 / 3 页")
    expect(page.locator("#transcript-body .passage")).to_have_count(7)
    assert page.locator("#player").get_attribute("src") is None
    page.get_by_role("button", name="逐句回听").click()
    page.locator(".sentence").last.click()
    page.wait_for_function("() => player.currentTime >= 33")

    with page.expect_response(lambda res: res.url.endswith(endpoint + "/text")) as copied:
        page.get_by_role("button", name="复制全文").click()
    expect(page.locator("#transcript-status")).to_have_text("全文已复制")
    text = page.evaluate("navigator.clipboard.readText()")
    assert text == copied.value.text() and "第 1 段测试文稿" in text and "第 67 段测试文稿" in text
    unpaged = page.request.get(url + endpoint)
    assert len(unpaged.json()["paragraphs"]) == 67 and len(first.value.body()) < len(unpaged.body())
    assert page.request.get(url + endpoint + "?page=0").status == 422
    assert page.request.get(url + endpoint + "?page_size=101").status == 422
    print(f"PASS 文稿首屏 {len(first.value.body())} B / 全文 {len(unpaged.body())} B，后翻与缓存、引用定位、复制全文、音频 Range 和暂停释放")


if __name__ == "__main__":
    main()
