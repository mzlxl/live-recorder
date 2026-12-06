# -*- coding: utf-8 -*-
"""抖音平台实现：主页 → 检测开播 → 进直播间 → 下播检测。

基于实测验证：开播时主页头部出现指向 live.douyin.com 的直播入口链接
（头像预览窗口），且 body 含「直播中」；直播间下播时 body 含「直播已结束」等。
"""
import time

from app.platforms.base import BasePlatform


class DouyinPlatform(BasePlatform):
    name = "douyin"
    label = "抖音"

    LIVE_END_KEYWORDS = (
        "直播已结束",
        "主播已下播",
        "直播已结束，期待下次",
        "直播暂时结束",
        "主播暂时离开",
    )

    def _live_entry_link(self, page):
        """返回主页头部的直播入口链接（排除导航/推荐里的 from_nav），无则 None。"""
        try:
            links = page.wait_for_function(
                """() => Array.from(document.querySelectorAll("a[href*='live.douyin.com']"),
                                    element => element.href)""",
                timeout=10000,
            ).json_value()
        except Exception:
            return None
        for l in links or []:
            if "from_nav" in l:  # 顶部「直播」导航项，非主播直播入口
                continue
            return l
        return None

    def is_live(self, page) -> bool:
        if self._live_entry_link(page):
            return True
        body = page.locator("body").inner_text(timeout=10000)
        if not body.strip() or not page.locator("h1").count():
            raise RuntimeError("主播主页未正常显示，无法确认开播状态，请检查主页或稍后重试")
        return "直播中" in body

    def enter_live(self, page) -> str:
        link = self._live_entry_link(page)
        if not link:
            return None
        page.goto(link, wait_until="domcontentloaded", timeout=60000)
        time.sleep(8)
        self._ensure_playing(page)
        return page.url

    def live_still_on(self, page) -> bool:
        """判断是否仍在直播。

        直播间 body 同时包含弹幕、礼物提示和推荐位，里面出现「直播已结束」等字样
        并不代表当前主播下播。只有页面已没有正在播放的视频，且出现下播文案时
        才判定结束，避免弹幕误伤把正在进行的录制停掉。
        """
        try:
            state = page.wait_for_function(
                """() => {
                    const v = document.querySelector('video');
                    const playing = !!(v && !v.paused && !v.ended && v.readyState > 2);
                    return {playing, body: !playing && document.body ? document.body.innerText : ''};
                }""",
                timeout=10000,
            ).json_value()
        except Exception:
            return True  # 读不到就继续，避免误停
        body = state.get("body") or ""
        return state["playing"] or not any(kw in body for kw in self.LIVE_END_KEYWORDS)

    def _ensure_playing(self, page):
        """确保直播间视频在播放且声音开启。"""
        try:
            page.wait_for_function(
                """() => {
                    const v = document.querySelector('video');
                    if (v) { v.muted = false; const pr = v.play(); if (pr) pr.catch(()=>{}); }
                    return true;
                }""",
                timeout=10000,
            )
        except Exception:
            pass
