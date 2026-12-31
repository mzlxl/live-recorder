"""录音库的音频、文稿及定时清理策略。每条记录独立提交，失败不影响其他项。"""

import logging
from datetime import datetime, timedelta
from pathlib import Path

import config
from app import db


def policy():
    with db._conn() as conn:
        row = dict(conn.execute("SELECT * FROM cleanup_policy WHERE id=1").fetchone())
    for key in ("enabled", "keep_transcript"):
        row[key] = bool(row[key])
    return row


def save_policy(enabled, run_at, retention_days, keep_transcript):
    with db._conn() as conn:
        conn.execute(
            """UPDATE cleanup_policy SET enabled=?, run_at=?, retention_days=?,
                        keep_transcript=? WHERE id=1""",
            (enabled, run_at, retention_days, keep_transcript),
        )


def remove(rec_id, keep_transcript=False, scheduled=None):
    with db._conn() as conn:
        # 与转写领取、批量操作、策略修改互斥；文件被占用时回滚该条的数据库修改。
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT r.*, x.status AS transcript_status, x.paragraphs NOT IN ('', '[]') AS has_text
               FROM recordings r LEFT JOIN transcripts x ON x.recording_id=r.id
               WHERE r.id=?""",
            (rec_id,),
        ).fetchone()
        if row is None:
            raise LookupError("录音不存在或已删除")
        if scheduled:
            settings = conn.execute("SELECT * FROM cleanup_policy WHERE id=1").fetchone()
            if not settings["enabled"] or settings["run_at"] != scheduled:
                raise ValueError("清理策略已变更")
            keep_transcript = settings["keep_transcript"]
            cutoff = (datetime.now() - timedelta(days=settings["retention_days"])).strftime(
                "%Y-%m-%d %H:%M:%S"
            )
            if row["status"] == "transcript_only" or not row["end_time"] or row["end_time"] >= cutoff:
                raise ValueError("不在清理范围内")
        if row["status"] in ("recording", "stopping", "saving"):
            raise ValueError("录音尚未保存")
        if conn.execute("SELECT 1 FROM processing_attempts WHERE recording_id=? AND status='running'",
                        (rec_id,)).fetchone():
            raise ValueError("后台处理尚未结束")
        if row["transcript_status"] == "running" or (scheduled and row["transcript_status"] == "queued"):
            raise ValueError("转写任务尚未结束")
        if keep_transcript:
            if row["status"] == "transcript_only":
                raise ValueError("已仅保留文稿")
            if row["transcript_status"] != "completed" or not row["has_text"]:
                raise ValueError("尚无可保留的完整文稿")
            conn.execute(
                """UPDATE recordings SET status='transcript_only', file_path=NULL, file_size=0
                            WHERE id=?""",
                (rec_id,),
            )
            conn.execute("""UPDATE processing_attempts SET status='interrupted',ended_at=?,error='录音已归档'
                            WHERE recording_id=? AND status='queued' AND stage!='knowledge'""", (db.now_str(), rec_id))
        else:
            conn.execute("DELETE FROM recordings WHERE id=?", (rec_id,))
        # 分片随整体音频一起删除；仅保留文稿时也删除分片
        part_paths = [r[0] for r in conn.execute(
            "SELECT file_path FROM recording_parts WHERE recording_id=?", (rec_id,))]
        conn.execute("DELETE FROM recording_parts WHERE recording_id=?", (rec_id,))
        if row["file_path"]:
            path = Path(row["file_path"])
            if not path.resolve().is_relative_to(Path(config.STORAGE_DIR).resolve()):
                raise ValueError("文件位于录音目录之外，请检查路径")
            shared = conn.execute(
                "SELECT 1 FROM recordings WHERE file_path=? LIMIT 1", (str(row["file_path"]),)
            ).fetchone()
            if not shared:
                try:
                    path.unlink(missing_ok=True)
                except OSError as exc:
                    raise ValueError("无法删除音频，请检查文件占用或目录权限") from exc
        for part_path in part_paths:
            part = Path(part_path)
            if part.resolve().is_relative_to(Path(config.STORAGE_DIR).resolve()):
                try:
                    part.unlink(missing_ok=True)
                except OSError:
                    pass
        if row["raw_path"]:
            raw = Path(row["raw_path"])
            if raw.resolve().is_relative_to(Path(config.STORAGE_DIR).resolve().parent / "capture_raw"):
                try:
                    raw.unlink(missing_ok=True)
                except OSError as exc:
                    raise ValueError("无法清理原始音频") from exc


def remove_many(ids, keep_transcript=False, scheduled=None):
    deleted, skipped = [], []
    for rec_id in dict.fromkeys(ids):
        try:
            remove(rec_id, keep_transcript, scheduled)
        except (LookupError, ValueError) as exc:
            skipped.append({"id": rec_id, "reason": str(exc)})
        else:
            deleted.append(rec_id)
    return {"deleted": deleted, "skipped": skipped}


def run_scheduled(run_at):
    settings = policy()
    if not settings["enabled"] or run_at != settings["run_at"]:
        return
    cutoff = (datetime.now() - timedelta(days=settings["retention_days"])).strftime("%Y-%m-%d %H:%M:%S")
    with db._conn() as conn:
        ids = [
            row[0]
            for row in conn.execute(
                """SELECT id FROM recordings
               WHERE status NOT IN ('recording','transcript_only') AND end_time != '' AND end_time < ?
               ORDER BY id""",
                (cutoff,),
            )
        ]
    result = remove_many(ids, scheduled=run_at)
    summary = f"已清理 {len(result['deleted'])} 条，跳过 {len(result['skipped'])} 条"
    if result["skipped"]:
        first = result["skipped"][0]
        summary += f"（#{first['id']} {first['reason']}）"
        logging.info("自动清理跳过的录音：%s", result["skipped"])
    with db._conn() as conn:
        conn.execute(
            "UPDATE cleanup_policy SET last_run=?, last_result=? WHERE id=1", (db.now_str(), summary)
        )
    return result
