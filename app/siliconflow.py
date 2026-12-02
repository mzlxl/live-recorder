# -*- coding: utf-8 -*-
"""硅基流动云端转录：按分片调用 OpenAI 兼容转录接口，无时间戳时按字数估算。

云端 /v1/audio/transcriptions 返回 {text, language, usage}，不含句级时间戳。
本模块把每段文本按字数比例分配到分片时长内，并叠加分片起始偏移，
生成与本地后端一致的 paragraphs 结构 [[{start,end,text}]]，
使逐句回听与知识库索引无需改动。
"""
import json
import logging
import os
import re
import subprocess
import tempfile

import config
from app import db
from app.recorder import detect_ffmpeg
from app.transcription import simplified_text

# 句子切分：中文标点优先，按标点断句后按字数分配时长
_SENTENCE_END = re.compile(r"[。！？!?；;]+")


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
    span = max(duration, len(sentences) * 0.2)
    groups = []
    group = []
    length = 0
    for index, sentence in enumerate(sentences):
        seg_start = start + span * sum(weights[:index]) / total
        seg_end = start + span * sum(weights[:index + 1]) / total
        if seg_end <= seg_start:
            seg_end = seg_start + 0.2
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


def transcribe_file(path, settings, timeout=300):
    """调用硅基流动转录单个音频文件，返回识别文本。"""
    import urllib.error
    import urllib.request
    import uuid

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
        body = head + file_head + fh.read() + tail
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Authorization": "Bearer " + settings["api_key"],
                 "Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:300]
        raise RuntimeError(f"硅基流动转录失败（HTTP {exc.code}）：{detail}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"连接硅基流动失败：{exc.reason}") from exc
    text = payload.get("text")
    if not isinstance(text, str):
        raise RuntimeError("硅基流动未返回有效文本")
    return text


def _slice_part(file_path, offset, duration, target):
    """切出单个分片：优先 stream copy，失败时降级为 AAC 重编码。"""
    ffmpeg = detect_ffmpeg() or "ffmpeg"
    commands = [
        [ffmpeg, "-y", "-v", "error", "-nostdin", "-ss", str(offset), "-i", file_path,
         "-t", str(duration), "-c", "copy", "-avoid_negative_ts", "make_zero", target],
        [ffmpeg, "-y", "-v", "error", "-nostdin", "-ss", str(offset), "-i", file_path,
         "-t", str(duration), "-vn", "-c:a", "aac", "-b:a", "128k", target],
    ]
    errors = []
    for cmd in commands:
        result = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=300)
        if result.returncode == 0 and os.path.isfile(target) and os.path.getsize(target) > 0:
            return os.path.getsize(target)
        errors.append((result.stderr or "").strip()[-200:])
    raise ValueError("音频分片失败：" + " / ".join(errors))


def recognize(rec_id, stopping, check=None):
    """逐分片转录并写入 SQLite 断点。"""
    record = db.get_recording(rec_id)
    if not record:
        raise ValueError("录音记录不存在")
    settings = config.siliconflow_settings()
    if not settings["api_key"]:
        raise ValueError("未配置硅基流动 API Key：请设置 RECORDER_SILICONFLOW_API_KEY 或 .model-settings.json 的 api_key")

    parts = db.list_parts(rec_id)
    state = db.get_transcript(rec_id)
    result = json.loads(state["paragraphs"] or "[]")
    processed = float(state["processed"] or 0)
    total_duration = float(record["duration"] or 0)

    # 临时目录放在有明确写权限的 storage 下（部分容器 /tmp 挂载受限）
    temp_root = os.path.join(os.path.dirname(db.DB_PATH), "sf-temp")
    os.makedirs(temp_root, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="recorder-sf-", dir=temp_root) as tmp:
        for index, part in enumerate(parts):
            offset = float(part["start_offset"] or 0)
            duration = float(part["duration"] or 0)
            if offset + duration <= processed:
                continue
            if stopping.is_set():
                raise InterruptedError
            if check:
                check()
            src = part["file_path"]
            if not os.path.isfile(src) or os.path.getsize(src) == 0:
                # 分片文件缺失时从整体文件现切
                if not record.get("file_path") or not os.path.isfile(record["file_path"]):
                    raise ValueError(f"第 {index + 1} 个分片及整体录音均不可用")
                src = os.path.join(tmp, f"part_{index}.m4a")
                _slice_part(record["file_path"], offset, duration, src)
            text = transcribe_file(src, settings)
            result.extend(_timed_paragraphs(text, offset, duration))
            processed = offset + duration
            payload = json.dumps(result, ensure_ascii=False)
            if not db.checkpoint(rec_id, processed, payload):
                raise InterruptedError

    # 没有分片表的历史录音：按配置时长内存切片（必须有自己的临时目录作用域）
    if not parts:
        path = record.get("file_path")
        if not path or not os.path.isfile(path):
            raise ValueError("录音文件缺失，请还原文件后重试")
        with tempfile.TemporaryDirectory(prefix="recorder-sf-", dir=temp_root) as tmp:
            offset = processed
            while offset < total_duration:
                if stopping.is_set():
                    raise InterruptedError
                if check:
                    check()
                duration = min(config.PART_SECONDS, total_duration - offset)
                chunk = os.path.join(tmp, f"chunk_{int(offset)}.m4a")
                _slice_part(path, offset, duration, chunk)
                text = transcribe_file(chunk, settings)
                result.extend(_timed_paragraphs(text, offset, duration))
                offset += duration
                processed = offset
                payload = json.dumps(result, ensure_ascii=False)
                if not db.checkpoint(rec_id, processed, payload):
                    raise InterruptedError

    payload = json.dumps(result, ensure_ascii=False)
    db.set_transcript_result(rec_id, "completed", payload)
    return result
