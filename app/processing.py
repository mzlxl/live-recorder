"""录音后处理的有限补偿、执行租约和详情状态。"""
import logging
import re
import sqlite3
import subprocess
import threading
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

import config
from app import db, executor, knowledge, worker
from app.recorder import detect_ffmpeg
from app.recorder.browser import SILENT_AUDIO, audio_duration, convert_audio

BEIJING = timezone(timedelta(hours=8))
RETRY_DAYS = 3
MAX_AUTO_ATTEMPTS = 3
STAGES = ("save", "transcript", "knowledge")


def local_text(value):
    return value.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def recovery_window(now):
    midnight = datetime.combine(now.astimezone(BEIJING).date(), time.min, BEIJING)
    return local_text(midnight - timedelta(days=RETRY_DAYS)), local_text(midnight)


def audio_exists(path):
    try:
        return bool(path and Path(path).is_file() and Path(path).stat().st_size > 0)
    except OSError:
        return False


def raw_exists(path):
    root = Path(config.STORAGE_DIR).resolve().parent / "capture_raw"
    return bool(path and Path(path).resolve().is_relative_to(root) and audio_exists(path))


def model_stages():
    settings = knowledge.model_settings()
    return bool(knowledge.model_name("CHAT", settings)), bool(knowledge.model_name("EMBEDDING", settings))


def stage_records(conn, ids, detail=False):
    placeholders = ",".join("?" for _ in ids)
    sql = f"""SELECT r.*, t.status AS transcript_status,t.error AS transcript_error,
                     t.processed,t.transcript_chars,
                     s.status AS knowledge_status,s.error AS knowledge_error,
                     s.embedding_error,s.processed_groups,
                     EXISTS(SELECT 1 FROM knowledge_segments p WHERE p.recording_id=r.id) AS has_segments,
                     EXISTS(SELECT 1 FROM knowledge_segments p WHERE p.recording_id=r.id
                            AND p.embedding IS NULL) AS embedding_pending
              FROM recordings r LEFT JOIN transcripts t ON t.recording_id=r.id
              LEFT JOIN knowledge_sources s ON s.recording_id=r.id WHERE r.id IN ({placeholders})"""
    data = {row["id"]: {**dict(row), "attempts": {}, "counts": {}} for row in conn.execute(sql, ids)}
    for row in conn.execute(f"""SELECT a.* FROM processing_attempts a WHERE recording_id IN ({placeholders})
                                 AND id=(SELECT max(b.id) FROM processing_attempts b
                                         WHERE b.recording_id=a.recording_id AND b.stage=a.stage)""", ids):
        data[row["recording_id"]]["attempts"][row["stage"]] = dict(row)
    for row in conn.execute(f"""SELECT recording_id,stage,count(*) AS amount FROM processing_attempts
                                 WHERE recording_id IN ({placeholders}) AND trigger='auto'
                                 GROUP BY recording_id,stage""", ids):
        data[row["recording_id"]]["counts"][row["stage"]] = row["amount"]
    if detail:
        for rec_id in ids:
            data[rec_id]["history"] = [dict(row) for row in conn.execute(
                "SELECT * FROM processing_attempts WHERE recording_id=? ORDER BY id DESC LIMIT 20", (rec_id,))]
    return data


