# -*- coding: utf-8 -*-
"""录制执行器：核心流程「主播主页 → 检测开播 → 进直播间 → 音频录制 → 下播自停」。

最多 config.MAX_CONCURRENT_RECORDINGS 路并发，每路独立浏览器与采集器。
多路并发时强制浏览器内采集，避免共享虚拟声卡/系统回环串音；单路时保持原有自动选路。
支持：暂停(暂停 ffmpeg 录音)/恢复/停止，以及按任务时间窗口扫描与录制。
"""
import ctypes
import logging
import os
import platform
import signal
import subprocess
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

# wintypes 只存在于 Windows，非 Windows 上不能导入，否则整个应用无法启动
_IS_WINDOWS = platform.system() == "Windows"
if _IS_WINDOWS:
    from ctypes import wintypes
else:
    wintypes = None

from playwright.sync_api import Error as PlaywrightError, sync_playwright

import config
from app import db, recording_process, worker
from app.stealth import apply_stealth
from app.platforms import get_platform
from app.recorder import current_recorder, detect_ffmpeg
from app.recorder.browser import BrowserAudioCapture, audio_duration
from app.recorder.loopback import LoopbackCapture

class _LowMemoryGate:
    """轻量模式资源门：录制组可并发共享，转写/保存 worker 独占。

    保留 Lock 风格的 acquire/release 供 worker 使用，录制侧用 acquire_shared/release_shared。
    """

    def __init__(self):
        self._cond = threading.Condition()
        self._readers = 0
        self._writer = False
        self._writer_waiting = 0

    def acquire_shared(self, timeout=None):
        """等待录制共享槽；timeout 为 None 时保持原有无界等待语义。返回是否取得。"""
        with self._cond:
            deadline = None if timeout is None else time.monotonic() + timeout
            # 轻量模式优先录制：只让正在执行的 worker 阻塞，不等待中的 worker
            while self._writer:
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(remaining)
            self._readers += 1
            return True

    def release_shared(self):
        with self._cond:
            if self._readers <= 0:
                raise RuntimeError("release unlocked shared slot")
            self._readers -= 1
            if self._readers == 0:
                self._cond.notify_all()

    def acquire(self, blocking=True, timeout=-1):
        if not blocking and timeout != -1:
            raise ValueError("can't specify a timeout for a non-blocking call")
        with self._cond:
            if not blocking:
                if self._writer or self._readers or self._writer_waiting:
                    return False
                self._writer = True
                return True
            deadline = None
            if timeout is not None and timeout != -1:
                deadline = time.monotonic() + timeout
            self._writer_waiting += 1
            try:
                while self._writer or self._readers:
                    if deadline is None:
                        self._cond.wait()
                    else:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            return False
                        self._cond.wait(remaining)
                self._writer = True
                return True
            finally:
                self._writer_waiting -= 1
                if self._writer_waiting == 0:
                    self._cond.notify_all()

    def release(self):
        with self._cond:
            if not self._writer:
                raise RuntimeError("release unlocked slot")
            self._writer = False
            self._cond.notify_all()


# 槽位计数：最多 config.MAX_CONCURRENT_RECORDINGS 路同时检查/录制
_slot_lock = threading.Lock()
_active_slots = 0
# task_id -> 是否强制浏览器内采集（多路并发时避免系统音串音）
_capture_policy = {}
# 轻量模式下录制组与转写/保存 worker 互斥
low_memory_slot = _LowMemoryGate()
recording_requested = threading.Event()
_running = set()
_closing = threading.Event()
last_result = {}
# 主进程保存控制状态，子进程保存本次录制的采集器和路径。
_run_state = {}
_suspended_pids = set()


if _IS_WINDOWS:
    class _ThreadEntry32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
        ]


def _win_thread_ids(pid):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Thread32First.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
    kernel32.Thread32First.restype = wintypes.BOOL
    kernel32.Thread32Next.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ThreadEntry32)]
    kernel32.Thread32Next.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    snapshot = kernel32.CreateToolhelp32Snapshot(0x4, 0)  # TH32CS_SNAPTHREAD
    if not snapshot or snapshot == ctypes.c_void_p(-1).value:
        return []
    entry = _ThreadEntry32()
    entry.dwSize = ctypes.sizeof(_ThreadEntry32)
    tids = []
    try:
        ok = kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while ok:
            if entry.th32OwnerProcessID == pid:
                tids.append(entry.th32ThreadID)
            ok = kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return tids


def _win_suspend(pid, suspend):
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenThread.restype = wintypes.HANDLE
    kernel32.SuspendThread.argtypes = [wintypes.HANDLE]
    kernel32.ResumeThread.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    invalid = ctypes.c_void_p(-1).value
    for tid in _win_thread_ids(pid):
        handle = kernel32.OpenThread(0x0002, False, tid)  # THREAD_SUSPEND_RESUME
        if not handle or handle == invalid:
            continue
        try:
            if suspend:
                kernel32.SuspendThread(handle)
            else:
                kernel32.ResumeThread(handle)
        finally:
            kernel32.CloseHandle(handle)


