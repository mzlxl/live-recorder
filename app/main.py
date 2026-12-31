# -*- coding: utf-8 -*-
"""FastAPI 入口：REST API + 前端静态页 + 产物静态服务。"""
import asyncio
import json
import logging
import os
import re
import secrets
import sqlite3
import time
from bisect import bisect_right
from collections import deque
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit, quote
from contextlib import asynccontextmanager
from typing import Annotated, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, PositiveInt, field_validator

ALLOWED_INTERVALS = (5, 10, 15, 20, 30, 45, 60, 90, 120)

# 慢速模型请求并发上限：避免占满 anyio 线程池导致所有 API（含健康检查）排队卡死
MAX_CONCURRENT_AI_REQUESTS = 4
_ai_semaphore = asyncio.Semaphore(MAX_CONCURRENT_AI_REQUESTS)


def validate_hhmm(value):
    if value is None or value == "":
        return value
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value):
        raise ValueError("时间格式必须为 HH:MM")
    return value


def validate_interval(value):
    if value is not None and value not in ALLOWED_INTERVALS:
        raise ValueError("检查频率必须是 5/10/15/20/30/45/60/90/120 分钟之一")
    return value

import config
from app import auth, cleanup, db, digest, executor, fsutils, knowledge, processing, transcription, worker
from app.scheduler import scheduler, reload_jobs, reload_cleanup_job
from app.platforms import list_platforms
from app.recorder import current_recorder, detect_ffmpeg
from app.recorder.loopback import LoopbackCapture


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.credentials = auth.load_credentials(config.AUTH_FILE)
    app.state.sessions = {}
    app.state.login_attempts = deque()
    db.init_db()
    knowledge.init()
    digest.init()
    processing.recover_interrupted_recordings()
    reload_jobs()
    reload_cleanup_job()
    digest.reload_schedule(scheduler)
    digest.catch_up()
    scheduler.add_job(digest.run_pending, "interval", seconds=10, id="daily_digest_worker",
                      replace_existing=True, coalesce=True, max_instances=1)
    scheduler.add_job(processing.nightly_retries, "cron", hour=2, minute=0, id="processing_retries",
                      replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=300)
    scheduler.add_job(processing.expire_attempts, "interval", minutes=1, id="processing_watchdog",
                      replace_existing=True, coalesce=True, max_instances=1, misfire_grace_time=300)
    scheduler.start()
    transcription.start()
    worker.start()
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)
        executor.stop_all()
        worker.stop()


app = FastAPI(title="直播录制系统", lifespan=lifespan)
SESSION_COOKIE = "recorder_session"
SESSION_SECONDS = 12 * 60 * 60
PUBLIC_ROUTES = {("GET", "/login"), ("GET", "/healthz"), ("POST", "/api/login")}


@app.middleware("http")
async def require_login(request: Request, call_next):
    method, path = request.method, request.url.path
    if method not in {"GET", "HEAD", "OPTIONS"}:
        scheme = "https" if config.AUTH_SECURE_COOKIE else request.url.scheme
        origin = request.headers.get("origin")
        if ((origin is not None and origin != f"{scheme}://{request.url.netloc}")
                or request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}):
            return JSONResponse({"detail": "拒绝跨站请求"}, status_code=403)

    if (method, path) not in PUBLIC_ROUTES:
        token = request.cookies.get(SESSION_COOKIE)
        sessions = request.app.state.sessions
        if sessions.get(token, 0) <= time.monotonic():
            sessions.pop(token, None)
            if path == "/api" or path.startswith(("/api/", "/recordings/")) or path == "/recordings":
                return JSONResponse({"detail": "请先登录"}, status_code=401,
                                    headers={"Cache-Control": "no-store"})
            return RedirectResponse("/login", status_code=303, headers={"Cache-Control": "no-store"})

    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz", include_in_schema=False)
async def health():
    return {"ok": True}


