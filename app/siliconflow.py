# -*- coding: utf-8 -*-
"""云端转写共用分片和断点，无时间戳时按字数估算。

云端 /v1/audio/transcriptions 返回 {text, language, usage}，不含句级时间戳。
本模块把每段文本按字数比例分配到分片时长内，并叠加分片起始偏移，
生成与本地后端一致的 paragraphs 结构 [[{start,end,text}]]，
使逐句回听与知识库索引无需改动。
"""
import base64
import json
import math
import os
import re
import ssl
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from http.client import HTTPException

import config
from app import db
from app.recorder import detect_ffmpeg
from app.transcription import ENGINE_LABELS, paragraphs, simplified_text

# 句子切分：中文标点优先，按标点断句后按字数分配时长
_SENTENCE_END = re.compile(r"[。！？!?；;]+")
UPLOAD_SECONDS = 300
UPLOAD_BYTES = 50_000_000
GROQ_UPLOAD_BYTES = 25_000_000
CLOUDFLARE_UPLOAD_SECONDS = 60


def _split_sentences(text):
    text = (text or "").strip()
    if not text:
        return []
    parts = [p.strip() for p in _SENTENCE_END.split(text) if p.strip()]
    # 标点已丢失时按长度兜底切开，保证逐句回听粒度
    result = []
    for part in parts:
        while len(part) > 60:
            cut = part.rfind("，", 0, 60)
            cut = cut + 1 if cut > 20 else 60
            result.append(part[:cut])
            part = part[cut:]
        if part:
            result.append(part)
    return result


def _timed_paragraphs(text, start, duration):
    """把一段文本按字数比例映射到 [start, start+duration]，生成段落列表。"""
    sentences = [s for s in _split_sentences(text)
                 if re.search(r"[\u4e00-\u9fffA-Za-z0-9]", s)]
    if not sentences:
        return []
    weights = [len(s) for s in sentences]
    total = sum(weights) or 1
    groups = []
    group = []
    length = 0
    used = 0
    for sentence, weight in zip(sentences, weights):
        seg_start = start + duration * used / total
        used += weight
        seg_end = start + duration * used / total
        entry = {"start": round(seg_start, 3), "end": round(seg_end, 3),
                 "text": simplified_text(sentence)}
        if group and (entry["start"] - group[-1]["end"] >= 2 or length + len(entry["text"]) > 160 or len(group) >= 5):
            groups.append(group)
            group, length = [], 0
        group.append(entry)
        length += len(entry["text"])
    if group:
        groups.append(group)
    return groups


def transcribe_file(path, settings, timeout=75, check=None, retry=True):
    """调用 OpenAI 兼容转写接口，返回识别文本。"""
    label = settings.get("label", "硅基流动")
    max_bytes = settings.get("upload_bytes", UPLOAD_BYTES)
    url = settings["base_url"].rstrip("/") + "/audio/transcriptions"
    boundary = "----recorder" + uuid.uuid4().hex
    filename = os.path.basename(path)

    def field(name, value):
        return (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n{value}\r\n").encode("utf-8")

    head = field("model", settings["model"])
    file_head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; "
                 f"filename=\"{filename}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode("utf-8")
    tail = f"\r\n--{boundary}--\r\n".encode("utf-8")
    with open(path, "rb") as fh:
        if os.fstat(fh.fileno()).st_size + len(head) + len(file_head) + len(tail) >= max_bytes:
            raise ValueError(f"{label}单次上传必须小于 {max_bytes // 1_000_000} MB")
        body = head + file_head + fh.read() + tail
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Authorization": "Bearer " + settings["api_key"],
                 "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    return _request_transcript(request, label, settings["api_key"], _response_text,
                               timeout, check, retry)


def _request_transcript(request, label, token, parse, timeout, check, retry):
    for delay in ((2, 4, 0) if retry else (0,)):
        if check:
            check()
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError("转写响应应为 JSON 对象")
                return parse(payload)
        except urllib.error.HTTPError as exc:
            with exc:
                detail = exc.read(300).decode("utf-8", "replace").replace(token, "[已隐藏]")
            if not delay or exc.code not in (429, 500, 502, 503, 504):
                raise RuntimeError(f"{label}转写失败（HTTP {exc.code}）：{detail}") from exc
        except (urllib.error.URLError, ssl.SSLEOFError, ConnectionError, TimeoutError, HTTPException) as exc:
            reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
            if not delay or isinstance(reason, ssl.SSLCertVerificationError):
                raise RuntimeError(f"连接{label}失败：{reason}") from exc
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            if not delay:
                raise RuntimeError(f"{label}未返回有效文本") from exc
        time.sleep(delay)


def _response_text(result):
    value = result["text"]
    if not isinstance(value, str):
        raise ValueError("响应缺少转写文本")
    return value


def _transcribe_cloudflare(path, settings, check, retry):
    with open(path, "rb") as audio:
        encoded = base64.b64encode(audio.read()).decode("ascii")
    token = settings["api_key"]
    body = json.dumps({"audio": encoded, "language": "zh", "task": "transcribe"}).encode("utf-8")
    headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}

    def parse(payload):
        if payload.get("success") is not True:
            raise ValueError("Cloudflare 转写未成功")
        result = payload["result"]
        return _response_text(result), result.get("segments")

    request = urllib.request.Request(settings["url"], data=body, headers=headers, method="POST")
    return _request_transcript(request, ENGINE_LABELS["cloudflare"], token, parse, 75, check, retry)


