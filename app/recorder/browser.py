# -*- coding: utf-8 -*-
"""浏览器内音频采集：无虚拟声卡时的回退方案。

通过 Web Audio API 把页面里的 <video>/<audio> 接到 MediaStreamDestination，
再用 MediaRecorder 录成 webm/opus，边录边回传分片落盘，停止后由 ffmpeg
转成 m4a(AAC)。不下载/解析直播流，完全走浏览器正常播放链路。
"""
import base64
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
import uuid

SILENT_AUDIO = "采集到的音轨全程静音"

_START_JS = """() => {
    if (window.__lrCapture) return window.__lrCapture.start();
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    if (!AudioCtx || !window.MediaRecorder) throw new Error('当前浏览器不支持 Web Audio / MediaRecorder');
    const ctx = new AudioCtx();
    const dest = ctx.createMediaStreamDestination();
    const input = ctx.createGain();
    const channels = ctx.createChannelSplitter(2);
    input.connect(dest);
    input.connect(channels);
    const meters = [0, 1].map(channel => {
        const meter = ctx.createAnalyser();
        meter.fftSize = 16384;
        channels.connect(meter, channel);
        return meter;
    });
    const samples = new Float32Array(meters[0].fftSize);
    let hasSound = false;
    let lastSoundAt = performance.now();
    let resuming = false;
    const resumeContext = () => {
        if (ctx.state !== 'suspended' || resuming) return;
        resuming = true;
        ctx.resume().catch(() => {}).finally(() => { resuming = false; });
    };
    const connected = new WeakMap();
    const elementSources = new WeakMap();
    let count = 0;
    let connectionErrors = 0;
    const connect = (el) => {
        const tracks = el.srcObject?.getAudioTracks?.() || [];
        const track = tracks.find(t => t.readyState === 'live' && t.enabled && !t.muted)
                   || tracks.find(t => t.readyState === 'live');
        const previous = connected.get(el);
        try {
            if (el.muted) el.muted = false;
            if (el.volume === 0) el.volume = 1;
            if (previous && previous.track === track) return;
            el.volume = 1;
            // 同一个元素只允许创建一次 MediaElementSource，切回普通 src 时重用它。
            let src = track ? ctx.createMediaStreamSource(new MediaStream([track])) : elementSources.get(el);
            if (!src) {
                src = ctx.createMediaElementSource(el);
                elementSources.set(el, src);
            }
            src.connect(input);
            if (!track) src.connect(ctx.destination);
            if (previous) previous.src.disconnect();
            connected.set(el, {src, track});
            count++;
        } catch (e) { connectionErrors++; }
    };
    document.querySelectorAll('video,audio').forEach(connect);
    const observer = new MutationObserver((records) => {
        for (const r of records) {
            for (const n of r.addedNodes) {
                if (n.nodeType !== 1) continue;
                if (n.matches && n.matches('video,audio')) connect(n);
                if (n.querySelectorAll) n.querySelectorAll('video,audio').forEach(connect);
            }
        }
    });
    observer.observe(document.documentElement, {childList: true, subtree: true});
    const mime = ['audio/webm;codecs=opus', 'audio/webm', 'audio/ogg;codecs=opus']
        .find(m => MediaRecorder.isTypeSupported(m)) || '';
    let pending = Promise.resolve();
    let chunkErrors = 0;
    const sendChunk = (data) => new Promise((resolve) => {
        const reader = new FileReader();
        reader.onerror = () => { chunkErrors++; resolve(); };
        reader.onload = () => {
            const value = String(reader.result || '');
            const comma = value.indexOf(',');
            // 单片失败只计数，绝不把 promise 链变成 rejected（否则后续分片永远停发）
            Promise.resolve().then(() => window.__lrChunk(value.slice(comma + 1)))
                .catch(() => { chunkErrors++; })
                .then(resolve, resolve);
        };
        reader.readAsDataURL(data);
    });
    const scan = setInterval(() => {
        document.querySelectorAll('video,audio').forEach(connect);
        resumeContext();
    }, 1200);
    const monitor = setInterval(() => {
        if (capture.rec?.state !== 'recording' || ctx.state !== 'running') return;
        // 分别检查两个声道，避免下混时相反相位互相抵消。
        const audible = meters.some(meter => {
            meter.getFloatTimeDomainData(samples);
            return samples.some(value => Math.abs(value) > 0.000032);
        });
        if (audible) {
            hasSound = true;
            lastSoundAt = performance.now();
        }
    }, 250);
    const capture = {
        ctx, observer, scan, monitor, resumeContext,
        resetSilence: () => { lastSoundAt = performance.now(); },
        signal: () => ({hasSound, silentSeconds: Math.floor((performance.now() - lastSoundAt) / 1000)}),
        drained: () => pending,
        errors: () => chunkErrors,
        connectionErrors: () => connectionErrors,
        elements: () => count,
        start() {
            if (!this.rec || this.rec.state === 'inactive') {
                this.rec = new MediaRecorder(dest.stream, mime ? {mimeType: mime} : undefined);
                this.rec.ondataavailable = (e) => {
                    if (e.data.size) {
                        pending = pending.then(() => sendChunk(e.data)).catch(() => { chunkErrors++; });
                    }
                };
                this.stopping = null;
                this.flushed = false;
                this.rec.start(1000);
            }
            resumeContext();
            if (!this.rec.mimeType) throw new Error('浏览器不支持音频录制（需要 Chromium/Edge）');
            return true;
        },
    };
    window.__lrCapture = capture;
    return capture.start();
}"""

