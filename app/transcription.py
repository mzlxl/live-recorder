"""本地 Whisper 单工作线程。SQLite 保存队列及结果，服务重启后重新处理未完成项。"""
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from opencc import OpenCC

import config
from app import db, executor, worker
from app.recorder import detect_ffmpeg


# 两种推理后端共用字典。历史文稿在 API 读取时使用同一转换。
simplified_text = OpenCC("t2s").convert


def paragraphs(segments):
    """按词时间戳和句末标点断句，无标点时保留 Whisper 的分段边界。"""
    result = []
    group = []
    length = 0
    for segment in segments:
        words = segment.get("words") or [
            {"word": segment["text"], "start": segment["start"], "end": segment["end"]}
        ]
        sentence = ""
        for index, word in enumerate(words):
            if not sentence:
                start = word["start"]
            sentence += word["word"]
            if index + 1 < len(words) and not re.search(r"[。！？.!?][”’\"]?$", sentence.rstrip()):
                continue
            text = simplified_text(sentence.strip())
            sentence = ""
            if not text:
                continue
            if group and (start - group[-1]["end"] >= 2 or length + len(text) > 160 or len(group) >= 5):
                result.append(group)
                group, length = [], 0
            group.append({"start": start, "end": word["end"], "text": text})
            length += len(text)
    if group:
        result.append(group)
    return result


def recognize(path, stopping, check=None):
    path = Path(path or "")
    if not path.is_file():
        raise ValueError("录音文件缺失，请还原文件后重试")
    command = os.environ.get("RECORDER_WHISPER") or "whisper"
    path_env = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
    whisper = shutil.which(command, path=path_env)
    if not whisper:
        raise ValueError("未找到 Whisper。请安装 openai-whisper 或配置 RECORDER_WHISPER 后重试")
    with tempfile.TemporaryDirectory(prefix="recorder-asr-") as directory:
        command = [whisper, str(path.resolve()), "--output_dir", directory, "--output_format", "json",
                   "--model", os.environ.get("RECORDER_WHISPER_MODEL") or "small",
                   "--language", "zh", "--word_timestamps", "True", "--verbose", "False",
                   "--fp16", "False", "--threads", "2"]
        env = os.environ.copy()
        ffmpeg = detect_ffmpeg()
        if ffmpeg:
            env["PATH"] = str(Path(ffmpeg).parent) + os.pathsep + env.get("PATH", "")
        with tempfile.TemporaryFile() as log, subprocess.Popen(
            command, stdout=subprocess.DEVNULL, stderr=log, env=env
        ) as proc:
            while proc.poll() is None:
                try:
                    if stopping.wait(0.5):
                        raise InterruptedError
                    if check:
                        check()
                except Exception:
                    proc.kill()
                    proc.wait()
                    raise
            if proc.returncode:
                log.seek(max(0, log.tell() - 600))
                raise ValueError("Whisper 执行失败：" + log.read().decode("utf-8", "replace").strip())
        output = Path(directory, path.stem + ".json")
        if not output.is_file():
            raise ValueError("Whisper 未生成文稿，请检查录音能否播放、模型是否完整后重试")
        return paragraphs(json.loads(output.read_text(encoding="utf-8"))["segments"])