def _suspend_process(proc):
    if proc.poll() is not None:
        return
    if getattr(proc, "is_browser_capture", False) or getattr(proc, "is_loopback", False):
        proc.pause()
        return
    if _IS_WINDOWS:
        if proc.pid not in _suspended_pids:
            _win_suspend(proc.pid, True)
            _suspended_pids.add(proc.pid)
    elif hasattr(signal, "SIGSTOP"):
        proc.send_signal(signal.SIGSTOP)


def _resume_process(proc):
    if getattr(proc, "is_browser_capture", False) or getattr(proc, "is_loopback", False):
        proc.resume()
        return
    if _IS_WINDOWS:
        if proc.pid in _suspended_pids:
            _win_suspend(proc.pid, False)
            _suspended_pids.discard(proc.pid)
    elif hasattr(signal, "SIGCONT"):
        proc.send_signal(signal.SIGCONT)


def _is_custom_capture(proc):
    return getattr(proc, "is_browser_capture", False) or getattr(proc, "is_loopback", False)


def is_running(task_id):
    return task_id in _running


def active_tasks():
    """正在检查或录制的 task_id 快照，供 API 并发读取。"""
    with _slot_lock:
        return list(_running)


# 转写占用资源时录制最多等待的秒数，避免线程永久挂起占用槽位
_LOW_MEMORY_WAIT_TIMEOUT = 60


@contextmanager
def _low_memory_recording_slot():
    """轻量模式下整组录制共享资源，与转写/保存 worker 互斥。"""
    if config.transcript_backend()[0] == "desktop":
        yield
        return
    if not low_memory_slot.acquire_shared(timeout=_LOW_MEMORY_WAIT_TIMEOUT):
        raise TimeoutError(f"转写任务持续占用录制资源，等待 {_LOW_MEMORY_WAIT_TIMEOUT}s 后放弃")
    try:
        yield
    finally:
        low_memory_slot.release_shared()


def is_capturing(task_id):
    state = _run_state.get(task_id)
    return bool(state and state["rec_id"] is not None)


def stopping_recording(task_id):
    state = _run_state.get(task_id)
    return state["rec_id"] if state and state["stop"] else None


def is_paused(task_id):
    s = _run_state.get(task_id)
    return bool(s and s["paused"])


def paused_since(task_id):
    """当前暂停开始的 Unix 秒，供前端精确扣除暂停时段。"""
    s = _run_state.get(task_id)
    return s.get("paused_wall") if s and s.get("paused") else None


def _settle_pause(s):
    """把本次暂停时长落库，供前端按开始时间实时计算已录制时长。"""
    paused_at = s.pop("paused_at", None)
    if paused_at:
        seconds = time.monotonic() - paused_at
        if s.get("rec_id"):
            db.add_paused_seconds(s["rec_id"], seconds)
        s["segment_paused"] = s.get("segment_paused", 0) + seconds
    s["paused"] = False


def pause_task(task_id):
    s = _run_state.get(task_id)
    if not s or s["paused"] or s["stop"]:
        return False
    if s.get("remote"):
        if s["rec_id"] is None:
            return False
        s.update(paused=True, paused_wall=time.time())
        s["command"].value = recording_process.PAUSE
        return True
    if not _is_custom_capture(s["proc"]):
        try:
            _suspend_process(s["proc"])
        except Exception:
            return False
    # 浏览器/回环采集的 page.evaluate 只能在录制线程调用，交由主循环执行
    s["sync_capture"] = True
    s["paused"] = True
    s["paused_at"] = time.monotonic()
    s["paused_wall"] = time.time()
    return True


def resume_task(task_id):
    s = _run_state.get(task_id)
    if not s or not s["paused"] or s["stop"]:
        return False
    if s.get("remote"):
        s["command"].value = recording_process.RUN
        s["paused"] = False
        return True
    if not _is_custom_capture(s["proc"]):
        try:
            _resume_process(s["proc"])
        except Exception:
            return False
    s["sync_capture"] = True
    _settle_pause(s)
    return True


def stop_task(task_id):
    s = _run_state.get(task_id)
    if not s:
        return False
    if s.get("remote"):
        s.update(stop=True, paused=False)
        s.setdefault("stop_at", time.monotonic() + recording_process.STOP_TIMEOUT)
        if "command" in s:
            s["command"].value = recording_process.STOP
        return True
    s["stop"] = True
    if s["paused"]:  # 暂停中先恢复，否则收不到退出指令
        if not _is_custom_capture(s["proc"]):
            try:
                _resume_process(s["proc"])
            except Exception:
                pass
        s["sync_capture"] = True
        _settle_pause(s)
    return True


