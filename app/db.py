# -*- coding: utf-8 -*-
"""SQLite 数据层：任务表 + 产物表"""
import json
import sqlite3
import os
from datetime import datetime

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(BASE_DIR, "storage", "recorder.db")
STORAGE_DIR = os.path.join(BASE_DIR, "storage", "recordings")
# 录音库只展示最近 5000 条，避免深分页拖慢查询。
RECORDINGS_VIEW_LIMIT = 5000

os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
os.makedirs(STORAGE_DIR, exist_ok=True)


def _conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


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
def list_tasks(with_counts=False):
    with _conn() as c:
        if with_counts:
            rows = c.execute("""SELECT t.*, COALESCE(r.n,0) AS recording_count FROM tasks t
                                LEFT JOIN (SELECT task_id, COUNT(*) AS n FROM recordings GROUP BY task_id) r
                                ON r.task_id=t.id ORDER BY t.id DESC""").fetchall()
        else:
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
        rows = c.execute("""SELECT id, recording_id, part_index, file_path, start_offset, duration, file_size
                            FROM recording_parts WHERE recording_id=? ORDER BY part_index""", (rec_id,)).fetchall()
    return [dict(r) for r in rows]


def replace_parts(rec_id, parts):
    """原子替换录音的所有分片；parts 为 (part_index, file_path, start_offset, duration, file_size) 列表。"""
    with _conn() as c:
        c.execute("DELETE FROM recording_parts WHERE recording_id=?", (rec_id,))
        c.executemany(
            """INSERT INTO recording_parts(recording_id,part_index,file_path,start_offset,duration,file_size)
               VALUES(?,?,?,?,?,?)""",
            ((rec_id, *part) for part in parts),
        )


def get_setting(key, default=""):
    with _conn() as c:
        row = c.execute("SELECT value FROM app_settings WHERE key=?", (key,)).fetchone()
    return row[0] if row else default


def set_setting(key, value):
    with _conn() as c:
        c.execute("INSERT INTO app_settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                  (key, value))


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
        if status == "completed" and file_size > 0:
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


def claim_transcript():
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        row = c.execute("""SELECT recording_id,file_path,duration,processed,paragraphs FROM transcripts
                           JOIN recordings ON id=recording_id
                           WHERE transcripts.status='queued' AND recordings.status='completed'
                           ORDER BY recording_id LIMIT 1""").fetchone()
        if row:
            attempt = begin_attempt(c, row[0], "transcript")
            if attempt is None:
                return None
            c.execute("UPDATE transcripts SET status='running' WHERE recording_id=?", (row[0],))
            return {**dict(row), "attempt": attempt}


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


def recover_transcripts():
    with _conn() as c:
        c.execute("UPDATE transcripts SET status='queued' WHERE status='running'")
        c.execute("""UPDATE recordings SET status='failed', error='服务中断，录音未正常保存',
                     end_time=COALESCE(NULLIF(end_time,''),?) WHERE status IN ('recording','stopping','saving')""",
                  (now_str(),))
        c.execute("""UPDATE processing_attempts SET status='interrupted',ended_at=?,error='服务重启'
                     WHERE status='running'""", (now_str(),))


def request_transcript(rec_id):
    with _conn() as c:
        c.execute("BEGIN IMMEDIATE")
        changed = c.execute("""INSERT INTO transcripts(recording_id)
                     SELECT id FROM recordings WHERE id=? AND status='completed'
                     ON CONFLICT(recording_id) DO UPDATE SET status='queued', error='', paragraphs=NULL, processed=0,
                                                            transcript_chars=0, transcript_size=0
                     WHERE status='failed'""", (rec_id,)).rowcount
        if changed:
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
    with _conn() as c:
        c.execute("BEGIN")
        task_total = c.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        task_enabled = c.execute("SELECT COUNT(*) FROM tasks WHERE enabled=1").fetchone()[0]
        rec_total = c.execute("SELECT COUNT(*) FROM recordings").fetchone()[0]
        rec_completed = c.execute("SELECT COUNT(*) FROM recordings WHERE status IN ('completed','transcript_only')").fetchone()[0]
        rec_failed = c.execute("SELECT COUNT(*) FROM recordings WHERE status='failed'").fetchone()[0]
        total_duration = c.execute("SELECT COALESCE(SUM(duration),0) FROM recordings").fetchone()[0]
        total_size = c.execute("SELECT COALESCE(SUM(file_size),0) FROM recordings").fetchone()[0]
        removed = c.execute("SELECT * FROM removed_recording_totals WHERE id=1").fetchone()
        transcript_chars, transcript_size = c.execute(
            "SELECT COALESCE(SUM(transcript_chars),0), COALESCE(SUM(transcript_size),0) FROM transcripts"
        ).fetchone()
        today_count = c.execute(
            "SELECT COUNT(*) FROM recordings WHERE start_time LIKE ?", (today + "%",)
        ).fetchone()[0]
        today_duration = c.execute(
            "SELECT COALESCE(SUM(duration),0) FROM recordings WHERE start_time LIKE ?", (today + "%",)
        ).fetchone()[0]
        today_size = c.execute(
            "SELECT COALESCE(SUM(file_size),0) FROM recordings WHERE start_time LIKE ?", (today + "%",)
        ).fetchone()[0]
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
