# -*- coding: utf-8 -*-
"""APScheduler 定时调度：单个全局扫描 job 按各任务频率检查开播并录制。"""
from datetime import datetime, timedelta
from threading import Lock
from zoneinfo import ZoneInfo

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app import cleanup, db
from app import executor

scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
ALLOWED_INTERVALS = (5, 10, 15, 20, 30, 45, 60, 90, 120)
_TZ = ZoneInfo("Asia/Shanghai")
MAX_CATCHUP = timedelta(minutes=2)  # 扫描延迟后只补最近一次，避免恢复时连续触发
# 任务上一次的逻辑检查点（非实际扫描时刻），按任务频率推算，重启后重新起算
_last_check = {}


def _trigger(task):
    minutes = task.get("interval_minutes")
    if minutes in ALLOWED_INTERVALS:
        return IntervalTrigger(minutes=minutes, timezone=_TZ)
    return CronTrigger.from_crontab(task["cron"], timezone=_TZ)


def _task_due(task, now):
    task_id = task["id"]
    last = _last_check.get(task_id)
    if last is None:
        return False
    try:
        nxt = _trigger(task).get_next_fire_time(last, now)
    except Exception as e:
        print(f"[scheduler] 任务 {task_id} 调度配置无效: {e}")
        return False
    if nxt is None or nxt > now:
        return False
    # 延迟过久时直接推进到当前，避免恢复后把积压的周期逐个补跑
    _last_check[task_id] = nxt if now - nxt <= MAX_CATCHUP else now
    return True


def scan_all_tasks():
    """全局扫描：按任务各自的频率和时间窗口触发检查，异步执行不阻塞扫描。"""
    now = datetime.now(_TZ)
    for task in db.list_tasks():
        if not task.get("enabled"):
            continue
        if not executor.in_time_range(task):
            continue
        if _task_due(task, now):
            executor.start_recording(task)


def reload_jobs():
    """注册唯一的全局扫描 job，并同步各任务的检查起点。任务增删改后调用。"""
    for job in scheduler.get_jobs():
        if job.id.startswith("task_") or job.id == "task_scanner":
            try:
                scheduler.remove_job(job.id)
            except JobLookupError:
                pass
    active = {t["id"] for t in db.list_tasks() if t.get("enabled")}
    now = datetime.now(_TZ)
    for task_id in list(_last_check):
        if task_id not in active:
            del _last_check[task_id]
    for task_id in active:
        _last_check.setdefault(task_id, now)
    scheduler.add_job(
        scan_all_tasks, "interval", minutes=1, id="task_scanner",
        replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=60,
    )


_cleanup_lock = Lock()


def reload_cleanup_job():
    with _cleanup_lock:
        settings = cleanup.policy()
        if not settings["enabled"]:
            try:
                scheduler.remove_job("library_cleanup")
            except JobLookupError:
                pass
            return
        hour, minute = map(int, settings["run_at"].split(":"))
        scheduler.add_job(cleanup.run_scheduled, "cron", hour=hour, minute=minute,
                          timezone=scheduler.timezone, args=[settings["run_at"]], id="library_cleanup",
                          replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=300)


def start():
    scheduler.start()
