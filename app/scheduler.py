# -*- coding: utf-8 -*-
"""APScheduler 定时调度：每个启用任务注册一个 cron job，到点检查开播并录制。"""
from threading import Lock

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app import cleanup, db
from app import executor

scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
ALLOWED_INTERVALS = (5, 10, 15, 20, 30, 45, 60, 90, 120)


def _job(task):
    result = executor.run_recording(task)
    return result


def reload_jobs():
    """重建所有启用任务的定时 job。任务增删改后调用。"""
    try:
        for job in scheduler.get_jobs():
            if job.id.startswith("task_"):
                scheduler.remove_job(job.id)
    except Exception:
        pass
    for task in db.list_tasks():
        if task.get("enabled"):
            try:
                minutes = task.get("interval_minutes")
                if minutes in ALLOWED_INTERVALS:
                    trigger = IntervalTrigger(minutes=minutes, timezone="Asia/Shanghai")
                else:
                    trigger = CronTrigger.from_crontab(task["cron"], timezone="Asia/Shanghai")
                scheduler.add_job(
                    _job,
                    trigger,
                    args=[task],
                    id=f"task_{task['id']}",
                    replace_existing=True,
                    misfire_grace_time=300,
                    coalesce=True,
                )
            except Exception as e:
                print(f"[scheduler] 任务 {task['id']} 调度配置无效: {e}")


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