@app.get("/login", include_in_schema=False)
def login_page():
    return FileResponse(os.path.join(config.WEB_DIR, "login.html"))


@app.post("/api/login", include_in_schema=False)
async def login(request: Request):
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "请发送 JSON")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 4096:
            raise HTTPException(413, "登录请求过大")
        body.extend(chunk)
    try:
        data = json.loads(body)
        username, password = data["username"], data["password"]
        if not isinstance(username, str) or not 1 <= len(username) <= 64:
            raise ValueError
        if not isinstance(password, str) or not 1 <= len(password) <= 256:
            raise ValueError
        password.encode("utf-8")
    except (ValueError, TypeError, KeyError, RecursionError):
        raise HTTPException(400, "登录请求格式无效") from None

    now = time.monotonic()
    attempts = request.app.state.login_attempts
    while attempts and attempts[0] <= now - 60:
        attempts.popleft()
    if len(attempts) >= 10:
        raise HTTPException(429, "登录请求过多，请稍后再试")
    attempts.append(now)
    if not await run_in_threadpool(auth.valid_login, request.app.state.credentials, username, password):
        raise HTTPException(401, "用户名或密码错误")
    if now in attempts:
        attempts.remove(now)

    sessions = request.app.state.sessions
    now = time.monotonic()
    for token, expires in list(sessions.items()):
        if expires <= now:
            del sessions[token]
    sessions.pop(request.cookies.get(SESSION_COOKIE), None)
    token = secrets.token_urlsafe(32)
    sessions[token] = now + SESSION_SECONDS
    response = Response(status_code=204)
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                        secure=config.AUTH_SECURE_COOKIE, samesite="strict")
    return response


@app.post("/api/logout", include_in_schema=False)
async def logout(request: Request):
    request.app.state.sessions.pop(request.cookies.get(SESSION_COOKIE), None)
    response = Response(status_code=204)
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=config.AUTH_SECURE_COOKIE, samesite="strict")
    return response


# ---------- 模型 ----------
class TaskIn(BaseModel):
    name: str
    platform: str = "douyin"
    anchor_home: str
    anchor_name: str = ""
    cron: str = "*/10 * * * *"
    interval_minutes: Optional[int] = None
    scan_start: str = ""
    scan_end: str = ""
    knowledge_base_id: PositiveInt | None = None

    @field_validator("interval_minutes")
    @classmethod
    def check_interval(cls, v):
        return validate_interval(v)

    @field_validator("scan_start", "scan_end")
    @classmethod
    def check_time(cls, v):
        return validate_hhmm(v)


class TaskUpdate(BaseModel):
    name: Optional[str] = None
    platform: Optional[str] = None
    anchor_home: Optional[str] = None
    anchor_name: Optional[str] = None
    cron: Optional[str] = None
    interval_minutes: Optional[int] = None
    enabled: Optional[bool] = None
    scan_start: Optional[str] = None
    scan_end: Optional[str] = None
    knowledge_base_id: PositiveInt | None = None

    @field_validator("interval_minutes")
    @classmethod
    def check_interval(cls, v):
        return validate_interval(v)

    @field_validator("scan_start", "scan_end")
    @classmethod
    def check_time(cls, v):
        return validate_hhmm(v)


# ---------- 元信息 ----------
@app.get("/api/platforms")
def api_platforms():
    return list_platforms()


