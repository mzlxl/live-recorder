"""录制子进程的生命周期和独立超时。"""
import logging
import multiprocessing
import os
import signal
import subprocess
import sys
import time

import config
from app import db

RUN, PAUSE, STOP = range(3)
CHECK_TIMEOUT = 240
CAPTURE_TIMEOUT = 45
STOP_TIMEOUT = 25
SAVE_TIMEOUT = 45
CLOSE_TIMEOUT = 15
EXIT_TIMEOUT = 3


def _record_child(task, force_browser, settings, command, events):
    if os.name != "nt":
        os.setsid()
    logging.basicConfig(level=logging.INFO)
    from app import executor

    db.DB_PATH, overrides = settings
    for name, value in overrides.items():
        setattr(config, name, value)
    last_tick = 0.0
    last_state = None

    def report(phase, rec_id=None):
        nonlocal last_tick, last_state
        now = time.monotonic()
        state = (phase, rec_id)
        if state != last_state or now - last_tick >= 1:
            events.send(("progress", state))
            last_tick, last_state = now, state
        return command.value

    try:
        executor._capture_policy[task["id"]] = force_browser
        report("checking")
        events.send(("result", executor._do_record(task, report=report)))
    finally:
        events.close()


def _signal(pid, sig):
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        pass


def _parent_pids():
    if sys.platform == "linux":
        # 直接读取内核进程表，内存压力下不用再启动和调度一个 ps 进程。
        parents = {}
        with os.scandir("/proc") as entries:
            for entry in entries:
                if not entry.name.isdigit():
                    continue
                try:
                    with open(os.path.join(entry.path, "stat"), "rb") as stat:
                        _, ppid, *_ = stat.read().rsplit(b")", 1)[1].split()
                    parents[int(entry.name)] = int(ppid)
                except (ProcessLookupError, FileNotFoundError, PermissionError):
                    continue
        return parents
    table = subprocess.check_output(["ps", "-axo", "pid=,ppid="], text=True, timeout=2)
    return {int(pid): int(ppid) for pid, ppid in (line.split() for line in table.splitlines())}


def _kill_tree(process):
    if not process.is_alive():
        return
    if os.name == "nt":
        # Worker 仍是树的根，先交给系统回收整棵树。
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
        except (OSError, subprocess.SubprocessError):
            logging.exception("无法通过 taskkill 回收录制进程树 %s", process.pid)
    else:
        # Chromium 可自行开启新会话。先冻结指定子树，再逐个回收脱离进程组的后代。
        frozen = {process.pid}
        _signal(process.pid, signal.SIGSTOP)
        try:
            for _ in range(4):
                descendants = _parent_pids()
                pending = {pid for pid, ppid in descendants.items() if ppid in frozen and pid not in frozen}
                if not pending:
                    break
                while pending:
                    for pid in pending:
                        _signal(pid, signal.SIGSTOP)
                    frozen.update(pending)
                    pending = {pid for pid, ppid in descendants.items() if ppid in pending and pid not in frozen}
        except (OSError, subprocess.SubprocessError):
            logging.exception("无法枚举录制进程树 %s", process.pid)
        finally:
            for pid in frozen - {process.pid}:
                _signal(pid, signal.SIGKILL)
            try:
                if os.getpgid(process.pid) == process.pid:
                    os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    if process.is_alive():
        process.kill()
    process.join(EXIT_TIMEOUT)
    if process.is_alive():
        raise RuntimeError("录制进程未能退出")


def supervise(task, force_browser, state):
    from app import processing

    ctx = multiprocessing.get_context("spawn")
    events, child_events = ctx.Pipe(duplex=False)
    command = ctx.RawValue("i", RUN)
    state["command"] = command
    if state.get("stop"):
        command.value = STOP
    overrides = {name: getattr(config, name) for name in (
        "STORAGE_DIR", "HEADLESS", "PART_SECONDS", "POLL_INTERVAL", "MAX_RECORD_DURATION",
        "AUDIO_STALL_TIMEOUT", "LIVE_END_CONFIRMATIONS")}
    process = ctx.Process(target=_record_child,
                          args=(task, force_browser, (db.DB_PATH, overrides), command, child_events),
                          daemon=True)
    started = last_tick = last_poll = time.monotonic()
    capture_grace_used = False
    phase = "checking"
    result = None
    message = ""
    try:
        process.start()
        child_events.close()
        while True:
            if state.get("stop_at") is not None:
                command.value = STOP
            if events.poll(.2):
                try:
                    kind, value = events.recv()
                except EOFError:
                    break
                if kind == "result":
                    result = value
                    break
                phase, rec_id = value
                last_tick = time.monotonic()
                capture_grace_used = False
                state.update(phase=phase, rec_id=rec_id)
                if phase in ("stopping", "saving", "closing"):
                    state["stop"] = True
            if not process.is_alive() and not events.poll():
                break
            now = time.monotonic()
            poll_gap = now - last_poll
            last_poll = now
            stop_at = state.get("stop_at")
            if state.get("service_stopping") and stop_at is not None and now >= stop_at:
                message = "服务停止，回收录制进程"
            elif phase == "checking" and now - started >= CHECK_TIMEOUT:
                message = "开播检查超时"
            elif phase in ("checking", "recording", "stopping") and stop_at is not None and now >= stop_at:
                message = "等待录制进程停止超时"
            elif phase in ("recording", "stopping") and now - last_tick >= CAPTURE_TIMEOUT:
                if phase == "recording" and stop_at is None and not capture_grace_used and poll_gap >= CAPTURE_TIMEOUT / 2:
                    logging.getLogger("uvicorn.error").warning(
                        "任务 %s 的录制监督停顿 %.1f 秒，等待录制进程恢复心跳", task["id"], poll_gap)
                    last_tick, capture_grace_used = now, True
                else:
                    message = "录制进程失去响应"
            elif phase == "saving" and now - last_tick >= SAVE_TIMEOUT:
                message = "保存进程失去响应"
            elif phase == "closing" and now - last_tick >= CLOSE_TIMEOUT:
                message = "浏览器退出超时"
            if message:
                break
        if result is not None:
            process.join(EXIT_TIMEOUT)
            return result
        message = message or "录制进程异常退出"
        _kill_tree(process)
        logging.getLogger("uvicorn.error").warning("任务 %s %s", task["id"], message)
        rec_id = state["rec_id"]
        if rec_id is not None:
            recording = db.get_recording(rec_id)
            if recording and recording["status"] == "completed":
                return f"音频已保存；{message}"
        if processing.interrupt_recording(task["id"], rec_id, message):
            return message + "，已排队恢复音频"
        return message
    finally:
        if process.pid is not None and process.is_alive():
            _kill_tree(process)
        events.close()
        child_events.close()
        process.close()
