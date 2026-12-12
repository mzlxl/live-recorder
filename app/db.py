# -*- coding: utf-8 -*-
"""SQLite 数据层：任务表 + 产物表"""
import json
import sqlite3
import os
from contextlib import contextmanager
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE_DIR, "storage", "recorder.db")
STORAGE_DIR = os.path.join(BASE_DIR, "storage", "recordings")
# 录音库只展示最近 5000 条，避免深分页拖慢查询。
RECORDINGS_VIEW_LIMIT = 5000
MIN_TRANSCRIPT_SECONDS = 10
# 录制中以已封存的真实音频时长为准，整场保存后以最终音频时长为准。
TRANSCRIPT_ELIGIBLE = f"""(
    (r.status='completed' AND r.duration >= {MIN_TRANSCRIPT_SECONDS})
    OR (r.status IN ('recording','stopping','saving') AND (
        SELECT COALESCE(SUM(duration),0) FROM recording_parts
        WHERE recording_id=r.id AND ready=1 AND file_size>0) >= {MIN_TRANSCRIPT_SECONDS})
)"""


def is_short_recording(record):
    return record["status"] == "completed" and (record["duration"] or 0) < MIN_TRANSCRIPT_SECONDS

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
os.makedirs(STORAGE_DIR, exist_ok=True)


@contextmanager
def _conn():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