def in_time_range(task):
    """当前时间是否落在任务的扫描时间窗口内。空值表示不限。"""
    ss = (task.get("scan_start") or "").strip()
    se = (task.get("scan_end") or "").strip()
    if not ss and not se:
        return True
    if ss and se and ss == se:
        return True  # 起止相同视为全天
    now = datetime.now().strftime("%H:%M")
    if ss and se:
        if ss <= se:
            return ss <= now <= se
        return now >= ss or now <= se  # 跨午夜
    if ss:
        return now >= ss
    return now <= se


def _reserve(task):
    global _active_slots
    if not in_time_range(task):
        return "不在扫描时间范围内，跳过"
    task_id = task["id"]
    with _slot_lock:
        if _closing.is_set():
            return "服务正在停止"
        if task_id in _running:
            return "该任务已在检查或录制中"
        limit = config.MAX_CONCURRENT_RECORDINGS
        if _active_slots >= limit:
            return f"当前已有 {_active_slots} 个任务在检查或录制（上限 {limit}），本次跳过"
        # 已有其他任务在录时强制浏览器内采集，避免共享系统音串音
        _capture_policy[task_id] = _active_slots > 0
        _active_slots += 1
        _running.add(task_id)
        recording_requested.set()


def _record_reserved(task):
    global _active_slots
    task_id = task["id"]
    try:
        with _low_memory_recording_slot():
            with _slot_lock:
                state = None
                if not _closing.is_set():
                    state = {"remote": True, "rec_id": None, "stop": False, "paused": False}
                    _run_state[task_id] = state
            if state is not None:
                last_result[task_id] = recording_process.supervise(task, _capture_policy[task_id], state)
    except Exception as exc:
        logging.getLogger("uvicorn.error").exception("任务 %s 录制异常", task_id)
        last_result[task_id] = f"录制失败：{exc}"
    finally:
        with _slot_lock:
            _run_state.pop(task_id, None)
            _active_slots -= 1
            if _active_slots == 0:
                recording_requested.clear()
                worker.wake_save()
            _running.discard(task_id)
            _capture_policy.pop(task_id, None)
    return last_result.get(task_id, "")


def stop_all():
    _closing.set()
    for task_id in active_tasks():
        stop_task(task_id)
        state = _run_state.get(task_id)
        if state:
            state.update(service_stopping=True, stop_at=time.monotonic() + recording_process.EXIT_TIMEOUT)
    deadline = time.monotonic() + 2 * recording_process.EXIT_TIMEOUT
    while active_tasks() and time.monotonic() < deadline:
        time.sleep(.1)


def run_recording(task):
    """定时调度入口。"""
    reason = _reserve(task)
    if reason:
        last_result[task["id"]] = reason
        return reason
    return _record_reserved(task)


def start_recording(task):
    """手动检查在响应前占用录制槽，重复请求立即得到反馈。"""
    reason = _reserve(task)
    if reason:
        return reason
    threading.Thread(target=_record_reserved, args=(task,), daemon=True).start()


def _segment_path(stem, index):
    return os.path.join(config.STORAGE_DIR, f"{stem}_segment{index:03d}.m4a")