def process(job, model_file, stopping, backend="whisper_cpp"):
    rec_id = job["recording_id"]
    part_index = job.get("part_index")
    part_path = job.get("part_path")
    attempt = job["attempt"]
    start = last_progress = time.monotonic()
    next_check = start
    processed = job["processed"]
    job_duration = float(job.get("part_duration") or job["duration"] or 0)
    deadline = start + min(86400, max(1800, job_duration * 4))

    def progress_value():
        if part_index is not None:
            row = db.get_part_transcript(rec_id, part_index)
            return float(row["processed"]) if row else processed
        return db.get_transcript(rec_id)["processed"]

    def check():
        nonlocal next_check, processed, last_progress
        now = time.monotonic()
        if now < next_check:
            return
        next_check = now + 15
        if not db.heartbeat(attempt):
            raise InterruptedError
        if now >= deadline:
            raise TimeoutError("转写超过本次处理时限")
        if model_file:
            progress = progress_value()
            if progress != processed:
                processed, last_progress = progress, now
            elif now - last_progress >= 1200:
                raise TimeoutError("转写连续 20 分钟没有新进度")

    def finish(status, paragraphs=None, error=""):
        if part_index is None:
            db.set_transcript_result(rec_id, status, paragraphs, error, attempt=attempt)
        else:
            db.set_part_transcript_result(rec_id, part_index, status, paragraphs, error, attempt=attempt)

    try:
        if part_index is not None and backend == "siliconflow":
            from app import siliconflow
            settings = config.siliconflow_settings()
            if not settings["api_key"]:
                raise ValueError("未配置硅基流动 API Key：请设置 RECORDER_SILICONFLOW_API_KEY 或 .model-settings.json 的 api_key")
            text = siliconflow.transcribe_file(part_path, settings)
            result = siliconflow._timed_paragraphs(text, 0, job_duration)
            payload = json.dumps(result, ensure_ascii=False)
            db.checkpoint_part(rec_id, part_index, job_duration, payload, attempt=attempt)
            finish("completed", payload)
        elif part_index is not None and model_file:
            module = "app.sensevoice" if backend == "sensevoice" else "app.whisper_cpp"
            command = [sys.executable, "-m", module, db.DB_PATH, str(rec_id), model_file,
                       str(attempt), str(part_index), part_path]
            with subprocess.Popen(command, cwd=config.BASE_DIR) as proc:
                try:
                    while proc.poll() is None:
                        if stopping.wait(0.25):
                            raise InterruptedError
                        check()
                except Exception:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                    raise
                if proc.returncode:
                    label = "SenseVoice" if backend == "sensevoice" else "量化"
                    raise RuntimeError(f"{label}转写进程异常退出（{proc.returncode}），请检查内存和模型后重试")
        elif backend == "siliconflow":
            from app import siliconflow
            siliconflow.recognize(rec_id, stopping, check)
        elif model_file:
            # 原生推理异常只结束子进程；SQLite 事务保留最后一个完整块。
            module = "app.sensevoice" if backend == "sensevoice" else "app.whisper_cpp"
            command = [sys.executable, "-m", module, db.DB_PATH, str(rec_id), model_file, str(attempt)]
            with subprocess.Popen(command, cwd=config.BASE_DIR) as proc:
                try:
                    while proc.poll() is None:
                        if stopping.wait(0.25) or executor.recording_requested.is_set():
                            raise InterruptedError
                        check()
                except Exception:
                    if proc.poll() is None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                    raise
                if proc.returncode:
                    label = "SenseVoice" if backend == "sensevoice" else "量化"
                    raise RuntimeError(f"{label}转写进程异常退出（{proc.returncode}），请检查内存和模型后重试")
        else:
            result = recognize(part_path or job["file_path"], stopping, check)
            payload = json.dumps(result, ensure_ascii=False)
            if part_index is not None:
                db.checkpoint_part(rec_id, part_index, job_duration, payload, attempt=attempt)
            finish("completed", payload)
    except InterruptedError:
        finish("queued")
    except Exception as exc:
        logging.exception("录音 %s 转写失败", rec_id)
        finish("failed", error=str(exc))


def current_engine():
    """全局转录引擎：siliconflow（默认）或 local。"""
    try:
        engine = db.get_setting("transcription_engine", "siliconflow")
    except Exception:
        engine = "siliconflow"
    return engine if engine in ("siliconflow", "local") else "siliconflow"


def dispatch(stopping):
    """执行一次转写检查与处理（由统一调度器调用，不自行循环）。"""
    engine = current_engine()
    backend, model_file = config.transcript_backend()
    if engine == "siliconflow":
        job = db.claim_transcript(engine)
        if job:
            process(job, None, stopping, "siliconflow")
    elif backend != "desktop":
        if executor.low_memory_slot.acquire(timeout=0.5):
            try:
                if not executor.recording_requested.is_set():
                    job = db.claim_transcript(engine)
                    if job:
                        process(job, model_file, stopping, backend)
            finally:
                executor.low_memory_slot.release()
                worker.wake_save()
    else:
        job = db.claim_transcript(engine)
        if job:
            process(job, model_file, stopping)


def start():
    db.recover_transcripts()