def init_db():
    with _conn() as c:
        c.executescript(
            """
            CREATE TABLE IF NOT EXISTS knowledge_bases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                platform TEXT NOT NULL DEFAULT 'douyin',
                anchor_home TEXT NOT NULL,
                anchor_name TEXT DEFAULT '',
                cron TEXT NOT NULL DEFAULT '*/10 * * * *',
                interval_minutes INTEGER,
                enabled INTEGER DEFAULT 1,
                scan_start TEXT DEFAULT '',
                scan_end TEXT DEFAULT '',
                created_at TEXT DEFAULT (datetime('now','localtime')),
                updated_at TEXT DEFAULT (datetime('now','localtime'))
            );
            CREATE TABLE IF NOT EXISTS recordings (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id INTEGER NOT NULL,
                start_time TEXT,
                end_time TEXT,
                duration INTEGER DEFAULT 0,
                file_path TEXT,
                file_size INTEGER DEFAULT 0,
                status TEXT DEFAULT 'recording',
                error TEXT DEFAULT '',
                paused_seconds INTEGER DEFAULT 0,
                transcript_engine TEXT NOT NULL DEFAULT '',
                transcript_seconds REAL NOT NULL DEFAULT 0,
                created_at TEXT DEFAULT (datetime('now','localtime')),
                FOREIGN KEY(task_id) REFERENCES tasks(id)
            );
            CREATE TABLE IF NOT EXISTS cleanup_policy (
                id INTEGER PRIMARY KEY CHECK (id=1),
                enabled INTEGER NOT NULL DEFAULT 1,
                run_at TEXT NOT NULL DEFAULT '03:00',
                retention_days INTEGER NOT NULL DEFAULT 30,
                keep_transcript INTEGER NOT NULL DEFAULT 0,
                last_run TEXT,
                last_result TEXT
            );
            INSERT OR IGNORE INTO cleanup_policy(id) VALUES(1);
            CREATE TABLE IF NOT EXISTS recording_parts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
                part_index INTEGER NOT NULL,
                file_path TEXT NOT NULL,
                start_offset REAL NOT NULL DEFAULT 0,
                duration REAL NOT NULL DEFAULT 0,
                file_size INTEGER NOT NULL DEFAULT 0,
                ready INTEGER NOT NULL DEFAULT 0,
                UNIQUE(recording_id, part_index)
            );
            CREATE INDEX IF NOT EXISTS recording_parts_recording
                ON recording_parts(recording_id, part_index);
            CREATE TABLE IF NOT EXISTS transcripts (
                recording_id INTEGER PRIMARY KEY REFERENCES recordings(id) ON DELETE CASCADE,
                status TEXT NOT NULL DEFAULT 'queued',
                paragraphs TEXT,
                processed REAL NOT NULL DEFAULT 0,
                transcript_chars INTEGER NOT NULL DEFAULT 0,
                transcript_size INTEGER NOT NULL DEFAULT 0,
                error TEXT DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS part_transcripts (
                recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
                part_index INTEGER NOT NULL,
                status TEXT NOT NULL DEFAULT 'queued',
                paragraphs TEXT,
                processed REAL NOT NULL DEFAULT 0,
                error TEXT NOT NULL DEFAULT '',
                PRIMARY KEY(recording_id, part_index)
            );
            CREATE TABLE IF NOT EXISTS app_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            INSERT OR IGNORE INTO app_settings(key,value) VALUES('transcription_engine','siliconflow');
            CREATE TABLE IF NOT EXISTS processing_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                recording_id INTEGER NOT NULL REFERENCES recordings(id) ON DELETE CASCADE,
                stage TEXT NOT NULL,
                trigger TEXT NOT NULL,
                status TEXT NOT NULL,
                queued_at TEXT NOT NULL,
                started_at TEXT,
                heartbeat_at TEXT,
                ended_at TEXT,
                error TEXT NOT NULL DEFAULT ''
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_processing_attempt
                ON processing_attempts(recording_id,stage) WHERE status IN ('queued','running');
            CREATE INDEX IF NOT EXISTS processing_attempts_recording
                ON processing_attempts(recording_id,stage,id DESC);
            CREATE INDEX IF NOT EXISTS recordings_by_end_time ON recordings(end_time);
            CREATE TABLE IF NOT EXISTS removed_recording_totals (
                id INTEGER PRIMARY KEY CHECK (id=1),
                count INTEGER NOT NULL DEFAULT 0,
                duration INTEGER NOT NULL DEFAULT 0,
                file_size INTEGER NOT NULL DEFAULT 0
            );
            INSERT OR IGNORE INTO removed_recording_totals(id) VALUES(1);
            CREATE TRIGGER IF NOT EXISTS accumulate_removed_recording
            AFTER DELETE ON recordings
            WHEN OLD.status != 'recording'
            BEGIN
                UPDATE removed_recording_totals
                SET count=count+1, duration=duration+COALESCE(OLD.duration,0),
                    file_size=file_size+COALESCE(OLD.file_size,0) WHERE id=1;
            END;
            CREATE TRIGGER IF NOT EXISTS accumulate_removed_audio
            AFTER UPDATE OF file_size ON recordings
            WHEN NEW.status='transcript_only' AND OLD.file_size > 0 AND NEW.file_size=0
            BEGIN
                UPDATE removed_recording_totals SET file_size=file_size+OLD.file_size WHERE id=1;
            END;
            """
        )
        c.execute("BEGIN IMMEDIATE")
        # 迁移：旧表补 scan_start/scan_end/interval_minutes 列
        cols = [r[1] for r in c.execute("PRAGMA table_info(tasks)").fetchall()]
        if "scan_start" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN scan_start TEXT DEFAULT ''")
        if "scan_end" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN scan_end TEXT DEFAULT ''")
        if "interval_minutes" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN interval_minutes INTEGER")
        if "knowledge_base_id" not in cols:
            c.execute("ALTER TABLE tasks ADD COLUMN knowledge_base_id INTEGER REFERENCES knowledge_bases(id)")
        recording_cols = {r[1] for r in c.execute("PRAGMA table_info(recordings)")}
        if "knowledge_base_id" not in recording_cols:
            c.execute("ALTER TABLE recordings ADD COLUMN knowledge_base_id INTEGER REFERENCES knowledge_bases(id)")

        if "raw_path" not in recording_cols:
            c.execute("ALTER TABLE recordings ADD COLUMN raw_path TEXT")
        if "paused_seconds" not in recording_cols:
            c.execute("ALTER TABLE recordings ADD COLUMN paused_seconds INTEGER DEFAULT 0")
        if "transcript_engine" not in recording_cols:
            c.execute("ALTER TABLE recordings ADD COLUMN transcript_engine TEXT NOT NULL DEFAULT ''")
        if "transcript_seconds" not in recording_cols:
            c.execute("ALTER TABLE recordings ADD COLUMN transcript_seconds REAL NOT NULL DEFAULT 0")
        part_cols = {r[1] for r in c.execute("PRAGMA table_info(recording_parts)")}
        if part_cols and "ready" not in part_cols:
            c.execute("ALTER TABLE recording_parts ADD COLUMN ready INTEGER NOT NULL DEFAULT 0")

        # 转录引擎全局设置（默认硅基流动）
        c.execute("INSERT OR IGNORE INTO app_settings(key,value) VALUES('transcription_engine','siliconflow')")

        transcript_cols = {r[1] for r in c.execute("PRAGMA table_info(transcripts)")}
        if "processed" not in transcript_cols:
            c.execute("ALTER TABLE transcripts ADD COLUMN processed REAL NOT NULL DEFAULT 0")
        if "transcript_chars" not in transcript_cols:
            c.execute("ALTER TABLE transcripts ADD COLUMN transcript_chars INTEGER NOT NULL DEFAULT 0")
            c.execute("ALTER TABLE transcripts ADD COLUMN transcript_size INTEGER NOT NULL DEFAULT 0")
            c.executemany(
                "UPDATE transcripts SET transcript_chars=?, transcript_size=? WHERE recording_id=?",
                ((*transcript_metrics(row["paragraphs"]), row["recording_id"])
                 for row in c.execute("SELECT recording_id, paragraphs FROM transcripts WHERE paragraphs IS NOT NULL")),
            )


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------- 任务 CRUD ----------
_task_counts_cache = {"at": 0.0, "counts": {}}


