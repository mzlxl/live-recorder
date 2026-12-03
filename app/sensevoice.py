"""SenseVoice int8 ONNX 按块解码，CPU 推理。仅启用轻量模式时加载依赖。"""
import json
import logging
import subprocess
import sys
from pathlib import Path

from app.recorder import detect_ffmpeg

SAMPLE_RATE = 16000
BLOCK_SECONDS = 30
MODEL_FILE = "model.int8.onnx"
TOKENS_FILE = "tokens.txt"


def _words(result, start_time, duration):
    """把 SenseVoice 的 token 时间戳转换成断句函数需要的词边界。"""
    raw_tokens = [str(token) for token in (getattr(result, "tokens", []) or [])]
    raw_stamps = list(getattr(result, "timestamps", []) or [])
    pairs = [
        (token, raw_stamps[index] if index < len(raw_stamps) else None)
        for index, token in enumerate(raw_tokens)
        if not token.startswith("<|")
    ]
    if not pairs:
        text = (getattr(result, "text", "") or "").strip()
        if not text:
            return []
        pairs = [(text, None)]
    estimated = [duration * index / len(pairs) for index in range(len(pairs))]
    words = []
    for index, (token, stamp) in enumerate(pairs):
        start = start_time + (float(stamp) if stamp is not None else estimated[index])
        next_stamp = pairs[index + 1][1] if index + 1 < len(pairs) else None
        end = start_time + (float(next_stamp) if next_stamp is not None else duration)
        if end <= start:
            end = min(start_time + duration, start + 0.05)
        words.append({"word": token, "start": round(start, 3), "end": round(end, 3)})
    return words


def decode(path, model_dir, processed):
    import numpy as np
    import sherpa_onnx

    directory = Path(model_dir)
    model = directory / MODEL_FILE
    tokens = directory / TOKENS_FILE
    if not model.is_file() or not tokens.is_file():
        raise ValueError("找不到 SenseVoice 模型，请检查 RECORDER_SENSEVOICE_DIR")
    if not Path(path or "").is_file():
        raise ValueError("录音文件缺失，请还原文件后重试")

    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model.resolve()), tokens=str(tokens.resolve()),
        num_threads=2, language="zh", use_itn=True, debug=False,
    )
    cmd = [detect_ffmpeg() or "ffmpeg", "-v", "error", "-nostdin", "-threads", "1",
           "-ss", str(processed), "-i", path, "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
           "-f", "s16le", "pipe:1"]
    block = SAMPLE_RATE * BLOCK_SECONDS * 2
    carry = b""
    with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
        try:
            while True:
                data = carry + proc.stdout.read(block - len(carry))
                if not data:
                    break
                samples = np.frombuffer(data, dtype="<i2")
                cut = len(samples)
                if len(data) == block:
                    # 在块尾两秒内选择能量最低的 20ms 间隔，尽量在停顿处切分。
                    tail = samples[-2 * SAMPLE_RATE:].astype(np.float32).reshape(-1, 320)
                    cut -= len(tail.ravel()) - int(np.square(tail).mean(axis=1).argmin()) * 320
                carry = data[cut * 2:]
                pcm = samples[:cut].astype(np.float32) / 32768
                duration = cut / SAMPLE_RATE
                segments = []
                if np.max(np.abs(pcm)) > 1 / 32768:
                    stream = recognizer.create_stream()
                    stream.accept_waveform(SAMPLE_RATE, pcm)
                    recognizer.decode_stream(stream)
                    words = _words(stream.result, processed, duration)
                    if words:
                        segments.append({"words": words})
                processed = round(processed + duration, 6)
                yield segments, processed
            if proc.wait():
                raise ValueError("音频解码失败，请检查文件是否完整")
        finally:
            if proc.poll() is None:
                proc.kill()


def recognize(db_path, rec_id, model_dir, attempt=None, part_index=None, part_path=None):
    from app import db
    from app.transcription import paragraphs

    db.DB_PATH = db_path
    is_part = part_index is not None
    if is_part:
        state = db.get_part_transcript(rec_id, part_index)
        if not state:
            return
        source = part_path
        checkpoint = lambda processed, payload: db.checkpoint_part(
            rec_id, part_index, processed, payload, attempt=attempt)
        finish = lambda status, payload=None, error="": db.set_part_transcript_result(
            rec_id, part_index, status, payload, error, attempt=attempt)
    else:
        state = db.get_transcript(rec_id)
        source = (db.get_recording(rec_id) or {}).get("file_path")
        checkpoint = lambda processed, payload: db.checkpoint(rec_id, processed, payload, attempt=attempt)
        finish = lambda status, payload=None, error="": db.set_transcript_result(
            rec_id, status, payload, error, attempt=attempt)
    result = json.loads(state["paragraphs"] or "[]")
    try:
        for segments, processed in decode(source, model_dir, state["processed"]):
            result.extend(paragraphs(segments))
            if not checkpoint(processed, json.dumps(result, ensure_ascii=False)):
                return
        finish("completed", json.dumps(result, ensure_ascii=False))
    except ModuleNotFoundError as exc:
        finish("failed", error=f"轻量转写缺少 {exc.name}，请安装 sherpa-onnx 后重试")
    except Exception as exc:
        logging.exception("录音 %s SenseVoice 转写失败", rec_id)
        finish("failed", error=str(exc))


if __name__ == "__main__":
    recognize(sys.argv[1], int(sys.argv[2]), sys.argv[3], int(sys.argv[4]) if len(sys.argv) > 4 else None,
              int(sys.argv[5]) if len(sys.argv) > 5 else None, sys.argv[6] if len(sys.argv) > 6 else None)
