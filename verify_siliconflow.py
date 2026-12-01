# -*- coding: utf-8 -*-
"""验证硅基流动云端转录链路：分片生成 → 逐片转录 → 时间戳估算 → 断点落库。"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

import config
from app import db, executor, siliconflow, transcription
from app.recorder import detect_ffmpeg as config_detect_ffmpeg

SOURCE = Path("web/studies/native/excerpt.mp3")


def main():
    tmp = tempfile.mkdtemp(prefix="recorder-sf-verify-")
    try:
        config.STORAGE_DIR = tmp
        db.DB_PATH = os.path.join(tmp, "test.db")
        db.init_db()
        settings = config.siliconflow_settings()
        if not settings["api_key"]:
            print("FAIL: 未配置 API Key")
            return 1
        print(f"API: {settings['base_url']}  model={settings['model']}")

        db.create_task("验证任务", "https://example.com")
        rec_id = db.create_recording(1)
        # 把测试音频转成真正的 m4a(AAC) 作为整体录音，模拟生产产物
        audio_path = os.path.join(tmp, "verify_audio.m4a")
        ffmpeg = config_detect_ffmpeg()
        subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(SOURCE),
                        "-c:a", "aac", "-b:a", "192k", audio_path], check=True, capture_output=True)
        duration = 15
        size = os.path.getsize(audio_path)
        db.finish_recording(rec_id, audio_path, duration, size, status="completed")

        # 生成分片（用 12 秒分片验证多片拼接逻辑）
        old_part = config.PART_SECONDS
        config.PART_SECONDS = 7
        try:
            executor._build_parts(rec_id, audio_path, duration)
        finally:
            config.PART_SECONDS = old_part
        parts = db.list_parts(rec_id)
        print(f"分片数: {len(parts)}  offsets={[p['start_offset'] for p in parts]}")
        if len(parts) < 2:
            print("FAIL: 分片数不足")
            return 1

        # 模拟后台领取任务（把 transcript 置为 running 并建立 attempt）
        with db._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = db.begin_attempt(conn, rec_id, "transcript")
            conn.execute("UPDATE transcripts SET status='running' WHERE recording_id=?", (rec_id,))

        # 云端转录
        stopping = threading.Event()
        result = siliconflow.recognize(rec_id, stopping)
        state = db.get_transcript(rec_id)
        print(f"转录状态: {state['status']}  段落数: {len(result)}")
        if state["status"] != "completed":
            print("FAIL: 转录未完成  错误:", state["error"])
            return 1
        total_chars = sum(len(s["text"]) for g in result for s in g)
        print("字符数:", total_chars)
        preview = "".join(s["text"] for g in result for s in g)[:80]
        print("文稿预览:", preview.encode("gbk", "replace").decode("gbk"))
        first = result[0][0]
        last = result[-1][-1]
        print(f"时间戳范围: {first['start']:.2f} → {last['end']:.2f}")
        if total_chars < 10:
            print("FAIL: 文稿内容过少")
            return 1
        if first["start"] < 0 or last["end"] <= first["start"]:
            print("FAIL: 时间戳无效")
            return 1
        if last["end"] > duration + 2:
            print("FAIL: 时间戳超出音频时长")
            return 1
        print("ALL_OK")
        return 0
    finally:
        import gc
        gc.collect()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
