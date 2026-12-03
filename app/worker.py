# -*- coding: utf-8 -*-
"""后台调度器：长任务与短任务分线程轮询，各线程内串行执行。"""
import logging
import threading

POLL_INTERVAL = 10


def _long_handlers():
    from app import knowledge, transcription
    return (
        ("transcript", transcription.dispatch),
        ("knowledge", knowledge.dispatch),
    )


def _short_handlers():
    from app import processing
    return (
        ("save", processing.dispatch),
    )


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
_long_dispatcher = Dispatcher("dispatcher-long", _long_handlers, _shutdown)
_short_dispatcher = Dispatcher("dispatcher-short", _short_handlers, _shutdown)


def start():
    _long_dispatcher.start()
    _short_dispatcher.start()


def stop():
    _shutdown.set()
    _long_dispatcher.join()
    _short_dispatcher.join()