_PAUSE_JS = """() => {
    const c = window.__lrCapture;
    if (!c) return false;
    if (c.rec.state === 'recording') c.rec.pause();
    return c.rec.state;
}"""

_RESUME_JS = """() => {
    const c = window.__lrCapture;
    if (!c) return false;
    if (c.rec.state === 'paused') c.rec.resume();
    c.resetSilence();
    c.resumeContext();
    return c.rec.state;
}"""

_STOP_JS = """(finalize) => {
    const c = window.__lrCapture;
    if (!c) return true;
    if (!c.stopping) {
        c.stopping = (async () => {
            if (c.rec.state !== 'inactive') {
                await new Promise((resolve) => {
                    c.rec.onstop = resolve;
                    c.rec.stop();
                });
            }
            try {
                await c.drained();
            } finally {
                c.flushed = true;
            }
        })();
        c.stopping.catch(() => {});
    }
    if (!finalize) return c.flushed;
    if (!c.finalizing) {
        c.finalizing = c.stopping.finally(() => {
            clearInterval(c.scan);
            clearInterval(c.monitor);
            c.observer.disconnect();
            window.__lrCapture = null;
            // 只等待录音分片回传。音频设备的关闭由浏览器异步完成。
            c.ctx.close().catch(() => {});
        });
        c.finalizing.catch(() => {});
    }
    return false;
}"""

_STATUS_JS = """() => {
    const c = window.__lrCapture;
    const media = [...document.querySelectorAll('video,audio')];
    const tracks = media.flatMap(m => m.srcObject?.getAudioTracks?.() || []);
    return {
        ...c?.signal(),
        context: c?.ctx.state ?? 'missing', recorder: c?.rec?.state ?? 'missing',
        connected: c?.elements() ?? 0, media: media.length,
        playing: media.filter(m => !m.paused && !m.ended && m.readyState >= 2).length,
        enabledUnmutedTracks: tracks.filter(t => t.readyState === 'live' && t.enabled && !t.muted).length,
        streamTracks: tracks.length, deliveryErrors: c?.errors() ?? 0,
        connectionErrors: c?.connectionErrors() ?? 0,
    };
}"""