def _cloudflare_paragraphs(text, segments, offset, span):
    if not isinstance(segments, list) or not segments:
        return _timed_paragraphs(text, offset, span)
    timed = []
    try:
        for segment in segments:
            start, end = float(segment["start"]), float(segment["end"])
            line = _response_text(segment)
            if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end and start < span):
                raise ValueError("时间戳超出音频分片")
            if line.strip():
                timed.append({"start": round(offset + start, 3), "end": round(offset + min(end, span), 3),
                              "text": line})
    except (KeyError, ValueError, TypeError):
        return _timed_paragraphs(text, offset, span)
    return paragraphs(timed) if timed else _timed_paragraphs(text, offset, span)


def _slice_part(file_path, offset, duration, target):
    """只压缩上传副本，避免大文件上传和高码率超限。"""
    ffmpeg = detect_ffmpeg() or "ffmpeg"
    codec = "libmp3lame" if target.endswith(".mp3") else "aac"
    cmd = [ffmpeg, "-y", "-v", "error", "-nostdin", "-ss", str(offset), "-i", file_path,
           "-t", str(duration), "-map", "0:a:0", "-c:a", codec, "-ac", "1", "-ar", "16000",
           "-b:a", "64k", target]
    result = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=75)
    if result.returncode or not os.path.isfile(target) or not os.path.getsize(target):
        raise ValueError("音频分片失败：" + result.stderr.strip()[-200:])


def _recognize_ranges(ranges, state, stopping, check, checkpoint, retry, provider):
    providers = {"siliconflow": config.siliconflow_settings, "groq": config.groq_settings,
                 "cloudflare": config.cloudflare_asr_settings}
    settings = providers[provider]()
    if provider == "groq":
        settings = {**settings, "label": "Groq", "upload_bytes": GROQ_UPLOAD_BYTES}
    if not settings["api_key"]:
        raise ValueError(f"未完整配置 {ENGINE_LABELS[provider]} 凭据")
    cloudflare = provider == "cloudflare"
    max_seconds = CLOUDFLARE_UPLOAD_SECONDS if cloudflare else UPLOAD_SECONDS
    max_file_bytes = min(UPLOAD_BYTES, settings.get("upload_bytes", UPLOAD_BYTES) - 4096)
    result = json.loads(state["paragraphs"] or "[]")
    processed = float(state["processed"] or 0)

    def keep_running():
        if stopping.is_set():
            raise InterruptedError
        if check:
            check()

    temp_root = os.path.join(os.path.dirname(db.DB_PATH), "sf-temp")
    os.makedirs(temp_root, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="recorder-sf-", dir=temp_root) as tmp:
        for path, source_offset, start, duration in ranges:
            end = start + duration
            offset = max(start, processed)
            while offset < end:
                keep_running()
                if not path or not os.path.isfile(path) or not os.path.getsize(path):
                    raise ValueError("录音文件缺失或为空，请还原文件后重试")
                span = min(max_seconds, end - offset)
                chunk = path
                if (cloudflare or source_offset is not None or offset != start or span < duration
                        or os.path.getsize(path) >= max_file_bytes):
                    chunk = os.path.join(tmp, "chunk.mp3" if cloudflare else "chunk.m4a")
                    _slice_part(path, (source_offset or 0) + (offset - start), span, chunk)
                if cloudflare:
                    text, segments = _transcribe_cloudflare(chunk, settings, keep_running, retry)
                    chunk_paragraphs = _cloudflare_paragraphs(text, segments, offset, span)
                else:
                    text = transcribe_file(chunk, settings, check=keep_running, retry=retry)
                    chunk_paragraphs = _timed_paragraphs(text, offset, span)
                keep_running()
                result.extend(chunk_paragraphs)
                offset = processed = min(offset + span, end)
                if not checkpoint(processed, json.dumps(result, ensure_ascii=False)):
                    raise InterruptedError
    return result


def recognize_part(job, stopping, check=None, retry=True, provider="siliconflow"):
    rec_id, index, attempt = job["recording_id"], job["part_index"], job["attempt"]
    ranges = [(job["part_path"], None, 0, float(job["part_duration"]))]
    return _recognize_ranges(ranges, job, stopping, check,
                             lambda progress, payload: db.checkpoint_part(rec_id, index, progress, payload, attempt),
                             retry, provider)


def recognize(rec_id, stopping, check=None, attempt=None, retry=True, provider="siliconflow"):
    """逐分片转录并写入 SQLite 断点，兼容没有录音分段的历史数据。"""
    record = db.get_recording(rec_id)
    if not record:
        raise ValueError("录音记录不存在")
    parts = db.list_parts(rec_id)
    ranges = []
    for part in parts:
        path = part["file_path"]
        offset = float(part["start_offset"] or 0)
        available = path and os.path.isfile(path) and os.path.getsize(path) > 0
        ranges.append((path if available else record["file_path"], None if available else offset,
                       offset, float(part["duration"] or 0)))
    if not ranges:
        ranges.append((record["file_path"], None, 0, float(record["duration"] or 0)))
    result = _recognize_ranges(ranges, db.get_transcript(rec_id), stopping, check,
                               lambda progress, payload: db.checkpoint(rec_id, progress, payload, attempt), retry, provider)
    db.set_transcript_result(rec_id, "completed", json.dumps(result, ensure_ascii=False), attempt=attempt)
    return result