@app.get("/api/status")
def api_status():
    rec = current_recorder()
    ffmpeg_bin = detect_ffmpeg()
    system_ready = bool(ffmpeg_bin and rec.device_ready())
    loopback_ready = bool(ffmpeg_bin and LoopbackCapture.SUPPORTED
                           and LoopbackCapture("", "").available())
    browser_ready = bool(ffmpeg_bin and config.browser_available())
    mode = "system" if system_ready else ("loopback" if loopback_ready else "browser")
    hints = {
        "system": rec.device_hint,
        "loopback": "未检测到虚拟声卡，已自动启用 Windows WASAPI 回环录系统输出（无需额外驱动）",
        "browser": "未检测到虚拟声卡，已自动启用浏览器内音频采集（macOS/Linux 无需额外驱动）",
    }
    running = executor.active_tasks()
    return {
        "ffmpeg": ffmpeg_bin,
        "browser": config.BROWSER_EXECUTABLE,
        "recorder_device_ready": system_ready or loopback_ready or browser_ready,
        "system_audio_ready": system_ready,
        "capture_mode": mode,
        "device_hint": hints[mode],
        "desktop_files": fsutils.desktop_available(),
        "running": running,
        "max_concurrent": config.MAX_CONCURRENT_RECORDINGS,
        "active_recordings": len(running),
    }


# ---------- 任务 ----------
@app.get("/api/tasks")
def api_tasks():
    tasks = db.list_tasks(with_counts=True)
    for t in tasks:
        t["running"] = executor.is_running(t["id"])
        t["paused"] = executor.is_paused(t["id"])
        t["paused_at"] = executor.paused_since(t["id"])
        t["capturing"] = executor.is_capturing(t["id"])
        t["stopping"] = bool(executor.stopping_recording(t["id"]))
        t["last_result"] = executor.last_result.get(t["id"], "")
    return tasks


def validate_task(fields):
    if fields.get("knowledge_base_id") is not None and not knowledge.has_base(fields["knowledge_base_id"]):
        raise HTTPException(422, "知识库不存在")
    if "name" in fields and not fields["name"].strip():
        raise HTTPException(422, "请填写任务名称")
    if fields.get("platform", "douyin") != "douyin":
        raise HTTPException(422, "请选择已支持的直播平台")
    if "anchor_home" in fields:
        try:
            url = urlsplit(fields["anchor_home"])
            valid = url.scheme in ("http", "https") and url.hostname in ("douyin.com", "www.douyin.com")
            valid = valid and re.fullmatch(r"/user/[\w-]+/?", url.path)
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(422, "请填写有效的抖音主播主页")


@app.post("/api/tasks")
def api_create(task: TaskIn):
    validate_task(task.model_dump())
    tid = db.create_task(task.name, task.anchor_home, task.platform, task.anchor_name,
                         task.cron, task.scan_start, task.scan_end, task.interval_minutes, task.knowledge_base_id)
    reload_jobs()
    return {"id": tid}


@app.put("/api/tasks/{task_id}")
def api_update(task_id: int, task: TaskUpdate):
    if not db.get_task(task_id):
        raise HTTPException(404, "任务不存在")
    fields = {k: v for k, v in task.model_dump().items() if v is not None}
    if "knowledge_base_id" in task.model_fields_set:
        fields["knowledge_base_id"] = task.knowledge_base_id
    if not fields:
        return {"ok": True}
    validate_task(fields)
    db.update_task(task_id, **fields)
    reload_jobs()
    return {"ok": True}


@app.delete("/api/tasks/{task_id}")
def api_delete(task_id: int, delete_files: bool = False):
    if executor.is_running(task_id):
        raise HTTPException(409, "请先结束录制或等待检查完成")
    if not db.get_task(task_id):
        raise HTTPException(404, "任务不存在")
    if delete_files:
        for r in db.list_recordings(task_id):
            fp = r.get("file_path")
            if fp and os.path.exists(fp):
                try:
                    os.remove(fp)
                except OSError as exc:
                    raise HTTPException(409, "无法删除音频，请关闭占用文件的程序后重试") from exc
    db.delete_recordings_by_task(task_id)
    db.delete_task(task_id)
    reload_jobs()
    return {"ok": True}


@app.post("/api/tasks/{task_id}/run")
def api_run(task_id: int):
    task = db.get_task(task_id)
    if not task:
        raise HTTPException(404, "任务不存在")
    reason = executor.start_recording(task)
    if reason:
        raise HTTPException(409, reason)
    return {"ok": True, "msg": "已触发，稍后查看产物"}


