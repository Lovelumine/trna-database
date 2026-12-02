# -*- coding: utf-8 -*-
"""Request-scoped AI runtime state, persistence, budgets, and quotas."""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from flask import current_app, has_app_context
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from . import db
from .ai_guardrails import redact_mapping, redact_security_text
from .models import AIQuotaWindow, AIRequestTrace, ChatMessage, ChatSession


class ModelBudgetExceeded(RuntimeError):
    """Raised when one request exceeds its model-call budget."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def new_request_id() -> str:
    return "req_" + secrets.token_hex(16)


@dataclass
class ModelBudget:
    maximum: int
    used: int = 0

    def consume(self) -> int:
        if self.used >= self.maximum:
            raise ModelBudgetExceeded("request model-call budget exhausted")
        self.used += 1
        return self.used


_MODEL_BUDGET: ContextVar[ModelBudget | None] = ContextVar("ensure_model_budget", default=None)
_TRACE_RECORDER: ContextVar["RequestTraceRecorder | None"] = ContextVar(
    "ensure_request_trace",
    default=None,
)


def begin_model_budget(max_calls: int) -> ModelBudget:
    budget = ModelBudget(max(1, int(max_calls or 1)))
    _MODEL_BUDGET.set(budget)
    return budget


def reset_model_budget() -> None:
    _MODEL_BUDGET.set(None)


def consume_model_call() -> int | None:
    budget = _MODEL_BUDGET.get()
    if budget is None:
        return None
    used = budget.consume()
    recorder = current_trace()
    if recorder:
        recorder.model_calls = used
    return used


def model_calls_used() -> int:
    budget = _MODEL_BUDGET.get()
    return int(budget.used if budget else 0)


def current_trace() -> "RequestTraceRecorder | None":
    return _TRACE_RECORDER.get()


@dataclass
class RequestTraceRecorder:
    request_id: str
    chat_id: str
    visitor_namespace: str
    input_chars: int
    provider: str = ""
    model: str = ""
    route: str = ""
    semantic_status: str = ""
    tool_steps: int = 0
    model_calls: int = 0
    started_at: datetime = field(default_factory=_utcnow)
    started_monotonic: float = field(default_factory=time.monotonic)
    events: list[dict[str, Any]] = field(default_factory=list)

    def mark(self, stage: str, **details: Any) -> None:
        safe = redact_mapping(details)
        self.events.append(
            {
                "stage": str(stage or "event")[:80],
                "elapsed_ms": self.elapsed_ms(),
                "details": safe,
            }
        )
        if len(self.events) > 80:
            self.events = self.events[-80:]

    def elapsed_ms(self) -> int:
        return max(0, int((time.monotonic() - self.started_monotonic) * 1000))

    def finish(
        self,
        *,
        status: str = "completed",
        output_chars: int = 0,
        error_code: str = "",
        provider_execution: dict | None = None,
        provider_fallback: dict | None = None,
    ) -> None:
        self.model_calls = max(self.model_calls, model_calls_used())
        self.mark(
            "request_finished",
            status=status,
            output_chars=int(output_chars or 0),
            provider_execution=provider_execution or {},
            provider_fallback=provider_fallback or {},
        )
        if not has_app_context() or "sqlalchemy" not in current_app.extensions:
            return
        payload = {
            "request_id": self.request_id,
            "model_calls": self.model_calls,
            "events": self.events,
            "provider_execution": redact_mapping(provider_execution or {}),
            "provider_fallback": redact_mapping(provider_fallback or {}),
        }
        try:
            db.session.add(
                AIRequestTrace(
                    request_id=self.request_id,
                    chat_id=self.chat_id or None,
                    visitor_namespace=self.visitor_namespace or None,
                    route=self.route or None,
                    status=status[:32],
                    provider=self.provider[:32] or None,
                    model=self.model[:128] or None,
                    semantic_status=self.semantic_status[:64] or None,
                    input_chars=int(self.input_chars or 0),
                    output_chars=int(output_chars or 0),
                    tool_steps=int(self.tool_steps or 0),
                    model_calls=int(self.model_calls or 0),
                    latency_ms=self.elapsed_ms(),
                    error_code=(error_code or "")[:64] or None,
                    trace_json=redact_security_text(
                        json.dumps(payload, ensure_ascii=False, default=str)
                    ),
                    completed_at=_utcnow(),
                )
            )
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
        except Exception:
            db.session.rollback()


def begin_request_trace(
    *,
    chat_id: str,
    visitor_namespace: str,
    question: str,
    provider: str,
    model: str,
) -> RequestTraceRecorder:
    recorder = RequestTraceRecorder(
        request_id=new_request_id(),
        chat_id=str(chat_id or ""),
        visitor_namespace=str(visitor_namespace or ""),
        input_chars=len(str(question or "")),
        provider=str(provider or ""),
        model=str(model or ""),
    )
    recorder.mark("request_started")
    _TRACE_RECORDER.set(recorder)
    return recorder


def reset_request_trace() -> None:
    _TRACE_RECORDER.set(None)


_MEMORY_LOCK = threading.Lock()
_MEMORY_SESSIONS: dict[str, dict[str, Any]] = {}


def _session_ttl() -> int:
    if not has_app_context():
        return 24 * 60 * 60
    return max(60, int(current_app.config.get("CHAT_SESSION_TTL_SECONDS", 24 * 60 * 60)))


def _session_max_entries() -> int:
    if not has_app_context():
        return 1000
    return max(1, int(current_app.config.get("CHAT_SESSION_MAX_ENTRIES", 1000)))


def _prune_memory_locked(now: float, preserve_chat_id: str = "") -> None:
    ttl = _session_ttl()
    expired = [
        key
        for key, value in _MEMORY_SESSIONS.items()
        if key != preserve_chat_id and now - float(value.get("updated_at") or 0) > ttl
    ]
    for key in expired:
        _MEMORY_SESSIONS.pop(key, None)
    max_entries = _session_max_entries()
    excess = len(_MEMORY_SESSIONS) - max_entries
    if excess <= 0:
        return
    oldest = sorted(
        (
            (float(value.get("updated_at") or 0), key)
            for key, value in _MEMORY_SESSIONS.items()
            if key != preserve_chat_id
        )
    )
    for _, key in oldest[:excess]:
        _MEMORY_SESSIONS.pop(key, None)


def _database_available() -> bool:
    return bool(has_app_context() and "sqlalchemy" in current_app.extensions)


def create_session(chat_id: str, visitor_namespace: str = "") -> dict:
    chat_id = str(chat_id or "").strip()
    if not chat_id:
        raise ValueError("chat_id is required")
    now = time.time()
    with _MEMORY_LOCK:
        _prune_memory_locked(now, preserve_chat_id=chat_id)
        payload = _MEMORY_SESSIONS.setdefault(
            chat_id,
            {"messages": [], "updated_at": now, "visitor_namespace": visitor_namespace},
        )
        payload["updated_at"] = now

    if not _database_available():
        return payload
    try:
        row = db.session.get(ChatSession, chat_id)
        if row is None:
            row = ChatSession(
                chat_id=chat_id,
                visitor_namespace=str(visitor_namespace or "")[:64],
                created_at=_utcnow(),
                updated_at=_utcnow(),
            )
            db.session.add(row)
        elif visitor_namespace:
            row.visitor_namespace = str(visitor_namespace)[:64]
        row.updated_at = _utcnow()
        db.session.commit()
        _prune_database_sessions()
    except Exception:
        db.session.rollback()
    return payload


def _prune_database_sessions() -> None:
    if not _database_available():
        return
    cutoff = _utcnow() - timedelta(seconds=_session_ttl())
    try:
        expired = ChatSession.query.filter(ChatSession.updated_at < cutoff).limit(50).all()
        if not expired:
            return
        for row in expired:
            db.session.delete(row)
        db.session.commit()
    except Exception:
        db.session.rollback()


def get_session(chat_id: str) -> dict:
    chat_id = str(chat_id or "").strip()
    now = time.time()
    with _MEMORY_LOCK:
        _prune_memory_locked(now, preserve_chat_id=chat_id)
        cached = _MEMORY_SESSIONS.get(chat_id)
        if cached is not None:
            cached["updated_at"] = now
            return cached

    messages: list[dict[str, str]] = []
    visitor_namespace = ""
    if _database_available():
        try:
            row = db.session.get(ChatSession, chat_id)
            if row is not None:
                cutoff = _utcnow() - timedelta(seconds=_session_ttl())
                if row.updated_at and row.updated_at < cutoff:
                    db.session.delete(row)
                    db.session.commit()
                    row = None
                else:
                    visitor_namespace = str(row.visitor_namespace or "")
                    messages = [
                        {"role": str(message.role), "content": str(message.content)}
                        for message in row.messages
                    ]
        except Exception:
            db.session.rollback()

    with _MEMORY_LOCK:
        payload = _MEMORY_SESSIONS.setdefault(
            chat_id,
            {
                "messages": messages,
                "updated_at": now,
                "visitor_namespace": visitor_namespace,
            },
        )
        payload["messages"] = messages
        payload["updated_at"] = now
        _prune_memory_locked(now, preserve_chat_id=chat_id)
        return payload


def _trim_messages(messages: list[dict[str, str]], max_messages: int) -> list[dict[str, str]]:
    limit = max(0, int(max_messages or 0))
    if limit and len(messages) > limit:
        return messages[-limit:]
    return messages


def append_message(
    chat_id: str,
    role: str,
    content: str,
    max_messages: int,
    *,
    visitor_namespace: str = "",
) -> None:
    chat_id = str(chat_id or "").strip()
    role_value = str(role or "").strip().lower()
    content_value = str(content or "").strip()
    if not chat_id or role_value not in {"user", "assistant"} or not content_value:
        return
    message = {"role": role_value, "content": content_value}
    session = get_session(chat_id)
    with _MEMORY_LOCK:
        session["messages"].append(message)
        session["messages"] = _trim_messages(session["messages"], max_messages)
        session["updated_at"] = time.time()

    if not _database_available():
        return
    try:
        row = db.session.get(ChatSession, chat_id)
        if row is None:
            row = ChatSession(
                chat_id=chat_id,
                visitor_namespace=str(visitor_namespace or "")[:64],
                created_at=_utcnow(),
                updated_at=_utcnow(),
            )
            db.session.add(row)
            db.session.flush()
        row.messages.append(ChatMessage(chat_id=chat_id, role=role_value, content=content_value))
        row.updated_at = _utcnow()
        db.session.flush()
        limit = max(0, int(max_messages or 0))
        if limit and len(row.messages) > limit:
            for old_message in list(row.messages)[: len(row.messages) - limit]:
                db.session.delete(old_message)
        db.session.commit()
    except Exception:
        db.session.rollback()


def replace_history(
    chat_id: str,
    history: list[dict[str, str]],
    max_messages: int,
    *,
    visitor_namespace: str = "",
) -> None:
    chat_id = str(chat_id or "").strip()
    if not chat_id or not isinstance(history, list):
        return
    normalized = []
    for item in history:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        content = str(item.get("content") or "").strip()
        if role in {"user", "assistant"} and content:
            normalized.append({"role": role, "content": content})
    normalized = _trim_messages(normalized, max_messages)

    session = get_session(chat_id)
    with _MEMORY_LOCK:
        session["messages"] = list(normalized)
        session["updated_at"] = time.time()

    if not _database_available():
        return
    try:
        row = db.session.get(ChatSession, chat_id)
        if row is None:
            row = ChatSession(
                chat_id=chat_id,
                visitor_namespace=str(visitor_namespace or "")[:64],
                created_at=_utcnow(),
                updated_at=_utcnow(),
            )
            db.session.add(row)
            db.session.flush()
        for message in list(row.messages):
            db.session.delete(message)
        db.session.flush()
        for item in normalized:
            db.session.add(
                ChatMessage(chat_id=chat_id, role=item["role"], content=item["content"])
            )
        row.updated_at = _utcnow()
        db.session.commit()
    except Exception:
        db.session.rollback()


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    reason: str = ""
    retry_after: int = 0
    minute_count: int = 0
    day_count: int = 0

    def public_metadata(self) -> dict:
        return {
            "allowed": self.allowed,
            "reason": self.reason,
            "retry_after": self.retry_after,
            "minute_count": self.minute_count,
            "day_count": self.day_count,
        }


_RATE_LOCK = threading.Lock()
_MEMORY_RATE: dict[str, tuple[int, float]] = {}
_LAST_QUOTA_CLEANUP = 0.0


def _quota_identity(visitor_id: str) -> str:
    raw = str(visitor_id or "anonymous").encode("utf-8")
    secret = b"ensure-ai-rate-limit"
    if has_app_context():
        secret = str(
            current_app.config.get("CHAT_VISITOR_SIGNING_SECRET")
            or current_app.config.get("SECRET_KEY")
            or "ensure-ai-rate-limit"
        ).encode("utf-8")
    return hashlib.sha256(secret + b":" + raw).hexdigest()[:24]


def _memory_rate_increment(bucket: str, ttl_seconds: int) -> int:
    now = time.monotonic()
    with _RATE_LOCK:
        count, expires_at = _MEMORY_RATE.get(bucket, (0, now + ttl_seconds))
        if expires_at <= now:
            count, expires_at = 0, now + ttl_seconds
        count += 1
        _MEMORY_RATE[bucket] = (count, expires_at)
        if len(_MEMORY_RATE) > 10_000:
            for key, (_, expiry) in list(_MEMORY_RATE.items()):
                if expiry <= now:
                    _MEMORY_RATE.pop(key, None)
        return count


def _database_rate_increment(bucket: str) -> int:
    with db.engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO ai_quota_windows (bucket_key, request_count, updated_at) "
                "VALUES (:bucket_key, 1, UTC_TIMESTAMP()) "
                "ON DUPLICATE KEY UPDATE request_count = request_count + 1, updated_at = UTC_TIMESTAMP()"
            ),
            {"bucket_key": bucket[:160]},
        )
        value = conn.execute(
            text(
                "SELECT request_count FROM ai_quota_windows WHERE bucket_key = :bucket_key"
            ),
            {"bucket_key": bucket[:160]},
        ).scalar()
    return int(value or 0)


def _cleanup_quota_windows() -> None:
    global _LAST_QUOTA_CLEANUP
    if not _database_available():
        return
    now = time.monotonic()
    if now - _LAST_QUOTA_CLEANUP < 3600:
        return
    _LAST_QUOTA_CLEANUP = now
    try:
        with db.engine.begin() as conn:
            conn.execute(
                text("DELETE FROM ai_quota_windows WHERE updated_at < UTC_TIMESTAMP() - INTERVAL 2 DAY")
            )
    except Exception:
        pass


def check_rate_limit(
    visitor_id: str,
    *,
    minute_limit: int,
    day_limit: int,
) -> RateLimitDecision:
    identity = _quota_identity(visitor_id)
    wall = _utcnow()
    minute_key = f"{identity}:m:{wall.strftime('%Y%m%d%H%M')}"
    day_key = f"{identity}:d:{wall.strftime('%Y%m%d')}"

    minute_count = 0
    day_count = 0
    backend_failed = False
    if _database_available():
        try:
            minute_count = _database_rate_increment(minute_key)
            day_count = _database_rate_increment(day_key)
            _cleanup_quota_windows()
        except Exception:
            backend_failed = True
    if not _database_available() or backend_failed:
        minute_count = _memory_rate_increment(minute_key, 60)
        day_count = _memory_rate_increment(day_key, 24 * 60 * 60)

    if minute_limit > 0 and minute_count > minute_limit:
        return RateLimitDecision(
            False,
            "minute_limit_exceeded",
            max(1, 60 - wall.second),
            minute_count,
            day_count,
        )
    if day_limit > 0 and day_count > day_limit:
        tomorrow = datetime.combine(wall.date() + timedelta(days=1), datetime.min.time())
        return RateLimitDecision(
            False,
            "day_limit_exceeded",
            max(1, int((tomorrow - wall).total_seconds())),
            minute_count,
            day_count,
        )
    return RateLimitDecision(True, "", 0, minute_count, day_count)
