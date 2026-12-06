# -*- coding: utf-8 -*-
"""后台调度器：转写与沉淀定期检查，恢复保存由事件唤醒。"""
import logging
import threading

POLL_INTERVAL = 10


def _long_handlers():
    from app import knowledge, transcription
    return (
        ("transcript", transcription.dispatch),
        ("knowledge", knowledge.dispatch),
    )


def _save_loop():
    from app import processing

    while not _shutdown.is_set():
        # 先清信号再检查持久队列，检查期间的新通知会留给下一轮。
        _save_ready.clear()
        try:
            while not _shutdown.is_set() and processing.dispatch(_shutdown):
                pass
        except Exception:
            logging.exception("后台保存任务执行失败")
        if _shutdown.is_set():
            return
        _save_ready.wait(POLL_INTERVAL)

class Dispatcher:
    """一个调度线程串行执行分配到的后台任务。"""

    def __init__(self, name, handlers, shutdown):
        self._shutdown = shutdown
        self._handlers = handlers
        self._thread = threading.Thread(target=self._run, name=name, daemon=True)

    def _run(self):
        while not self._shutdown.wait(POLL_INTERVAL):
            for key, handler in self._handlers():
                if self._shutdown.is_set():
                    return
                try:
                    handler(self._shutdown)
                except Exception:
                    logging.exception("后台任务 %s 执行失败", key)

    def start(self):
        self._thread.start()

    def join(self):
        self._thread.join(timeout=5)


_shutdown = threading.Event()
_save_ready = threading.Event()
_long_dispatcher = Dispatcher("dispatcher-long", _long_handlers, _shutdown)
_save_thread = threading.Thread(target=_save_loop, name="dispatcher-short", daemon=True)


def wake_save():
    _save_ready.set()


def start():
    _long_dispatcher.start()
    _save_thread.start()


def stop():
    _shutdown.set()
    wake_save()
    _long_dispatcher.join()
    _save_thread.join(timeout=5)