def list_tasks(with_counts=False):
    if with_counts:
        import time as _time
        if _time.monotonic() - _task_counts_cache["at"] < 10:
            counts = _task_counts_cache["counts"]
            with _conn() as c:
                return [{**dict(r), "recording_count": counts.get(r["id"], 0)}
                        for r in c.execute("SELECT * FROM tasks ORDER BY id DESC")]
        with _conn() as c:
            rows = c.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
            counts = {r["task_id"]: r["n"] for r in c.execute(
                "SELECT task_id, COUNT(*) AS n FROM recordings GROUP BY task_id")}
        _task_counts_cache.update(at=_time.monotonic(), counts=counts)
        return [{**dict(r), "recording_count": counts.get(r["id"], 0)} for r in rows]
    with _conn() as c:
        rows = c.execute("SELECT * FROM tasks ORDER BY id DESC").fetchall()
    return [dict(r) for r in rows]


def get_task(task_id):
    with _conn() as c:
        r = c.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
    return dict(r) if r else None


def create_task(name, anchor_home, platform="douyin", anchor_name="", cron="*/10 * * * *",
                scan_start="", scan_end="", interval_minutes=None, knowledge_base_id=None):
    with _conn() as c:
        cur = c.execute(
            "INSERT INTO tasks(name,platform,anchor_home,anchor_name,cron,interval_minutes,enabled,scan_start,scan_end,"
            "knowledge_base_id) VALUES(?,?,?,?,?,?,1,?,?,?)",
            (name, platform, anchor_home, anchor_name, cron, interval_minutes, scan_start, scan_end, knowledge_base_id),
        )
        return cur.lastrowid


def update_task(task_id, **fields):
    allowed = {"name", "platform", "anchor_home", "anchor_name", "cron", "interval_minutes",
               "enabled", "scan_start", "scan_end", "knowledge_base_id"}
    sets, vals = [], []
    for k, v in fields.items():
        if k in allowed:
            sets.append(f"{k}=?")
            vals.append(v)
    if not sets:
        return
    sets.append("updated_at=?")
    vals.append(now_str())
    vals.append(task_id)
    with _conn() as c:
        c.execute(f"UPDATE tasks SET {', '.join(sets)} WHERE id=?", vals)


def delete_task(task_id):
    with _conn() as c:
        c.execute("DELETE FROM tasks WHERE id=?", (task_id,))