def convert_audio(ffmpeg_bin, raw_path, out_path, timeout, heartbeat=None):
    temporary = f"{out_path}.{uuid.uuid4().hex}.m4a"
    cmd = [ffmpeg_bin, "-y", "-hide_banner", "-nostats", "-i", raw_path, "-vn",
           "-af", "volumedetect", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", temporary]
    deadline = time.monotonic() + timeout
    try:
        with subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                              text=True, errors="replace") as proc:
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("音频转码超过本次处理时限")
                    if heartbeat:
                        heartbeat()
                    try:
                        _, stderr = proc.communicate(timeout=min(15, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except Exception:
                proc.kill()
                proc.communicate()
                raise
        if proc.returncode != 0:
            raise ValueError((stderr or "ffmpeg 转码失败").strip()[-300:])
        peak = re.search(r"max_volume: ([-.0-9]+) dB", stderr)
        if peak and float(peak[1]) <= -90:
            raise ValueError(SILENT_AUDIO + "，请检查直播间声音或配置系统音频设备")
        duration = audio_duration(ffmpeg_bin, temporary, heartbeat)
        if heartbeat:
            heartbeat()
        os.replace(temporary, out_path)
        return duration
    finally:
        if os.path.exists(temporary):
            os.remove(temporary)


def audio_duration(ffmpeg_bin, path, heartbeat=None):
    command = [ffmpeg_bin, "-hide_banner", "-i", path]
    for attempt in range(2):
        if heartbeat:
            heartbeat()
        try:
            metadata = subprocess.run(command, capture_output=True, text=True, errors="replace", timeout=15)
            break
        except subprocess.TimeoutExpired:
            if attempt:
                raise
            logging.getLogger("uvicorn.error").warning("音频时长探测超时，重试同一文件：%s", path)
    clock = re.search(r"Duration: (\d+):(\d+):([\d.]+)", metadata.stderr)
    if not clock or "Audio:" not in metadata.stderr or not os.path.getsize(path):
        raise ValueError("文件缺少可读取的音频时长或音轨")
    return int(clock[1]) * 3600 + int(clock[2]) * 60 + float(clock[3])


class _NoopStdin:
    def write(self, data):
        return len(data)

    def flush(self):
        pass


class BrowserAudioCapture:
    """模拟 subprocess.Popen 的最小接口，便于复用原有录制主循环。"""

    is_browser_capture = True

    def __init__(self, page, ffmpeg_bin, out_path, raw_path=None, binding=None):
        self.page = page
        self.ffmpeg_bin = ffmpeg_bin
        self.out_path = out_path
        self.stdin = _NoopStdin()
        self.pid = -1
        self._binding = binding
        self._persistent = raw_path is not None
        if raw_path is None:
            fd, raw_path = tempfile.mkstemp(prefix="live_recorder_", suffix=".webm")
            os.close(fd)
        self.raw_path = raw_path
        self.save_heartbeat = None
        self.on_flushed = None
        self.saved_duration = None
        self._raw = open(self.raw_path, "wb")
        self._started_at = time.monotonic()
        self._done = False
        self._returncode = None
        self._error = ""
        self.failure_reason = ""
        self._chunks = 0
        self.last_chunk_at = time.monotonic()
        self._paused = False
        self._rotate_threads = []

    def wait_rotations(self, timeout=300, heartbeat=None):
        """等待所有后台段转码结束，供任务停止后的合并步骤使用。"""
        deadline = time.monotonic() + timeout
        for thread in list(self._rotate_threads):
            while thread.is_alive():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                if heartbeat:
                    heartbeat()
                thread.join(timeout=min(15, remaining))

    def _on_chunk(self, _source, data_b64):
        if not data_b64 or self._raw.closed:
            return
        try:
            data = base64.b64decode(data_b64)
        except Exception:
            return
        if data:
            self._raw.write(data)
            self._raw.flush()
            self._chunks += 1
            self.last_chunk_at = time.monotonic()

    @staticmethod
    def bind(target, on_chunk):
        binding = "__lrChunk_" + uuid.uuid4().hex
        target.expose_binding(binding, on_chunk)
        return binding

    def start(self):
        self.page.on("crash", self._page_crashed)
        self.page.on("close", self._page_closed)
        if self._binding is None:
            self._binding = self.bind(self.page, self._on_chunk)
        self.page.wait_for_function(
            "(name) => { window.__lrChunk = (data) => window[name](data); return true; }",
            arg=self._binding,
            timeout=10000,
        )
        self._start_recorder()

    def _page_crashed(self, _page):
        self.failure_reason = "Chromium 直播页面崩溃"

    def _page_closed(self, _page):
        if not self._done and not self.failure_reason:
            self.failure_reason = "直播页面已关闭"

    def _start_recorder(self):
        self.page.wait_for_function(_START_JS, timeout=10000)

    def wait(self, seconds):
        # Playwright 同步 API 只在调用期间分发 expose_binding 回调。
        self.page.wait_for_timeout(seconds * 1000)

    def signal_status(self):
        try:
            return self.page.wait_for_function(_STATUS_JS, timeout=10000).json_value()
        except Exception as exc:
            return {"page": str(exc).split("\n", 1)[0]}

    def describe_status(self):
        return f"已落盘分片={self._chunks}，浏览器状态={self.signal_status()}"

    def pause(self):
        try:
            self.page.evaluate(_PAUSE_JS)
            self._paused = True
        except Exception:
            pass

    def resume(self):
        try:
            self.page.evaluate(_RESUME_JS)
            self._paused = False
        except Exception:
            pass

    def rotate(self, part_path, next_out_path, next_raw_path, on_done):
        """封存当前段并立刻开始下一段，转码在后台线程进行，不中断直播采集。"""
        if self._done:
            raise RuntimeError("浏览器采集已结束，无法分段")
        self.page.wait_for_function(_STOP_JS, arg=False, timeout=10000)
        old_raw = self.raw_path
        old_started = self._started_at
        self._raw.close()
        self.raw_path = next_raw_path
        self._raw = open(next_raw_path, "wb")
        self.out_path = next_out_path
        self._started_at = time.monotonic()
        self._chunks = 0
        self.last_chunk_at = time.monotonic()
        self._paused = False

        def convert():
            try:
                if not os.path.getsize(old_raw):
                    raise ValueError("浏览器未采集到音频数据")
                duration = convert_audio(
                    self.ffmpeg_bin, old_raw, part_path,
                    min(14400, max(180, time.monotonic() - old_started)),
                )
                if on_done(part_path, duration, os.path.getsize(part_path)):
                    os.remove(old_raw)
            except Exception:
                logging.exception("浏览器音频分段转码失败：%s", part_path)

        thread = threading.Thread(target=convert, name="capture-rotate", daemon=True)
        self._rotate_threads.append(thread)
        thread.start()
        self._start_recorder()

    def poll(self):
        return self._returncode

    def kill(self):
        try:
            self._finalize(allow_error=True)
        except Exception:
            pass

    def communicate(self, timeout=None):
        self._finalize()
        return None, self._error.encode("utf-8", "replace")

    def _finalize(self, allow_error=False):
        if self._done:
            return
        self._done = True
        started = time.monotonic()
        if not self.failure_reason:
            try:
                self.page.wait_for_function(_STOP_JS, arg=True, timeout=10000)
            except Exception as exc:
                if not allow_error:
                    self._error = f"停止浏览器采集失败: {exc}"
        self._raw.close()
        if self.on_flushed:
            self.on_flushed()
        logging.getLogger("uvicorn.error").info("浏览器音频分片收尾耗时 %.2fs", time.monotonic() - started)
        try:
            if not os.path.getsize(self.raw_path):
                raise ValueError("浏览器未采集到音频数据（页面可能没有播放中的视频/音频）")
            started = time.monotonic()
            self.saved_duration = convert_audio(
                self.ffmpeg_bin, self.raw_path, self.out_path,
                min(14400, max(180, started - self._started_at)), self.save_heartbeat,
            )
            logging.getLogger("uvicorn.error").info("浏览器音频转码耗时 %.2fs", time.monotonic() - started)
            self._returncode = 0
        except Exception as exc:
            self._returncode = 1
            self._error = str(exc)
        finally:
            if not self._persistent and os.path.exists(self.raw_path):
                os.remove(self.raw_path)