def statuses(row, chat_enabled, embedding_enabled, now):
    original = row["status"]
    archived = original == "transcript_only"
    end = row["end_time"] or ""
    next_scan = datetime.combine(now.astimezone(BEIJING).date(), time(2), BEIJING)
    if now >= next_scan:
        next_scan += timedelta(days=1)
    floor, ceiling = recovery_window(next_scan)
    available = not archived and original == "completed" and audio_exists(row["file_path"])
    ready = row["transcript_status"] == "completed"
    short = db.is_short_recording(row)
    save_status = "completed" if archived else original
    if save_status == "recording" and executor.stopping_recording(row["task_id"]) == row["id"]:
        save_status = "stopping"
    if not row["knowledge_base_id"]:
        knowledge_status = "unlinked"
    elif not ready:
        # 分段转录进行中时，已摄取段落的沉淀状态也应实时可见
        if row["transcript_status"] == "running" and row["knowledge_status"] in ("queued", "running", "completed"):
            knowledge_status = row["knowledge_status"]
        else:
            knowledge_status = "waiting"
    elif row["knowledge_status"] == "empty":
        knowledge_status = "empty"
    elif row["knowledge_status"] == "failed" or row["embedding_error"]:
        knowledge_status = "failed"
    elif row["knowledge_status"] == "completed" or (
        not chat_enabled and embedding_enabled and row["has_segments"] and not row["embedding_pending"]
    ):
        knowledge_status = "completed"
    elif not chat_enabled and not embedding_enabled:
        knowledge_status = "unconfigured"
    else:
        knowledge_status = "queued"
    has_text = (original in ("completed", "transcript_only") and ready and row["transcript_chars"]
                and (row["duration"] or 0) >= db.MIN_TRANSCRIPT_SECONDS)
    retriable_knowledge = has_text and row["knowledge_base_id"] and (
        (row["knowledge_status"] == "failed" and (chat_enabled or not row["has_segments"]))
        or (embedding_enabled and row["embedding_error"]))
    states = {
        "save": (save_status, row["error"], original == "failed" and raw_exists(row["raw_path"])),
        "transcript": (row["transcript_status"] or "waiting", row["transcript_error"], available),
        "knowledge": (knowledge_status, row["knowledge_error"] or row["embedding_error"], bool(retriable_knowledge)),
    }
    result = {}
    for stage, (state, error, retryable) in states.items():
        attempt = row["attempts"].get(stage)
        if short and stage != "save":
            retryable = False
            if state != "completed":
                state, error = "skipped", ""
        elif attempt and attempt["status"] in ("queued", "running") and (not archived or stage == "knowledge"):
            if stage != "save" or state not in ("stopping", "saving"):
                state = attempt["status"]
        count = row["counts"].get(stage, 0)
        can_retry = bool(state == "failed" and retryable)
        silent = stage == "save" and SILENT_AUDIO in (error or "")
        exhausted = state == "failed" and (silent or end < floor or count >= MAX_AUTO_ATTEMPTS)
        result[stage] = {
            "status": state, "error": error or "", "can_retry": can_retry,
            "auto_exhausted": exhausted,
            "next_auto_at": local_text(next_scan) if can_retry and not exhausted and floor <= end < ceiling else None,
            "auto_attempts": count, "last_attempt": attempt,
        }
    return result


def attach(rows, detail=False):
    now = datetime.now(BEIJING)
    models = model_stages()
    for offset in range(0, len(rows), 200):
        batch = rows[offset:offset + 200]
        with db._conn() as conn:
            grouped = stage_records(conn, [row["id"] for row in batch], detail)
        for row in batch:
            state = grouped.get(row["id"])
            if state is None:
                continue
            row["processing"] = statuses(state, *models, now)
            if detail:
                row["processing_history"] = state["history"]
            row.pop("raw_path", None)
    return rows


def retry(rec_id, stage, base_id=None, trigger="manual", now=None):
    if stage not in STAGES:
        return False
    now = now or datetime.now(BEIJING)
    models = model_stages()
    with db._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = stage_records(conn, [rec_id]).get(rec_id)
        if not row or (base_id is not None and row["knowledge_base_id"] != base_id):
            return False
        state = statuses(row, *models, now)[stage]
        if not state["can_retry"]:
            return False
        if trigger == "auto":
            floor, ceiling = recovery_window(now)
            if not floor <= (row["end_time"] or "") < ceiling or state["auto_exhausted"]:
                return False
            if conn.execute("""SELECT 1 FROM processing_attempts WHERE recording_id=? AND stage=?
                               AND trigger='auto' AND queued_at>=?""", (rec_id, stage, ceiling)).fetchone():
                return False
        if not db.queue_attempt(conn, rec_id, stage, trigger):
            return False
        if stage == "transcript":
            parts = conn.execute("""UPDATE part_transcripts SET status='queued',error=''
                                    WHERE recording_id=? AND status='failed'""", (rec_id,)).rowcount
            # 分段重试沿用已有文稿和断点，整条人工重试允许重新识别。
            reset = (",paragraphs=NULL,processed=0,transcript_chars=0,transcript_size=0"
                     if trigger == "manual" and not parts else "")
            conn.execute("UPDATE transcripts SET status='queued',error=''" + reset + " WHERE recording_id=?", (rec_id,))
            if reset:
                conn.execute("UPDATE recordings SET transcript_seconds=0 WHERE id=?", (rec_id,))
        elif stage == "knowledge":
            if row["has_segments"]:
                # 重新核对文稿与索引的内容，未变的章节和向量仍可复用。
                conn.execute("""UPDATE knowledge_sources SET
                                ingested_processed=CASE WHEN status='failed' THEN 0 ELSE ingested_processed END,
                                status=CASE WHEN status='failed' THEN 'queued' ELSE status END,
                                error='',embedding_error='' WHERE recording_id=?""", (rec_id,))
    if stage == "save":
        worker.wake_save()
    return True


