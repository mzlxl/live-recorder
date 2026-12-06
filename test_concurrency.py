"""验证并发录制槽位、超限拒绝、事件清理与轻量模式资源门。"""
import threading
import time
import unittest
from unittest.mock import patch

import config
from app import executor


class ConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.entered = {tid: threading.Event() for tid in (1, 2, 3)}
        self.release = {tid: threading.Event() for tid in (1, 2, 3)}
        self.tasks = [{"id": tid, "platform": "douyin", "anchor_home": ""} for tid in (1, 2, 3)]

        def fake_record(task, force_browser, state):
            tid = task["id"]
            entered = self.entered.setdefault(tid, threading.Event())
            released = self.release.setdefault(tid, threading.Event())
            entered.set()
            released.wait(5)
            return "ok"

        self.gate = executor._LowMemoryGate()
        replacements = (
            patch.object(config, "MAX_CONCURRENT_RECORDINGS", 3),
            patch.object(config, "whisper_cpp_model", return_value=None),
            patch.object(executor, "low_memory_slot", self.gate),
            patch.object(executor.recording_process, "supervise", fake_record),
        )
        for replacement in replacements:
            replacement.start()
            self.addCleanup(replacement.stop)
        self.addCleanup(self._release_all)

    def _release_all(self):
        for event in self.release.values():
            event.set()

    def _wait_running(self, task_id, running):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if executor.is_running(task_id) == running:
                return True
            time.sleep(0.02)
        return False

    def test_three_slots_and_reject_fourth(self):
        for task in self.tasks:
            self.assertIsNone(executor.start_recording(task))
        extra = {"id": 4, "platform": "douyin", "anchor_home": ""}
        reason = executor.start_recording(extra)
        self.assertIsNotNone(reason)
        self.assertIn("上限 3", reason)
        for tid in (1, 2, 3):
            self.assertTrue(self.entered[tid].wait(5))
        self.assertEqual([1, 2, 3], sorted(executor.active_tasks()))
        self.assertTrue(executor.recording_requested.is_set())
        # 第一路单录沿用原有自动选路，后两路强制浏览器内采集避免串音
        self.assertFalse(executor._capture_policy[1])
        self.assertTrue(executor._capture_policy[2])
        self.assertTrue(executor._capture_policy[3])

        self.release[1].set()
        self.assertTrue(self._wait_running(1, False))
        self.assertEqual(2, len(executor.active_tasks()))
        self.assertTrue(executor.recording_requested.is_set())

        # 释放后槽位可复用，新任务同样强制浏览器内采集
        self.assertIsNone(executor.start_recording(extra))
        self.assertTrue(self.entered[4].wait(5))
        self.assertTrue(executor._capture_policy[4])
        self.assertIsNotNone(executor.start_recording({"id": 5, "platform": "douyin", "anchor_home": ""}))

        with patch.object(executor.worker, "wake_save") as wake_save:
            self._release_all()
            for tid in (2, 3, 4):
                self.assertTrue(self._wait_running(tid, False))
            wake_save.assert_called_once_with()
        self.assertEqual([], executor.active_tasks())
        self.assertEqual({}, executor._capture_policy)
        self.assertFalse(executor.recording_requested.is_set())

    def test_duplicate_task_rejected(self):
        self.assertIsNone(executor.start_recording(self.tasks[0]))
        self.assertTrue(self.entered[1].wait(5))
        self.assertIn("已在检查或录制", executor.start_recording(self.tasks[0]))
        self._release_all()
        self.assertTrue(self._wait_running(1, False))

    def test_low_memory_gate(self):
        gate = self.gate
        self.assertTrue(gate.acquire(blocking=False))
        self.assertFalse(gate.acquire(blocking=False))
        gate.release()
        gate.acquire_shared()
        gate.acquire_shared()
        self.assertFalse(gate.acquire(blocking=False))
        self.assertFalse(gate.acquire(timeout=0.05))
        gate.release_shared()
        self.assertFalse(gate.acquire(blocking=False))
        gate.release_shared()
        self.assertTrue(gate.acquire(blocking=False))
        gate.release()

    def test_low_memory_gate_shared_timeout(self):
        gate = self.gate
        self.assertTrue(gate.acquire(blocking=False))
        started = time.monotonic()
        self.assertFalse(gate.acquire_shared(timeout=0.05))
        self.assertLess(time.monotonic() - started, 1.0)
        gate.release()
        self.assertTrue(gate.acquire_shared(timeout=1))
        gate.release_shared()


if __name__ == "__main__":
    unittest.main()