@app.post("/api/tasks/{task_id}/pause")
def api_pause(task_id: int):
    if not executor.is_running(task_id):
        raise HTTPException(400, "该任务未在录制中")
    return {"ok": executor.pause_task(task_id)}


@app.post("/api/tasks/{task_id}/resume")
def api_resume(task_id: int):
    if not executor.is_running(task_id):
        raise HTTPException(400, "该任务未在录制中")
    return {"ok": executor.resume_task(task_id)}


@app.post("/api/tasks/{task_id}/stop")
def api_stop(task_id: int):
    if not executor.is_running(task_id):
        raise HTTPException(400, "该任务未在录制中")
    return {"ok": executor.stop_task(task_id)}


# ---------- 产物 ----------
def with_file_info(rec):
    fp = rec.get("file_path")
    try:
        exists = bool(fp and os.path.isfile(fp) and os.path.getsize(fp) > 0)
    except FileNotFoundError:  # 同时进行的清理可能刚移除了文件
        exists = False
    rec["file_exists"] = exists
    rec["file_url"] = "/recordings/" + quote(os.path.basename(fp)) if fp and exists else None
    return rec


@app.get("/api/recordings")
def api_recordings(task_id: Optional[int] = None, limit: int = 200):
    limit = min(max(1, limit), 2000)
    return processing.attach([with_file_info(r) for r in db.list_recordings(task_id, limit=limit)])