# ---------- 产物 CRUD ----------
def list_recordings(task_id=None, limit=None, offset=0):
    query = """SELECT r.*, t.name AS task_name, x.status AS transcript_status,
                      COALESCE(x.transcript_chars,0) AS transcript_chars,
                      COALESCE(x.transcript_size,0) AS transcript_size
               FROM recordings r LEFT JOIN tasks t ON t.id=r.task_id
               LEFT JOIN transcripts x ON x.recording_id=r.id"""
    with _conn() as c:
        where, args = (" WHERE r.task_id=?", (task_id,)) if task_id is not None else ("", ())
        query += where + " ORDER BY r.id DESC"
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            args += (limit, max(0, offset))
        rows = c.execute(query, args).fetchall()
    return [dict(r) for r in rows]


def count_recordings(task_id=None):
    """返回录音库可见条数：按任务筛选后最多 RECORDINGS_VIEW_LIMIT 条。"""
    with _conn() as c:
        where, args = (" WHERE task_id=?", (task_id,)) if task_id is not None else ("", ())
        total = c.execute("SELECT COUNT(*) FROM recordings" + where, args).fetchone()[0]
    return min(total, RECORDINGS_VIEW_LIMIT)


def create_recording(task_id):
    with _conn() as c:
        cur = c.execute(
            """INSERT INTO recordings(task_id,start_time,status,knowledge_base_id)
               VALUES(?,?,'recording',(SELECT knowledge_base_id FROM tasks WHERE id=?))""",
            (task_id, now_str(), task_id),
        )
        return cur.lastrowid


def list_parts(rec_id):
    with _conn() as c:
        rows = c.execute("""SELECT id, recording_id, part_index, file_path, start_offset, duration, file_size, ready
                            FROM recording_parts WHERE recording_id=? ORDER BY part_index""", (rec_id,)).fetchall()
    return [dict(r) for r in rows]


def upsert_part(rec_id, part_index, file_path, start_offset, duration, file_size, ready=1):
    """录制中落下一个可转写分片；ready=0 仅登记占位，后续再补文件。"""
    with _conn() as c:
        c.execute("""INSERT INTO recording_parts
                       (recording_id,part_index,file_path,start_offset,duration,file_size,ready)
                     VALUES(?,?,?,?,?,?,?)
                     ON CONFLICT(recording_id,part_index) DO UPDATE SET
                       file_path=excluded.file_path, start_offset=excluded.start_offset,
                       duration=excluded.duration, file_size=excluded.file_size, ready=excluded.ready""",
                  (rec_id, part_index, file_path, round(start_offset, 3), round(duration, 3), file_size, int(ready)))


def replace_parts(rec_id, parts):
    """原子替换录音的所有分片；parts 为 (part_index, file_path, start_offset, duration, file_size) 列表。"""
    with _conn() as c:
        c.execute("DELETE FROM recording_parts WHERE recording_id=?", (rec_id,))
        c.executemany(
            """INSERT INTO recording_parts(recording_id,part_index,file_path,start_offset,duration,file_size,ready)
               VALUES(?,?,?,?,?,?,1)""",
            ((rec_id, *part) for part in parts),
        )


def queue_part_transcript(rec_id):
    """录音达到最短时长后，为所有已就绪分片建立转写作业。"""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        changed = c.execute(f"""INSERT OR IGNORE INTO part_transcripts(recording_id,part_index,status)
                                SELECT f.recording_id,f.part_index,'queued' FROM recording_parts f
                                JOIN recordings r ON r.id=f.recording_id
                                WHERE r.id=? AND f.ready=1 AND f.file_size>0 AND {TRANSCRIPT_ELIGIBLE}""",
                            (rec_id,)).rowcount
        if changed:
            c.execute("""INSERT OR IGNORE INTO transcripts(recording_id,status)
                         VALUES(?,'running')""", (rec_id,))
        return bool(changed)