def _rotate_segment(task_id):
    """封存当前段并启动下一段；返回 (proc, capture) 供主循环继续轮询。

    浏览器采集先重启采集再后台转码，避免转码期间漏录；系统音/回环则在 ffmpeg
    写完当前文件后立即换到新文件。失败只记录日志，不中断录制主流程。
    """
    st = _run_state.get(task_id)
    if not st or st.get("stop"):
        return None, None
    rec_id = st["rec_id"]
    index = int(st.get("segment_index", 0))
    offset = float(st.get("segment_offset", 0))
    elapsed = max(0.0, time.monotonic() - st["segment_start"] - float(st.get("segment_paused", 0)))
    stem = Path(st["base_out_path"]).stem
    part_path = _segment_path(stem, index)
    next_out = _segment_path(stem, index + 1)
    ffmpeg_bin = st["ffmpeg_bin"]
    proc = st["proc"]
    capture = st.get("capture")

    def register(path, duration):
        try:
            size = os.path.getsize(path) if os.path.isfile(path) else 0
            if size <= 0:
                return False
            db.upsert_part(rec_id, index, path, offset, duration, size, ready=1)
            if db.queue_part_transcript(rec_id):
                logging.getLogger("uvicorn.error").info("录音 %s 第 %s 段已完成，转写已排队", rec_id, index + 1)
            return True
        except Exception:
            logging.exception("录音 %s 第 %s 段落库失败", rec_id, index + 1)
            return False

    def register_device_segment(path):
        if path != part_path and os.path.isfile(path):
            # 合并会覆盖整体音频路径，首段先改用自己的文件，避免恢复时重复拼接。
            os.replace(path, part_path)
            path = part_path
        register(path, elapsed)

    if isinstance(proc, BrowserAudioCapture):
        raw_dir = Path(config.STORAGE_DIR).parent / "capture_raw"
        next_raw = str(raw_dir / (Path(next_out).stem + ".webm"))
        proc.rotate(part_path, next_out, next_raw, lambda path, duration, size: register(path, duration))
        st["raw_path"] = next_raw
        # 旧 raw 会由后台转码线程删除，必须把当前分片路径回写数据库，
        # 否则保存失败后的重试会指向已不存在的文件。
        with db._conn() as conn:
            conn.execute("UPDATE recordings SET raw_path=? WHERE id=?", (next_raw, rec_id))
        new_proc, new_capture = proc, proc
    elif getattr(proc, "is_loopback", False):
        old_out = st["out_path"]
        proc._stop.set()
        try:
            proc.communicate(timeout=12)
        except Exception:
            proc.kill()
        register_device_segment(old_out)
        new_capture = LoopbackCapture(ffmpeg_bin, next_out)
        new_capture.start()
        new_proc = new_capture
    else:
        old_out = st["out_path"]
        if proc.poll() is None:
            try:
                if st.get("paused"):
                    _resume_process(proc)
                proc.stdin.write(b"q\n")
                proc.stdin.flush()
            except Exception:
                pass
        try:
            proc.wait(timeout=12)
        except Exception:
            proc.kill()
            proc.wait(timeout=5)
        register_device_segment(old_out)
        new_proc = subprocess.Popen(
            st["recorder"].ffmpeg_cmd(next_out, ffmpeg_bin),
            # stderr 不接管道：长时间录制写满管道缓冲区会让 ffmpeg 阻塞、停止产出音频
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        new_capture = None

    st["proc"] = new_proc
    st["capture"] = new_capture
    st["out_path"] = next_out
    st["segment_index"] = index + 1
    st["segment_offset"] = offset + elapsed
    st["segment_start"] = time.monotonic()
    st["segment_paused"] = 0
    return new_proc, new_capture


def _build_parts(rec_id, file_path, duration):
    """保存成功后按 1 小时把整体录音切成物理分片，供云端转录逐片上传。

    使用 ffmpeg stream copy，秒级完成且不重新编码；失败不阻断录制主流程，
    云端转录会在分片缺失时回退到整体文件现切。
    """
    try:
        from app import db as _db
        from app.recorder import detect_ffmpeg as _ffmpeg
        ffmpeg = _ffmpeg()
        if not ffmpeg or not os.path.isfile(file_path):
            return
        parts = []
        offset = 0.0
        index = 0
        total = float(duration or 0)
        while offset < total:
            span = min(float(config.PART_SECONDS), total - offset)
            target = os.path.join(config.STORAGE_DIR, f"{Path(file_path).stem}_part{index:03d}.m4a")
            cmd = [ffmpeg, "-y", "-v", "error", "-nostdin", "-ss", str(offset),
                   "-i", file_path, "-t", str(span), "-c", "copy",
                   "-avoid_negative_ts", "make_zero", target]
            subprocess.run(cmd, check=True, capture_output=True, timeout=300)
            size = os.path.getsize(target) if os.path.isfile(target) else 0
            if size > 0:
                parts.append((index, target, round(offset, 3), round(span, 3), size))
            offset += span
            index += 1
        if parts:
            _db.replace_parts(rec_id, parts)
    except Exception:
        logging.exception("录音 %s 生成分片失败", rec_id)


def _merge_parts(rec_id, parts, target, ffmpeg_bin, heartbeat=None):
    """把已分段的文件合并为完整录音，供播放器与历史回听继续使用。

    先写临时文件再原子替换：系统音模式下第 0 段就是 target 本身，直接让
    ffmpeg 输出到 target 会在打开输出时截断输入，合并出空文件。
    """
    if not parts or not ffmpeg_bin:
        return False
    listing = target + ".concat.txt"
    temporary = f"{target}.{uuid.uuid4().hex}.merged.m4a"
    try:
        with open(listing, "w", encoding="utf-8") as fh:
            for part in parts:
                path = str(Path(part["file_path"]).resolve()).replace("\\", "/").replace("'", "'\\''")
                fh.write("file '" + path + "'\n")
        with subprocess.Popen(
            [ffmpeg_bin, "-y", "-v", "error", "-f", "concat", "-safe", "0",
             "-i", listing, "-c", "copy", "-movflags", "+faststart", temporary],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        ) as proc:
            deadline = time.monotonic() + 300
            try:
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("音频合并超过处理时限")
                    if heartbeat:
                        heartbeat()
                    try:
                        _, stderr = proc.communicate(timeout=min(15, remaining))
                        break
                    except subprocess.TimeoutExpired:
                        continue
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.communicate()
        if proc.returncode != 0 or not os.path.isfile(temporary) or os.path.getsize(temporary) <= 0:
            logging.getLogger("uvicorn.error").warning(
                "录音 %s 合并分段失败：%s", rec_id, (stderr or b"").decode("utf-8", "replace")[-200:])
            return False
        os.replace(temporary, target)
        return True
    except InterruptedError:
        raise
    except Exception:
        logging.exception("录音 %s 合并分段异常", rec_id)
        return False
    finally:
        for path in (listing, temporary):
            try:
                os.remove(path)
            except OSError:
                pass


def _ffmpeg_error_hint(stderr_text, recorder):
    text = (stderr_text or "").strip()
    low = text.lower()
    if ("could not find audio device" in low or "device not found" in low
            or ("dshow" in low and "error" in low)):
        return "未找到虚拟声卡采集设备：" + recorder.device_hint
    if "permission denied" in low or "access is denied" in low:
        return "录音设备权限不足：" + recorder.device_hint
    if text:
        return "ffmpeg：" + text[-300:]
    return "ffmpeg 未输出音频数据，请检查系统音路由：" + recorder.device_hint


def _do_record(task, report=None):
    task_id = task["id"]
    # 并发槽由 _reserve 决策：已有其他任务在录时必须走浏览器内采集，避免串音
    force_browser = _capture_policy.get(task_id, False)
    platform = get_platform(task["platform"])
    recorder = current_recorder()
    ffmpeg_bin = detect_ffmpeg()
    start_ts = time.time()
    rec_id = None
    out_path = ""
    system_audio = False
    attempt = None
    raw_path = None
    browser = None
    if report is None:
        report = lambda phase, rec_id=None: recording_process.RUN

    def sync_command():
        command = report("recording", rec_id)
        state = _run_state[task_id]
        if command == recording_process.STOP:
            stop_task(task_id)
        elif command == recording_process.PAUSE and not state["paused"]:
            pause_task(task_id)
        elif command == recording_process.RUN and state["paused"]:
            resume_task(task_id)

    try:
        if not ffmpeg_bin:
            raise RuntimeError("未找到 ffmpeg，请安装后加入 PATH 或设置 RECORDER_FFMPEG")
        system_audio = (not force_browser) and recorder.device_ready()
        with sync_playwright() as p:
            browser = p.chromium.launch(
                headless=config.HEADLESS,
                executable_path=config.BROWSER_EXECUTABLE,
                args=config.BROWSER_ARGS,
            )
            ctx = browser.new_context(
                user_agent=config.UA,
                viewport={"width": 1280, "height": 800},
                locale="zh-CN",
            )
            capture = None
            browser_binding = None
            if not system_audio:
                def on_browser_chunk(source, data):
                    if isinstance(capture, BrowserAudioCapture):
                        capture._on_chunk(source, data)

                # 在空上下文注册，避免等待直播页面或其子帧响应绑定请求。
                browser_binding = BrowserAudioCapture.bind(ctx, on_browser_chunk)
            page = ctx.new_page()
            apply_stealth(page)

            # 1) 打开主播主页
            page.goto(task["anchor_home"], wait_until="domcontentloaded", timeout=60000)
            time.sleep(10)

            # 2) 检测是否开播
            if not platform.is_live(page):
                browser.close()
                return "未开播"

            # 3) 进入直播间
            live_url = platform.enter_live(page)
            if not live_url:
                browser.close()
                return "进入直播间失败"

            # 4) 创建产物记录，启动录制
            #    单路且有虚拟声卡时录系统音；多路并发强制浏览器内采集，每页独立不串音
            rec_id = db.create_recording(task_id)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            out_path = os.path.join(config.STORAGE_DIR, f"task{task_id}_{ts}.m4a")
            with db._conn() as conn:
                conn.execute("UPDATE recordings SET file_path=? WHERE id=?", (out_path, rec_id))
            report("checking", rec_id)
            if system_audio:
                ffmpeg_proc = subprocess.Popen(
                    recorder.ffmpeg_cmd(out_path, ffmpeg_bin),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    # 长录制中 ffmpeg 持续写 stderr；管道无人消费写满后会阻塞录制
                    stderr=subprocess.DEVNULL,
                )
            else:
                # 无虚拟声卡或并发：Windows 单路可用 WASAPI 回环，其余走浏览器内采集
                loopback = None if force_browser else LoopbackCapture(ffmpeg_bin, out_path)
                use_loopback = bool(loopback) and _IS_WINDOWS and loopback.available()
                if use_loopback:
                    capture = loopback
                else:
                    raw_dir = Path(config.STORAGE_DIR).parent / "capture_raw"
                    raw_dir.mkdir(parents=True, exist_ok=True)
                    raw_path = str(raw_dir / (Path(out_path).stem + ".webm"))
                    capture = BrowserAudioCapture(page, ffmpeg_bin, out_path,
                                                  raw_path=raw_path, binding=browser_binding)
                with db._conn() as conn:
                    conn.execute("UPDATE recordings SET file_path=?,raw_path=? WHERE id=?",
                                 (out_path, raw_path, rec_id))
                capture.start()
                ffmpeg_proc = capture
            _run_state[task_id] = {
                "proc": ffmpeg_proc, "paused": False, "stop": False,
                "rec_id": rec_id, "out_path": out_path, "base_out_path": out_path,
                "ffmpeg_bin": ffmpeg_bin, "recorder": recorder,
                "capture": capture, "raw_path": raw_path if not system_audio else None,
                "sync_capture": False, "capture_paused": False,
                "segment_start": time.monotonic(), "segment_index": 0,
                "segment_offset": 0.0, "segment_paused": 0.0,
            }
            start_ts = time.time()  # 录制计时从录音启动后开始

            # 5) 轮询：停止请求 / 超时 / 时间窗口结束 / 下播 / 采集失效
            stop_reason = "未知"
            capture_failed = False
            end_votes = 0
            last_chunk_count = getattr(ffmpeg_proc, "_chunks", None)
            last_chunk_at = time.monotonic()
            signal_warning = ""
            while ffmpeg_proc.poll() is None:
                sync_command()
                st = _run_state.get(task_id, {})
                if st.get("stop"):
                    stop_reason = "手动停止"
                    break
                if isinstance(capture, BrowserAudioCapture) and capture.failure_reason:
                    stop_reason = capture.failure_reason
                    capture_failed = True
                    break
                # 每小时封存一段并立即开始下一段，已保存的段可边录边转
                if (not st.get("paused") and st.get("segment_start")
                        and time.monotonic() - st["segment_start"] >= config.PART_SECONDS):
                    try:
                        rotated_proc, rotated_capture = _rotate_segment(task_id)
                        if rotated_proc is None:
                            stop_reason = "手动停止"
                            break
                        ffmpeg_proc, capture = rotated_proc, rotated_capture
                        st = _run_state.get(task_id, {})
                        out_path = st["out_path"]
                        last_chunk_count = getattr(ffmpeg_proc, "_chunks", None)
                        last_chunk_at = time.monotonic()
                    except Exception:
                        logging.exception("录音 %s 分段失败，继续当前录制", rec_id)
                        st["segment_start"] = time.monotonic()
                # 浏览器采集的 page.evaluate 必须在录制线程调用，不能由 API 线程直接调用
                if st.get("sync_capture") and _is_custom_capture(ffmpeg_proc):
                    want = bool(st.get("paused"))
                    if want != bool(st.get("capture_paused")):
                        try:
                            if want:
                                ffmpeg_proc.pause()
                            else:
                                ffmpeg_proc.resume()
                            st["capture_paused"] = want
                        except Exception:
                            pass
                    st["sync_capture"] = False
                if time.time() - start_ts > config.MAX_RECORD_DURATION:
                    stop_reason = "达到最大录制时长"
                    break
                if not in_time_range(task):
                    stop_reason = "超出任务扫描时间窗口"
                    break
                # 浏览器分片长时间不增长说明采集已失效，否则会产出莫名其妙的短录音
                if config.AUDIO_STALL_TIMEOUT > 0 and isinstance(capture, BrowserAudioCapture):
                    now_mono = time.monotonic()
                    chunk_count = capture._chunks
                    if st.get("paused") or chunk_count != last_chunk_count:
                        last_chunk_count = chunk_count
                        last_chunk_at = now_mono
                    elif now_mono - last_chunk_at > config.AUDIO_STALL_TIMEOUT:
                        stop_reason = "音频分片停滞超过 %ss" % config.AUDIO_STALL_TIMEOUT
                        logging.getLogger("uvicorn.error").warning(
                            "录音 %s %s：%s", rec_id, stop_reason, capture.describe_status())
                        capture_failed = True
                        break
                    if not st.get("paused"):
                        signal = capture.signal_status()
                        if "silentSeconds" in signal:
                            silent_seconds = signal["silentSeconds"]
                            heard = signal["hasSound"]
                            warning = ""
                            if silent_seconds >= min(30, config.AUDIO_STALL_TIMEOUT):
                                warning = "录制中持续无声" if heard else "录制开始后尚未采集到声音"
                            if warning != signal_warning:
                                signal_warning = warning
                                with db._conn() as conn:
                                    conn.execute("UPDATE recordings SET error=? WHERE id=? AND status='recording'",
                                                 (warning, rec_id))
                                logging.getLogger("uvicorn.error").log(
                                    logging.WARNING if warning else logging.INFO,
                                    "录音 %s %s：%s", rec_id, warning or "声音已恢复", signal)
                            if not heard and silent_seconds >= config.AUDIO_STALL_TIMEOUT:
                                stop_reason = f"录制开始后连续 {silent_seconds} 秒未采集到声音"
                                capture_failed = True
                                break
                if not st.get("paused"):
                    if platform.live_still_on(page):
                        end_votes = 0
                    else:
                        end_votes += 1
                        if end_votes < config.LIVE_END_CONFIRMATIONS:
                            logging.getLogger("uvicorn.error").warning(
                                "录音 %s 疑似下播（%d/%d），继续观察",
                                rec_id, end_votes, config.LIVE_END_CONFIRMATIONS)
                    if end_votes >= config.LIVE_END_CONFIRMATIONS:
                        stop_reason = "连续检测到下播"
                        break
                # 分段等待，让暂停/恢复/停止请求及时生效
                deadline = time.monotonic() + config.POLL_INTERVAL
                while time.monotonic() < deadline:
                    sync_command()
                    st = _run_state.get(task_id, {})
                    if st.get("stop") or st.get("sync_capture"):
                        break
                    interval = min(0.5, config.POLL_INTERVAL)
                    if isinstance(capture, BrowserAudioCapture):
                        try:
                            capture.wait(interval)
                        except PlaywrightError as exc:
                            stop_reason = capture.failure_reason or f"浏览器采集连接已断开（{type(exc).__name__}）"
                            capture_failed = True
                            break
                        if capture.failure_reason:
                            stop_reason = capture.failure_reason
                            capture_failed = True
                            break
                    else:
                        time.sleep(interval)
                if capture_failed:
                    break

            if stop_reason == "未知" and ffmpeg_proc.poll() is not None:
                stop_reason = "采集进程提前退出"
            logging.getLogger("uvicorn.error").info("录音 %s 停止原因：%s", rec_id, stop_reason)

            # 6) 优雅停止：Windows 下 terminate() 是硬杀，MP4 来不及写 moov 头会变空文件
            _run_state[task_id]["stop"] = True
            report("stopping", rec_id)
            saving_started = time.monotonic()
            with db._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                attempt = db.begin_attempt(conn, rec_id, "save")
                conn.execute("UPDATE recordings SET status='stopping' WHERE id=?", (rec_id,))

            def saving():
                with db._conn() as conn:
                    conn.execute("UPDATE recordings SET status='saving' WHERE id=? AND status='stopping'", (rec_id,))
                report("saving", rec_id)

            def heartbeat():
                report("saving", rec_id)
                if not db.heartbeat(attempt):
                    raise InterruptedError("保存尝试已失效")

            if isinstance(capture, BrowserAudioCapture):
                capture.on_flushed = saving
                capture.save_heartbeat = heartbeat
            stderr_text = ""
            _custom_capture = (getattr(ffmpeg_proc, "is_browser_capture", False)
                               or getattr(ffmpeg_proc, "is_loopback", False))
            if ffmpeg_proc.poll() is None and not _custom_capture:
                try:
                    if _run_state[task_id]["paused"]:
                        _resume_process(ffmpeg_proc)
                    ffmpeg_proc.stdin.write(b"q\n")
                    ffmpeg_proc.stdin.flush()
                except Exception:
                    pass
            try:
                _, err = ffmpeg_proc.communicate(timeout=12)
                stderr_text = (err or b"").decode("utf-8", "replace").strip()
            except Exception:
                try:
                    ffmpeg_proc.kill()
                except Exception:
                    pass
                try:
                    _, err = ffmpeg_proc.communicate(timeout=5)
                    stderr_text = (err or b"").decode("utf-8", "replace").strip()
                except Exception:
                    stderr_text = ""
            _suspended_pids.discard(ffmpeg_proc.pid)
            saving()
            if isinstance(capture, BrowserAudioCapture):
                capture.wait_rotations(heartbeat=heartbeat)

            duration = int(time.time() - start_ts)
            size = os.path.getsize(out_path) if os.path.exists(out_path) else 0
            live_state = _run_state.get(task_id, {})
            segmented = int(live_state.get("segment_index", 0)) > 0
            total_offset = float(live_state.get("segment_offset", 0))
            base_out_path = live_state["base_out_path"]

            # 最后一段可能只写出容器头（下播瞬间没有音频帧），先判定它是否可用
            tail_error = ""
            capture_warning = "音频采集中断：" + stop_reason if capture_failed else ""
            if size == 0 or ffmpeg_proc.poll() not in (0, None):
                tail_error = stderr_text if (capture and stderr_text) else _ffmpeg_error_hint(stderr_text, recorder)
            final_duration = 0
            if not tail_error:
                try:
                    # 读取封装时长，排除暂停、转码和浏览器退出耗时，同时验证音轨存在。
                    final_duration = (capture.saved_duration if isinstance(capture, BrowserAudioCapture)
                                      else audio_duration(ffmpeg_bin, out_path, heartbeat))
                except Exception as exc:
                    tail_error = str(exc)
            if capture_warning and not final_duration and not tail_error:
                tail_error = "已采集的音频时长不足以形成可用录音"
            if capture_warning and tail_error:
                tail_error = f"{capture_warning}；{tail_error}"

            # 先前封存的段已是独立可播放的有效音频；不能因为最后几十秒的空文件
            # 把整条录音判失败，否则几小时的录音会被全部丢弃。
            saved_parts = []
            if tail_error and segmented:
                # 只有容器头的空 m4a 约几百字节，不能当作有效音频参与合并
                saved_parts = [p for p in db.list_parts(rec_id)
                               if p.get("ready") and (p.get("file_size") or 0) > 1024
                               and os.path.isfile(p["file_path"])]
            if tail_error and not saved_parts:
                db.finish_recording(rec_id, out_path, duration, size, status="failed",
                                    error=tail_error, attempt=attempt)
                report("closing", rec_id)
                browser.close()
                return "录制失败：" + tail_error
            if tail_error:
                logging.getLogger("uvicorn.error").warning(
                    "录音 %s 最后一段无效（%s），改用已保存的 %d 段作为最终产物",
                    rec_id, tail_error, len(saved_parts))
            else:
                duration = int(final_duration or 0)

            final_path, final_size = out_path, size
            save_warning = tail_error or capture_warning
            if segmented:
                if not tail_error:
                    db.upsert_part(rec_id, live_state["segment_index"], out_path, total_offset,
                                   final_duration, size, ready=1)
                parts = saved_parts if tail_error else [
                    p for p in db.list_parts(rec_id)
                    if p.get("ready") and (p.get("file_size") or 0) > 1024 and os.path.isfile(p["file_path"])
                ]
                if _merge_parts(rec_id, parts, base_out_path, ffmpeg_bin, heartbeat):
                    final_path, final_size = base_out_path, os.path.getsize(base_out_path)
                    duration = int(sum(float(p["duration"]) for p in parts))
                    if len(parts) < live_state["segment_index"] + 1 and not save_warning:
                        save_warning = "部分录音分段缺失，已合并可用分段"
                elif parts:
                    # 合并失败也要保住有效分片，绝不回退到空尾段
                    final_path, final_size = parts[0]["file_path"], os.path.getsize(parts[0]["file_path"])
                    duration = int(parts[0]["duration"])
                    merge_warning = "分段合并失败，完整音频未生成，已保留可用分段"
                    save_warning = f"{save_warning}；{merge_warning}" if save_warning else merge_warning
            if db.finish_recording(rec_id, final_path, duration, final_size, status="completed",
                                   error=save_warning, attempt=attempt):
                report("saving", rec_id)
                if segmented:
                    db.queue_part_transcript(rec_id)
                    db.finish_partial_transcript(rec_id)
                else:
                    _build_parts(rec_id, out_path, duration)
                current_raw = live_state.get("raw_path") or raw_path
                if current_raw:
                    try:
                        Path(current_raw).unlink(missing_ok=True)
                    except OSError:
                        logging.exception("录音 %s 原始分片清理失败", rec_id)
            logging.getLogger("uvicorn.error").info("录音 %s 保存总耗时 %.2fs", rec_id, time.monotonic() - saving_started)
            report("closing", rec_id)
            try:
                browser.close()
            except Exception:
                logging.exception("录音 %s 保存成功后的浏览器关闭失败", rec_id)
            if save_warning:
                return f"已保存可用音频 {duration}s / {final_size} 字节（{save_warning}）"
            return f"录制完成 {duration}s / {final_size} 字节"
    except Exception as e:
        logging.getLogger("uvicorn.error").exception("任务 %s 录制异常（录音 %s）", task_id, rec_id)
        # 异常路径必须关闭浏览器，否则 Chrome 进程泄漏（EPIPE/TargetClosedError 尤其常见）
        if browser is not None:
            report("closing", rec_id)
            try:
                if browser.is_connected():
                    browser.close()
            except Exception:
                logging.getLogger("uvicorn.error").warning("录制异常后关闭浏览器失败，任务 %s", task_id, exc_info=True)
        st = _run_state.pop(task_id, None)
        if st and st.get("proc"):
            proc = st["proc"]
            _suspended_pids.discard(proc.pid)
            if proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass
        if rec_id:
            size = os.path.getsize(out_path) if os.path.isfile(out_path) else 0
            db.finish_recording(rec_id, out_path, int(time.time() - start_ts), size,
                                status="failed", error=str(e), attempt=attempt)
        return f"录制异常: {e}"
