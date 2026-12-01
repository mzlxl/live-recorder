# -*- coding: utf-8 -*-
"""对比本地 sherpa-onnx SenseVoice int8 与硅基流动云端的效率和准确率。"""
import difflib
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import sherpa_onnx

import config
from app.recorder import detect_ffmpeg
from app.siliconflow import transcribe_file

AUDIO = os.environ.get("COMPARE_AUDIO", "/opt/recorder/storage/recordings/task2_20261201_233840.m4a")
MODEL_DIR = os.environ.get("RECORDER_SENSEVOICE_DIR", "/models/sensevoice")


def normalize(text):
    text = re.sub(r"<\|[^|]+\|>", "", text or "")
    text = re.sub(r"[\s，。！？、,!?.；;：:\"'“”‘’😊😀😂🎉]", "", text)
    return text.lower()


def local_transcribe(path):
    model = Path(MODEL_DIR)
    recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=str(model / "model.int8.onnx"),
        tokens=str(model / "tokens.txt"),
        num_threads=2, language="zh", use_itn=True, debug=False,
    )
    # 转 16k 单声道 PCM
    pcm_path = "/tmp/compare_asr.pcm"
    subprocess.run([detect_ffmpeg(), "-y", "-v", "error", "-i", path,
                    "-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", pcm_path],
                   check=True, capture_output=True)
    samples = np.fromfile(pcm_path, dtype="<i2").astype(np.float32) / 32768
    t0 = time.perf_counter()
    text = ""
    block = 16000 * 30
    for i in range(0, len(samples), block):
        stream = recognizer.create_stream()
        stream.accept_waveform(16000, samples[i:i + block])
        recognizer.decode_stream(stream)
        text += (stream.result.text or "")
    elapsed = time.perf_counter() - t0
    os.remove(pcm_path)
    return text, elapsed


def cloud_transcribe(path):
    settings = config.siliconflow_settings()
    t0 = time.perf_counter()
    text = transcribe_file(path, settings, timeout=300)
    elapsed = time.perf_counter() - t0
    return text, elapsed


def main():
    if not os.path.isfile(AUDIO):
        print("FAIL: 音频不存在", AUDIO)
        return 1
    duration = 67  # 已知测试音频时长
    print(f"音频: {AUDIO}  时长: {duration}s")
    print(f"模型目录: {MODEL_DIR}")

    try:
        local_text, local_time = local_transcribe(AUDIO)
        print(f"\n[本地 sherpa-onnx SenseVoice int8]")
        print(f"  耗时: {local_time:.2f}s  RTF: {local_time/duration:.4f}  倍数: {duration/local_time:.1f}x")
        print(f"  文本: {local_text[:120].encode('gbk','replace').decode('gbk')}")
    except Exception as e:
        print("本地转录失败:", e)
        local_text, local_time = "", 0

    try:
        cloud_text, cloud_time = cloud_transcribe(AUDIO)
        print(f"\n[硅基流动云端 SenseVoiceSmall]")
        print(f"  耗时: {cloud_time:.2f}s  RTF: {cloud_time/duration:.4f}  倍数: {duration/cloud_time:.1f}x")
        print(f"  文本: {cloud_text[:120].encode('gbk','replace').decode('gbk')}")
    except Exception as e:
        print("云端转录失败:", e)
        cloud_text, cloud_time = "", 0

    a, b = normalize(local_text), normalize(cloud_text)
    ratio = difflib.SequenceMatcher(None, a, b).ratio() if a and b else 0
    print(f"\n[对比]")
    print(f"  字符数: 本地={len(a)} 云端={len(b)}")
    print(f"  文本相似度: {ratio:.2%}  (仅作参考，非严格 CER)")
    if local_time and cloud_time:
        print(f"  速度比: 云端 {cloud_time/local_time:.2f}x 本地耗时 (云端{'更快' if cloud_time<local_time else '更慢'})")
    print("COMPARE_DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