def claim_part_transcript(engine=None):
    """领取一个分片转写任务，并同步占用该录音的转写阶段租约。"""
    query = f"""SELECT p.recording_id,p.part_index,p.paragraphs,p.processed,
                      r.file_path,r.duration,f.file_path AS part_path,
                      f.start_offset,f.duration AS part_duration
               FROM part_transcripts p
               JOIN recording_parts f ON f.recording_id=p.recording_id AND f.part_index=p.part_index
               JOIN recordings r ON r.id=p.recording_id
               WHERE p.status='queued' AND f.ready=1 AND f.file_size>0 AND {TRANSCRIPT_ELIGIBLE}
               ORDER BY p.recording_id,p.part_index LIMIT 1"""
    # 队列为空时只读返回，不抢写锁
    with _conn() as c:
        if c.execute(query).fetchone() is None:
            return None
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(query).fetchone()
        if not row:
            return None
        attempt = begin_attempt(c, row["recording_id"], "transcript")
        if attempt is None:
            return None
        if engine:
            c.execute("UPDATE recordings SET transcript_engine=? WHERE id=?", (engine, row["recording_id"]))
        c.execute("UPDATE part_transcripts SET status='running' WHERE recording_id=? AND part_index=?",
                  (row["recording_id"], row["part_index"]))
        c.execute("UPDATE transcripts SET status='running' WHERE recording_id=?", (row["recording_id"],))
        return {**dict(row), "attempt": attempt}


def get_part_transcript(rec_id, part_index):
    with _conn() as c:
        row = c.execute("""SELECT status,paragraphs,processed,error FROM part_transcripts
                           WHERE recording_id=? AND part_index=?""", (rec_id, part_index)).fetchone()
    return dict(row) if row else None


def checkpoint_part(rec_id, part_index, processed, paragraphs, attempt=None):
    with _conn() as c:
        return c.execute("""UPDATE part_transcripts SET processed=?, paragraphs=?
                            WHERE recording_id=? AND part_index=? AND status='running'
                            AND (? IS NULL OR EXISTS(SELECT 1 FROM processing_attempts
                                                     WHERE id=? AND status='running'))""",
                         (processed, paragraphs, rec_id, part_index, attempt, attempt)).rowcount == 1


def _attempt_seconds(c, attempt):
    """按一次处理记录的执行起止时间计算耗时（秒）。"""
    if not attempt:
        return 0.0
    row = c.execute("SELECT started_at, ended_at FROM processing_attempts WHERE id=?", (attempt,)).fetchone()
    if not row or not row["started_at"] or not row["ended_at"]:
        return 0.0
    try:
        start = datetime.strptime(row["started_at"], "%Y-%m-%d %H:%M:%S")
        end = datetime.strptime(row["ended_at"], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return 0.0
    return max(0.0, (end - start).total_seconds())


def set_part_transcript_result(rec_id, part_index, status, paragraphs=None, error="", attempt=None):
    """合并单个分片的转写结果，并在全部就绪分片完成后结束该录音的转写阶段。"""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        if attempt is not None and not end_attempt(c, attempt, "interrupted" if status == "queued" else status, error):
            return False
        if status == "completed":
            part = c.execute("""SELECT start_offset,duration FROM recording_parts
                                WHERE recording_id=? AND part_index=?""", (rec_id, part_index)).fetchone()
            if not part:
                return False
            offset = float(part["start_offset"] or 0)
            incoming = json.loads(paragraphs or "[]")
            for group in incoming:
                for sentence in group:
                    sentence["start"] = round(float(sentence.get("start") or 0) + offset, 3)
                    sentence["end"] = round(float(sentence.get("end") or 0) + offset, 3)
            updated = c.execute("""UPDATE part_transcripts SET status='completed',paragraphs=?,processed=?,error=''
                                   WHERE recording_id=? AND part_index=? AND status='running'""",
                                (json.dumps(incoming, ensure_ascii=False), round(offset + float(part["duration"] or 0), 3),
                                 rec_id, part_index))
            if not updated.rowcount:
                return False
            completed = c.execute("""SELECT paragraphs,processed FROM part_transcripts
                                      WHERE recording_id=? AND status='completed' ORDER BY part_index""",
                                  (rec_id,)).fetchall()
            merged = [group for row in completed for group in json.loads(row["paragraphs"] or "[]")]
            payload = json.dumps(merged, ensure_ascii=False)
            c.execute("""UPDATE transcripts SET paragraphs=?,processed=?,transcript_chars=?,transcript_size=?
                         WHERE recording_id=?""",
                      (payload, max(row["processed"] for row in completed), *transcript_metrics(payload), rec_id))
        else:
            c.execute("""UPDATE part_transcripts SET status=?,error=?
                         WHERE recording_id=? AND part_index=? AND status='running'""",
                      (status, error, rec_id, part_index))
        _finish_partial_transcript(c, rec_id)
        if status == "completed":
            seconds = _attempt_seconds(c, attempt)
            if seconds:
                c.execute("""UPDATE recordings SET transcript_seconds=COALESCE(transcript_seconds,0)+?
                             WHERE id=?""", (seconds, rec_id))
        return True


def _finish_partial_transcript(c, rec_id):
    record = c.execute("SELECT status FROM recordings WHERE id=?", (rec_id,)).fetchone()
    if not record or record["status"] != "completed":
        return False
    failed = c.execute("""SELECT error FROM part_transcripts WHERE recording_id=? AND status='failed'
                           ORDER BY part_index LIMIT 1""", (rec_id,)).fetchone()
    c.execute("""UPDATE transcripts SET status=?,error=?
                 WHERE recording_id=? AND status='running'
                   AND EXISTS(SELECT 1 FROM part_transcripts WHERE recording_id=?)
                   AND NOT EXISTS(SELECT 1 FROM part_transcripts WHERE recording_id=? AND status IN ('queued','running'))""",
              ("failed" if failed else "completed", failed["error"] if failed else "", rec_id, rec_id, rec_id))
    return True


def finish_partial_transcript(rec_id):
    """任务停止后收尾：分段转写全部完成时才把整场转写标记为完成。"""
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        return _finish_partial_transcript(c, rec_id)


def add_paused_seconds(rec_id, seconds):
    if seconds <= 0:
        return
    with _conn() as c:
        c.execute("UPDATE recordings SET paused_seconds=COALESCE(paused_seconds,0)+? WHERE id=?",
                  (int(seconds), rec_id))


def get_setting(key, default=""):
    with _conn() as c:
        row = c.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key, value):
    set_settings({key: value})


