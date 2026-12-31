"""验收单条、批量和清理设置。使用临时 SQLite 与音频文件，独立于用户录音库。"""

import json
import tempfile
import wave
from pathlib import Path

from playwright.sync_api import expect, sync_playwright

import config
from app import db
from test_e2e import CREDENTIALS, PROFILE, isolated_service, pick, sign_in


def add_record(task, transcript=True, duration=1):
    rec_id = db.create_recording(task)
    path = Path(config.STORAGE_DIR, f"{rec_id}.wav")
    with wave.open(str(path), "wb") as output:
        output.setparams((1, 2, 8000, 8000 * duration, "NONE", "not compressed"))
        output.writeframes(bytes(16000 * duration))
    with db._conn() as conn:
        conn.execute(
            """UPDATE recordings SET file_path=?, file_size=?, status='completed', end_time=?, duration=?
                        WHERE id=?""",
            (str(path), path.stat().st_size, db.now_str(), duration, rec_id),
        )
        if transcript:
            text = json.dumps([[{"start": 0, "end": 1, "text": "这份文稿可以保留。"}]], ensure_ascii=False)
            conn.execute(
                """INSERT INTO transcripts(recording_id,status,paragraphs,transcript_chars,transcript_size)
                   VALUES(?,'completed',?,?,?)""",
                (rec_id, text, 9, len(text.encode("utf-8"))),
            )
    return rec_id, path


def verify_auth(page, url):
    assert page.request.get(url + "/healthz").json() == {"ok": True}
    assert page.request.get(url + "/api/tasks").status == 401
    assert page.request.get(url + "/recordings/sample.wav").status == 401
    assert page.request.get(url + "/docs", max_redirects=0).status == 303
    assert page.request.post(
        url + "/api/login", headers={"Content-Type": "application/json"}, data="{}"
    ).status == 400
    assert page.request.post(
        url + "/api/login", headers={"Origin": "https://example.test"}, data=CREDENTIALS
    ).status == 403
    page.goto(url)
    expect(page).to_have_url(url + "/login")
    page.get_by_label("用户名").fill(CREDENTIALS["username"])
    page.get_by_label("密码").fill("incorrect-password")
    page.get_by_role("button", name="登录").click()
    expect(page.get_by_role("alert")).to_have_text("用户名或密码错误")
    page.get_by_label("密码").fill(CREDENTIALS["password"])
    page.get_by_role("button", name="登录").click()
    expect(page).to_have_url(url + "/")
    assert page.request.get(url + "/api/tasks").status == 200
    cookie, = page.context.cookies()
    assert cookie["httpOnly"] and cookie["sameSite"] == "Strict"
    page.get_by_role("button", name="退出").click()
    expect(page).to_have_url(url + "/login")
    assert page.request.get(
        url + "/api/tasks", headers={"Cookie": f'{cookie["name"]}={cookie["value"]}'}
    ).status == 401
    sign_in(page, url)


def verify_transcript_settings(page, url):
    page.goto(url + "/#recordings")
    trigger = page.locator("#transcript-engine")
    dialog = page.get_by_role("dialog", name="转写设置")
    default = dialog.get_by_label("默认引擎")
    fallback = dialog.get_by_label("备用引擎")
    save = dialog.get_by_role("button", name="保存转写设置")
    trigger.click()
    expect(default).to_have_text("硅基流动")
    expect(fallback).to_have_text("自研本地")
    pick(page, default, "自研本地")
    save.click()
    expect(dialog.get_by_role("alert")).to_have_text("默认和备用转写引擎不能相同")
    pick(page, fallback, "硅基流动")
    save.click()
    expect(trigger).to_have_text("转写：自研本地")
    trigger.click()
    expect(fallback).to_have_text("硅基流动")
    pick(page, fallback, "无备用")
    save.click()
    expect(dialog).not_to_be_visible()
    engine_endpoint = url + "/api/transcript-engine"
    assert page.request.get(engine_endpoint).json()["fallback"] == ""
    assert page.request.put(engine_endpoint, data={"engine": "", "fallback": "local"}).status == 422
    assert page.request.put(engine_endpoint, data={"engine": "siliconflow", "fallback": "local"}).ok