@app.get("/api/recordings/page")
def api_recordings_page(task_id: Optional[int] = None, page: int = 1, page_size: int = 20):
    if page < 1 or page_size not in (20, 50, 100):
        raise HTTPException(400, "分页参数无效")
    offset = (page - 1) * page_size
    total = db.count_recordings(task_id)
    rows = (
        db.list_recordings(task_id, limit=min(page_size, total - offset), offset=offset)
        if offset < total
        else []
    )
    return {
        "items": processing.attach([with_file_info(r) for r in rows]),
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@app.get("/api/recordings/{rec_id}")
def api_recording(rec_id: int):
    rec = db.get_recording(rec_id)
    if not rec:
        raise HTTPException(404, "录音不存在")
    task = db.get_task(rec["task_id"])
    result = processing.attach([with_file_info({**rec, "task_name": task["name"] if task else ""})], detail=True)[0]
    result["parts"] = db.list_parts(rec_id)
    return result


@app.post("/api/recordings/{rec_id}/processing/{stage}/retry")
def api_retry_processing(rec_id: int, stage: str):
    if not db.get_recording(rec_id):
        raise HTTPException(404, "录音不存在")
    if not processing.retry(rec_id, stage):
        raise HTTPException(409, "该阶段当前无法重试，请检查处理状态、所需的音频或文稿及模型配置")
    return {"ok": True}


class TranscriptEngineIn(BaseModel):
    engine: str
    fallback: Optional[str] = None


def transcript_cloud_readiness():
    return {
        "groq": bool(config.groq_settings()["api_key"]),
        "cloudflare": bool(config.cloudflare_asr_settings()["api_key"]),
    }


@app.get("/api/transcript-engine")
def api_transcript_engine():
    engine, fallback = transcription.engine_settings()
    readiness = transcript_cloud_readiness()
    return {
        "engine": engine,
        "fallback": fallback,
        "options": list(transcription.ENGINE_LABELS),
        "siliconflow_ready": bool(config.siliconflow_settings()["api_key"]),
        **{f"{name}_ready": ready for name, ready in readiness.items()},
        "model": config.SILICONFLOW_MODEL,
    }


@app.put("/api/transcript-engine")
def api_save_transcript_engine(body: TranscriptEngineIn):
    if body.engine not in transcription.ENGINE_LABELS:
        raise HTTPException(422, "请选择默认转写引擎")
    fallback = body.fallback or ""
    if "fallback" not in body.model_fields_set:
        current, fallback = transcription.engine_settings()
        if fallback == body.engine:
            fallback = current
    if fallback and fallback not in transcription.ENGINE_LABELS:
        raise HTTPException(422, "备用转写引擎无效")
    if fallback == body.engine:
        raise HTTPException(422, "默认和备用转写引擎不能相同")
    for name, ready in transcript_cloud_readiness().items():
        if name in (body.engine, fallback) and not ready:
            raise HTTPException(422, f"服务端未完整配置 {transcription.ENGINE_LABELS[name]} 凭据")
    db.set_settings({"transcription_engine": body.engine, "transcription_fallback": fallback})
    return {"ok": True, "engine": body.engine, "fallback": fallback}


class KnowledgeBaseIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class KnowledgeQuery(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    previous_question: str = Field(default="", max_length=500)
    task_id: PositiveInt | None = None
    date_from: date | None = None
    date_to: date | None = None

    @field_validator("question")
    @classmethod
    def check_question(cls, value):
        if not value.strip():
            raise ValueError("请输入问题或关键词")
        return value.strip()

    def filters(self):
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise HTTPException(422, "开始日期不能晚于结束日期")
        return {"task_id": self.task_id, "date_from": self.date_from, "date_to": self.date_to}


class ChatTurn(BaseModel):
    question: str = Field(max_length=500)
    answer: str = Field(max_length=2000)


class KnowledgeAsk(KnowledgeQuery):
    history: list[ChatTurn] = Field(default_factory=list, max_length=4)
    conversation_id: PositiveInt | None = None
    request_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


@app.get("/api/knowledge-model")
def api_model_settings():
    settings = knowledge.model_settings()
    return {"chat_enabled": bool(knowledge.model_name("CHAT", settings)),
            "embedding_enabled": bool(knowledge.model_name("EMBEDDING", settings))}


@app.get("/api/knowledge-bases")
def api_knowledge_bases():
    return knowledge.list_bases()


@app.post("/api/knowledge-bases", status_code=201)
def api_create_knowledge_base(body: KnowledgeBaseIn):
    name = body.name.strip()
    if not name:
        raise HTTPException(422, "请输入知识库名称")
    try:
        return {"id": knowledge.create_base(name)}
    except sqlite3.IntegrityError as exc:
        raise HTTPException(409, "知识库名称已存在") from exc


def require_knowledge_base(base_id):
    if not knowledge.has_base(base_id):
        raise HTTPException(404, "知识库不存在")


@app.get("/api/knowledge-bases/{base_id}/sources")
def api_knowledge_sources(base_id: int):
    require_knowledge_base(base_id)
    return knowledge.sources(base_id)


@app.get("/api/knowledge-bases/{base_id}/conversations")
def api_knowledge_conversations(base_id: int, before: PositiveInt | None = None):
    require_knowledge_base(base_id)
    return knowledge.conversations(base_id, before)


@app.post("/api/knowledge-bases/{base_id}/conversations", status_code=201)
def api_create_knowledge_conversation(base_id: int):
    require_knowledge_base(base_id)
    return {"id": knowledge.create_conversation(base_id)}


@app.get("/api/knowledge-bases/{base_id}/conversations/{conversation_id}/turns")
def api_knowledge_turns(base_id: int, conversation_id: int, before: PositiveInt | None = None):
    page = knowledge.conversation_turns(base_id, conversation_id, before)
    if page is None:
        raise HTTPException(404, "会话不存在")
    return page


@app.post("/api/knowledge-bases/{base_id}/sources/{rec_id}/retry")
def api_retry_knowledge_source(base_id: int, rec_id: int):
    require_knowledge_base(base_id)
    if not processing.retry(rec_id, "knowledge", base_id=base_id):
        raise HTTPException(409, "没有可重试的整理任务")
    return {"ok": True}


@app.post("/api/knowledge-bases/{base_id}/search")
async def api_knowledge_search(base_id: int, body: KnowledgeQuery):
    def work():
        require_knowledge_base(base_id)
        return {"matches": knowledge.search(base_id, body.question, **body.filters())}

    async with _ai_semaphore:
        return await run_in_threadpool(work)


def prepare_knowledge_answer(base_id, body):
    require_knowledge_base(base_id)
    history = [turn.model_dump() for turn in body.history]
    previous = body.previous_question
    after_id = None
    saved = None
    if body.conversation_id is not None:
        page = knowledge.conversation_turns(base_id, body.conversation_id, limit=4)
        if page is None:
            raise HTTPException(404, "会话不存在")
        items = page["items"]
        after_id = items[-1]["id"] if items else None
        history = [{"question": turn["question"], "answer": turn["result"]["answer"][:2000]} for turn in items]
        previous = ""
        saved = knowledge.saved_turn(body.conversation_id, body.request_id)
        if saved is not None and saved[0] != body.question:
            raise HTTPException(409, "该消息标识已被其他问题使用")
    previous = history[-1]["question"] if history else previous
    return (base_id, body.question, previous.strip(), history), body.filters(), after_id, saved


def finish_knowledge_answer(body, result, after_id):
    if body.conversation_id is None or not result.get("answer") or result.get("error"):
        return result
    try:
        if knowledge.save_turn(body.conversation_id, body.request_id, body.question, result, after_id):
            return result
        saved = knowledge.saved_turn(body.conversation_id, body.request_id)
        if saved is not None and saved[0] == body.question:
            return saved[1]
        return {**result, "error": "会话在回答期间已更新，本轮未保存。请重新打开会话后重试。"}
    except sqlite3.Error:
        logging.exception("知识库问答保存失败")
        return {**result, "error": "回答未保存到历史记录，请稍后重试。"}


@app.post("/api/knowledge-bases/{base_id}/ask")
async def api_knowledge_ask(base_id: int, body: KnowledgeAsk):
    def work():
        args, filters, after_id, saved = prepare_knowledge_answer(base_id, body)
        if saved is not None:
            return saved[1]
        return finish_knowledge_answer(body, knowledge.ask(*args, **filters), after_id)

    async with _ai_semaphore:
        return await run_in_threadpool(work)


@app.post("/api/knowledge-bases/{base_id}/ask/stream")
async def api_knowledge_ask_stream(base_id: int, body: KnowledgeAsk, request: Request):
    args, filters, after_id, saved = await run_in_threadpool(prepare_knowledge_answer, base_id, body)

    async def generate():
        if saved is not None:
            yield json.dumps({**saved[1], "type": "complete"}, ensure_ascii=False) + "\n"
            return
        events = knowledge.stream_answer(*args, **filters)
        async with _ai_semaphore:
            try:
                while True:
                    event = await run_in_threadpool(next, events, None)
                    if event is None:
                        break
                    if event["type"] == "complete":
                        if await request.is_disconnected():
                            break
                        result = {key: value for key, value in event.items() if key != "type"}
                        result = await run_in_threadpool(finish_knowledge_answer, body, result, after_id)
                        yield json.dumps({**result, "type": "complete"}, ensure_ascii=False) + "\n"
                        break
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            finally:
                events.close()

    return StreamingResponse(generate(), media_type="application/x-ndjson",
                             headers={"X-Accel-Buffering": "no"})


def transcript_result(rec_id):
    rec = db.get_recording(rec_id)
    if not rec:
        raise HTTPException(404, "录音不存在")
    result = db.get_transcript(rec_id)
    if db.is_short_recording(rec) and result["status"] != "completed":
        result.update(status="skipped", error="", paragraphs=None)
    return result


@app.get("/api/recordings/{rec_id}/transcript")
def api_transcript(rec_id: int, page: Annotated[int | None, Query(ge=1)] = None,
                   page_size: Annotated[int, Query(ge=1, le=100)] = 30,
                   at: Annotated[float | None, Query(ge=0, allow_inf_nan=False)] = None):
    result = transcript_result(rec_id)
    paginated = page is not None or at is not None
    groups = json.loads(result["paragraphs"] or "[]") if not paginated or result["status"] == "completed" else []
    if paginated:
        groups = [group for group in groups if group]
        total = len(groups)
        pages = max(1, (total + page_size - 1) // page_size)
        if at is not None:
            index = max(0, bisect_right(groups, at, key=lambda group: float(group[0]["start"])) - 1)
            page = index // page_size + 1
        page = min(page or 1, pages)
        result["pagination"] = {"page": page, "pages": pages, "total": total,
                                "sentences": sum(map(len, groups))}
        start = (page - 1) * page_size
        groups = groups[start:start + page_size]
    result["paragraphs"] = groups
    for group in groups:
        for sentence in group:
            sentence["text"] = transcription.simplified_text(sentence["text"])
    return result


@app.get("/api/recordings/{rec_id}/transcript/text", response_class=PlainTextResponse)
def api_transcript_text(rec_id: int):
    result = transcript_result(rec_id)
    if result["status"] != "completed":
        raise HTTPException(409, "文稿尚未完成")
    groups = json.loads(result["paragraphs"] or "[]")
    return "\n\n".join(" ".join(transcription.simplified_text(line["text"]) for line in group)
                       for group in groups if group)


@app.post("/api/recordings/{rec_id}/transcript")
def api_request_transcript(rec_id: int):
    rec = db.get_recording(rec_id)
    if not rec:
        raise HTTPException(404, "录音不存在")
    if db.is_short_recording(rec):
        raise HTTPException(409, f"录音不足 {db.MIN_TRANSCRIPT_SECONDS} 秒，已跳过转写")
    if rec["status"] != "completed" or not with_file_info(rec)["file_exists"]:
        raise HTTPException(409, "需要已完成且文件可用的录音")
    if db.get_transcript(rec_id)["status"] == "unavailable" and db.request_transcript(rec_id):
        return {"ok": True}
    if not processing.retry(rec_id, "transcript"):
        raise HTTPException(409, "只有失败的转写可以重试")
    return {"ok": True}


_audio_size_cache = {"signature": None, "size": 0}


def _remaining_audio_size():
    """音频目录大小缓存；目录条目或 mtime 变化时重新统计。"""
    try:
        st = os.stat(config.STORAGE_DIR)
        signature = (st.st_mtime_ns, st.st_ctime_ns)
    except OSError:
        return 0
    if _audio_size_cache["signature"] == signature:
        return _audio_size_cache["size"]
    size = 0
    with os.scandir(config.STORAGE_DIR) as files:
        for entry in files:
            if not entry.name.lower().endswith((".m4a", ".wav")):
                continue
            try:
                if entry.is_file(follow_symlinks=False):
                    size += entry.stat(follow_symlinks=False).st_size
            except FileNotFoundError:
                continue  # 清理可能与总览刷新同时发生
    _audio_size_cache.update(signature=signature, size=size)
    return size


@app.get("/api/dashboard")
def api_dashboard():
    stats = db.dashboard_stats()
    audio_size = _remaining_audio_size()
    stats["remaining_audio_size"] = audio_size
    stats["remaining_storage_size"] = audio_size + stats["transcript_size"]
    running = [db.get_task(tid) for tid in executor.active_tasks()]
    running = [t for t in running if t]
    for t in running:
        t["paused"] = executor.is_paused(t["id"])
        t["capturing"] = executor.is_capturing(t["id"])
        t["stopping"] = bool(executor.stopping_recording(t["id"]))
        t["last_result"] = executor.last_result.get(t["id"], "")
    stats["running_tasks"] = running
    stats["recent"] = processing.attach([with_file_info(r) for r in stats["recent"]])
    return stats


class DeleteRecordings(BaseModel):
    ids: list[PositiveInt] = Field(min_length=1)
    keep_transcript: bool = False


class CleanupPolicy(BaseModel):
    enabled: bool
    retention_days: int = Field(strict=True, ge=1, le=36500)
    run_at: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    keep_transcript: bool


class DigestSchedule(BaseModel):
    enabled: bool
    run_at: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")


@app.get("/api/digests")
def api_digests():
    job = scheduler.get_job("daily_digest")
    return {**digest.settings(), "runs": digest.runs(),
            "yesterday": (datetime.now(digest.BEIJING).date() - timedelta(days=1)).isoformat(),
            "next_run": job.next_run_time.isoformat() if job and job.next_run_time else None}


@app.put("/api/digests/schedule")
def api_digest_schedule(settings: DigestSchedule):
    db.set_settings({"digest_enabled": "1" if settings.enabled else "0", "digest_run_at": settings.run_at})
    digest.reload_schedule(scheduler)
    return api_digests()


@app.post("/api/digests/{day}/run", status_code=202)
def api_digest_run(day: date):
    if day >= datetime.now(digest.BEIJING).date():
        raise HTTPException(422, "只能整理昨天及更早的直播")
    accepted = digest.enqueue(day)
    return {**api_digests(), "accepted": accepted}


@app.get("/api/digests/{day}/html")
def api_digest_html(day: date):
    path = digest.path_for(day)
    if not path.is_file():
        raise HTTPException(404, "这个日期还没有日报")
    return FileResponse(path, media_type="text/html", headers={
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
        "Cache-Control": "private, no-store",
    })


@app.get("/api/cleanup-policy")
def api_cleanup_policy():
    return cleanup.policy()


@app.put("/api/cleanup-policy")
def api_save_cleanup_policy(settings: CleanupPolicy):
    cleanup.save_policy(**settings.model_dump())
    reload_cleanup_job()
    return cleanup.policy()


@app.post("/api/recordings/bulk-delete")
def api_bulk_delete(request: DeleteRecordings):
    return cleanup.remove_many(request.ids, request.keep_transcript)


@app.delete("/api/recordings/{rec_id}")
def api_delete_recording(rec_id: int, keep_transcript: bool = False):
    try:
        cleanup.remove(rec_id, keep_transcript)
    except LookupError as exc:
        raise HTTPException(404, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return {"ok": True}


@app.post("/api/recordings/{rec_id}/open")
def api_open_recording(rec_id: int):
    rec = db.get_recording(rec_id)
    if not rec:
        raise HTTPException(404, "产物不存在")
    if not fsutils.desktop_available():
        raise HTTPException(409, "服务器没有图形桌面，请使用浏览器试听或下载")
    try:
        return {"ok": fsutils.open_file(rec.get("file_path"))}
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(500, str(e))


@app.post("/api/recordings/{rec_id}/reveal")
def api_reveal_recording(rec_id: int):
    rec = db.get_recording(rec_id)
    if not rec:
        raise HTTPException(404, "产物不存在")
    if not fsutils.desktop_available():
        raise HTTPException(409, "服务器没有图形桌面，请使用浏览器试听或下载")
    try:
        return {"ok": fsutils.reveal_file(rec.get("file_path"))}
    except FileNotFoundError as e:
        raise HTTPException(404, str(e))
    except Exception as e:
        raise HTTPException(500, str(e))


@app.post("/api/recordings/folder")
def api_open_folder():
    if not fsutils.desktop_available():
        raise HTTPException(409, "服务器没有图形桌面，请使用浏览器试听或下载")
    try:
        return {"ok": fsutils.open_dir(config.STORAGE_DIR)}
    except Exception as e:
        raise HTTPException(500, str(e))


# ---------- 静态 ----------
app.mount("/recordings", StaticFiles(directory=config.STORAGE_DIR), name="recordings")
app.mount("/", StaticFiles(directory=config.WEB_DIR, html=True), name="web")