def get_settings(keys):
    with _conn() as c:
        placeholders = ",".join("?" for _ in keys)
        return dict(c.execute(f"SELECT key,value FROM app_settings WHERE key IN ({placeholders})", keys))


def set_settings(settings):
    with _conn() as c:
        c.executemany("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                      settings.items())


def finish_recording(rec_id, file_path, duration, file_size, status="completed", error="", attempt=None):
    with _conn() as c:
        if attempt is not None and not end_attempt(c, attempt, status, error):
            return False
        c.execute(
            """UPDATE recordings SET end_time=COALESCE(NULLIF(end_time,''),?),duration=?,file_path=?,
                      file_size=?,status=?,error=?,raw_path=CASE WHEN ?='completed' THEN NULL ELSE raw_path END
               WHERE id=?""",
            (now_str(), duration, file_path, file_size, status, error, status, rec_id),
        )
        if status == "completed" and file_size > 0 and duration >= MIN_TRANSCRIPT_SECONDS:
            c.execute("INSERT OR IGNORE INTO transcripts(recording_id) VALUES(?)", (rec_id,))
        return True


def queue_attempt(conn, rec_id, stage, trigger):
    return conn.execute("""INSERT OR IGNORE INTO processing_attempts
                           (recording_id,stage,trigger,status,queued_at) VALUES(?,?,?,'queued',?)""",
                        (rec_id, stage, trigger, now_str())).rowcount == 1


def begin_attempt(conn, rec_id, stage):
    queue_attempt(conn, rec_id, stage, "initial")
    row = conn.execute("""SELECT id FROM processing_attempts
                          WHERE recording_id=? AND stage=? AND status='queued'""", (rec_id, stage)).fetchone()
    if row:
        conn.execute("UPDATE processing_attempts SET status='running',started_at=?,heartbeat_at=? WHERE id=?",
                     (now_str(), now_str(), row[0]))
        return row[0]
    return None


def end_attempt(conn, attempt, status, error=""):
    return conn.execute("""UPDATE processing_attempts SET status=?,error=?,ended_at=?
                           WHERE id=? AND status='running'""",
                        (status, error, now_str(), attempt)).rowcount == 1


def heartbeat(attempt):
    with _conn() as conn:
        return conn.execute("""UPDATE processing_attempts SET heartbeat_at=?
                               WHERE id=? AND status='running'""", (now_str(), attempt)).rowcount == 1


def claim_transcript(engine=None):
    part_job = claim_part_transcript(engine)
    if part_job:
        return part_job
    query = f"""SELECT recording_id,file_path,duration,processed,paragraphs FROM transcripts
               JOIN recordings r ON r.id=recording_id
               WHERE transcripts.status='queued' AND r.status='completed'
                 AND r.duration >= {MIN_TRANSCRIPT_SECONDS}
               ORDER BY recording_id LIMIT 1"""
    # 队列为空时只读返回，不抢写锁
    with _conn() as c:
        if c.execute(query).fetchone() is None:
            return None
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute(query).fetchone()
        if row:
            attempt = begin_attempt(c, row[0], "transcript")
            if attempt is None:
                return None
            if engine:
                c.execute("UPDATE recordings SET transcript_engine=? WHERE id=?", (engine, row[0]))
            c.execute("UPDATE transcripts SET status='running' WHERE recording_id=?", (row[0],))
            return {**dict(row), "attempt": attempt}


def mark_transcript_engine(rec_id, attempt, engine):
    with _conn() as c:
        return c.execute("""UPDATE recordings SET transcript_engine=? WHERE id=?
                            AND EXISTS(SELECT 1 FROM processing_attempts
                                       WHERE id=? AND recording_id=? AND stage='transcript' AND status='running')""",
                         (engine, rec_id, attempt, rec_id)).rowcount == 1


def transcript_metrics(paragraphs):
    if not paragraphs:
        return 0, 0
    chars = sum(not char.isspace() for group in json.loads(paragraphs)
                for sentence in group for char in sentence["text"])
    return chars, len(paragraphs.encode("utf-8"))


def checkpoint(rec_id, processed, paragraphs, attempt=None):
    with _conn() as c:
        return c.execute("""UPDATE transcripts SET processed=?, paragraphs=?,
                                transcript_chars=?, transcript_size=?
                            WHERE recording_id=? AND status='running'
                            AND (? IS NULL OR EXISTS(SELECT 1 FROM processing_attempts
                                                     WHERE id=? AND status='running'))""",
                         (processed, paragraphs, *transcript_metrics(paragraphs), rec_id, attempt, attempt)).rowcount == 1


def set_transcript_result(rec_id, status, paragraphs=None, error="", attempt=None):
    chars, size = (None, None) if paragraphs is None else transcript_metrics(paragraphs)
    with _conn() as c:
        if attempt is None:
            c.execute("BEGIN IMMEDIATE")
            row = c.execute("""SELECT id FROM processing_attempts WHERE recording_id=?
                               AND stage='transcript' AND status='running'""", (rec_id,)).fetchone()
            attempt = row[0] if row else None
        if attempt is not None and not end_attempt(c, attempt, "interrupted" if status == "queued" else status, error):
            return
        c.execute("""UPDATE transcripts SET status=?, paragraphs=COALESCE(?,paragraphs), error=?,
                            transcript_chars=COALESCE(?,transcript_chars), transcript_size=COALESCE(?,transcript_size)
                     WHERE recording_id=? AND status='running'""", (status, paragraphs, error, chars, size, rec_id))
        if status == "completed":
            seconds = _attempt_seconds(c, attempt)
            if seconds:
                c.execute("UPDATE recordings SET transcript_seconds=? WHERE id=?", (seconds, rec_id))


def recover_transcripts():
    with _conn() as c:
        c.execute("UPDATE part_transcripts SET status='queued' WHERE status='running'")
        c.execute("UPDATE transcripts SET status='queued' WHERE status='running'")
        c.execute("""UPDATE recordings SET status='failed', error='服务中断，录音未正常保存',
                     end_time=COALESCE(NULLIF(end_time,''),?) WHERE status IN ('recording','stopping','saving')""",
                  (now_str(),))
        c.execute("""UPDATE processing_attempts SET status='interrupted',ended_at=?,error='服务重启'
                     WHERE status='running'""", (now_str(),))


def request_transcript(rec_id):
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        changed = c.execute(f"""INSERT INTO transcripts(recording_id)
                     SELECT id FROM recordings WHERE id=? AND status='completed' AND duration >= {MIN_TRANSCRIPT_SECONDS}
                     ON CONFLICT(recording_id) DO UPDATE SET status='queued', error='', paragraphs=NULL, processed=0,
                                                            transcript_chars=0, transcript_size=0
                     WHERE status='failed'""", (rec_id,)).rowcount
        if changed:
            c.execute("""UPDATE part_transcripts SET status='queued',error='',paragraphs=NULL,processed=0
                         WHERE recording_id=? AND status='failed'""", (rec_id,))
            c.execute("UPDATE recordings SET transcript_seconds=0 WHERE id=?", (rec_id,))
            queue_attempt(c, rec_id, "transcript", "manual")
        return bool(changed)


def get_transcript(rec_id):
    with _conn() as c:
        row = c.execute("""SELECT status, paragraphs, processed, error, transcript_chars, transcript_size
                           FROM transcripts WHERE recording_id=?""",
                        (rec_id,)).fetchone()
        return dict(row) if row else {"status": "unavailable", "paragraphs": None, "error": "",
                                     "transcript_chars": 0, "transcript_size": 0}


def get_recording(rec_id):
    with _conn() as c:
        r = c.execute("SELECT * FROM recordings WHERE id=?", (rec_id,)).fetchone()
    return dict(r) if r else None


def delete_recording(rec_id):
    with _conn() as c:
        c.execute("DELETE FROM recordings WHERE id=?", (rec_id,))


def delete_recordings_by_task(task_id):
    with _conn() as c:
        c.execute("DELETE FROM recordings WHERE task_id=?", (task_id,))


def dashboard_stats():
    """看板统计：任务概览 + 产物概览 + 今日数据 + 最近产物。"""
    today = datetime.now().strftime("%Y-%m-%d")
    prefix = today + "%"
    with _conn() as c:
        rec = c.execute("""SELECT COUNT(*) AS total,
                                  SUM(status IN ('completed','transcript_only')) AS completed,
                                  SUM(status='failed') AS failed,
                                  COALESCE(SUM(duration),0) AS duration,
                                  COALESCE(SUM(file_size),0) AS size,
                                  SUM(start_time LIKE ?) AS today_count,
                                  COALESCE(SUM(CASE WHEN start_time LIKE ? THEN duration ELSE 0 END),0) AS today_duration,
                                  COALESCE(SUM(CASE WHEN start_time LIKE ? THEN file_size ELSE 0 END),0) AS today_size
                           FROM recordings""", (prefix, prefix, prefix)).fetchone()
        tasks = c.execute("SELECT COUNT(*) AS total, COALESCE(SUM(enabled=1),0) AS enabled FROM tasks").fetchone()
        removed = c.execute("SELECT * FROM removed_recording_totals WHERE id=1").fetchone()
        transcript_chars, transcript_size = c.execute(
            "SELECT COALESCE(SUM(transcript_chars),0), COALESCE(SUM(transcript_size),0) FROM transcripts"
        ).fetchone()
    task_total, task_enabled = tasks["total"], tasks["enabled"]
    rec_total, rec_completed, rec_failed = rec["total"], rec["completed"] or 0, rec["failed"] or 0
    total_duration, total_size = rec["duration"], rec["size"]
    today_count, today_duration, today_size = rec["today_count"] or 0, rec["today_duration"], rec["today_size"]
    recent = list_recordings(limit=10)
    return {
        "task_total": task_total,
        "task_enabled": task_enabled,
        "rec_total": rec_total,
        "rec_completed": rec_completed,
        "rec_failed": rec_failed,
        "total_duration": total_duration,
        "total_size": total_size,
        "lifetime_duration": total_duration + removed["duration"],
        "lifetime_audio_size": total_size + removed["file_size"],
        "lifetime_count": rec_completed + rec_failed + removed["count"],
        "transcript_chars": transcript_chars,
        "transcript_size": transcript_size,
        "today_count": today_count,
        "today_duration": today_duration,
        "today_size": today_size,
        "recent": recent,
    }