def verify(page, url, engine):
    task = db.create_task(engine, PROFILE)
    one, first_file = add_record(task)
    two, second_file = add_record(task)
    three, third_file = add_record(task)
    missing, fourth_file = add_record(task, False)
    audio = page.request.get(url + f"/recordings/{first_file.name}", headers={"Range": "bytes=0-43"})
    assert audio.status == 206 and audio.body().startswith(b"RIFF")
    audio_size = first_file.stat().st_size
    stats = page.request.get(url + "/api/dashboard").json()
    assert stats["lifetime_duration"] == 4 and stats["remaining_audio_size"] == 4 * audio_size
    assert stats["transcript_chars"] == 27
    assert stats["remaining_storage_size"] == stats["remaining_audio_size"] + stats["transcript_size"]
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    verify_transcript_settings(page, url)
    page.goto(url + "/?settings=cleanup#recordings")
    policy = page.get_by_role("dialog", name="定时清理")
    expect(policy).to_be_visible()
    page.get_by_role("button", name="取消", exact=True).click()
    top_cleanup = page.get_by_role("banner").get_by_role("button", name="定时清理", exact=True)
    for tab in ("dashboard", "recordings", "tasks"):
        page.locator(f"[data-tab={tab}]").click()
        expect(top_cleanup).to_be_in_viewport(ratio=1)
        if tab == "dashboard":
            expect(page.locator("#stat-cards")).to_contain_text("累计录制时长")
            expect(page.locator("#stat-cards")).to_contain_text("剩余录音文件占用")
            expect(page.locator("#stat-cards")).to_contain_text("27 字")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        top_cleanup.click()
        expect(policy).to_be_visible()
        page.keyboard.press("Escape")
        expect(top_cleanup).to_be_focused()
    workspace = page.locator("#page-tasks")
    shortcut = workspace.get_by_role("button", name="仅删音频，保留文稿", exact=True)
    top_cleanup.click()
    expect(page.locator("#policy-enabled")).to_be_checked()
    expect(page.locator("#retention-days")).to_have_value("30")
    expect(page.locator("#policy-mode [value=all]")).to_be_checked()
    page.locator("#retention-days").fill("0")
    policy.get_by_text("保存设置", exact=True).click()
    expect(page.locator("#policy-error")).to_be_visible()
    page.locator("#retention-days").fill("15")
    pick(page, page.get_by_role("combobox", name="每日执行时间小时"), "23")
    pick(page, page.get_by_role("combobox", name="每日执行时间分钟"), "59")
    page.locator("#policy-mode [value=audio]").check()
    policy.get_by_text("保存设置", exact=True).click()
    top_cleanup.click()
    expect(policy).to_be_visible()
    expect(page.locator("#policy-mode [value=audio]")).to_be_checked()
    expect(page.locator("#retention-days")).to_have_value("15")
    page.keyboard.press("Escape")
    # 当前选中的是没有文稿的录音，保留文稿请求不得误删原文件。
    shortcut.click()
    expect(page.locator("#confirm-mode [value=audio]")).to_be_checked()
    page.locator("#confirm-submit").click()
    expect(page.locator("#toast")).to_contain_text("尚无可保留")
    assert fourth_file.exists()
    kept, kept_path = add_record(task)
    page.reload()
    expect(workspace.locator("#transcript-body")).to_contain_text("这份文稿可以保留。")
    shortcut.click()
    page.get_by_role("button", name="取消", exact=True).click()
    assert kept_path.exists()
    workspace.get_by_role("button", name="删除录音", exact=True).click()
    expect(page.locator("#confirm-mode [value=all]")).to_be_checked()
    page.locator("#confirm-mode [value=audio]").check()
    expect(page.locator("#confirm-submit")).to_have_text("仅删除音频")
    page.keyboard.press("Escape")
    shortcut.click()
    expect(page.locator("#confirm-mode [value=audio]")).to_be_checked()
    page.locator("#confirm-submit").click()
    expect(workspace.locator("#record-meta")).to_contain_text("音频已删除")
    expect(workspace.locator("#record-meta")).to_contain_text("9 字")
    expect(workspace.locator("#transcript-body")).to_contain_text("这份文稿可以保留。")
    assert not kept_path.exists() and db.get_transcript(kept)["status"] == "completed"
    workspace.get_by_role("button", name="删除文稿", exact=True).click()
    page.locator("#confirm-submit").click()
    expect(workspace.locator("#record-count")).to_contain_text("4")
    page.locator("[data-tab=recordings]").click()
    expect(page.locator("#policy-summary")).to_contain_text("23:59 · 保留 15 天")
    page.locator("#policy-open").click()
    expect(page.locator("#policy-mode [value=audio]")).to_be_checked()
    page.locator("#retention-days").fill("21")
    page.locator("#policy-enabled").uncheck()
    policy.get_by_text("保存设置", exact=True).click()
    expect(page.locator("#policy-summary")).to_have_text("定时清理已关闭")
    settings = page.request.get(url + "/api/cleanup-policy").json()
    assert not settings["enabled"] and settings["retention_days"] == 21

    def read(i):
        page.locator(f'#recording-list [data-action=read][data-id="{i}"]').click()

    read(one)
    page.get_by_role("button", name="删除录音", exact=True).click()
    expect(page.locator("#confirm-mode [value=all]")).to_be_checked()
    page.locator("#confirm-mode [value=audio]").check()
    page.locator("#confirm-submit").click()
    expect(page.locator("#reader")).not_to_be_visible()
    expect(page.locator("#recording-list")).to_contain_text("已归档 · 未关联知识库")
    assert not first_file.exists()
    read(one)
    expect(page.locator("#transcript-body")).to_contain_text("这份文稿可以保留。")
    expect(page.locator("#audio-panel")).not_to_be_visible()
    expect(page.locator("#sentence-view")).not_to_be_visible()
    if engine == "chromium":
        page.locator("#copy-text").click()
        expect(page.locator("#transcript-status")).to_have_text("全文已复制")
        assert page.evaluate("navigator.clipboard.readText()") == "这份文稿可以保留。"
    page.keyboard.press("Escape")
    page.locator("#bulk-toggle").click()
    page.locator("#bulk-all").check()
    expect(page.locator("#bulk-count")).to_contain_text("4 条")
    page.locator("#bulk-delete").click()
    page.get_by_role("button", name="取消", exact=True).click()
    assert second_file.exists() and third_file.exists() and fourth_file.exists()
    pick(page, page.locator("#filter-task"), engine)
    expect(page.locator("#bulk-bar")).not_to_be_visible()
    page.locator("#bulk-toggle").click()
    for i in (two, missing):
        page.locator(f'[data-mark="{i}"]').check()
    page.locator("#bulk-delete").click()
    expect(page.locator("#confirm-mode [value=all]")).to_be_checked()
    page.locator("#confirm-mode [value=audio]").check()
    page.locator("#confirm-submit").click()
    expect(page.locator("#bulk-report")).to_contain_text(f"#{missing}")
    assert not second_file.exists() and fourth_file.exists()
    expect(page.locator("#bulk-count")).to_contain_text("1 条")
    page.locator("#bulk-all").check()
    page.locator("#bulk-delete").click()
    expect(page.locator("#confirm-mode [value=all]")).to_be_checked()
    page.locator("#confirm-submit").click()
    expect(page.locator("#recording-list")).to_contain_text("暂无匹配")
    assert not third_file.exists() and not fourth_file.exists()
    assert all(db.get_recording(i) is None for i in (one, two, three, missing))
    stats = page.request.get(url + "/api/dashboard").json()
    assert (stats["lifetime_count"], stats["lifetime_duration"], stats["lifetime_audio_size"]) == (5, 5, 5 * audio_size)
    assert (stats["remaining_audio_size"], stats["transcript_chars"], stats["transcript_size"]) == (0, 0, 0)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert not errors, errors


