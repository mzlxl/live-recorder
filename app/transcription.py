"""单线程调度云端与本地转写，沿用 SQLite 队列和断点。"""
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


CLOUD_ENGINES = ("siliconflow", "groq", "cloudflare")
ENGINE_LABELS = {"siliconflow": "硅基流动", "local": "自研本地", "groq": "Groq",
                 "cloudflare": "Cloudflare Whisper"}
_pending_fallback = None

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


def recognize(path, stopping, check=None, offset=0):
    path = Path(path or "")
    if not path.is_file():
        raise ValueError("录音文件缺失，请还原文件后重试")
    command = os.environ.get("RECORDER_WHISPER") or "whisper"
    path_env = str(Path(sys.executable).parent) + os.pathsep + os.environ.get("PATH", "")
    whisper = shutil.which(command, path=path_env)
    if not whisper:
        raise ValueError("未找到 Whisper。请安装 openai-whisper 或配置 RECORDER_WHISPER 后重试")
    with tempfile.TemporaryDirectory(prefix="recorder-asr-") as directory:
        ffmpeg = detect_ffmpeg()
        if offset:
            remaining = Path(directory, "remaining.m4a")
            subprocess.run([ffmpeg or "ffmpeg", "-v", "error", "-nostdin", "-ss", str(offset),
                            "-i", str(path.resolve()), "-map", "0:a:0", "-c:a", "aac", str(remaining)],
                           check=True, timeout=75)
            path = remaining
        command = [whisper, str(path.resolve()), "--output_dir", directory, "--output_format", "json",
                   "--model", os.environ.get("RECORDER_WHISPER_MODEL") or "small",
                   "--language", "zh", "--word_timestamps", "True", "--verbose", "False",
                   "--fp16", "False", "--threads", "2"]
        env = os.environ.copy()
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
        result = paragraphs(json.loads(output.read_text(encoding="utf-8"))["segments"])
        if offset:
            for group in result:
                for sentence in group:
                    sentence["start"] += offset
                    sentence["end"] += offset
        return result


class RecordingPriority(InterruptedError):
    pass


def process(job, model_file, stopping, backend="whisper_cpp", fallback=None, primary_error=""):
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
        if stopping.is_set():
            raise InterruptedError
        if backend in CLOUD_ENGINES:
            from app import siliconflow
            if part_index is None:
                siliconflow.recognize(rec_id, stopping, check, attempt=attempt, retry=not fallback, provider=backend)
            else:
                result = siliconflow.recognize_part(job, stopping, check, retry=not fallback, provider=backend)
                finish("completed", json.dumps(result, ensure_ascii=False))
        elif model_file:
            module = "app.sensevoice" if backend == "sensevoice" else "app.whisper_cpp"
            command = [sys.executable, "-m", module, db.DB_PATH, str(rec_id), model_file, str(attempt)]
            if part_index is not None:
                command.extend((str(part_index), part_path))
            with tempfile.TemporaryFile() as log, subprocess.Popen(command, cwd=config.BASE_DIR, stderr=log) as proc:
                try:
                    while proc.poll() is None:
                        if stopping.wait(0.25):
                            raise InterruptedError
                        if part_index is None and executor.recording_requested.is_set():
                            raise RecordingPriority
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
                    log.seek(max(0, log.tell() - 1200))
                    detail = log.read().decode("utf-8", "replace").strip().splitlines()
                    raise RuntimeError(detail[-1] if detail else f"本地转写进程异常退出（{proc.returncode}）")
        else:
            result = json.loads(job["paragraphs"] or "[]") if processed else []
            if processed < job_duration:
                result.extend(recognize(part_path or job["file_path"], stopping, check, offset=processed))
            payload = json.dumps(result, ensure_ascii=False)
            if part_index is not None:
                db.checkpoint_part(rec_id, part_index, job_duration, payload, attempt=attempt)
            finish("completed", payload)
    except RecordingPriority:
        if primary_error:
            return (job, "local", primary_error)
        finish("queued")
    except InterruptedError:
        finish("queued")
    except Exception as exc:
        logging.exception("录音 %s 转写失败", rec_id)
        engine = backend if backend in CLOUD_ENGINES else "local"
        error = f"{ENGINE_LABELS[engine]}：{exc}"
        if fallback:
            return (job, fallback, error)
        finish("failed", error=f"{primary_error}；{error}" if primary_error else str(exc))


def engine_settings():
    settings = db.get_settings(("transcription_engine", "transcription_fallback"))
    engine = settings.get("transcription_engine", "siliconflow")
    if engine not in ENGINE_LABELS:
        engine = "siliconflow"
    fallback = settings.get("transcription_fallback", "local" if engine == "siliconflow" else "")
    return engine, fallback if fallback in ENGINE_LABELS and fallback != engine else ""


def _dispatch_engine(engine, stopping, fallback="", pending=None):
    backend, model_file = (engine, None) if engine in CLOUD_ENGINES else config.transcript_backend()
    needs_slot = engine == "local" and backend != "desktop"
    if needs_slot and (executor.recording_requested.is_set() or not executor.low_memory_slot.acquire(timeout=0.5)):
        return pending
    try:
        if needs_slot and executor.recording_requested.is_set():
            return pending
        if pending:
            job, _, primary_error = pending
            if not db.mark_transcript_engine(job["recording_id"], job["attempt"], engine):
                return None
            part = job.get("part_index")
            progress = (db.get_transcript(job["recording_id"]) if part is None
                        else db.get_part_transcript(job["recording_id"], part))
            if progress is None:
                return None
            job = {**job, "processed": progress["processed"], "paragraphs": progress["paragraphs"]}
        else:
            job, primary_error = db.claim_transcript(engine), ""
        if job:
            return process(job, model_file, stopping, backend, fallback, primary_error)
    finally:
        if needs_slot:
            executor.low_memory_slot.release()
            worker.wake_save()


def dispatch(stopping):
    """同一次租约内尝试备用，录制占用资源时保留待执行的备用。"""
    global _pending_fallback
    if _pending_fallback is None:
        engine, fallback = engine_settings()
        _pending_fallback = _dispatch_engine(engine, stopping, fallback)
    if _pending_fallback:
        job, engine, _ = _pending_fallback
        if db.heartbeat(job["attempt"]):
            _pending_fallback = _dispatch_engine(engine, stopping, pending=_pending_fallback)
        else:
            _pending_fallback = None


def start():
    db.recover_transcripts()