def expire_attempts(now=None):
    now = now or datetime.now(BEIJING)
    cutoff = local_text(now - timedelta(minutes=5))
    reason = "执行失联，超过 5 分钟未更新心跳"
    too_old = "已超出自动补偿时间窗口"
    floor, _ = recovery_window(now)
    with db._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        rows = conn.execute("""SELECT a.id,a.recording_id,a.stage,a.status FROM processing_attempts a
                               JOIN recordings r ON r.id=a.recording_id
                               WHERE (a.status='running' AND a.heartbeat_at<?)
                               OR (a.status='queued' AND a.trigger='auto' AND r.end_time<?)""",
                            (cutoff, floor)).fetchall()
        for row in rows:
            error = reason if row["status"] == "running" else too_old
            conn.execute("UPDATE processing_attempts SET status='failed',ended_at=?,error=? WHERE id=?",
                         (db.now_str(), error, row["id"]))
            rec_id = row["recording_id"]
            if row["stage"] == "save":
                conn.execute("""UPDATE recordings SET status='failed',error=?,end_time=COALESCE(NULLIF(end_time,''),?)
                                WHERE id=? AND status IN ('stopping','saving','failed')""", (error, db.now_str(), rec_id))
            elif row["stage"] == "transcript":
                conn.execute("""UPDATE part_transcripts SET status='failed',error=?
                                WHERE recording_id=? AND status='running'""", (error, rec_id))
                conn.execute("UPDATE transcripts SET status='failed',error=? WHERE recording_id=? AND status IN ('running','queued')",
                             (error, rec_id))
            else:
                conn.execute("""UPDATE knowledge_sources SET status='failed',error=?,embedding_error=?
                                WHERE recording_id=? AND status!='empty'""", (error, error, rec_id))
    return len(rows)


def nightly_retries(now=None):
    now = now or datetime.now(BEIJING)
    expire_attempts(now)
    floor, ceiling = recovery_window(now)
    with db._conn() as conn:
        ids = [row[0] for row in conn.execute("""SELECT id FROM recordings WHERE end_time>=? AND end_time<?
                                                AND status IN ('completed','failed','transcript_only') ORDER BY end_time""",
                                             (floor, ceiling))]
    count = 0
    for rec_id in ids:
        for stage in STAGES:
            try:
                if retry(rec_id, stage, trigger="auto", now=now):
                    count += 1
                    break
            except (OSError, ValueError, sqlite3.Error):
                logging.exception("录音 %s 的 %s 阶段补偿入队失败", rec_id, stage)
    logging.info("夜间补偿已入队 %s 条", count)
    return count