def verify_pagination(page, url, engine):
    task = db.create_task("分页验收 " + engine, PROFILE)
    for _ in range(25):
        add_record(task)
    base = "/api/recordings/page?task_id=" + str(task)
    first = page.request.get(url + base).json()
    assert (first["page"], first["page_size"], first["total"]) == (1, 20, 25)
    assert len(first["items"]) == 20
    assert len(page.request.get(url + base + "&page=2").json()["items"]) == 5
    assert len(page.request.get(url + base + "&page_size=50").json()["items"]) == 25
    assert page.request.get(url + base + "&page=3").json()["items"] == []
    assert page.request.get(url + base + "&page_size=7").status == 400

    page.locator("[data-tab=recordings]").click()
    pick(page, page.locator("#filter-task"), "分页验收 " + engine)
    expect(page.locator("#page-info")).to_contain_text("共 25 条录音")
    expect(page.locator("#page-current")).to_have_text("第 1 / 2 页")
    assert page.locator("#recording-list .row").count() == 20
    expect(page.locator("#page-prev")).to_be_disabled()
    page.locator("#page-next").click()
    expect(page.locator("#page-current")).to_have_text("第 2 / 2 页")
    assert page.locator("#recording-list .row").count() == 5
    pick(page, page.locator("#page-size"), "50 条")
    expect(page.locator("#page-current")).to_have_text("第 1 / 1 页")
    assert page.locator("#recording-list .row").count() == 25
    expect(page.locator("#page-next")).to_be_disabled()

    capped_task = db.create_task("分页上限 " + engine, PROFILE)
    with db._conn() as conn:
        conn.executemany(
            "INSERT INTO recordings(task_id,start_time,status) VALUES(?,?,'completed')",
            [(capped_task, db.now_str()) for _ in range(5001)],
        )
    capped = page.request.get(url + f"/api/recordings/page?task_id={capped_task}").json()
    assert capped["total"] == 5000 and len(capped["items"]) == 20
    last = page.request.get(url + f"/api/recordings/page?task_id={capped_task}&page=250").json()
    assert len(last["items"]) == 20
    beyond = page.request.get(url + f"/api/recordings/page?task_id={capped_task}&page=251").json()
    assert beyond["items"] == []
    pick(page, page.locator("#filter-task"), "分页上限 " + engine)
    expect(page.locator("#page-info")).to_contain_text("仅显示最近 5000 条")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


if __name__ == "__main__":
    with sync_playwright() as pw:
        for name, width in (("chromium", 1440), ("webkit", 375), ("firefox", 320)):
            with tempfile.TemporaryDirectory() as tmp, isolated_service(Path(tmp)) as url:
                browser = getattr(pw, name).launch(
                    **({"executable_path": config.BROWSER_EXECUTABLE} if name == "chromium" else {})
                )
                page = browser.new_page(
                    viewport={"width": width, "height": 780},
                    permissions=["clipboard-read", "clipboard-write"] if name == "chromium" else [],
                )
                verify_auth(page, url)
                verify(page, url, name)
                verify_pagination(page, url, name)
                browser.close()
                print(f"PASS {name} {width}px 单删、批删、保留文稿、筛选、分页和清理设置", flush=True)
