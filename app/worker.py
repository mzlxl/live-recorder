# -*- coding: utf-8 -*-
"""统一后台调度器：单线程串行轮询，每次 tick 跑完所有任务，不并行。"""
import logging
import threading

POLL_INTERVAL = 10


class Dispatcher:
    """一个调度线程串行执行所有后台任务，避免并发扎堆。"""

    def __init__(self):
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="dispatcher", daemon=True)

    def _run(self):
        from app import knowledge, processing, transcription
        handlers = (
            ("transcript", transcription.dispatch),
            ("knowledge", knowledge.dispatch),
            ("save", processing.dispatch),
        )
        while not self._stop.wait(POLL_INTERVAL):
            for key, handler in handlers:
                if self._stop.is_set():
                    return
                try:
                    handler(self._stop)
                except Exception:
                    logging.exception("后台任务 %s 执行失败", key)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=5)


_dispatcher = Dispatcher()


def start():
    _dispatcher.start()


def stop():
    _dispatcher.stop()