def interrupt_recording(task_id, rec_id, reason):
    """子进程退出后关闭旧租约，只给存在本地产物的录音排队恢复。"""
    with db._conn() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""SELECT * FROM recordings
                               WHERE task_id=? AND (? IS NULL OR id=?)
                                 AND status IN ('recording','stopping','saving')
                               ORDER BY id DESC LIMIT 1""", (task_id, rec_id, rec_id)).fetchone()
        if row is None:
            return False
        rec_id = row["id"]
        now = db.now_str()
        conn.execute("""UPDATE processing_attempts SET status='interrupted',ended_at=?,error=?
                        WHERE recording_id=? AND stage='save' AND status IN ('queued','running')""",
                     (now, reason, rec_id))
        conn.execute("""UPDATE recordings SET status='failed',error=?,end_time=COALESCE(end_time,?) WHERE id=?""",
                     (reason, now, rec_id))
        if not row["file_path"]:
            return False
        files, raw_files = _recovery_files(row["file_path"])
        queued = bool(files or raw_files) and db.queue_attempt(conn, rec_id, "save", "watchdog")
    if queued:
        worker.wake_save()
    return queued


def recover_interrupted_recordings():
    with db._conn() as conn:
        rows = conn.execute("SELECT id,task_id FROM recordings WHERE status IN ('recording','stopping','saving')").fetchall()
    for row in rows:
        interrupt_recording(row["task_id"], row["id"], "服务中断，录制进程已退出")


def _recovery_files(path):
    root = Path(config.STORAGE_DIR).resolve()
    base = Path(path).resolve()
    if base.parent != root:
        return {}, {}
    segment = re.compile(re.escape(base.stem) + r"_segment(\d{3,})")

    def collect(directory, suffix):
        files = {}
        for candidate in directory.glob(base.stem + "*" + suffix):
            if candidate.resolve().parent != directory or not audio_exists(candidate):
                continue
            match = segment.fullmatch(candidate.stem)
            if match:
                files[int(match[1])] = candidate
            elif candidate.stem == base.stem:
                files.setdefault(0, candidate)
        return files

    return collect(root, ".m4a"), collect(root.parent / "capture_raw", ".webm")


def _recover_audio(row, ffmpeg, timeout, heartbeat):
    base = Path(row["file_path"]).resolve()
    files, raw_files = _recovery_files(base)
    parts = []
    consumed = []
    duration = 0.0
    for index in sorted(files.keys() | raw_files.keys()):
        heartbeat()
        path = files.get(index)
        try:
            seconds = audio_duration(ffmpeg, path, heartbeat) if path else 0
        except InterruptedError:
            raise
        except (OSError, ValueError, subprocess.SubprocessError):
            seconds = 0
        raw = raw_files.get(index)
        if not seconds and raw:
            path = base if raw.stem == base.stem else base.with_name(raw.stem + ".m4a")
            try:
                seconds = convert_audio(ffmpeg, raw, path, timeout, heartbeat)
            except InterruptedError:
                raise
            except (OSError, ValueError, subprocess.SubprocessError):
                logging.exception("录音 %s 无法恢复第 %s 段", row["id"], index + 1)
        if seconds > 0:
            if raw:
                consumed.append(raw)
            parts.append((index, path, duration, seconds, path.stat().st_size))
            duration += seconds
    if not parts:
        raise ValueError("无可恢复的有效音频")
    final_path = parts[0][1]
    if len(parts) > 1 and final_path == base:
        index, _, offset, span, size = parts[0]
        final_path = base.replace(base.with_name(f"{base.stem}_segment{index:03d}.m4a"))
        parts[0] = (index, final_path, offset, span, size)
    if len(parts) > 1 or parts[0][0] > 0:
        for index, path, offset, span, size in parts:
            db.upsert_part(row["id"], index, str(path), offset, span, size)
    warning = row["error"]
    if len(parts) > 1:
        if executor._merge_parts(row["id"], [{"file_path": p[1]} for p in parts], str(base), ffmpeg, heartbeat):
            final_path = base
        else:
            duration = parts[0][3]
            warning += "；分段合并失败，已保留可用分段"
    return str(final_path), duration, consumed, warning


def save_retry(stopping=None):
    select_save = """SELECT r.*,a.trigger AS save_trigger FROM recordings r
                     JOIN processing_attempts a ON a.recording_id=r.id
                     WHERE a.stage='save' AND a.status='queued' AND r.status='failed'
                     ORDER BY a.id LIMIT 1"""
    with db._conn() as conn:
        if conn.execute(select_save).fetchone() is None:
            return False
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(select_save).fetchone()
        if row is None:
            return False
        rec_id = row["id"]
        attempt = db.begin_attempt(conn, rec_id, "save")
        conn.execute("UPDATE recordings SET status='saving',error='' WHERE id=?", (rec_id,))

    def heartbeat():
        if stopping is not None and stopping.is_set():
            raise InterruptedError("服务中断，保存尝试已停止")
        if not db.heartbeat(attempt):
            raise InterruptedError("保存尝试已失效")

    raw, path = row["raw_path"], row["file_path"]
    try:
        if not path or not Path(path).resolve().is_relative_to(Path(config.STORAGE_DIR).resolve()):
            raise ValueError("音频保存路径无效")
        ffmpeg = detect_ffmpeg()
        if not ffmpeg:
            raise ValueError("未找到 ffmpeg")
        timeout = min(14400, max(180, (row["duration"] or 0) * 2))
        warning = ""
        if row["save_trigger"] == "watchdog":
            timeout = min(14400, max(timeout, config.PART_SECONDS))
            path, duration, raw_files, warning = _recover_audio(row, ffmpeg, timeout, heartbeat)
        else:
            if not raw_exists(raw):
                raise ValueError("原始音频已不可用")
            duration = convert_audio(ffmpeg, raw, path, timeout, heartbeat)
            raw_files = [Path(raw)]
        if db.finish_recording(rec_id, path, int(duration), Path(path).stat().st_size, error=warning, attempt=attempt):
            if row["save_trigger"] == "watchdog":
                db.queue_part_transcript(rec_id)
                db.finish_partial_transcript(rec_id)
            for raw_file in raw_files:
                try:
                    raw_file.unlink(missing_ok=True)
                except OSError:
                    logging.exception("录音 %s 原始分片清理失败", rec_id)
    except (OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
        error = f"{row['error']}；{exc}" if row["save_trigger"] == "watchdog" else str(exc)
        db.finish_recording(rec_id, path, row["duration"], row["file_size"], "failed", error, attempt)
    return True


def dispatch(stopping):
    """资源允许时处理一条保存任务，返回是否处理了任务。"""
    if stopping.is_set() or executor.recording_requested.is_set():
        return False
    if executor.low_memory_slot.acquire(blocking=False):
        try:
            if not executor.recording_requested.is_set():
                return save_retry(stopping)
        except (OSError, ValueError, sqlite3.Error):
            logging.exception("补偿保存任务执行失败")
        finally:
            executor.low_memory_slot.release()
    return False


def start():
    pass
