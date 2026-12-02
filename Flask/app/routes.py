# -*- coding: utf-8 -*-
from flask import (
    Blueprint,
    request,
    jsonify,
    send_file,
    current_app,
    Response,
    stream_with_context,
    after_this_request,
    redirect,
)
import csv
import hmac
import json
import hashlib
import io
import inspect
import mimetypes
import os
import secrets
import threading
import time
import zipfile
import math
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlsplit
from zoneinfo import ZoneInfo
from sqlalchemy import text, bindparam, Integer, or_
import re
import requests
from PIL import Image
from werkzeug.utils import secure_filename
from werkzeug.http import http_date
from . import db
from .admin import (
    admin_required,
    admin_write_required,
    audit_admin_action,
    current_admin,
    get_csrf_token,
    login_admin_session,
    logout_admin_session,
    serialize_admin_user,
    verify_admin_credentials,
)
from .models import AdminAuditLog, MediaAsset, MediaBinding
from .ai_contracts import ToolContractError, validate_tool_params
from .ai_guardrails import detect_prompt_injection, fixed_security_refusal
from .ai_runtime import (
    ModelBudgetExceeded,
    append_message as runtime_append_message,
    begin_model_budget,
    begin_request_trace,
    check_rate_limit,
    consume_model_call,
    create_session as runtime_create_session,
    current_trace,
    get_session as runtime_get_session,
    replace_history as runtime_replace_history,
    reset_model_budget,
    reset_request_trace,
)
from .settings_store import (
    get_setting,
    get_ai_workflow_settings,
    get_llm_settings,
    get_table_column_labels,
    get_table_default_visible_columns,
    get_table_media_field_config,
    get_table_virtual_media_fields,
    redact_llm_settings_for_audit,
    save_ai_workflow_settings,
    save_llm_settings,
    save_table_column_labels,
    save_table_default_visible_columns,
    save_table_media_field_config,
    save_table_virtual_media_fields,
)

from .logic.align import (
    search_in_csvs,
    search_in_mysql,
)

bp = Blueprint("routes", __name__)

EXPORT_TABLES = [
    "coding_variation_cancer",
    "coding_variation_genetic_disease",
    "nonsense_sup_rna",
    "frameshift_sup_trna",
    "Engineered_sup_tRNA",
    "function_and_modification",
    "aars_recognition",
    "ef_tu",
]

PUBLIC_COUNT_TABLES = tuple(
    dict.fromkeys(
        EXPORT_TABLES
        + [
            "trna_records",
            "genomes",
            "trna_ribosome_interactions",
            "pmid_article_info_extended",
            "engineered_sup_trna_perpos_counts",
        ]
    )
)

EXPORT_NAME_BY_TABLE = {
    "coding_variation_cancer": "Coding Variation in Cancer",
    "coding_variation_genetic_disease": "Coding Variation in Disease",
    "nonsense_sup_rna": "Nonsense Sup-RNA",
    "frameshift_sup_trna": "Frameshift sup-tRNA",
    "Engineered_sup_tRNA": "Engineered sup-tRNA",
    "function_and_modification": "Function of Modification",
    "aars_recognition": "aaRS Recognition",
    "ef_tu": "EF-Tu recognition site",
}

PUBLIC_COUNT_TABLE_ALIASES = {
    **EXPORT_NAME_BY_TABLE,
    "trna_records": "tRNA Records",
    "genomes": "Genomes",
    "trna_ribosome_interactions": "tRNA-Ribosome Interactions",
    "pmid_article_info_extended": "PMID Article Cache",
    "engineered_sup_trna_perpos_counts": "Engineered Per-position Counts",
}
_AI_PUBLIC_TABLES = frozenset(PUBLIC_COUNT_TABLES)


def _normalize_public_table_name(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    by_lower = {table.lower(): table for table in PUBLIC_COUNT_TABLES}
    canonical = by_lower.get(raw.lower())
    if canonical:
        return canonical
    for table, display in PUBLIC_COUNT_TABLE_ALIASES.items():
        if display.lower() == raw.lower():
            return table
    compact = re.sub(r"[^a-z0-9]+", "", raw.lower())
    if not compact:
        return ""
    for table in PUBLIC_COUNT_TABLES:
        if re.sub(r"[^a-z0-9]+", "", table.lower()) == compact:
            return table
    for table, display in PUBLIC_COUNT_TABLE_ALIASES.items():
        if re.sub(r"[^a-z0-9]+", "", display.lower()) == compact:
            return table
    return ""


def _resolve_count_target_tables(question: str) -> list:
    q = str(question or "").lower()
    if not q or not _is_count_question(q):
        return []
    matches = []
    for table in sorted(PUBLIC_COUNT_TABLES, key=len, reverse=True):
        aliases = [table, PUBLIC_COUNT_TABLE_ALIASES.get(table, "")]
        if any(alias and alias.lower() in q for alias in aliases):
            matches.append(table)
    if not matches:
        return []
    # Keep canonical whitelist order for stable plans and evidence.
    return [table for table in PUBLIC_COUNT_TABLES if table in matches]


def _resolve_count_target_table(question: str) -> str:
    targets = _resolve_count_target_tables(question)
    return targets[0] if targets else ""


def _normalize_table_name(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    if raw in EXPORT_TABLES:
        return raw

    lowered = raw.lower()
    for table in EXPORT_TABLES:
        if table.lower() == lowered:
            return table
    for table, display in EXPORT_NAME_BY_TABLE.items():
        if display.lower() == lowered:
            return table

    compact = re.sub(r"[^a-z0-9]+", "", lowered)
    if not compact:
        return ""
    for table in EXPORT_TABLES:
        if re.sub(r"[^a-z0-9]+", "", table.lower()) == compact:
            return table
    for table, display in EXPORT_NAME_BY_TABLE.items():
        if re.sub(r"[^a-z0-9]+", "", display.lower()) == compact:
            return table

    return _detect_table_from_question(raw)

_EXPORT_TASK_LOCK = threading.Lock()
_EXPORT_TASKS = {}

_CHAT_LOCK = threading.Lock()
_CHAT_SESSIONS = {}
_CHAT_VISITOR_COOKIE = "ensure_chat_visitor"
_CHAT_VISITOR_MAX_AGE = 365 * 24 * 60 * 60
_CHAT_MESSAGE_MAX_CHARS = 20_000
_CHAT_HISTORY_MAX_CHARS = 120_000
_CHAT_SESSION_TTL_SECONDS = 24 * 60 * 60
_CHAT_SESSION_MAX_ENTRIES = 1_000
_EMBED_LOCK = threading.Lock()
_EMBED_INDEX = []
_EMBED_INDEX_MTIME = 0.0
_EMBED_INDEX_META = {}

_TOOL_NAMES = {
    "current_time",
    "tables_list",
    "table_count",
    "table_info",
    "table_rows",
    "table_stats",
    "search_alignment",
    "ensure_lookup",
    "pubmed_search",
    "pubmed_fetch",
    "docs_list",
    "docs_search",
    "doc_get",
    "site_map",
    "api_reference",
    "repo_search",
    "repo_file",
}

_TABLE_DEEPEN_TOOLS = {
    "tables_list",
    "table_count",
    "table_info",
    "table_rows",
    "table_stats",
    "ensure_lookup",
    "search_alignment",
}
_PUBMED_DEEPEN_TOOLS = {"pubmed_search", "pubmed_fetch"}
_DOC_DEEPEN_TOOLS = {"docs_list", "docs_search", "doc_get", "site_map", "api_reference", "repo_search", "repo_file"}

_INTERNAL_TOOL_MARKUP_RE = re.compile(
    r"<\s*/?\s*(?:function|function_call|parameter|tool_call|tool)(?:\s*=|\s*>|\s+)|"
    r"<\|\s*(?:tool_call|function_call)[^>]*\|>|"
    r"[\"']tool_calls[\"']\s*:\s*\[|"
    r"[\"']function[\"']\s*:\s*\{(?=[^{}]{0,800}[\"'](?:name|arguments)[\"']\s*:)|"
    r"[\"']type[\"']\s*:\s*[\"']function[\"'](?=[^{}]{0,800}[\"'](?:function|arguments)[\"']\s*:)|"
    r"[\"'](?:function|name)[\"']\s*:\s*[\"'](?:query_db|database_query|current_time|tables_list|table_count|table_info|table_rows|table_stats|search_alignment|ensure_lookup|pubmed_search|pubmed_fetch|docs_list|docs_search|doc_get|site_map|api_reference|repo_search|repo_file)[\"'](?=[^{}\n]{0,800}[\"']arguments[\"']\s*:)|"
    r"\[\s*SQL\s*:\s*(?:SELECT|WITH|INSERT|UPDATE|DELETE|PRAGMA|EXPLAIN)\b|"
    r"(?:query_db|database_query)\s*\(|"
    r"(?:^|[\n;])\s*(?:SELECT\s+(?=[^\n;]{0,400}(?:COUNT\s*\(|\bAS\b|,|\*))"
    r"(?=[^\n;]{1,400}\bFROM\b)[^\n;]{1,400}?\s+FROM\s+[`\"'\w.]|"
    r"WITH\s+[A-Za-z_]\w*\s+AS\s*\((?=[^\n;]{0,800}\bSELECT\b)|"
    r"PRAGMA\s+[A-Za-z_]\w*\s*(?:=|\()|"
    r"EXPLAIN(?:\s+QUERY\s+PLAN)?\s+(?:SELECT|WITH|INSERT|UPDATE|DELETE)\b|"
    r"INSERT\s+INTO\s+[`\"'\w.]|UPDATE\s+[`\"'\w.]+\s+SET\s+|"
    r"DELETE\s+FROM\s+[`\"'\w.])",
    flags=re.IGNORECASE,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REPO_ALLOWED_TEXT_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".jsx", ".vue", ".css", ".scss", ".md", ".json", ".yml", ".yaml"}
_REPO_DENY_PARTS = {".git", "node_modules", "dist", ".venv", "__pycache__", "cache", "exports"}
_REPO_DENY_NAMES = {".env", ".env.local", ".env.production", ".env.development"}
_REPO_ALLOWED_PATHS = [
    _REPO_ROOT / "src",
    _REPO_ROOT / "Flask" / "app",
    _REPO_ROOT / "Flask" / "config.py",
    _REPO_ROOT / "Flask" / "wsgi.py",
    _REPO_ROOT / "README.md",
    _REPO_ROOT / "package.json",
    _REPO_ROOT / "vite.config.js",
    _REPO_ROOT / "vite.config.ts",
]

_TIMEZONE_ALIASES = {
    "asia/shanghai": "Asia/Shanghai",
    "shanghai": "Asia/Shanghai",
    "beijing": "Asia/Shanghai",
    "北京时间": "Asia/Shanghai",
    "上海时间": "Asia/Shanghai",
    "china": "Asia/Shanghai",
    "china standard time": "Asia/Shanghai",
    "cst china": "Asia/Shanghai",
    "utc": "UTC",
    "gmt": "UTC",
    "new york": "America/New_York",
    "纽约": "America/New_York",
    "nyc": "America/New_York",
    "los angeles": "America/Los_Angeles",
    "洛杉矶": "America/Los_Angeles",
    "la time": "America/Los_Angeles",
    "san francisco": "America/Los_Angeles",
    "london": "Europe/London",
    "伦敦": "Europe/London",
    "tokyo": "Asia/Tokyo",
    "东京": "Asia/Tokyo",
    "singapore": "Asia/Singapore",
    "新加坡": "Asia/Singapore",
}

def _get_ollama_config():
    base = current_app.config.get("OLLAMA_BASE_URL") or "http://127.0.0.1:11434"
    model = current_app.config.get("OLLAMA_MODEL") or ""
    timeout = current_app.config.get("OLLAMA_TIMEOUT") or 120
    system_prompt = current_app.config.get("OLLAMA_SYSTEM_PROMPT") or ""
    max_messages = current_app.config.get("OLLAMA_MAX_MESSAGES") or 20
    try:
        timeout = float(timeout)
    except Exception:
        timeout = 120
    try:
        max_messages = int(max_messages)
    except Exception:
        max_messages = 20
    return base, model, timeout, system_prompt, max_messages


def _get_llm_runtime(requested_model: str = "", requested_provider: str = "") -> dict:
    cfg = get_llm_settings(include_secrets=True)
    model = str(requested_model or "").strip()
    provider = str(requested_provider or "").strip().lower()

    ollama_models = cfg.get("ollama_models") or []
    deepseek_models = cfg.get("deepseek_models") or []
    xiaomi_models = cfg.get("xiaomi_models") or []
    workbuddy_models = cfg.get("workbuddy_models") or []
    active_provider = str(cfg.get("active_provider") or "deepseek").strip().lower()

    if not provider:
        if model and model in deepseek_models:
            provider = "deepseek"
        elif model and model in xiaomi_models:
            provider = "xiaomi"
        elif model and model in workbuddy_models:
            provider = "workbuddy"
        elif model and model in ollama_models:
            provider = "ollama"
        else:
            provider = active_provider

    supported_providers = ("ollama", "deepseek", "xiaomi", "workbuddy")
    if provider not in supported_providers:
        provider = active_provider if active_provider in supported_providers else "deepseek"

    provider_models = {
        "deepseek": deepseek_models,
        "xiaomi": xiaomi_models,
        "workbuddy": workbuddy_models,
        "ollama": ollama_models,
    }.get(provider, [])
    if model and provider_models and model not in provider_models:
        model = ""

    if not model:
        model = str(cfg.get("active_model") or "").strip()
    if model and provider_models and model not in provider_models:
        model = ""
    if not model:
        model = {
            "deepseek": str(cfg.get("deepseek_default_model") or "deepseek-v4-pro"),
            "xiaomi": str(cfg.get("xiaomi_default_model") or "mimo-v2.5-pro"),
            "workbuddy": str(cfg.get("workbuddy_default_model") or "deepseek-v4.1-flash"),
            "ollama": str(cfg.get("ollama_default_model") or ""),
        }.get(provider, "")

    # Relay credentials are deliberately not part of get_llm_settings(), the
    # admin API, or its audit payload. A hidden AppSetting takes precedence;
    # when the row is absent, deployment-only environment configuration is
    # used. Catching lookup errors keeps model-selection helpers usable in
    # migrations/tests before the AppSetting table is available.
    try:
        relay_config_base = str(current_app.config.get("XIAOMI_RELAY_BASE_URL") or "").strip()
        relay_config_key = str(current_app.config.get("XIAOMI_RELAY_API_KEY") or "").strip()
        relay_allowed_hosts = str(
            current_app.config.get("XIAOMI_RELAY_ALLOWED_HOSTS") or "api.klapi.dpdns.org"
        ).strip()
    except RuntimeError:
        relay_config_base = str(os.getenv("XIAOMI_RELAY_BASE_URL") or "").strip()
        relay_config_key = str(os.getenv("XIAOMI_RELAY_API_KEY") or "").strip()
        relay_allowed_hosts = str(
            os.getenv("XIAOMI_RELAY_ALLOWED_HOSTS") or "api.klapi.dpdns.org"
        ).strip()
    try:
        hidden_relay_base = get_setting("llm_xiaomi_relay_base_url", None)
        hidden_relay_key = get_setting("llm_xiaomi_relay_api_key", None)
    except Exception:
        hidden_relay_base = None
        hidden_relay_key = None

    runtime = {
        "provider": provider,
        "model": model,
        "timeout": float(cfg.get("timeout") or 120),
        "system_prompt": str(cfg.get("system_prompt") or ""),
        "max_messages": int(cfg.get("max_messages") or 20),
        "ollama_base_url": str(cfg.get("ollama_base_url") or ""),
        "deepseek_base_url": str(cfg.get("deepseek_base_url") or "https://api.deepseek.com"),
        "deepseek_api_key": str(cfg.get("deepseek_api_key") or ""),
        "xiaomi_base_url": str(cfg.get("xiaomi_base_url") or "https://api.xiaomimimo.com/v1"),
        "xiaomi_api_key": str(cfg.get("xiaomi_api_key") or ""),
        "workbuddy_base_url": str(cfg.get("workbuddy_base_url") or "https://dsh.lumoxuan.cn/workbuddy-api/v1"),
        "workbuddy_api_key": str(cfg.get("workbuddy_api_key") or ""),
        "xiaomi_relay_base_url": str(
            relay_config_base if hidden_relay_base is None else hidden_relay_base
        ).strip(),
        "xiaomi_relay_api_key": str(
            relay_config_key if hidden_relay_key is None else hidden_relay_key
        ).strip(),
        "xiaomi_relay_allowed_hosts": relay_allowed_hosts,
        "model_options": list(cfg.get("model_options") or []),
        "ollama_models": list(ollama_models),
        "deepseek_models": list(deepseek_models),
        "xiaomi_models": list(xiaomi_models),
        "workbuddy_models": list(workbuddy_models),
        # Models the resolved provider may serve. Visitor-facing chat rotates
        # over this list instead of accepting a client-supplied model.
        "provider_models": list(provider_models),
    }
    return runtime


# ---------------------------------------------------------------------------
# Visitor-facing model rotation
#
# The web UI no longer exposes a model picker, so the backend owns model
# choice: every visitor chat request advances a per-provider round-robin
# cursor over the provider's configured model list (AppSetting
# ``llm_<provider>_models_json``). Helper calls that build their own runtime
# (conversation router, retrieval judge, PMID extractors, title generation)
# keep using the configured active model and are not rotated; the final
# critic deliberately copies the answer runtime, so it reviews with the same
# model that produced the answer.
# ---------------------------------------------------------------------------
_MODEL_ROTATION_LOCK = threading.Lock()
_MODEL_ROTATION_CURSOR: dict[str, int] = {}


def _apply_model_rotation(runtime: dict) -> dict:
    """Point ``runtime`` at the next model of the active provider.

    Runtimes without a ``provider_models`` list (unit tests, internal
    helpers, single-model providers) are returned unchanged.
    """
    if not isinstance(runtime, dict):
        return runtime
    provider = str(runtime.get("provider") or "").strip().lower()
    candidates = [
        str(item).strip()
        for item in (runtime.get("provider_models") or [])
        if str(item).strip()
    ]
    if not provider or len(candidates) < 2:
        return runtime
    with _MODEL_ROTATION_LOCK:
        index = _MODEL_ROTATION_CURSOR.get(provider, 0) % len(candidates)
        _MODEL_ROTATION_CURSOR[provider] = index + 1
    runtime["model"] = candidates[index]
    runtime["model_rotation"] = {
        "provider": provider,
        "index": index,
        "count": len(candidates),
    }
    try:
        current_app.logger.info(
            "Model rotation picked %s (%s %d/%d)",
            candidates[index],
            provider,
            index + 1,
            len(candidates),
        )
    except Exception:
        pass
    return runtime


def _get_tool_router_config():
    enable = bool(current_app.config.get("TOOL_ROUTER_ENABLE", True))
    max_steps = int(current_app.config.get("TOOL_ROUTER_MAX_STEPS", 2) or 2)
    model = str(current_app.config.get("TOOL_ROUTER_MODEL") or "").strip()
    timeout = float(current_app.config.get("TOOL_ROUTER_TIMEOUT", 20) or 20)
    max_chars = int(current_app.config.get("TOOL_RESULT_MAX_CHARS", 5000) or 5000)
    return enable, max_steps, model, timeout, max_chars

def _get_pubmed_config():
    enable = bool(current_app.config.get("PUBMED_ENABLE", True))
    base = current_app.config.get("PUBMED_EUTILS_BASE") or "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"
    api_key = str(current_app.config.get("PUBMED_API_KEY") or "").strip()
    tool = str(current_app.config.get("PUBMED_TOOL") or "ENSURE").strip()
    email = str(current_app.config.get("PUBMED_EMAIL") or "").strip()
    timeout = float(current_app.config.get("PUBMED_TIMEOUT") or 12)
    retmax = int(current_app.config.get("PUBMED_RETMAX") or 10)
    retmax = max(1, min(retmax, 50))
    abstract_max = int(current_app.config.get("PUBMED_ABSTRACT_MAX_CHARS") or 1200)
    abstract_max = max(200, min(abstract_max, 5000))
    return enable, base, api_key, tool, email, timeout, retmax, abstract_max

def _get_pubmed_router_config():
    enable = bool(current_app.config.get("PUBMED_ROUTER_ENABLE", True))
    model = str(current_app.config.get("PUBMED_ROUTER_MODEL") or "").strip()
    timeout = float(current_app.config.get("PUBMED_ROUTER_TIMEOUT", 10) or 10)
    return enable, model, timeout

def _get_pmid_extractor_config():
    enable = bool(current_app.config.get("PMID_EXTRACTOR_ENABLE", True))
    model = str(current_app.config.get("PMID_EXTRACTOR_MODEL") or "").strip()
    timeout = float(current_app.config.get("PMID_EXTRACTOR_TIMEOUT", 10) or 10)
    return enable, model, timeout


def _get_ai_workflow_config() -> dict:
    try:
        return get_ai_workflow_settings()
    except Exception:
        return {
            "workflow_enable": True,
            "conversation_router_enable": True,
            "conversation_router_model": "",
            "conversation_router_timeout": 15,
            "router_confidence_threshold": 0.7,
            "max_retrieval_rounds": 2,
            "max_tool_steps_per_round": 4,
            "max_total_tool_steps": 12,
            "retrieval_judge_enable": True,
            "retrieval_judge_model": "",
            "retrieval_judge_threshold": 0.8,
            "stop_on_no_new_evidence": True,
            "stop_on_repeated_plan": True,
            "allow_pubmed_deepen": True,
            "allow_table_deepen": True,
            "allow_doc_deepen": True,
            "final_critic_enable": True,
        }


def _optional_bool(value):
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return None


def _apply_request_workflow_overrides(workflow: dict, payload: dict) -> dict:
    effective = dict(workflow or {})
    deep_review = _optional_bool((payload or {}).get("deep_review"))
    if deep_review is None:
        deep_review = True
    effective["request_deep_review"] = deep_review
    if not deep_review:
        effective["max_retrieval_rounds"] = 1
        effective["retrieval_judge_enable"] = False
        effective["final_critic_enable"] = False
    return effective

def _select_chat_model(requested: str, fallback: str) -> str:
    if not isinstance(requested, str):
        return fallback
    candidate = requested.strip()
    if not candidate:
        return fallback
    runtime = _get_llm_runtime(candidate)
    allowed = set(runtime.get("model_options") or [])
    if allowed and candidate in allowed:
        return candidate
    if not allowed:
        return candidate
    return fallback


def _chat_signing_secret() -> bytes:
    secret = str(
        current_app.config.get("CHAT_VISITOR_SIGNING_SECRET")
        or current_app.config.get("SECRET_KEY")
        or "ensure-chat"
    ).encode("utf-8")
    return hashlib.sha256(secret + b":anonymous-chat").digest()


def _chat_visitor_id(create: bool = False) -> tuple[str, bool]:
    visitor_id = str(request.cookies.get(_CHAT_VISITOR_COOKIE) or "").strip().lower()
    if re.fullmatch(r"[a-f0-9]{32,128}", visitor_id):
        return visitor_id, False
    if not create:
        return "", False
    return secrets.token_hex(24), True


def _chat_storage_namespace(visitor_id: str) -> str:
    digest = hmac.new(
        _chat_signing_secret(),
        f"storage:{visitor_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return digest[:24]


def _chat_cookie_secure() -> bool:
    configured = current_app.config.get("CHAT_VISITOR_COOKIE_SECURE")
    if configured is not None:
        return bool(configured)
    hostname = str(request.host or "").split(":", 1)[0].strip().lower()
    return hostname not in {"", "localhost", "127.0.0.1", "::1"}


def _set_chat_visitor_cookie(response: Response, visitor_id: str) -> None:
    response.set_cookie(
        _CHAT_VISITOR_COOKIE,
        visitor_id,
        max_age=_CHAT_VISITOR_MAX_AGE,
        secure=_chat_cookie_secure(),
        httponly=True,
        samesite="Lax",
        path="/",
    )


def _disable_identity_caching(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store, private"
    response.headers["Pragma"] = "no-cache"


def _create_chat_id(visitor_id: str) -> str:
    nonce = secrets.token_hex(16)
    signature = hmac.new(
        _chat_signing_secret(),
        f"chat:{visitor_id}:{nonce}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return f"v1.{nonce}.{signature}"


def _chat_id_belongs_to_visitor(chat_id: str, visitor_id: str) -> bool:
    match = re.fullmatch(r"v1\.([a-f0-9]{32})\.([a-f0-9]{32})", str(chat_id or "").strip().lower())
    if not match or not visitor_id:
        return False
    nonce, supplied_signature = match.groups()
    expected_signature = hmac.new(
        _chat_signing_secret(),
        f"chat:{visitor_id}:{nonce}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()[:32]
    return hmac.compare_digest(supplied_signature, expected_signature)


def _contains_internal_tool_markup(value: str) -> bool:
    return bool(_INTERNAL_TOOL_MARKUP_RE.search(str(value or "")))


class UnsafeModelOutputError(ValueError):
    """Raised when model output contains internal tool or SQL markup."""


def _visible_answer_fallback(question: str) -> str:
    if _detect_language(question) == "zh":
        return "本次回答包含了不应展示的内部调用信息，已被安全拦截。请您重试一次。"
    return "This response contained an internal tool instruction and was safely blocked. Please try again."


def _sanitize_visible_answer(value: str, question: str = "") -> str:
    text_value = str(value or "").strip()
    if not _contains_internal_tool_markup(text_value):
        return text_value
    return _visible_answer_fallback(question)


def _sanitize_outbound_tool_text(value: str, *, is_error: bool = False) -> str:
    """Return a bounded, user-safe tool status without internal instructions."""
    if is_error:
        return "Tool request failed."
    text_value = str(value or "").strip()
    if not text_value:
        return ""
    if _contains_internal_tool_markup(text_value):
        return "Tool output was safely withheld."
    return text_value[:500]


def _prune_chat_sessions_locked(now: float | None = None, preserve_chat_id: str = "") -> None:
    """Keep compatibility for tests and callers that inspect the legacy cache."""
    current_time = float(now if now is not None else time.time())
    ttl = max(60, int(_CHAT_SESSION_TTL_SECONDS))
    expired = [
        key
        for key, value in _CHAT_SESSIONS.items()
        if key != preserve_chat_id
        and current_time - float((value or {}).get("updated_at") or 0) > ttl
    ]
    for key in expired:
        _CHAT_SESSIONS.pop(key, None)
    max_entries = max(1, int(_CHAT_SESSION_MAX_ENTRIES))
    excess = len(_CHAT_SESSIONS) - max_entries
    if excess <= 0:
        return
    oldest = sorted(
        (
            (float((value or {}).get("updated_at") or 0), key)
            for key, value in _CHAT_SESSIONS.items()
            if key != preserve_chat_id
        ),
        key=lambda item: (item[0], item[1]),
    )
    for _, key in oldest[:excess]:
        _CHAT_SESSIONS.pop(key, None)


def _get_chat_session(chat_id: str):
    return runtime_get_session(chat_id)

def _append_chat_message(chat_id: str, role: str, content: str, max_messages: int):
    bounded_content = str(content or "").strip()[:_CHAT_MESSAGE_MAX_CHARS]
    if not bounded_content:
        return
    runtime_append_message(chat_id, role, bounded_content, max_messages)

def _replace_chat_history(chat_id: str, history: list, max_messages: int):
    if not isinstance(history, list):
        return
    trimmed = history[-max_messages:] if max_messages else list(history)
    runtime_replace_history(chat_id, trimmed, max_messages)

def _normalize_client_history(items, max_messages: int) -> list:
    if not isinstance(items, list):
        return []
    normalized = []
    for item in items:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role in {"assistant", "bot", "model"}:
            role = "assistant"
        elif role in {"user", "human"}:
            role = "user"
        else:
            continue
        raw_content = str(item.get("content") or "").strip()
        if not raw_content:
            continue
        # Never feed leaked provider/tool syntax back into the model. A single
        # malformed assistant turn can otherwise contaminate every later turn
        # because the browser sends its local history with each request.
        if role == "assistant" and _contains_internal_tool_markup(raw_content):
            continue
        content = raw_content[:_CHAT_MESSAGE_MAX_CHARS]
        normalized.append({"role": role, "content": content})
    if max_messages and len(normalized) > max_messages:
        normalized = normalized[-max_messages:]
    total_chars = 0
    bounded_reversed = []
    for item in reversed(normalized):
        content = str(item.get("content") or "")
        remaining = _CHAT_HISTORY_MAX_CHARS - total_chars
        if remaining <= 0:
            break
        if len(content) > remaining:
            content = content[-remaining:]
        bounded_reversed.append({"role": item.get("role"), "content": content})
        total_chars += len(content)
    return list(reversed(bounded_reversed))

def _build_ollama_messages(session_messages, system_prompt: str, extra_system: str = ""):
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    if extra_system:
        messages.append({"role": "system", "content": extra_system})
    messages.extend(session_messages or [])
    return messages

def _detect_language(text: str) -> str:
    raw = str(text or "")
    cjk = len(re.findall(r"[\u4e00-\u9fff]", raw))
    latin = len(re.findall(r"[A-Za-z]", raw))
    if cjk >= 6 and cjk >= latin:
        return "zh"
    if latin >= 4 and latin > cjk:
        return "en"
    if cjk > 0:
        return "zh"
    return "en"


def _history_messages_before_current(session_messages: list, current_message: str) -> list:
    items = list(session_messages or [])
    current = str(current_message or "").strip()
    if items:
        last = items[-1]
        if (
            isinstance(last, dict)
            and str(last.get("role") or "").strip().lower() == "user"
            and str(last.get("content") or "").strip() == current
        ):
            return items[:-1]
    return items


def _find_last_message_by_role(session_messages: list, role: str) -> str:
    target_role = str(role or "").strip().lower()
    for item in reversed(session_messages or []):
        if not isinstance(item, dict):
            continue
        if str(item.get("role") or "").strip().lower() != target_role:
            continue
        content = str(item.get("content") or "").strip()
        if content:
            return content
    return ""


def _find_message_by_role_offset(session_messages: list, role: str, offset: int) -> str:
    target_role = str(role or "").strip().lower()
    target_offset = max(1, int(offset or 1))
    seen = 0
    for item in reversed(session_messages or []):
        if not isinstance(item, dict):
            continue
        if str(item.get("role") or "").strip().lower() != target_role:
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        seen += 1
        if seen == target_offset:
            return content
    return ""


def _detect_history_transform_request(question: str, session_messages: list) -> dict | None:
    q = str(question or "").strip()
    if not q:
        return None
    qlow = q.lower()
    has_reference = bool(
        re.search(
            r"上一次|上一条|上条|刚才|刚刚|前面|上面|之前|那段|那个回答|上个回答|previous answer|last answer|previous response|last response|that answer|above answer|above response",
            q,
            flags=re.IGNORECASE,
        )
    )
    if not has_reference:
        return None

    transform_type = ""
    target_language = ""
    if re.search(r"翻译|translate", q, flags=re.IGNORECASE):
        transform_type = "translate"
        if re.search(r"中文|汉语|chinese", q, flags=re.IGNORECASE):
            target_language = "zh"
        elif re.search(r"英文|英语|english", q, flags=re.IGNORECASE):
            target_language = "en"
        else:
            target_language = _detect_language(q)
    elif re.search(r"总结|概括|summari[sz]e|tl;dr", q, flags=re.IGNORECASE):
        transform_type = "summarize"
    elif re.search(r"改写|重写|润色|rephrase|rewrite|polish", q, flags=re.IGNORECASE):
        transform_type = "rewrite"
    else:
        return None

    history_before_current = _history_messages_before_current(session_messages, q)
    source_text = _find_last_message_by_role(history_before_current, "assistant")
    if not source_text:
        return None
    return {
        "type": transform_type,
        "source_text": source_text,
        "target_language": target_language,
        "reference_text": q,
    }


def _history_transform_prompt(transform: dict) -> str:
    mode = str((transform or {}).get("type") or "").strip().lower()
    target_language = str((transform or {}).get("target_language") or "").strip().lower()
    if mode == "translate":
        if target_language == "zh":
            return (
                "请仅根据给定文本做忠实翻译，翻译成中文。"
                "不要补充新事实，不要检索外部信息，不要解释过程。"
                "如果原文已经是中文，就做自然润色后返回。"
            )
        if target_language == "en":
            return (
                "Translate the given text into English only."
                " Do not add facts, retrieve outside information, or explain your process."
                " If the source is already English, lightly polish it and return only the rewritten text."
            )
        return (
            "Translate the given text into the language implied by the user's request."
            " Do not add facts, retrieve outside information, or explain your process."
        )
    if mode == "summarize":
        return (
            "Summarize the given assistant answer only."
            " Do not retrieve outside information or add new facts."
            " Keep the summary faithful to the source."
        )
    return (
        "Rewrite the given assistant answer only according to the user's request."
        " Do not retrieve outside information or add new facts."
        " Return only the rewritten answer."
    )


def _run_history_transform(runtime: dict, model: str, system_prompt: str, transform: dict, question: str) -> str:
    instruction = _history_transform_prompt(transform)
    source_text = str((transform or {}).get("source_text") or "")
    request_text = str(question or "").strip()
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "system", "content": instruction},
        {"role": "user", "content": f"User request:\n{request_text}\n\nSource answer:\n{source_text}"},
    ]
    return _llm_visible_once(runtime, messages, question, model=model)


def _build_router_history_snippet(session_messages: list, current_message: str, max_items: int = 8, max_chars: int = 2400) -> str:
    history_before_current = _history_messages_before_current(session_messages, current_message)
    lines = []
    for item in history_before_current[-max_items:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        content = str(item.get("content") or "").strip().replace("\r\n", "\n")
        if not content:
            continue
        if len(content) > 320:
            content = content[:320].rstrip() + "..."
        lines.append(f"{role}: {content}")
    snippet = "\n".join(lines).strip() or "None"
    if len(snippet) > max_chars:
        snippet = snippet[-max_chars:]
    return snippet


def _conversation_router_prompt() -> str:
    return (
        "You are a conversation router for ENSURE. Decide how the assistant should handle the user's latest message.\n"
        "Return JSON only with this schema:\n"
        "{\"route\":\"history_transform\"|\"knowledge_retrieval\"|\"direct_answer\"|\"clarify\","
        "\"confidence\":0.0,"
        "\"reason\":\"...\","
        "\"transform_type\":\"translate\"|\"rewrite\"|\"summarize\"|\"none\","
        "\"target_message_role\":\"assistant\"|\"user\"|\"\","
        "\"target_message_offset\":0,"
        "\"target_language\":\"zh\"|\"en\"|\"\","
        "\"clarification_question\":\"...\"}\n"
        "Rules:\n"
        "- Choose history_transform when the user wants to translate, rewrite, polish, summarize, or lightly expand a previous chat message.\n"
        "- Treat requests like 'make the previous answer clearer', 'turn it into three sentences', or 'expand that answer a bit' as history_transform if no new external facts are required.\n"
        "- If the user asks to expand the previous answer with new examples, counts, citations, PMIDs, papers, methods, database rows, or other fresh evidence, choose knowledge_retrieval instead.\n"
        "- Prefer history_transform even if ENSURE is mentioned, as long as no new external facts are needed.\n"
        "- Choose knowledge_retrieval only when the assistant needs ENSURE/database/docs/PubMed/repository evidence.\n"
        "- Choose direct_answer for identity, greeting, or simple conversational replies that can be answered from the chat alone.\n"
        "- Choose clarify when the user references prior content ambiguously or the requested target message cannot be identified confidently.\n"
        "- target_message_offset counts backward among messages of target_message_role before the current user message. 1 means the latest matching message.\n"
        "- If route is not history_transform, set transform_type to \"none\", target_message_role to \"\", target_message_offset to 0, and target_language to \"\".\n"
        "- If route is not clarify, set clarification_question to an empty string.\n"
        "- Keep reason short.\n"
    )


def _extract_json_object(text_value: str) -> dict:
    raw = str(text_value or "").strip()
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    match = re.search(r"\{[\s\S]*\}", raw)
    if not match:
        return {}
    try:
        data = json.loads(match.group(0))
        if isinstance(data, dict):
            return data
    except Exception:
        return {}
    return {}


def _parse_conversation_router_output(text_value: str) -> dict:
    data = _extract_json_object(text_value)
    route = str(data.get("route") or "").strip().lower()
    if route not in {"history_transform", "knowledge_retrieval", "direct_answer", "clarify"}:
        route = ""
    confidence = max(0.0, min(float(data.get("confidence") or 0.0), 1.0))
    transform_type = str(data.get("transform_type") or "").strip().lower()
    if transform_type not in {"translate", "rewrite", "summarize"}:
        transform_type = "none"
    target_role = str(data.get("target_message_role") or "").strip().lower()
    if target_role not in {"assistant", "user"}:
        target_role = ""
    try:
        target_offset = int(data.get("target_message_offset") or 0)
    except Exception:
        target_offset = 0
    target_offset = max(0, min(target_offset, 10))
    target_language = str(data.get("target_language") or "").strip().lower()
    if target_language not in {"zh", "en"}:
        target_language = ""
    clarification_question = str(data.get("clarification_question") or "").strip()
    reason = str(data.get("reason") or "").strip()
    if route != "history_transform":
        transform_type = "none"
        target_role = ""
        target_offset = 0
        target_language = ""
    if route != "clarify":
        clarification_question = ""
    return {
        "route": route,
        "confidence": confidence,
        "reason": reason,
        "transform_type": transform_type,
        "target_message_role": target_role,
        "target_message_offset": target_offset,
        "target_language": target_language,
        "clarification_question": clarification_question,
    }


def _fallback_conversation_route(question: str, session_messages: list, intent: str, force_evidence: bool) -> dict:
    transform = _detect_history_transform_request(question, session_messages)
    if transform:
        return {
            "route": "history_transform",
            "confidence": 1.0,
            "reason": "deterministic_history_transform_fallback",
            "transform_type": str(transform.get("type") or "rewrite"),
            "target_message_role": "assistant",
            "target_message_offset": 1,
            "target_language": str(transform.get("target_language") or ""),
            "clarification_question": "",
            "source_text": str(transform.get("source_text") or "").strip(),
        }
    if re.search(
        r"上一次|上一条|上条|刚才|刚刚|前面|上面|之前|那段|那个回答|上个回答|previous|last|above|that answer|that response",
        str(question or ""),
        flags=re.IGNORECASE,
    ):
        return {
            "route": "clarify",
            "confidence": 0.0,
            "reason": "ambiguous_reference_fallback",
            "transform_type": "none",
            "target_message_role": "",
            "target_message_offset": 0,
            "target_language": "",
            "clarification_question": "",
        }
    if force_evidence or intent == "retrieval":
        route = "knowledge_retrieval"
        reason = "retrieval_fallback"
    else:
        route = "direct_answer"
        reason = "direct_answer_fallback"
    return {
        "route": route,
        "confidence": 0.0,
        "reason": reason,
        "transform_type": "none",
        "target_message_role": "",
        "target_message_offset": 0,
        "target_language": "",
        "clarification_question": "",
    }


def _route_conversation_request(
    runtime: dict,
    model: str,
    session_messages: list,
    question: str,
    workflow: dict,
    intent: str,
    force_evidence: bool,
) -> dict:
    fallback = _fallback_conversation_route(question, session_messages, intent, force_evidence)
    if _extract_ensure_ids(question or "") and fallback.get("route") == "knowledge_retrieval":
        fallback["confidence"] = 1.0
        fallback["reason"] = "exact_ensure_id_retrieval"
        return fallback
    if force_evidence and fallback.get("route") == "knowledge_retrieval":
        fallback["confidence"] = 1.0
        fallback["reason"] = "evidence_required_retrieval"
        return fallback
    if not workflow.get("conversation_router_enable", True):
        return fallback

    router_model = _select_chat_model(
        str(workflow.get("conversation_router_model") or "").strip(),
        model,
    )
    router_timeout = float(workflow.get("conversation_router_timeout") or runtime.get("timeout") or 15)
    router_threshold = float(workflow.get("router_confidence_threshold") or 0.7)
    history_snippet = _build_router_history_snippet(session_messages, question)
    messages = [
        {"role": "system", "content": _conversation_router_prompt()},
        {"role": "user", "content": f"Conversation history before the latest user message:\n{history_snippet}\n\nLatest user message:\n{question}"},
    ]
    try:
        reply = _llm_once(runtime, messages, model=router_model, timeout=router_timeout)
        routed = _parse_conversation_router_output(reply)
    except Exception:
        return fallback

    if not routed.get("route"):
        return fallback
    if float(routed.get("confidence") or 0.0) < router_threshold:
        return fallback

    if routed.get("route") == "history_transform":
        target_role = str(routed.get("target_message_role") or "").strip().lower() or "assistant"
        target_offset = int(routed.get("target_message_offset") or 1)
        source_text = _find_message_by_role_offset(
            _history_messages_before_current(session_messages, question),
            target_role,
            target_offset,
        )
        if not source_text:
            return {
                "route": "clarify",
                "confidence": float(routed.get("confidence") or 0.0),
                "reason": "router_target_missing",
                "transform_type": "none",
                "target_message_role": "",
                "target_message_offset": 0,
                "target_language": "",
                "clarification_question": str(routed.get("clarification_question") or "").strip(),
            }
        routed["target_message_role"] = target_role
        routed["target_message_offset"] = max(1, target_offset)
        routed["source_text"] = source_text
    return routed


def _direct_answer_prompt(lang: str) -> str:
    if lang == "zh":
        return (
            "请直接根据当前对话回答用户。"
            "不要检索数据库、文档、PubMed 或仓库代码，也不要提及检索过程。"
            "绝对不要输出 function、parameter、tool-call 标记、SQL 或内部调用格式。"
        )
    return (
        "Answer directly from the current conversation only."
        " Do not retrieve database, document, PubMed, or repository evidence, and do not mention retrieval."
        " Never output function, parameter, tool-call tags, SQL, or any internal invocation syntax."
    )


def _run_direct_answer(runtime: dict, system_prompt: str, session_messages: list, style_prompt: str, question: str, model: str = "") -> str:
    extra_system = _direct_answer_prompt(_detect_language(question))
    if style_prompt:
        extra_system += "\n\nStyle:\n" + style_prompt
    messages = _build_ollama_messages(session_messages, system_prompt, extra_system)
    return _llm_visible_once(runtime, messages, question, model=model)


def _run_direct_answer_stream(
    runtime: dict,
    system_prompt: str,
    session_messages: list,
    style_prompt: str,
    question: str,
    model: str = "",
):
    """Yield true provider deltas while withholding a safety-sized tail.

    The tail prevents a forbidden tool/SQL marker from being streamed before
    the complete marker can be recognized. It is short enough that users still
    receive progressive output rather than a fully buffered final answer.
    """

    extra_system = _direct_answer_prompt(_detect_language(question))
    if style_prompt:
        extra_system += "\n\nStyle:\n" + style_prompt
    messages = _build_ollama_messages(session_messages, system_prompt, extra_system)
    pending = ""
    complete = ""
    hold_chars = 160
    emitted = False
    try:
        for chunk, done in _llm_stream(runtime, messages, model=model):
            token = str(chunk or "")
            pending += token
            complete += token
            if _contains_internal_tool_markup(complete):
                raise UnsafeModelOutputError("unsafe provider output was blocked")
            while len(pending) > hold_chars:
                emit_chars = len(pending) - hold_chars
                emitted = True
                yield pending[:emit_chars]
                pending = pending[emit_chars:]
            if done:
                break
    except UnsafeModelOutputError:
        raise
    except Exception:
        # A provider or relay may not support SSE even though the same request
        # works in non-streaming mode. Only fall back before any user-visible
        # delta has been emitted; partial streams must fail closed.
        if emitted:
            raise
        answer = _llm_once(runtime, messages, model=model).strip()
        if _contains_internal_tool_markup(answer):
            raise UnsafeModelOutputError("unsafe provider output was blocked")
        if not answer:
            raise ValueError("provider returned no visible answer")
        yield answer
        return
    if pending:
        yield pending
    if not complete.strip():
        raise ValueError("provider returned no visible answer")


def _default_clarification_question(question: str) -> str:
    if _detect_language(question) == "zh":
        return "请您再明确一点：您是希望我处理上一条回答、上一条问题，还是想让我继续检索新的 ENSURE 证据？"
    return (
        "Please clarify whether you want me to transform the previous answer, transform your previous question, "
        "or retrieve new ENSURE evidence."
    )


def _non_retrieval_evidence_text(route_name: str, source_role: str = "assistant") -> str:
    route = str(route_name or "").strip().lower()
    source = str(source_role or "").strip().lower()
    if route == "history_transform":
        source_label = "previous assistant answer" if source == "assistant" else "previous user message"
        return (
            "No external retrieval was used.\n"
            f"- Route: history_transform\n"
            f"- Source: {source_label}\n"
            "- Basis: transformed directly from the existing conversation history"
        )
    if route == "direct_answer":
        return (
            "No external retrieval was used.\n"
            "- Route: direct_answer\n"
            "- Basis: answered directly from the active conversation context"
        )
    if route == "clarify":
        return (
            "No external retrieval was used.\n"
            "- Route: clarify\n"
            "- Basis: the request was ambiguous, so the assistant asked a focused follow-up question first"
        )
    return "No external retrieval was used."

def _ollama_stream(base: str, model: str, messages: list, timeout: float):
    url = base.rstrip("/") + "/api/chat"
    payload = {"model": model, "messages": messages, "stream": True}
    resp = requests.post(url, json=payload, stream=True, timeout=timeout)
    resp.raise_for_status()
    for line in resp.iter_lines(decode_unicode=True):
        if not line:
            continue
        data = json.loads(line)
        if data.get("error"):
            raise RuntimeError(data["error"])
        msg = data.get("message") or {}
        content = msg.get("content") or ""
        done = bool(data.get("done"))
        yield content, done

def _ollama_once(base: str, model: str, messages: list, timeout: float) -> str:
    url = base.rstrip("/") + "/api/chat"
    payload = {"model": model, "messages": messages, "stream": False}
    resp = requests.post(url, json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json() or {}
    msg = data.get("message") or {}
    return msg.get("content") or ""


def _normalize_deepseek_thinking_options(runtime: dict) -> dict:
    enabled = bool(runtime.get("thinking_enabled", False))
    effort = str(runtime.get("reasoning_effort") or "high").strip().lower()
    if effort not in ("high", "max"):
        effort = "high"
    options = {
        "thinking": {"type": "enabled" if enabled else "disabled"},
    }
    if enabled:
        options["reasoning_effort"] = effort
    return options


def _apply_deepseek_thinking(runtime: dict, payload: dict) -> dict:
    next_runtime = dict(runtime or {})
    next_runtime["thinking_enabled"] = bool((payload or {}).get("thinking_enabled", False))
    next_runtime["reasoning_effort"] = str((payload or {}).get("reasoning_effort") or "high").strip().lower()
    return next_runtime


class LLMProtocolError(RuntimeError):
    """A provider returned HTTP success without a usable chat response."""


def _close_provider_response(response) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        close()


def _reject_redirect_response(response) -> None:
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int) and 300 <= status_code < 400:
        raise requests.HTTPError("provider redirects are not allowed", response=response)


def _openai_compatible_once(
    base: str,
    api_key: str,
    payload: dict,
    timeout: float,
) -> str:
    url = base.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    response = requests.post(
        url,
        json=payload,
        headers=headers,
        timeout=timeout,
        allow_redirects=False,
    )
    try:
        _reject_redirect_response(response)
        response.raise_for_status()
        try:
            data = response.json()
        except Exception as exc:
            raise LLMProtocolError("provider returned malformed JSON") from exc
        if not isinstance(data, dict) or data.get("error"):
            raise LLMProtocolError("provider returned a malformed completion")
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise LLMProtocolError("provider returned no completion choice")
        message = choices[0].get("message")
        if not isinstance(message, dict):
            raise LLMProtocolError("provider returned no completion message")
        content = message.get("content")
        if not isinstance(content, str) or not content.strip():
            raise LLMProtocolError("provider returned empty completion content")
        return content
    finally:
        _close_provider_response(response)


def _openai_compatible_stream(
    base: str,
    api_key: str,
    payload: dict,
    timeout: float,
    deadline: float | None = None,
):
    url = base.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    response = requests.post(
        url,
        json=payload,
        headers=headers,
        stream=True,
        timeout=timeout,
        allow_redirects=False,
    )
    saw_content = False
    absolute_deadline = float(deadline) if deadline is not None else time.monotonic() + max(0.1, timeout)
    try:
        _reject_redirect_response(response)
        response.raise_for_status()
        # OpenAI-compatible relays do not always include a charset on SSE.
        response.encoding = "utf-8"
        for line in response.iter_lines(decode_unicode=True):
            # Check every raw SSE line, including heartbeat/usage events that
            # are filtered before the higher-level provider wrapper sees them.
            if time.monotonic() >= absolute_deadline:
                raise requests.Timeout("provider stream stage deadline exhausted")
            if not line or not line.startswith("data:"):
                continue
            raw = line[5:].strip()
            if raw == "[DONE]":
                if not saw_content:
                    raise LLMProtocolError("provider stream ended without content")
                yield "", True
                return
            try:
                data = json.loads(raw)
            except Exception as exc:
                raise LLMProtocolError("provider stream returned malformed JSON") from exc
            if not isinstance(data, dict) or data.get("error"):
                raise LLMProtocolError("provider stream returned a malformed event")
            choices = data.get("choices")
            # Usage-only events are valid, but they cannot make an otherwise
            # empty stream successful.
            if not isinstance(choices, list) or not choices:
                continue
            choice = choices[0]
            if not isinstance(choice, dict):
                raise LLMProtocolError("provider stream returned a malformed choice")
            delta = choice.get("delta") or {}
            if not isinstance(delta, dict):
                raise LLMProtocolError("provider stream returned a malformed delta")
            content = delta.get("content") or ""
            if not isinstance(content, str):
                raise LLMProtocolError("provider stream returned non-text content")
            if content:
                saw_content = True
            done = choice.get("finish_reason") is not None
            if done and not saw_content:
                raise LLMProtocolError("provider stream finished without content")
            if content or done:
                yield content, done
            if done:
                return
        raise LLMProtocolError("provider stream closed before completion")
    finally:
        _close_provider_response(response)


def _deepseek_stream(
    base: str,
    api_key: str,
    model: str,
    messages: list,
    timeout: float,
    runtime: dict | None = None,
    deadline: float | None = None,
):
    if not api_key:
        raise RuntimeError("DeepSeek API key is not configured")
    payload = {"model": model, "messages": messages, "stream": True}
    payload.update(_normalize_deepseek_thinking_options(runtime or {}))
    yield from _openai_compatible_stream(base, api_key, payload, timeout, deadline=deadline)


def _deepseek_once(base: str, api_key: str, model: str, messages: list, timeout: float, runtime: dict | None = None) -> str:
    if not api_key:
        raise RuntimeError("DeepSeek API key is not configured")
    payload = {"model": model, "messages": messages, "stream": False}
    payload.update(_normalize_deepseek_thinking_options(runtime or {}))
    return _openai_compatible_once(base, api_key, payload, timeout)


def _workbuddy_stream(
    base: str,
    api_key: str,
    model: str,
    messages: list,
    timeout: float,
    runtime: dict | None = None,
    deadline: float | None = None,
):
    if not api_key:
        raise RuntimeError("WorkBuddy API key is not configured")
    payload = {"model": model or "deepseek-v4.1-flash", "messages": messages, "stream": True}
    yield from _openai_compatible_stream(base, api_key, payload, timeout, deadline=deadline)


def _workbuddy_once(
    base: str,
    api_key: str,
    model: str,
    messages: list,
    timeout: float,
    runtime: dict | None = None,
) -> str:
    if not api_key:
        raise RuntimeError("WorkBuddy API key is not configured")
    payload = {"model": model or "deepseek-v4.1-flash", "messages": messages, "stream": False}
    return _openai_compatible_once(base, api_key, payload, timeout)


def _normalize_xiaomi_thinking_options(runtime: dict) -> dict:
    return {
        "thinking": {
            "type": "enabled" if bool(runtime.get("thinking_enabled", False)) else "disabled",
        },
    }


def _xiaomi_stream(
    base: str,
    api_key: str,
    model: str,
    messages: list,
    timeout: float,
    runtime: dict | None = None,
    deadline: float | None = None,
):
    if not api_key:
        raise RuntimeError("Xiaomi MiMo API key is not configured")
    payload = {"model": model, "messages": messages, "stream": True}
    payload.update(_normalize_xiaomi_thinking_options(runtime or {}))
    yield from _openai_compatible_stream(base, api_key, payload, timeout, deadline=deadline)


def _xiaomi_once(base: str, api_key: str, model: str, messages: list, timeout: float, runtime: dict | None = None) -> str:
    if not api_key:
        raise RuntimeError("Xiaomi MiMo API key is not configured")
    payload = {"model": model, "messages": messages, "stream": False}
    payload.update(_normalize_xiaomi_thinking_options(runtime or {}))
    return _openai_compatible_once(base, api_key, payload, timeout)


def _reset_provider_execution(runtime: dict) -> None:
    runtime.pop("_provider_execution", None)
    runtime.pop("_provider_fallback", None)


def _record_provider_execution(runtime: dict, logical_provider: str, final_endpoint: str) -> None:
    runtime["_provider_execution"] = {
        "logical_provider": logical_provider,
        "final_endpoint": final_endpoint,
        "fallback_used": final_endpoint not in {"xiaomi_official", logical_provider},
    }


def _provider_error_status(exc: Exception) -> int | None:
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    return status_code if isinstance(status_code, int) else None


def _provider_error_reason(exc: Exception) -> str:
    status_code = _provider_error_status(exc)
    if isinstance(exc, requests.Timeout):
        return "timeout"
    if isinstance(exc, requests.ConnectionError):
        return "connection_error"
    if isinstance(
        exc,
        (requests.exceptions.ChunkedEncodingError, requests.exceptions.ContentDecodingError),
    ):
        return "connection_error"
    if isinstance(exc, LLMProtocolError):
        return "protocol_error"
    if status_code is not None:
        return f"http_{status_code}"
    return "provider_error"


def _is_transient_transport_error(exc: Exception) -> bool:
    return isinstance(
        exc,
        (
            requests.Timeout,
            requests.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError,
        ),
    )


def _official_xiaomi_can_fallback(exc: Exception) -> bool:
    status_code = _provider_error_status(exc)
    return (
        _is_transient_transport_error(exc)
        or isinstance(exc, LLMProtocolError)
        or status_code in {402, 408, 409, 425, 429}
        or (status_code is not None and status_code >= 500)
    )


def _workbuddy_can_fallback(exc: Exception) -> bool:
    status_code = _provider_error_status(exc)
    return (
        _is_transient_transport_error(exc)
        or isinstance(exc, LLMProtocolError)
        or status_code in {402, 408, 409, 425, 429}
        or (status_code is not None and status_code >= 500)
    )


def _relay_xiaomi_can_fallback(exc: Exception) -> bool:
    status_code = _provider_error_status(exc)
    if status_code in {400, 404, 422}:
        return False
    return status_code in {401, 402, 403, 408, 409, 425, 429} or (
        status_code is not None and status_code >= 500
    ) or _is_transient_transport_error(exc) or isinstance(exc, LLMProtocolError)


def _validate_xiaomi_relay_base_url(base_url: str, allowed_hosts) -> str:
    raw = str(base_url or "").strip()
    if not raw or any(char.isspace() for char in raw):
        raise ValueError("MiMo relay base URL is invalid")
    try:
        parsed = urlsplit(raw)
        port = parsed.port
    except Exception as exc:
        raise ValueError("MiMo relay base URL is invalid") from exc
    hosts = {
        item.strip().lower().rstrip(".")
        for item in re.split(r"[,\s]+", str(allowed_hosts or ""))
        if item.strip()
    }
    hostname = str(parsed.hostname or "").lower().rstrip(".")
    path_lower = str(parsed.path or "").lower()
    if (
        parsed.scheme.lower() != "https"
        or not hostname
        or hostname not in hosts
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or port not in (None, 443)
        or ".." in (parsed.path or "").split("/")
        or "%2e" in path_lower
    ):
        raise ValueError("MiMo relay base URL is invalid")
    return raw.rstrip("/")


def _xiaomi_relay_config(runtime: dict) -> tuple[str, str] | None:
    raw_base = str(runtime.get("xiaomi_relay_base_url") or "").strip()
    api_key = str(runtime.get("xiaomi_relay_api_key") or "").strip()
    if not raw_base and not api_key:
        return None
    if not raw_base or not api_key:
        raise RuntimeError("MiMo relay configuration is incomplete")
    base = _validate_xiaomi_relay_base_url(
        raw_base,
        runtime.get("xiaomi_relay_allowed_hosts") or "api.klapi.dpdns.org",
    )
    return base, api_key


def _deepseek_fallback_runtime(runtime: dict) -> dict:
    fallback_runtime = _get_llm_runtime(requested_provider="deepseek")
    fallback_runtime["thinking_enabled"] = bool(runtime.get("thinking_enabled", False))
    fallback_runtime["reasoning_effort"] = str(runtime.get("reasoning_effort") or "high")
    return fallback_runtime


def _stage_timeout(deadline: float, stage_deadline: float) -> float:
    remaining = min(deadline, stage_deadline) - time.monotonic()
    if remaining <= 0:
        raise requests.Timeout("provider fallback deadline exhausted")
    return max(0.05, remaining)


def _xiaomi_deadlines(timeout: float, relay_configured: bool) -> tuple[float, float, float]:
    started = time.monotonic()
    total = max(0.1, float(timeout))
    deadline = started + total
    official_fraction = 0.55 if relay_configured else 0.70
    relay_fraction = 0.82 if relay_configured else official_fraction
    return started + (total * official_fraction), started + (total * relay_fraction), deadline


def _xiaomi_once_with_fallback(
    runtime: dict,
    messages: list,
    chosen_model: str,
    timeout: float,
) -> str:
    relay_configured = bool(
        str(runtime.get("xiaomi_relay_base_url") or "").strip()
        or str(runtime.get("xiaomi_relay_api_key") or "").strip()
    )
    official_deadline, relay_deadline, deadline = _xiaomi_deadlines(timeout, relay_configured)
    try:
        answer = _xiaomi_once(
            str(runtime.get("xiaomi_base_url") or "https://api.xiaomimimo.com/v1"),
            str(runtime.get("xiaomi_api_key") or ""),
            chosen_model,
            messages,
            _stage_timeout(deadline, official_deadline),
            runtime,
        )
        if not isinstance(answer, str) or not answer.strip():
            raise LLMProtocolError("official MiMo returned empty completion content")
        _record_provider_execution(runtime, "xiaomi", "xiaomi_official")
        return answer
    except Exception as official_error:
        if not _official_xiaomi_can_fallback(official_error):
            raise
        last_error = official_error

    relay = _xiaomi_relay_config(runtime)
    if relay is not None:
        current_app.logger.warning(
            "Official MiMo request failed (%s); trying configured MiMo relay",
            _provider_error_reason(last_error),
        )
        relay_base, relay_key = relay
        try:
            answer = _xiaomi_once(
                relay_base,
                relay_key,
                chosen_model,
                messages,
                _stage_timeout(deadline, relay_deadline),
                runtime,
            )
            if not isinstance(answer, str) or not answer.strip():
                raise LLMProtocolError("MiMo relay returned empty completion content")
            _record_provider_execution(runtime, "xiaomi", "xiaomi_relay")
            return answer
        except Exception as relay_error:
            if not _relay_xiaomi_can_fallback(relay_error):
                raise
            last_error = relay_error

    fallback_runtime = _deepseek_fallback_runtime(runtime)
    fallback_key = str(fallback_runtime.get("deepseek_api_key") or "").strip()
    if not fallback_key:
        raise last_error
    fallback_reason = _provider_error_reason(last_error)
    current_app.logger.warning(
        "MiMo request chain failed (%s); trying configured DeepSeek fallback",
        fallback_reason,
    )
    answer = _deepseek_once(
        str(fallback_runtime.get("deepseek_base_url") or "https://api.deepseek.com"),
        fallback_key,
        str(fallback_runtime.get("model") or "deepseek-v4-pro"),
        messages,
        _stage_timeout(deadline, deadline),
        fallback_runtime,
    )
    if not isinstance(answer, str) or not answer.strip():
        raise LLMProtocolError("DeepSeek fallback returned empty completion content")
    runtime["_provider_fallback"] = {
        "from_provider": "xiaomi",
        "to_provider": "deepseek",
        "reason": fallback_reason,
    }
    _record_provider_execution(runtime, "xiaomi", "deepseek")
    return answer


def _xiaomi_stream_with_fallback(runtime: dict, messages: list, chosen_model: str, timeout: float):
    relay_configured = bool(
        str(runtime.get("xiaomi_relay_base_url") or "").strip()
        or str(runtime.get("xiaomi_relay_api_key") or "").strip()
    )
    official_deadline, relay_deadline, deadline = _xiaomi_deadlines(timeout, relay_configured)
    stage = "official"
    relay = None
    fallback_runtime = None
    fallback_reason = "provider_error"
    last_error = None

    while True:
        emitted = False
        stream = None
        try:
            if stage == "official":
                attempt_deadline = min(deadline, official_deadline)
                stream = _xiaomi_stream(
                    str(runtime.get("xiaomi_base_url") or "https://api.xiaomimimo.com/v1"),
                    str(runtime.get("xiaomi_api_key") or ""),
                    chosen_model,
                    messages,
                    _stage_timeout(deadline, official_deadline),
                    runtime,
                    deadline=attempt_deadline,
                )
                endpoint = "xiaomi_official"
            elif stage == "relay":
                attempt_deadline = min(deadline, relay_deadline)
                relay_base, relay_key = relay
                stream = _xiaomi_stream(
                    relay_base,
                    relay_key,
                    chosen_model,
                    messages,
                    _stage_timeout(deadline, relay_deadline),
                    runtime,
                    deadline=attempt_deadline,
                )
                endpoint = "xiaomi_relay"
            else:
                attempt_deadline = deadline
                stream = _deepseek_stream(
                    str(fallback_runtime.get("deepseek_base_url") or "https://api.deepseek.com"),
                    str(fallback_runtime.get("deepseek_api_key") or ""),
                    str(fallback_runtime.get("model") or "deepseek-v4-pro"),
                    messages,
                    _stage_timeout(deadline, deadline),
                    fallback_runtime,
                    deadline=attempt_deadline,
                )
                endpoint = "deepseek"
            for content, done in stream:
                # requests' read timeout is per socket read. A provider could
                # otherwise keep an SSE call alive forever by sending periodic
                # heartbeat/events. Enforce the shared absolute stage/global
                # deadline before releasing every chunk.
                if time.monotonic() >= attempt_deadline:
                    raise requests.Timeout("provider stream stage deadline exhausted")
                if content:
                    emitted = True
                    _record_provider_execution(runtime, "xiaomi", endpoint)
                    if endpoint == "deepseek":
                        runtime["_provider_fallback"] = {
                            "from_provider": "xiaomi",
                            "to_provider": "deepseek",
                            "reason": fallback_reason,
                        }
                if done and not emitted:
                    raise LLMProtocolError("provider stream finished without content")
                yield content, done
                if done:
                    return
            raise LLMProtocolError("provider stream closed before completion")
        except Exception as exc:
            if emitted:
                # Never splice a second provider onto a response after even one
                # user-visible token has escaped from the first provider.
                raise
            last_error = exc
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

        if stage == "official":
            if not _official_xiaomi_can_fallback(last_error):
                raise last_error
            relay = _xiaomi_relay_config(runtime)
            if relay is not None:
                current_app.logger.warning(
                    "Official MiMo stream failed (%s) before output; trying configured MiMo relay",
                    _provider_error_reason(last_error),
                )
                stage = "relay"
                continue
        elif stage == "relay":
            if not _relay_xiaomi_can_fallback(last_error):
                raise last_error
        else:
            raise last_error

        fallback_runtime = _deepseek_fallback_runtime(runtime)
        if not str(fallback_runtime.get("deepseek_api_key") or "").strip():
            raise last_error
        fallback_reason = _provider_error_reason(last_error)
        current_app.logger.warning(
            "MiMo stream chain failed (%s) before output; trying configured DeepSeek fallback",
            fallback_reason,
        )
        stage = "deepseek"


def _workbuddy_once_with_fallback(
    runtime: dict,
    messages: list,
    chosen_model: str,
    timeout: float,
) -> str:
    deadline = time.monotonic() + max(0.1, float(timeout))
    workbuddy_deadline = time.monotonic() + max(0.1, float(timeout)) * 0.8
    try:
        answer = _workbuddy_once(
            str(runtime.get("workbuddy_base_url") or "https://dsh.lumoxuan.cn/workbuddy-api/v1"),
            str(runtime.get("workbuddy_api_key") or ""),
            chosen_model,
            messages,
            _stage_timeout(deadline, workbuddy_deadline),
            runtime,
        )
        if not isinstance(answer, str) or not answer.strip():
            raise LLMProtocolError("WorkBuddy returned empty completion content")
        _record_provider_execution(runtime, "workbuddy", "workbuddy")
        return answer
    except Exception as workbuddy_error:
        if not _workbuddy_can_fallback(workbuddy_error):
            raise
        last_error = workbuddy_error

    fallback_runtime = _deepseek_fallback_runtime(runtime)
    fallback_key = str(fallback_runtime.get("deepseek_api_key") or "").strip()
    if not fallback_key:
        raise last_error
    fallback_reason = _provider_error_reason(last_error)
    current_app.logger.warning(
        "WorkBuddy request failed (%s); trying configured DeepSeek fallback",
        fallback_reason,
    )
    answer = _deepseek_once(
        str(fallback_runtime.get("deepseek_base_url") or "https://api.deepseek.com"),
        fallback_key,
        str(fallback_runtime.get("model") or "deepseek-v4-pro"),
        messages,
        _stage_timeout(deadline, deadline),
        fallback_runtime,
    )
    if not isinstance(answer, str) or not answer.strip():
        raise LLMProtocolError("DeepSeek fallback returned empty completion content")
    runtime["_provider_fallback"] = {
        "from_provider": "workbuddy",
        "to_provider": "deepseek",
        "reason": fallback_reason,
    }
    _record_provider_execution(runtime, "workbuddy", "deepseek")
    return answer


def _workbuddy_stream_with_fallback(runtime: dict, messages: list, chosen_model: str, timeout: float):
    started = time.monotonic()
    deadline = started + max(0.1, float(timeout))
    workbuddy_deadline = started + max(0.1, float(timeout)) * 0.8
    stage = "workbuddy"
    fallback_runtime = None
    fallback_reason = "provider_error"
    last_error = None

    while True:
        emitted = False
        stream = None
        try:
            if stage == "workbuddy":
                attempt_deadline = min(deadline, workbuddy_deadline)
                stream = _workbuddy_stream(
                    str(runtime.get("workbuddy_base_url") or "https://dsh.lumoxuan.cn/workbuddy-api/v1"),
                    str(runtime.get("workbuddy_api_key") or ""),
                    chosen_model,
                    messages,
                    _stage_timeout(deadline, workbuddy_deadline),
                    runtime,
                    deadline=attempt_deadline,
                )
            else:
                attempt_deadline = deadline
                stream = _deepseek_stream(
                    str(fallback_runtime.get("deepseek_base_url") or "https://api.deepseek.com"),
                    str(fallback_runtime.get("deepseek_api_key") or ""),
                    str(fallback_runtime.get("model") or "deepseek-v4-pro"),
                    messages,
                    _stage_timeout(deadline, deadline),
                    fallback_runtime,
                    deadline=attempt_deadline,
                )
            for content, done in stream:
                if time.monotonic() >= attempt_deadline:
                    raise requests.Timeout("provider stream stage deadline exhausted")
                if content:
                    emitted = True
                    _record_provider_execution(runtime, "workbuddy", stage)
                    if stage == "deepseek":
                        runtime["_provider_fallback"] = {
                            "from_provider": "workbuddy",
                            "to_provider": "deepseek",
                            "reason": fallback_reason,
                        }
                if done and not emitted:
                    raise LLMProtocolError("provider stream finished without content")
                yield content, done
                if done:
                    return
            raise LLMProtocolError("provider stream closed before completion")
        except Exception as exc:
            if emitted:
                raise
            last_error = exc
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

        if stage != "workbuddy":
            raise last_error
        if not _workbuddy_can_fallback(last_error):
            raise last_error
        fallback_runtime = _deepseek_fallback_runtime(runtime)
        if not str(fallback_runtime.get("deepseek_api_key") or "").strip():
            raise last_error
        fallback_reason = _provider_error_reason(last_error)
        current_app.logger.warning(
            "WorkBuddy stream failed (%s) before output; trying configured DeepSeek fallback",
            fallback_reason,
        )
        stage = "deepseek"


def _direct_stream_with_metadata(runtime: dict, logical_provider: str, endpoint: str, stream):
    try:
        for content, done in stream:
            if content or done:
                _record_provider_execution(runtime, logical_provider, endpoint)
            yield content, done
    finally:
        close = getattr(stream, "close", None)
        if callable(close):
            close()


def _llm_stream(runtime: dict, messages: list, model: str = ""):
    consume_model_call()
    provider = str(runtime.get("provider") or "deepseek")
    chosen_model = str(model or runtime.get("model") or "").strip()
    timeout = float(runtime.get("timeout") or 120)
    _reset_provider_execution(runtime)
    if provider == "deepseek":
        stream = _deepseek_stream(
            str(runtime.get("deepseek_base_url") or "https://api.deepseek.com"),
            str(runtime.get("deepseek_api_key") or ""),
            chosen_model,
            messages,
            timeout,
            runtime,
        )
        return _direct_stream_with_metadata(runtime, "deepseek", "deepseek", stream)
    if provider == "xiaomi":
        return _xiaomi_stream_with_fallback(runtime, messages, chosen_model, timeout)
    if provider == "workbuddy":
        return _workbuddy_stream_with_fallback(runtime, messages, chosen_model, timeout)
    stream = _ollama_stream(
        str(runtime.get("ollama_base_url") or ""),
        chosen_model,
        messages,
        timeout,
    )
    return _direct_stream_with_metadata(runtime, "ollama", "ollama", stream)


def _llm_once(runtime: dict, messages: list, model: str = "", timeout: float | None = None) -> str:
    consume_model_call()
    provider = str(runtime.get("provider") or "deepseek")
    chosen_model = str(model or runtime.get("model") or "").strip()
    timeout_value = float(timeout if timeout is not None else (runtime.get("timeout") or 120))
    _reset_provider_execution(runtime)
    if provider == "deepseek":
        answer = _deepseek_once(
            str(runtime.get("deepseek_base_url") or "https://api.deepseek.com"),
            str(runtime.get("deepseek_api_key") or ""),
            chosen_model,
            messages,
            timeout_value,
            runtime,
        )
        _record_provider_execution(runtime, "deepseek", "deepseek")
        return answer
    if provider == "xiaomi":
        return _xiaomi_once_with_fallback(runtime, messages, chosen_model, timeout_value)
    if provider == "workbuddy":
        return _workbuddy_once_with_fallback(runtime, messages, chosen_model, timeout_value)
    answer = _ollama_once(
        str(runtime.get("ollama_base_url") or ""),
        chosen_model,
        messages,
        timeout_value,
    )
    _record_provider_execution(runtime, "ollama", "ollama")
    return answer


def _provider_fallback_metadata(runtime: dict) -> dict | None:
    value = (runtime or {}).get("_provider_fallback")
    if not isinstance(value, dict):
        return None
    allowed_providers = {"xiaomi", "deepseek", "workbuddy", "ollama"}
    from_provider = str(value.get("from_provider") or "").strip().lower()
    to_provider = str(value.get("to_provider") or "").strip().lower()
    reason = str(value.get("reason") or "provider_error").strip().lower()
    if from_provider not in allowed_providers or to_provider not in allowed_providers:
        return None
    if not re.fullmatch(r"(?:http_\d{3}|timeout|connection_error|protocol_error|provider_error)", reason):
        reason = "provider_error"
    return {
        "from_provider": from_provider,
        "to_provider": to_provider,
        "reason": reason,
    }


def _provider_execution_metadata(runtime: dict) -> dict | None:
    value = (runtime or {}).get("_provider_execution")
    if not isinstance(value, dict):
        return None
    logical_provider = str(value.get("logical_provider") or "").strip().lower()
    final_endpoint = str(value.get("final_endpoint") or "").strip().lower()
    if logical_provider not in {"xiaomi", "deepseek", "workbuddy", "ollama"}:
        return None
    allowed_endpoints = {
        "xiaomi": {"xiaomi_official", "xiaomi_relay", "deepseek"},
        "deepseek": {"deepseek"},
        "workbuddy": {"workbuddy", "deepseek"},
        "ollama": {"ollama"},
    }
    if final_endpoint not in allowed_endpoints[logical_provider]:
        return None
    return {
        "logical_provider": logical_provider,
        "final_endpoint": final_endpoint,
        "fallback_used": bool(value.get("fallback_used", False)),
    }


def _llm_visible_once(
    runtime: dict,
    messages: list,
    question: str,
    model: str = "",
    timeout: float | None = None,
) -> str:
    """Generate user-visible text and recover once from provider tool-markup leakage."""
    answer = _llm_once(runtime, messages, model=model, timeout=timeout).strip()
    if not _contains_internal_tool_markup(answer):
        return answer

    retry_messages = list(messages or []) + [
        {
            "role": "system",
            "content": (
                "The previous draft was rejected because it exposed an internal tool instruction. "
                "Return only the final user-facing answer. Never output function/parameter/tool-call tags, "
                "raw SQL, JSON tool requests, or narration about calling a tool. Use only the evidence already provided."
            ),
        }
    ]
    retry = _llm_once(runtime, retry_messages, model=model, timeout=timeout).strip()
    return _sanitize_visible_answer(retry, question)

def _get_embedding_config():
    return {
        "enable": current_app.config.get("EMBEDDING_ENABLE", True),
        "service_url": str(
            current_app.config.get("EMBEDDING_SERVICE_URL")
            or "http://127.0.0.1:11435"
        ).rstrip("/"),
        "model": str(
            current_app.config.get("EMBEDDING_MODEL")
            or "jinaai/jina-embeddings-v2-base-zh"
        ).strip(),
        "timeout": float(current_app.config.get("EMBEDDING_TIMEOUT") or 120),
        "batch_size": max(1, int(current_app.config.get("EMBEDDING_BATCH_SIZE") or 16)),
        "index_path": current_app.config.get("EMBEDDING_INDEX_PATH") or "",
        "auto_build": bool(current_app.config.get("EMBEDDING_AUTO_BUILD", False)),
        "max_rows": int(current_app.config.get("EMBEDDING_MAX_ROWS") or 8000),
        "per_table": int(current_app.config.get("EMBEDDING_PER_TABLE") or 2000),
        "docs_dir": current_app.config.get("EMBEDDING_DOCS_DIR") or "",
        "docs_max_chunks": int(
            current_app.config.get("EMBEDDING_DOCS_MAX_CHUNKS") or 120
        ),
        "docs_chunk_size": int(
            current_app.config.get("EMBEDDING_DOCS_CHUNK_SIZE") or 1200
        ),
        "docs_chunk_overlap": int(
            current_app.config.get("EMBEDDING_DOCS_CHUNK_OVERLAP") or 150
        ),
    }


def _service_embed_many(
    service_url: str,
    model: str,
    texts: list[str],
    timeout: float,
    input_type: str = "passage",
):
    if not texts:
        return []
    url = service_url.rstrip("/") + "/embed"
    payload = {"texts": texts, "input_type": input_type}
    # The embedding endpoint is loopback-only. Disable environment proxies so
    # HTTP_PROXY cannot redirect this request away from the local service.
    resp = requests.post(
        url,
        json=payload,
        timeout=(min(5.0, timeout), timeout),
        proxies={"http": None, "https": None},
    )
    resp.raise_for_status()
    data = resp.json()
    response_model = str(data.get("model") or "")
    if response_model and response_model != model:
        raise RuntimeError(
            f"embedding model mismatch: configured {model}, service returned {response_model}"
        )
    embeddings = data.get("embeddings")
    if not isinstance(embeddings, list):
        raise RuntimeError("embedding response missing embeddings")
    if len(embeddings) != len(texts):
        raise RuntimeError(
            f"embedding count mismatch: expected {len(texts)}, got {len(embeddings)}"
        )
    dimensions = int(data.get("dimensions") or 0)
    for vector in embeddings:
        if not isinstance(vector, list) or not vector:
            raise RuntimeError("embedding response contains an invalid vector")
        if dimensions and len(vector) != dimensions:
            raise RuntimeError("embedding response contains inconsistent dimensions")
    return embeddings


def _service_embed(
    service_url: str,
    model: str,
    text_value: str,
    timeout: float,
    input_type: str = "query",
):
    vectors = _service_embed_many(
        service_url,
        model,
        [text_value],
        timeout,
        input_type=input_type,
    )
    return vectors[0]

def _cosine_similarity(a, b):
    if not a or not b:
        return 0.0
    if len(a) != len(b):
        return 0.0
    dot = 0.0
    na = 0.0
    nb = 0.0
    for i in range(len(a)):
        va = float(a[i])
        vb = float(b[i])
        dot += va * vb
        na += va * va
        nb += vb * vb
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))

def _split_text(text: str, chunk_size: int, overlap: int):
    s = str(text or "").strip()
    if not s:
        return []
    if chunk_size <= 0:
        return [s]
    if overlap < 0:
        overlap = 0
    chunks = []
    start = 0
    while start < len(s):
        end = min(len(s), start + chunk_size)
        chunks.append(s[start:end])
        if end >= len(s):
            break
        start = max(0, end - overlap)
    return chunks

def _markdown_to_text(markdown: str):
    s = str(markdown or "")
    # Keep image URLs so the assistant knows screenshots exist.
    s = re.sub(r"!\[[^\]]*\]\(([^)]+)\)", r"Image: \1", s)
    # Replace links with text + url.
    s = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", s)
    # Strip code fences.
    s = re.sub(r"```[\s\S]*?```", "", s)
    # Basic cleanup.
    s = re.sub(r"[\t\r]+", " ", s)
    return s

def _read_pdf_text(path: str) -> str:
    try:
        from pypdf import PdfReader
    except Exception:
        try:
            from PyPDF2 import PdfReader
        except Exception:
            PdfReader = None
    try:
        if PdfReader:
            reader = PdfReader(path)
            parts = []
            for page in reader.pages:
                try:
                    parts.append(page.extract_text() or "")
                except Exception:
                    continue
            return "\n".join(parts)
    except Exception:
        pass
    try:
        result = subprocess.run(
            ["pdftotext", "-layout", path, "-"],
            check=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return result.stdout or ""
    except Exception:
        return ""

def _iter_doc_chunks(docs_dir: str, max_chunks: int, chunk_size: int, overlap: int):
    if not docs_dir or not os.path.isdir(docs_dir):
        return []
    items = []
    files = [f for f in os.listdir(docs_dir) if f.lower().endswith((".md", ".pdf"))]
    files.sort()
    for fname in files:
        fpath = os.path.join(docs_dir, fname)
        text = ""
        if fname.lower().endswith(".md"):
            try:
                with open(fpath, "r", encoding="utf-8") as handle:
                    raw = handle.read()
                text = _markdown_to_text(raw)
            except Exception:
                text = ""
        else:
            text = _read_pdf_text(fpath)
        if not text:
            continue
        header = f"Doc: {fname}\n"
        chunks = _split_text(header + text, chunk_size, overlap)
        for chunk in chunks:
            items.append({"source": f"public/docs/{fname}", "text": chunk})
            if max_chunks and len(items) >= max_chunks:
                return items
    return items

def _load_embedding_index(path: str):
    global _EMBED_INDEX, _EMBED_INDEX_MTIME, _EMBED_INDEX_META
    if not path or not os.path.exists(path):
        with _EMBED_LOCK:
            _EMBED_INDEX = []
            _EMBED_INDEX_MTIME = 0.0
            _EMBED_INDEX_META = {}
        return []
    mtime = os.path.getmtime(path)
    with _EMBED_LOCK:
        if _EMBED_INDEX and _EMBED_INDEX_MTIME == mtime:
            return _EMBED_INDEX
        items = []
        metadata = {}
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except Exception:
                    continue
                if isinstance(record, dict) and record.get("_meta"):
                    metadata = record
                    continue
                if isinstance(record, dict) and isinstance(record.get("embedding"), list):
                    items.append(record)
        _EMBED_INDEX = items
        _EMBED_INDEX_MTIME = mtime
        _EMBED_INDEX_META = metadata
        return items

def _build_embedding_index(base: str, model: str, timeout: float):
    cfg = _get_embedding_config()
    enable = cfg["enable"]
    index_path = cfg["index_path"]
    max_rows = cfg["max_rows"]
    per_table = cfg["per_table"]
    docs_dir = cfg["docs_dir"]
    docs_max_chunks = cfg["docs_max_chunks"]
    docs_chunk_size = cfg["docs_chunk_size"]
    docs_chunk_overlap = cfg["docs_chunk_overlap"]
    batch_size = cfg["batch_size"]
    if not enable or not index_path:
        return []
    os.makedirs(os.path.dirname(index_path) or ".", exist_ok=True)

    index_version = str(current_app.config.get("EMBEDDING_INDEX_VERSION") or "3")
    failures = 0
    candidates = []
    started_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()

    # Documentation is deliberately indexed first. It is small, stable, and
    # directly answers usage/method questions; large record tables must not
    # starve these chunks out of the budget.
    doc_chunks = _iter_doc_chunks(
        docs_dir,
        docs_max_chunks,
        docs_chunk_size,
        docs_chunk_overlap,
    )
    for chunk in doc_chunks:
        if len(candidates) >= max_rows:
            break
        candidates.append(
            (
                {
                    "type": "doc",
                    "source": chunk["source"],
                    "text": _compact_value(chunk["text"], 700),
                    "search_text": str(chunk["text"])[:1200],
                },
                str(chunk["text"]),
            )
        )

    # Ordered by expected semantic value. Deliberately exclude the 169k-row
    # trna_records table from dense indexing; it remains available through SQL,
    # full-text, exact-ID, and count tools.
    curated_tables = [
        "Engineered_sup_tRNA",
        "pmid_article_info_extended",
        "nonsense_sup_rna",
        "frameshift_sup_trna",
        "coding_variation_cancer",
        "coding_variation_genetic_disease",
        "function_and_modification",
        "aars_recognition",
        "ef_tu",
        "trna_ribosome_interactions",
        "genomes",
    ]
    try:
        with db.engine.connect() as conn:
            for table in curated_tables:
                if len(candidates) >= max_rows:
                    break
                try:
                    _, col_names = _get_table_columns(table)
                except Exception:
                    failures += 1
                    continue
                if not col_names:
                    continue
                limit = min(per_table, max_rows - len(candidates))
                if limit <= 0:
                    break
                sql = text(f"SELECT * FROM `{table}` LIMIT {int(limit)}")
                try:
                    rows = conn.execute(sql).fetchall()
                except Exception:
                    failures += 1
                    continue
                for row in rows:
                    if len(candidates) >= max_rows:
                        break
                    fields = _pick_row_fields(row, col_names, 12, 500)
                    if not fields:
                        continue
                    text_parts = [f"{key}: {value}" for key, value in fields]
                    text_value = f"table: {table}\n" + "\n".join(text_parts)
                    candidates.append(
                        (
                            {
                                "type": "row",
                                "table": table,
                                "fields": fields,
                                "search_text": text_value[:2400],
                            },
                            text_value,
                        )
                    )
    except Exception:
        failures += 1

    if not candidates:
        raise RuntimeError(
            "embedding index build produced no source records"
        )

    vectors = []
    for start in range(0, len(candidates), batch_size):
        batch = candidates[start : start + batch_size]
        texts = [text_value for _, text_value in batch]
        try:
            batch_vectors = _service_embed_many(
                base,
                model,
                texts,
                timeout,
                input_type="passage",
            )
        except Exception as exc:
            batch_number = (start // batch_size) + 1
            raise RuntimeError(
                f"embedding service failed for batch {batch_number}: {exc}"
            ) from exc
        vectors.extend(batch_vectors)

    if len(vectors) != len(candidates):
        raise RuntimeError(
            f"embedding index build produced {len(vectors)} vectors "
            f"for {len(candidates)} source records"
        )

    items = []
    for (item, _), vector in zip(candidates, vectors):
        item["embedding"] = vector
        items.append(item)

    canonical = "".join(
        json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n" for item in items
    )
    content_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    metadata = {
        "_meta": True,
        "index_version": index_version,
        "model": model,
        "built_at": started_at,
        "entry_count": len(items),
        "failed_embeddings": failures,
        "dimensions": len(vectors[0]) if vectors else 0,
        "content_sha256": content_hash,
        "curated_tables": curated_tables,
    }

    temp_path = (
        f"{index_path}.tmp.{os.getpid()}.{threading.get_ident()}"
    )
    try:
        with open(temp_path, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(metadata, ensure_ascii=False) + "\n")
            for item in items:
                handle.write(json.dumps(item, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, index_path)
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)

    with _EMBED_LOCK:
        global _EMBED_INDEX_META
        _EMBED_INDEX[:] = items
        _EMBED_INDEX_MTIME = os.path.getmtime(index_path)
        _EMBED_INDEX_META = metadata
    return items

def _lexical_overlap_score(question: str, candidate: str) -> float:
    query_terms = {
        term.lower()
        for term in re.findall(r"[A-Za-z0-9_]{3,}|[\u4e00-\u9fff]{2,}", question or "")
    }
    if not query_terms:
        return 0.0
    haystack = str(candidate or "").lower()
    matched = sum(1 for term in query_terms if term in haystack)
    return matched / max(1, len(query_terms))


def _semantic_retrieve_with_status(question: str):
    cfg = _get_embedding_config()
    enable = cfg["enable"]
    model = cfg["model"]
    index_path = cfg["index_path"]
    auto_build = cfg["auto_build"]
    service_url = cfg["service_url"]
    timeout = cfg["timeout"]
    if not enable:
        return "", "", {
            "status": "disabled",
            "degraded": True,
            "message": "Semantic retrieval is disabled; deterministic SQL and full-text retrieval remain active.",
        }

    if not index_path or not os.path.exists(index_path):
        if not auto_build:
            return "", "", {
                "status": "index_missing",
                "degraded": True,
                "message": "The semantic index is not built; deterministic SQL and full-text retrieval remain active.",
            }
    index = _load_embedding_index(index_path)
    if not index and auto_build:
        try:
            index = _build_embedding_index(service_url, model, timeout)
        except Exception:
            return "", "", {
                "status": "build_failed",
                "degraded": True,
                "message": "Semantic index construction failed; deterministic retrieval remains active.",
            }
    if not index:
        return "", "", {
            "status": "index_empty",
            "degraded": True,
            "message": "The semantic index contains no vectors; deterministic retrieval remains active.",
        }

    meta_model = str((_EMBED_INDEX_META or {}).get("model") or "")
    if meta_model and meta_model != model:
        return "", "", {
            "status": "index_model_mismatch",
            "degraded": True,
            "message": "The semantic index was built with a different embedding model; deterministic retrieval remains active.",
        }

    qtext = _normalize_query_text(question, 200)
    if not qtext:
        return "", "", {
            "status": "empty_query",
            "degraded": False,
            "message": "No semantic query text was available.",
        }

    try:
        qvec = _service_embed(
            service_url,
            model,
            qtext,
            timeout,
            input_type="query",
        )
    except Exception:
        return "", "", {
            "status": "embedding_unavailable",
            "degraded": True,
            "message": "The embedding service is unavailable; deterministic SQL and full-text retrieval remain active.",
        }

    scored = []
    for item in index:
        sim = _cosine_similarity(qvec, item.get("embedding") or [])
        lexical = _lexical_overlap_score(
            qtext,
            str(item.get("search_text") or item.get("text") or "") + " " + json.dumps(item.get("fields") or [], ensure_ascii=False),
        )
        hybrid = (0.88 * float(sim)) + (0.12 * lexical)
        scored.append((hybrid, float(sim), lexical, item))
    scored.sort(key=lambda value: value[0], reverse=True)

    # Reciprocal-rank fusion keeps document and table channels from one
    # modality dominating solely because it has more index entries.
    rrf_k = max(1, int(current_app.config.get("EMBEDDING_HYBRID_RRF_K") or 60))
    channel_items = {
        "doc": [entry for entry in scored if entry[3].get("type") == "doc"],
        "row": [entry for entry in scored if entry[3].get("type") != "doc"],
    }
    fused = []
    for channel, entries in channel_items.items():
        for rank, entry in enumerate(entries[:50], 1):
            hybrid, sim, lexical, item = entry
            rrf = 1.0 / (rrf_k + rank)
            channel_weight = 1.05 if channel == "doc" else 1.0
            fused.append((hybrid + channel_weight * rrf, sim, lexical, item))
    fused.sort(key=lambda value: value[0], reverse=True)

    max_results = int(current_app.config.get("RAG_MAX_RESULTS") or 6)
    top_items = [entry for entry in fused[:max_results] if entry[1] > 0 or entry[2] > 0]
    if not top_items:
        return "", "", {
            "status": "no_match",
            "degraded": False,
            "message": "Semantic retrieval returned no sufficiently related evidence.",
        }

    context_lines = []
    evidence_lines = []
    for idx, (_, _, _, item) in enumerate(top_items, 1):
        if item.get("type") == "doc":
            source = item.get("source") or "docs"
            snippet = item.get("text") or item.get("search_text") or ""
            context_lines.append(f"[{idx}] doc: {source}; {snippet}")
            evidence_lines.append(f"{idx}. Doc `{source}` — {snippet}")
        else:
            fields = item.get("fields") or []
            context_lines.append(
                f"[{idx}] table: {item.get('table')}; "
                + "; ".join(f"{k}: {v}" for k, v in fields)
            )
            evidence_lines.append(
                f"{idx}. Table `{item.get('table')}` — "
                + "; ".join(f"{k}: {v}" for k, v in fields)
            )

    context = "Retrieved records (semantic match):\n" + "\n".join(context_lines)
    evidence = "\n".join(evidence_lines)
    return context, evidence, {
        "status": "ok",
        "degraded": False,
        "message": "Semantic retrieval completed with hybrid document/table ranking.",
        "result_count": len(top_items),
        "index_version": (_EMBED_INDEX_META or {}).get("index_version"),
    }


def _semantic_retrieve(question: str):
    context, evidence, _ = _semantic_retrieve_with_status(question)
    return context, evidence

def _normalize_query_text(text: str, max_len: int = 200) -> str:
    s = str(text or "").strip()
    if len(s) > max_len:
        s = s[:max_len]
    return s

_QUERY_SYNONYMS = {
    "sup-trna": ["suppressor trna", "sup trna", "suppressor tRNA", "sup-tRNA"],
    "suppressor trna": ["sup-trna", "sup tRNA", "nonsense", "frameshift"],
    "nonsense": ["stop codon", "readthrough", "amber", "ochre", "opal"],
    "frameshift": ["frame shift", "slippage"],
    "aars": ["aminoacyl trna synthetase", "aminoacyl-tRNA synthetase"],
    "ef-tu": ["elongation factor tu", "eftu"],
    "trna modification": ["modification", "modified base", "modomics"],
}

def _expand_query_text(text: str) -> str:
    if not text:
        return text
    enable = bool(current_app.config.get("RAG_QUERY_EXPAND", True))
    if not enable:
        return text
    low = text.lower()
    additions = []
    for key, vals in _QUERY_SYNONYMS.items():
        if key in low:
            additions.extend(vals)
    if not additions:
        return text
    # Deduplicate while preserving order
    seen = set()
    dedup = []
    for val in additions:
        if val in seen:
            continue
        seen.add(val)
        dedup.append(val)
    return text + " " + " ".join(dedup)

def _extract_ensure_ids(text: str) -> list:
    if not text:
        return []
    # Accept public-facing forms such as ENSURE-1206, ENSURE_ID 1206, and
    # coordinated queries such as "ENSURE_ID 1206 and 1211".
    series_pattern = re.compile(
        r"\bensure(?:[-_ ]?ids?)?[-_ ]*"
        r"(\d{1,9}(?:\s*(?:,|/|、|和|与|及|and|&)\s*\d{1,9})*)",
        flags=re.IGNORECASE,
    )
    seen = set()
    result = []
    for match in series_pattern.finditer(str(text)):
        for digits in re.findall(r"\d{1,9}", match.group(1)):
            normalized = digits.lstrip("0") or "0"
            if normalized in seen:
                continue
            seen.add(normalized)
            result.append(f"ENSURE-{normalized}")
    return result

def _expand_ensure_ids(ids: list) -> list:
    variants = set()
    for raw in ids or []:
        m = re.search(r"(\d+)", str(raw))
        if not m:
            continue
        digits = m.group(1)
        base = digits.lstrip("0") or "0"
        padded = base.zfill(4) if len(base) < 4 else base
        for num in {base, padded}:
            # Engineered_sup_tRNA stores ENSURE_ID as a bare numeric value,
            # while other datasets and URLs use ENSURE- / ENSURE_ prefixes.
            variants.add(num)
            for sep in ("", "-", "_"):
                variants.add(f"ENSURE{sep}{num}")
    return sorted(variants)

def _find_column(columns: list, keywords: list) -> str:
    for col in columns:
        low = str(col).lower()
        if any(k in low for k in keywords):
            return col
    return ""

def _compact_value(value, max_len: int) -> str:
    if value is None:
        return ""
    s = str(value)
    s = s.replace("\n", " ").replace("\r", " ").strip()
    if len(s) > max_len:
        return s[: max_len - 3] + "..."
    return s

def _doc_snippet(path: str, max_len: int = 600) -> str:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except Exception:
        return ""
    text = _markdown_to_text(raw)
    text = text.strip()
    if not text:
        return ""
    if len(text) > max_len:
        return text[: max_len - 3] + "..."
    return text

def _natural_doc_context(question: str):
    if not re.search(r"natural|天然|sup-?trna|sup trna", str(question or ""), flags=re.IGNORECASE):
        return "", ""
    docs_dir = current_app.config.get("EMBEDDING_DOCS_DIR") or ""
    if not docs_dir:
        return "", ""
    path = os.path.join(docs_dir, "3-Natural Sup-tRNA.md")
    if not os.path.exists(path):
        return "", ""
    snippet = _doc_snippet(path, 700)
    if not snippet:
        return "", ""
    context = "Natural sup-tRNA definition and features (from Help docs):\n" + snippet
    evidence = f"Doc `public/docs/3-Natural Sup-tRNA.md` — {snippet}"
    return context, evidence

def _paper_meta_context(question: str):
    if not re.search(r"author|authors|作者|论文|paper|pmid|doi|发表", str(question or ""), flags=re.IGNORECASE):
        return "", ""
    docs_dir = current_app.config.get("EMBEDDING_DOCS_DIR") or ""
    if not docs_dir:
        return "", ""
    path = os.path.join(docs_dir, "0-ENSURE-Overview.md")
    if not os.path.exists(path):
        return "", ""
    try:
        with open(path, "r", encoding="utf-8") as handle:
            content = handle.read()
    except Exception:
        return "", ""

    authors_match = re.search(r"^Authors:\\s*(.+)$", content, flags=re.MULTILINE)
    doi_match = re.search(r"DOI\\s+([^,\\n]+)", content, flags=re.IGNORECASE)
    pmid_match = re.search(r"PMID\\s+(\\d+)", content, flags=re.IGNORECASE)

    parts = []
    evidence = []
    if authors_match:
        authors = authors_match.group(1).strip()
        parts.append(f"Authors: {authors}")
        evidence.append(f"Doc `public/docs/0-ENSURE-Overview.md` — Authors: {authors}")
    if doi_match:
        doi = doi_match.group(1).strip()
        parts.append(f"DOI: {doi}")
        evidence.append(f"Doc `public/docs/0-ENSURE-Overview.md` — DOI: {doi}")
    if pmid_match:
        pmid = pmid_match.group(1).strip()
        parts.append(f"PMID: {pmid}")
        evidence.append(f"Doc `public/docs/0-ENSURE-Overview.md` — PMID: {pmid}")

    if not parts:
        return "", ""
    context = "ENSURE paper metadata:\n" + "\n".join(parts)
    return context, "\n".join(evidence)

def _is_count_question(text: str) -> bool:
    return bool(re.search(r"\bhow many\b|count|数量|多少|有几", str(text or ""), flags=re.IGNORECASE))

def _is_identity_question(text: str) -> bool:
    return bool(re.search(r"你是谁|你叫什么|名字|who are you|your name", str(text or ""), flags=re.IGNORECASE))

def _is_greeting(text: str) -> bool:
    return bool(re.search(r"\bhi\b|\bhello\b|你好|您好|hey", str(text or ""), flags=re.IGNORECASE))

def _mentions_platform(text: str) -> bool:
    return bool(re.search(r"\bensure\b|数据库|网站|平台|this site|this database", str(text or ""), flags=re.IGNORECASE))

def _evidence_required(text: str) -> bool:
    if _is_identity_question(text) or _is_greeting(text):
        return False
    if _is_count_question(text):
        return True
    if re.search(r"原理|逻辑|机制|解释|为什么|how does|why", str(text or ""), flags=re.IGNORECASE):
        return False
    if re.search(r"作者|authors|pmid|doi|发表|哪年|when was|published|publication", str(text or ""), flags=re.IGNORECASE):
        return True
    if re.search(r"条目|记录|统计|页面|功能|特点|特征|操作|帮助|文档|怎么用|如何使用|下载|搜索|blast|api|物种|species", str(text or ""), flags=re.IGNORECASE):
        return True
    if re.search(r"ENSURE[_-]?\\d+|\\bpmid\\b", str(text or ""), flags=re.IGNORECASE):
        return True
    if _mentions_platform(text):
        return True
    return False

def _strict_allowed_response(question: str) -> str:
    if _is_identity_question(question):
        return "我是Yingying（荧荧），ENSURE 数据库的助手。"
    if _is_greeting(question):
        return "你好，我是Yingying（荧荧）。可以帮你查询 ENSURE 的内容。"
    return ""

_STRUCTURED_SOURCE_FIELDS = (
    "source_id",
    "source_type",
    "table",
    "record_pk",
    "ENSURE_ID",
    "PMID",
    "DOI",
    "url",
    "excerpt",
)

_STRUCTURED_SOURCE_CONTEXT_MAX_SOURCES = 16
_STRUCTURED_SOURCE_CONTEXT_MAX_EXCERPT_CHARS = 400
_STRUCTURED_SOURCE_CONTEXT_MAX_CHARS = 7000

_TABLE_SOURCE_ROUTES = {
    "coding_variation_cancer": "/CodingVariationDisease",
    "coding_variation_genetic_disease": "/CodingVariationDisease",
    "nonsense_sup_rna": "/naturalsuptRNA",
    "frameshift_sup_trna": "/naturalsuptRNA",
    "Engineered_sup_tRNA": "/tRNAtherapeutics",
    "function_and_modification": "/tRNAElements",
    "aars_recognition": "/tRNAElements",
    "ef_tu": "/tRNAElements",
}


def _source_pair(
    row: dict,
    exact_names: tuple[str, ...] = (),
    contains: tuple[str, ...] = (),
) -> tuple[str, str]:
    if not isinstance(row, dict):
        return "", ""
    lowered = {str(key).lower(): key for key in row.keys()}
    for name in exact_names:
        key = lowered.get(str(name).lower())
        if key is not None and row.get(key) not in (None, ""):
            return str(key), _compact_value(row.get(key), 500)
    for key, value in row.items():
        low = str(key).lower()
        if value not in (None, "") and any(token in low for token in contains):
            return str(key), _compact_value(value, 500)
    return "", ""


def _source_value(row: dict, exact_names: tuple[str, ...] = (), contains: tuple[str, ...] = ()) -> str:
    return _source_pair(row, exact_names, contains)[1]


def _split_pmids(value) -> list[str]:
    """Return individual, URL-safe PubMed identifiers from a mixed field."""
    seen = set()
    pmids = []
    for pmid in re.findall(r"(?<!\d)\d{5,9}(?!\d)", str(value or "")):
        if pmid in seen:
            continue
        seen.add(pmid)
        pmids.append(pmid)
    return pmids


def _normalize_doi(value: str) -> str:
    doi = str(value or "").strip()
    doi = re.sub(r"^https?://(?:dx\.)?doi\.org/", "", doi, flags=re.IGNORECASE)
    return doi.strip().strip("<>[]{}.,; ")


def _split_dois(value) -> list[str]:
    seen = set()
    dois = []
    for match in re.findall(
        r"10\.\d{4,9}/[-._;()/:A-Z0-9]+",
        str(value or ""),
        flags=re.IGNORECASE,
    ):
        doi = _normalize_doi(match.rstrip(".,;)"))
        if not doi or doi.lower() in seen:
            continue
        seen.add(doi.lower())
        dois.append(doi)
    return dois


def _document_source_url(path: str) -> str:
    filename = os.path.basename(str(path or "").replace("\\", "/").strip())
    if not filename:
        return ""
    return "/help.html?" + urlencode({"file": filename})


def _table_source_url(
    table: str,
    *,
    search_column: str = "",
    search_text: str = "",
) -> str:
    route = _TABLE_SOURCE_ROUTES.get(str(table or "").strip())
    if not route:
        return ""
    params = {"table": str(table).strip(), "expand": "1"}
    if search_column and search_text:
        params["search_column"] = str(search_column).strip()
        params["search_text"] = str(search_text).strip()
    return route + "?" + urlencode(params)


def _new_structured_source(
    source_type: str,
    *,
    table: str = "",
    record_pk: str = "",
    ensure_id: str = "",
    pmid: str = "",
    doi: str = "",
    url: str = "",
    excerpt: str = "",
) -> dict:
    normalized_pmids = _split_pmids(pmid)
    normalized_pmid = normalized_pmids[0] if normalized_pmids else ""
    normalized_doi = _normalize_doi(doi)
    normalized_url = str(url or "").strip()
    normalized_ensure_id = _compact_value(ensure_id, 240)
    if not normalized_url and normalized_ensure_id:
        normalized_url = "/expanded/" + quote(normalized_ensure_id, safe="")
    if not normalized_url and normalized_pmid:
        normalized_url = f"https://pubmed.ncbi.nlm.nih.gov/{normalized_pmid}/"
    if not normalized_url and normalized_doi:
        normalized_url = "https://doi.org/" + quote(normalized_doi, safe="/")
    return {
        "source_id": "",
        "source_type": str(source_type or "evidence").strip() or "evidence",
        "table": str(table or "").strip(),
        "record_pk": _compact_value(record_pk, 240),
        "ENSURE_ID": normalized_ensure_id,
        "PMID": normalized_pmid,
        "DOI": normalized_doi,
        "url": normalized_url,
        "excerpt": _compact_value(excerpt, 900),
    }


def _table_row_sources(table: str, row: dict, source_type: str = "table_row") -> list[dict]:
    row_map = dict(row or {})
    columns = list(row_map.keys())
    ensure_column, ensure_id = _source_pair(
        row_map,
        exact_names=("ENSURE_ID", "ensure_id", "ENSUREID"),
        contains=("ensure_id", "ensureid"),
    )
    pmid_column, pmid_value = _source_pair(
        row_map,
        exact_names=("PMID", "PubMed_ID", "PubMedID"),
        contains=("pmid", "pubmed"),
    )
    _, doi_value = _source_pair(row_map, exact_names=("DOI",), contains=("doi",))
    record_column, record_value = _source_pair(
        row_map,
        exact_names=("ID", "id", "record_id", "Record_ID"),
    )
    pmids = _split_pmids(pmid_value)
    dois = _split_dois(doi_value)
    record_pk = ensure_id or record_value or (pmids[0] if pmids else "") or (dois[0] if dois else "")
    fields = _pick_row_fields(row_map, columns, 10, 260)
    excerpt = "; ".join(f"{key}: {value}" for key, value in fields)
    search_column = ensure_column or record_column or pmid_column
    search_text = ensure_id or record_value or (pmids[0] if pmids else "")
    url = ""
    if not ensure_id:
        url = _table_source_url(table, search_column=search_column, search_text=search_text)

    # A database field can contain several PMIDs. Each citation source must
    # carry exactly one legal PMID so the UI never constructs a malformed URL.
    identifiers = [(pmid, dois[0] if len(dois) == 1 else "") for pmid in pmids]
    if not identifiers:
        identifiers = [("", doi) for doi in dois] or [("", "")]
    return [
        _new_structured_source(
            source_type,
            table=table,
            record_pk=record_pk,
            ensure_id=ensure_id,
            pmid=pmid,
            doi=doi,
            url=url,
            excerpt=excerpt,
        )
        for pmid, doi in identifiers
    ]


def _pubmed_item_source(item: dict, source_type: str) -> dict:
    item = dict(item or {})
    pmid_value = _source_value(item, exact_names=("pmid", "PMID"), contains=("pmid",))
    doi_value = _source_value(item, exact_names=("doi", "DOI"), contains=("doi",))
    pmids = _split_pmids(pmid_value)
    dois = _split_dois(doi_value)
    pmid = pmids[0] if pmids else ""
    doi = dois[0] if dois else _normalize_doi(doi_value)
    parts = []
    for key in ("title", "journal", "pubdate", "authors", "abstract"):
        value = item.get(key)
        if isinstance(value, list):
            value = ", ".join(str(part) for part in value if str(part).strip())
        value = _compact_value(value, 700)
        if value:
            parts.append(f"{key}: {value}")
    return _new_structured_source(
        source_type,
        record_pk=pmid or doi,
        pmid=pmid,
        doi=doi,
        excerpt="; ".join(parts),
    )


def _tool_result_sources(name: str, result: dict) -> list[dict]:
    if not isinstance(result, dict) or result.get("error"):
        return []
    sources: list[dict] = []
    if name == "table_rows":
        table = str(result.get("table") or "")
        for row in result.get("rows") or []:
            if isinstance(row, dict):
                sources.extend(_table_row_sources(table, row))
        return sources
    if name == "ensure_lookup":
        for hit in result.get("hits") or []:
            if not isinstance(hit, dict):
                continue
            table = str(hit.get("table") or "")
            for row in hit.get("rows") or []:
                if isinstance(row, dict):
                    sources.extend(_table_row_sources(table, row, "ensure_record"))
        return sources
    if name in {"pubmed_search", "pubmed_fetch"}:
        source_type = "pubmed_article" if name == "pubmed_search" else "pubmed_abstract"
        for item in result.get("items") or []:
            if isinstance(item, dict):
                sources.append(_pubmed_item_source(item, source_type))
        return sources
    if name == "docs_search":
        for hit in result.get("hits") or []:
            if not isinstance(hit, dict):
                continue
            path = str(hit.get("source") or hit.get("filename") or "").strip()
            sources.append(_new_structured_source(
                "document",
                record_pk=path,
                url=_document_source_url(path),
                excerpt=str(hit.get("snippet") or ""),
            ))
        return sources
    if name == "doc_get":
        filename = str(result.get("filename") or "").strip()
        return [_new_structured_source(
            "document",
            record_pk=filename,
            url=_document_source_url(filename),
            excerpt=str(result.get("content") or ""),
        )]
    if name == "repo_search":
        for hit in result.get("hits") or []:
            if not isinstance(hit, dict):
                continue
            path = str(hit.get("path") or "").strip()
            line = str(hit.get("line") or "").strip()
            sources.append(_new_structured_source(
                "repository",
                record_pk=f"{path}:{line}" if line else path,
                excerpt=str(hit.get("snippet") or ""),
            ))
        return sources
    if name == "repo_file":
        path = str(result.get("path") or "").strip()
        start_line = str(result.get("start_line") or "").strip()
        end_line = str(result.get("end_line") or "").strip()
        location = path
        if start_line:
            location += f":{start_line}"
            if end_line and end_line != start_line:
                location += f"-{end_line}"
        return [_new_structured_source(
            "repository",
            record_pk=location,
            excerpt=str(result.get("content") or ""),
        )]
    if name == "search_alignment":
        rows = result.get("results") or []
        if isinstance(rows, dict):
            rows = rows.get("rows") or rows.get("results") or []
        for row in rows[:20] if isinstance(rows, list) else []:
            if isinstance(row, dict):
                table = str(row.get("table") or row.get("source_table") or "")
                sources.extend(_table_row_sources(table, row, "alignment_result"))
        return sources
    if name in {"table_info", "table_stats"}:
        table = str(result.get("table") or "")
        try:
            excerpt = json.dumps(result, ensure_ascii=False, default=str)
        except Exception:
            excerpt = str(result)
        return [_new_structured_source(
            "table_metadata" if name == "table_info" else "table_statistic",
            table=table,
            record_pk=table,
            url=_table_source_url(table),
            excerpt=excerpt,
        )]
    if name in {"site_map", "api_reference"}:
        filename = "public/docs/99-Site-Map.md" if name == "site_map" else "public/docs/98-API-Reference.md"
        return [_new_structured_source(
            "document",
            record_pk=filename,
            url=_document_source_url(filename),
            excerpt=str(result.get("content") or ""),
        )]
    if name == "current_time":
        return [_new_structured_source(
            "runtime",
            record_pk=str(result.get("timezone") or "current_time"),
            excerpt=_tool_summary(name, result),
        )]
    return []


def _rag_evidence_sources(evidence: str) -> list[dict]:
    sources: list[dict] = []
    for raw_line in str(evidence or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("Tool `"):
            continue
        line = re.sub(r"^\d+[.)]\s*", "", line)
        doc_match = re.match(r"Doc\s+`([^`]+)`\s*[—-]\s*(.*)", line, flags=re.IGNORECASE)
        table_match = re.match(r"Table\s+`([^`]+)`(?:\s+[^—-]*)?\s*[—-]\s*(.*)", line, flags=re.IGNORECASE)
        source_type = "rag_evidence"
        table = ""
        record_pk = ""
        excerpt = line
        if doc_match:
            source_type = "document"
            record_pk = doc_match.group(1).strip()
            excerpt = doc_match.group(2).strip()
        elif table_match:
            source_type = "table_evidence"
            table = table_match.group(1).strip()
            record_pk = table
            excerpt = table_match.group(2).strip()
        pmids = _split_pmids(line)
        doi_match = re.search(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+", line, flags=re.IGNORECASE)
        ensure_match = re.search(r"\bENSURE[-_ ]?\d+\b", line, flags=re.IGNORECASE)
        ensure_id = ensure_match.group(0) if ensure_match else ""
        doi = doi_match.group(0).rstrip(".,;)") if doi_match else ""
        url = ""
        if source_type == "document":
            url = _document_source_url(record_pk)
        elif table:
            url = _table_source_url(table)
        identifiers = pmids or [""]
        for pmid in identifiers:
            sources.append(_new_structured_source(
                source_type,
                table=table,
                record_pk=record_pk or ensure_id or pmid or doi,
                ensure_id=ensure_id,
                pmid=pmid,
                doi=doi if len(identifiers) == 1 else "",
                url=url,
                excerpt=excerpt,
            ))
    return sources


def _build_structured_sources(
    rag_evidence: str,
    tool_cache: dict | None = None,
    tool_trace: list | None = None,
    max_sources: int = _STRUCTURED_SOURCE_CONTEXT_MAX_SOURCES,
) -> list[dict]:
    # Exact tool output is more useful than generated RAG summaries. Keep the
    # latter as a fallback, but never let it consume S1 before a real row or
    # PubMed record.
    candidates: list[dict] = []
    cached_tool_names = set()
    for key, result in (tool_cache or {}).items():
        name = str(key or "").split(":", 1)[0]
        cached_tool_names.add(name)
        candidates.extend(_tool_result_sources(name, result))
    for trace in tool_trace or []:
        if not isinstance(trace, dict):
            continue
        name = str(trace.get("tool") or "").strip()
        summary = _sanitize_outbound_tool_text(trace.get("summary") or "")
        if not name or not summary or name in cached_tool_names:
            continue
        candidates.append(_new_structured_source(
            "tool_trace",
            record_pk=name,
            excerpt=summary,
        ))
    candidates.extend(_rag_evidence_sources(rag_evidence))

    source_priority = {
        "ensure_record": 0,
        "table_row": 1,
        "alignment_result": 2,
        "pubmed_abstract": 3,
        "pubmed_article": 4,
        "table_statistic": 5,
        "table_metadata": 6,
        "document": 7,
        "repository": 8,
        "runtime": 9,
        "tool_trace": 10,
        "table_evidence": 11,
        "rag_evidence": 12,
    }
    candidates = [
        candidate
        for _, candidate in sorted(
            enumerate(candidates),
            key=lambda item: (
                source_priority.get(str((item[1] or {}).get("source_type") or ""), 20),
                item[0],
            ),
        )
    ]

    sources: list[dict] = []
    seen = set()
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        normalized = {field: str(candidate.get(field) or "").strip() for field in _STRUCTURED_SOURCE_FIELDS}
        if not normalized.get("excerpt") and not any(
            normalized.get(field) for field in ("table", "record_pk", "ENSURE_ID", "PMID", "DOI", "url")
        ):
            continue
        if normalized.get("source_type") == "rag_evidence" and not any(
            normalized.get(field) for field in ("table", "record_pk", "ENSURE_ID", "PMID", "DOI", "url")
        ):
            # The human-readable evidence trace still contains this text. A
            # source card without an identity or destination is not useful.
            continue
        signature = tuple(normalized.get(field, "") for field in _STRUCTURED_SOURCE_FIELDS if field != "source_id")
        if signature in seen:
            continue
        seen.add(signature)
        normalized["source_id"] = f"S{len(sources) + 1}"
        sources.append(normalized)
        if max_sources and len(sources) >= max_sources:
            break
    return sources


def _structured_sources_context(
    sources: list[dict],
    *,
    max_sources: int = _STRUCTURED_SOURCE_CONTEXT_MAX_SOURCES,
    max_excerpt_chars: int = _STRUCTURED_SOURCE_CONTEXT_MAX_EXCERPT_CHARS,
    max_chars: int = _STRUCTURED_SOURCE_CONTEXT_MAX_CHARS,
) -> str:
    if not sources:
        return ""
    lines = [
        "Structured source ledger (cite factual claims with the exact [S#] identifiers below):"
    ]
    for source in sources[:max(0, int(max_sources or 0))]:
        metadata = []
        for key in ("source_type", "table", "record_pk", "ENSURE_ID", "PMID", "DOI", "url"):
            value = str(source.get(key) or "").strip()
            if value:
                metadata.append(f"{key}={value}")
        excerpt = _compact_value(source.get("excerpt"), max(40, int(max_excerpt_chars or 0)))
        line = f"[{source.get('source_id')}] " + "; ".join(metadata)
        remaining = max(0, int(max_chars or 0) - len("\n".join(lines)) - len(line) - 11)
        if excerpt and remaining > 40:
            line += f"; excerpt={_compact_value(excerpt, min(len(excerpt), remaining))}"
        if max_chars and len("\n".join(lines + [line])) > max_chars:
            break
        lines.append(line)
    return "\n".join(lines)


def _attach_structured_sources(context: str, sources: list[dict]) -> str:
    ledger = _structured_sources_context(sources)
    return "\n\n".join(part for part in (str(context or "").strip(), ledger) if part)


_SOURCE_CITATION_RE = re.compile(r"\[S(\d+)\]", flags=re.IGNORECASE)


def _validate_answer_source_citations(
    answer: str,
    sources: list[dict],
    *,
    require_citation: bool = False,
) -> tuple[str, list[str], list[str]]:
    """Remove invented [S#] tokens and enforce one real citation if required."""
    valid_order = [
        str(source.get("source_id") or "").strip()
        for source in sources or []
        if str(source.get("source_id") or "").strip()
    ]
    valid = set(valid_order)
    cited = []
    removed = []

    def replace(match):
        source_id = f"S{match.group(1)}"
        if source_id not in valid:
            if source_id not in removed:
                removed.append(source_id)
            return ""
        if source_id not in cited:
            cited.append(source_id)
        return f"[{source_id}]"

    cleaned = _SOURCE_CITATION_RE.sub(replace, str(answer or ""))
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    cleaned = re.sub(r"\s+([,.;:!?，。；：！？])", r"\1", cleaned).strip()
    if require_citation and cleaned and valid_order and not cited:
        cited.append(valid_order[0])
        cleaned = f"{cleaned} [{valid_order[0]}]"
    return cleaned, cited, removed


def _structured_sources_markdown(sources: list[dict]) -> str:
    if not sources:
        return ""
    lines = ["Structured sources:"]
    for source in sources:
        source_id = str(source.get("source_id") or "")
        source_type = str(source.get("source_type") or "evidence")
        location = str(source.get("record_pk") or source.get("table") or "").strip()
        label = f"**[{source_id}]** {source_type}"
        if location:
            label += f" `{location}`"
        pmid = str(source.get("PMID") or "").strip()
        doi = str(source.get("DOI") or "").strip()
        url = str(source.get("url") or "").strip()
        identifiers = []
        if pmid:
            identifiers.append(f"PMID {pmid}")
        if doi:
            identifiers.append(f"DOI {doi}")
        if identifiers:
            label += " — " + ", ".join(identifiers)
        if url:
            label += f" ([open source]({url}))"
        excerpt = str(source.get("excerpt") or "").strip()
        if excerpt:
            label += f" — {excerpt}"
        lines.append(f"- {label}")
    return "\n".join(lines)


def _format_evidence_block(evidence: str, sources: list[dict] | None = None) -> str:
    parts = []
    structured = _structured_sources_markdown(sources or [])
    if structured:
        parts.append(structured)
    if evidence:
        parts.append("Evidence trace:\n" + evidence)
    if not parts:
        parts.append("No relevant records found.")
    return "\n\nSearch results:\n" + "\n\n".join(parts)

# ---------------------- Tool Router & Helpers ----------------------

def _docs_dir() -> str:
    docs_dir = current_app.config.get("EMBEDDING_DOCS_DIR") or ""
    if docs_dir and os.path.isdir(docs_dir):
        return docs_dir
    # Fallback to repo-relative public/docs
    return os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "public", "docs")
    )

def _list_docs() -> list:
    docs_dir = _docs_dir()
    if not docs_dir or not os.path.isdir(docs_dir):
        return []
    files = [
        f for f in os.listdir(docs_dir)
        if f.lower().endswith((".md", ".pdf"))
    ]
    files.sort()
    return files

def _find_snippet(text: str, keyword: str, max_len: int = 400) -> str:
    if not text or not keyword:
        return ""
    low = text.lower()
    key = keyword.lower()
    idx = low.find(key)
    if idx < 0:
        return ""
    start = max(0, idx - 200)
    end = min(len(text), idx + 200)
    snippet = text[start:end].replace("\n", " ").strip()
    if len(snippet) > max_len:
        snippet = snippet[: max_len - 3] + "..."
    return snippet

def _docs_search(keyword: str, limit: int = 3):
    if not keyword:
        return []
    docs_dir = _docs_dir()
    if not docs_dir or not os.path.isdir(docs_dir):
        return []
    hits = []
    for fname in _list_docs():
        path = os.path.join(docs_dir, fname)
        text = ""
        if fname.lower().endswith(".md"):
            try:
                with open(path, "r", encoding="utf-8") as handle:
                    raw = handle.read()
                text = _markdown_to_text(raw)
            except Exception:
                text = ""
        else:
            text = _read_pdf_text(path)
        if not text:
            continue
        snippet = _find_snippet(text, keyword, 420)
        if snippet:
            hits.append({"source": f"public/docs/{fname}", "snippet": snippet})
            if limit and len(hits) >= limit:
                break
    return hits

def _doc_get(filename: str, max_len: int = 1200) -> str:
    if not filename:
        return ""
    docs_dir = _docs_dir()
    if not docs_dir or not os.path.isdir(docs_dir):
        return ""
    safe = os.path.basename(filename)
    path = os.path.join(docs_dir, safe)
    if not os.path.exists(path):
        return ""
    if safe.lower().endswith(".md"):
        snippet = _doc_snippet(path, max_len)
        return snippet
    text = _read_pdf_text(path)
    text = (text or "").strip()
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text

def _repo_path_allowed(path: Path) -> bool:
    try:
        resolved = path.resolve()
        resolved.relative_to(_REPO_ROOT)
    except Exception:
        return False
    if not resolved.exists() or not resolved.is_file():
        return False
    rel = resolved.relative_to(_REPO_ROOT)
    if any(part in _REPO_DENY_PARTS for part in rel.parts):
        return False
    if rel.name in _REPO_DENY_NAMES:
        return False
    allowed = False
    for item in _REPO_ALLOWED_PATHS:
        if item.is_dir():
            try:
                resolved.relative_to(item.resolve())
                allowed = True
                break
            except Exception:
                continue
        elif resolved == item.resolve():
            allowed = True
            break
    if not allowed:
        return False
    if rel.name in {"README.md", "package.json", "vite.config.js", "vite.config.ts", "config.py", "wsgi.py"}:
        return True
    return resolved.suffix.lower() in _REPO_ALLOWED_TEXT_SUFFIXES

def _iter_repo_files():
    for item in _REPO_ALLOWED_PATHS:
        if not item.exists():
            continue
        if item.is_file():
            if _repo_path_allowed(item):
                yield item.resolve()
            continue
        for path in item.rglob("*"):
            if not path.is_file():
                continue
            if _repo_path_allowed(path):
                yield path.resolve()

def _resolve_repo_path_hint(raw_hint: str) -> str:
    hint = str(raw_hint or "").strip().strip("`'\"")
    if not hint:
        return ""
    normalized = hint.replace("\\", "/").lstrip("./")
    candidate = (_REPO_ROOT / normalized).resolve()
    if _repo_path_allowed(candidate):
        return str(candidate.relative_to(_REPO_ROOT))
    basename = Path(normalized).name
    if not basename:
        return ""
    matches = []
    for path in _iter_repo_files():
        rel = str(path.relative_to(_REPO_ROOT))
        if rel == normalized or rel.endswith("/" + normalized) or path.name == basename:
            matches.append(rel)
    if not matches:
        return ""
    matches.sort(key=lambda item: (0 if item == normalized else 1, len(item), item))
    return matches[0]

def _looks_like_repo_question(question: str) -> bool:
    q = str(question or "")
    return bool(re.search(
        r"源码|代码|实现|架构|组件|前端|后端|仓库|\brepo\b|\brepository\b|codebase|source code|"
        r"vue|flask|typescript|javascript|python|hook|composable|函数|模块|页面怎么实现|"
        r"\.vue\b|\.py\b|\.ts\b|\.tsx\b|\.js\b|README|wsgi|config\.py",
        q,
        flags=re.IGNORECASE,
    ))

def _extract_repo_path_hints(question: str) -> list[str]:
    q = str(question or "")
    hints = []
    patterns = [
        r"(?:src|Flask)/[A-Za-z0-9_./-]+",
        r"[A-Za-z0-9_-]+\.(?:vue|ts|tsx|js|jsx|py|md|json|css|scss|ya?ml)",
    ]
    for pattern in patterns:
        for match in re.findall(pattern, q):
            value = str(match).strip().strip("`'\"")
            if value and value not in hints:
                hints.append(value)
    return hints[:4]

def _extract_repo_search_terms(query: str) -> list[str]:
    raw = str(query or "").strip()
    if not raw:
        return []
    terms = []
    for token in re.findall(r"[A-Za-z0-9_./-]+\.(?:vue|ts|tsx|js|jsx|py|md|json|css|scss|ya?ml)", raw):
        if token not in terms:
            terms.append(token)
    for token in re.findall(r"[A-Za-z_][A-Za-z0-9_:/.-]{2,}", raw):
        low = token.lower()
        if low in {"the", "and", "for", "with", "this", "that", "what", "which", "where", "how", "why", "are", "can"}:
            continue
        if token not in terms:
            terms.append(token)
    for token in re.findall(r"[\u4e00-\u9fff]{2,12}", raw):
        if token not in terms:
            terms.append(token)
    if raw not in terms:
        terms.insert(0, raw)
    return terms[:8]

def _repo_search_tool(params: dict) -> dict:
    query = str(params.get("query") or params.get("keyword") or "").strip()
    try:
        limit = int(params.get("limit") or 8)
    except Exception:
        limit = 8
    limit = max(1, min(limit, 20))
    terms = _extract_repo_search_terms(query)
    if not terms:
        return {"query": query, "hits": []}

    hits = []
    for path in _iter_repo_files():
        rel = str(path.relative_to(_REPO_ROOT))
        rel_lower = rel.lower()
        try:
            text = path.read_text(encoding="utf-8")
        except Exception:
            continue
        lines = text.splitlines()
        path_terms = [term for term in terms if term.lower() in rel_lower]
        path_bonus = 4 * len(path_terms)
        file_hits = []
        for lineno, line in enumerate(lines, start=1):
            low = line.lower()
            score = 0
            matched = []
            for term in terms:
                t = term.lower()
                if t and t in low:
                    score += 6 if t == terms[0].lower() else 3
                    matched.append(term)
            if score <= 0:
                continue
            snippet = line.strip()
            if len(snippet) > 220:
                snippet = snippet[:217] + "..."
            file_hits.append({
                "path": rel,
                "line": lineno,
                "snippet": snippet,
                "score": score + path_bonus,
                "matched_terms": list(dict.fromkeys(path_terms + matched)),
            })
        if not file_hits and path_bonus:
            fallback_line = next((idx + 1 for idx, line in enumerate(lines) if line.strip()), 1)
            snippet = lines[fallback_line - 1].strip() if lines else rel
            if len(snippet) > 220:
                snippet = snippet[:217] + "..."
            file_hits.append({
                "path": rel,
                "line": fallback_line,
                "snippet": snippet,
                "score": path_bonus,
                "matched_terms": path_terms,
            })
        file_hits.sort(key=lambda item: (-int(item.get("score") or 0), int(item.get("line") or 0)))
        hits.extend(file_hits[:3])
    hits.sort(key=lambda item: (-int(item.get("score") or 0), str(item.get("path") or ""), int(item.get("line") or 0)))
    return {"query": query, "hits": hits[:limit]}

def _repo_file_tool(params: dict) -> dict:
    raw_path = _resolve_repo_path_hint(str(params.get("path") or ""))
    if not raw_path:
        return {"error": "path is required"}
    candidate = (_REPO_ROOT / raw_path).resolve()
    if not _repo_path_allowed(candidate):
        return {"error": "path is not allowed"}
    try:
        start_line = int(params.get("start_line") or 1)
    except Exception:
        start_line = 1
    try:
        max_lines = int(params.get("max_lines") or 120)
    except Exception:
        max_lines = 120
    start_line = max(1, start_line)
    max_lines = max(1, min(max_lines, 220))
    try:
        lines = candidate.read_text(encoding="utf-8").splitlines()
    except Exception as exc:
        return {"error": f"unable to read file: {exc}"}
    start_idx = start_line - 1
    end_idx = min(len(lines), start_idx + max_lines)
    content = "\n".join(lines[start_idx:end_idx])
    return {
        "path": str(candidate.relative_to(_REPO_ROOT)),
        "start_line": start_line,
        "end_line": end_idx,
        "content": content,
    }

def _pubmed_request(endpoint: str, params: dict) -> dict:
    enable, base, api_key, tool, email, timeout, _, _ = _get_pubmed_config()
    if not enable:
        raise RuntimeError("PubMed search is disabled")
    safe_params = dict(params or {})
    safe_params.setdefault("retmode", "json")
    if api_key:
        safe_params["api_key"] = api_key
    if tool:
        safe_params["tool"] = tool
    if email:
        safe_params["email"] = email
    url = base.rstrip("/") + "/" + endpoint.lstrip("/")
    resp = requests.get(url, params=safe_params, timeout=timeout)
    resp.raise_for_status()
    return resp.json()

def _pubmed_esearch(term: str, retmax: int, sort: str = "", mindate: str = "", maxdate: str = "") -> dict:
    params = {"db": "pubmed", "term": term, "retmax": retmax}
    if sort:
        params["sort"] = sort
    if mindate or maxdate:
        params["mindate"] = mindate
        params["maxdate"] = maxdate
        params["datetype"] = "pdat"
    return _pubmed_request("esearch.fcgi", params)

def _pubmed_esummary(pmids: list) -> dict:
    if not pmids:
        return {}
    params = {"db": "pubmed", "id": ",".join(pmids)}
    return _pubmed_request("esummary.fcgi", params)

def _pubmed_extract_items(summary: dict) -> list:
    result = summary.get("result") or {}
    uids = result.get("uids") or []
    items = []
    for uid in uids:
        record = result.get(uid) or {}
        title = record.get("title") or ""
        pubdate = record.get("pubdate") or ""
        journal = record.get("fulljournalname") or record.get("source") or ""
        authors_raw = record.get("authors") or []
        authors = [a.get("name") for a in authors_raw if isinstance(a, dict) and a.get("name")]
        articleids = record.get("articleids") or []
        doi = ""
        for aid in articleids:
            if isinstance(aid, dict) and aid.get("idtype") == "doi":
                doi = aid.get("value") or ""
                break
        items.append({
            "pmid": uid,
            "title": title,
            "journal": journal,
            "pubdate": pubdate,
            "authors": authors,
            "doi": doi,
        })
    return items

def _pubmed_efetch(pmids: list) -> str:
    enable, base, api_key, tool, email, timeout, _, _ = _get_pubmed_config()
    if not enable:
        raise RuntimeError("PubMed search is disabled")
    if not pmids:
        return ""
    params = {
        "db": "pubmed",
        "id": ",".join(pmids),
        "retmode": "xml",
    }
    if api_key:
        params["api_key"] = api_key
    if tool:
        params["tool"] = tool
    if email:
        params["email"] = email
    url = base.rstrip("/") + "/efetch.fcgi"
    resp = requests.get(url, params=params, timeout=timeout)
    resp.raise_for_status()
    return resp.text or ""

def _pubmed_parse_abstracts(xml_text: str) -> list:
    if not xml_text:
        return []
    try:
        import xml.etree.ElementTree as ET
        root = ET.fromstring(xml_text)
    except Exception:
        return []
    items = []
    for article in root.findall(".//PubmedArticle"):
        pmid = ""
        pmid_node = article.find(".//PMID")
        if pmid_node is not None and pmid_node.text:
            pmid = pmid_node.text.strip()
        title = ""
        title_node = article.find(".//ArticleTitle")
        if title_node is not None:
            title = "".join(title_node.itertext()).strip()
        abstract_texts = []
        for abst in article.findall(".//AbstractText"):
            label = abst.attrib.get("Label") or ""
            text = "".join(abst.itertext()).strip()
            if not text:
                continue
            if label:
                abstract_texts.append(f"{label}: {text}")
            else:
                abstract_texts.append(text)
        abstract = "\n".join(abstract_texts).strip()
        if pmid or title or abstract:
            items.append({"pmid": pmid, "title": title, "abstract": abstract})
    return items

def _pubmed_fetch_tool(params: dict) -> dict:
    enable, _, _, _, _, _, _, abstract_max = _get_pubmed_config()
    if not enable:
        return {"error": "PubMed search is disabled"}
    params = params or {}
    pmids = params.get("pmids") or []
    if isinstance(pmids, str):
        pmids = [p for p in pmids.replace(";", ",").split(",") if p.strip()]
    if not pmids:
        return {"error": "pmids is required"}
    try:
        xml_text = _pubmed_efetch(pmids)
        items = _pubmed_parse_abstracts(xml_text)
        trimmed = []
        for item in items:
            abstract = item.get("abstract") or ""
            if len(abstract) > abstract_max:
                abstract = abstract[: abstract_max - 3] + "..."
            trimmed.append({
                "pmid": item.get("pmid") or "",
                "title": item.get("title") or "",
                "abstract": abstract,
            })
        return {"pmids": pmids, "items": trimmed}
    except Exception as exc:
        return {"error": str(exc)}

def _pubmed_search_tool(params: dict) -> dict:
    enable, _, _, _, _, _, default_retmax, _ = _get_pubmed_config()
    if not enable:
        return {"error": "PubMed search is disabled"}
    params = params or {}
    query = (params.get("query") or params.get("term") or "").strip()
    pmids = params.get("pmids") or []
    if isinstance(pmids, str):
        pmids = [p for p in pmids.replace(";", ",").split(",") if p.strip()]
    retmax = int(params.get("retmax") or default_retmax)
    retmax = max(1, min(retmax, 50))
    sort = (params.get("sort") or "").strip()
    mindate = (params.get("mindate") or "").strip()
    maxdate = (params.get("maxdate") or "").strip()

    if not query and not pmids:
        return {"error": "query or pmids is required"}

    try:
        if pmids:
            summary = _pubmed_esummary(pmids)
            items = _pubmed_extract_items(summary)
            return {"query": query, "count": len(items), "pmids": pmids, "items": items}

        esearch = _pubmed_esearch(query, retmax, sort=sort, mindate=mindate, maxdate=maxdate)
        result = esearch.get("esearchresult") or {}
        ids = result.get("idlist") or []
        count = int(result.get("count") or 0)
        summary = _pubmed_esummary(ids)
        items = _pubmed_extract_items(summary)
        return {"query": query, "count": count, "pmids": ids, "items": items}
    except Exception as exc:
        return {"error": str(exc)}

def _normalize_timezone_name(name: str) -> str:
    raw = str(name or "").strip()
    if not raw:
        return ""
    return _TIMEZONE_ALIASES.get(raw.lower(), raw)

def _extract_time_timezone(question: str) -> str:
    q = str(question or "").lower()
    if not q:
        return ""
    for alias, canonical in _TIMEZONE_ALIASES.items():
        if alias in q:
            return canonical
    return ""

def _needs_current_time(question: str) -> bool:
    q = str(question or "")
    if not q:
        return False
    return bool(re.search(
        r"(现在几点|当前时间|现在时间|现在几时|今天几号|今天日期|今天多少号|当前日期|今天星期几|当前星期几|北京时间|上海时间|"
        r"纽约时间|东京时间|伦敦时间|新加坡时间|"
        r"what(?:'s| is)?(?: the)? current time|what time is it|time now|current date|today'?s date|what day is it|date now|"
        r"time in [a-z/_ -]+|date in [a-z/_ -]+)",
        q,
        flags=re.IGNORECASE,
    ))

def _current_time_tool(params: dict) -> dict:
    requested = _normalize_timezone_name(params.get("timezone") or "")
    default_timezone = _normalize_timezone_name(current_app.config.get("DEFAULT_TIMEZONE") or "Asia/Shanghai")
    timezone_name = requested or default_timezone or "UTC"
    try:
        tz = ZoneInfo(timezone_name)
    except Exception:
        timezone_name = default_timezone or "UTC"
        try:
            tz = ZoneInfo(timezone_name)
        except Exception:
            timezone_name = "UTC"
            tz = ZoneInfo("UTC")

    now = datetime.now(tz)
    offset = now.strftime("%z")
    if offset and len(offset) == 5:
        offset = f"{offset[:3]}:{offset[3:]}"
    weekday_en = now.strftime("%A")
    weekday_zh = {
        "Monday": "星期一",
        "Tuesday": "星期二",
        "Wednesday": "星期三",
        "Thursday": "星期四",
        "Friday": "星期五",
        "Saturday": "星期六",
        "Sunday": "星期日",
    }.get(weekday_en, "")
    return {
        "timezone": timezone_name,
        "iso": now.isoformat(timespec="seconds"),
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "datetime": now.strftime("%Y-%m-%d %H:%M:%S"),
        "weekday_en": weekday_en,
        "weekday_zh": weekday_zh,
        "utc_offset": offset or "",
        "unix": int(now.timestamp()),
    }

def _tool_router_prompt() -> str:
    return (
        "You are a tool router. Decide if a tool call is needed to answer the user.\n"
        "Return JSON only. Do NOT include extra text or code fences.\n"
        "If a tool is needed, return: {\"tool\": \"<name>\", \"params\": {...}}\n"
        "If no tool is needed, return: {\"tool\": \"none\"}\n\n"
        "Available tools:\n"
        "- current_time: get the current date/time. params: {timezone?}\n"
        "- tables_list: list database tables.\n"
        "- table_count: return the exact COUNT(*) for one public database table. params: {table}\n"
        "- table_info: get table schema. params: {table}\n"
        "- table_rows: query rows. params: {table, page, page_size, search_text, search_column, "
        "sort_by, sort_order, case_insensitive, use_fulltext, fulltext_index, filters}\n"
        "- table_stats: compute stats. params: {table, stats, search_text, search_column, "
        "case_insensitive}\n"
        "- search_alignment: run sequence alignment search. params: {query_seq, tables OR csv_paths, "
        "number, match, mismatch, gap_open, gap_extend, pmids, ensure_ids}\n"
        "- ensure_lookup: find ENSURE_ID across tables. params: {ensure_id, tables?, limit_per_table?}\n"
        "- pubmed_search: search PubMed. params: {query OR term, retmax?, sort?, mindate?, maxdate?, pmids?}\n"
        "- pubmed_fetch: fetch PubMed abstracts. params: {pmids}\n"
        "- docs_list: list files in public/docs.\n"
        "- docs_search: keyword search in public/docs. params: {keyword, limit}\n"
        "- doc_get: get a doc snippet. params: {filename, max_len}\n"
        "- site_map: get website routes/structure.\n"
        "- api_reference: get API reference summary.\n"
        "- repo_search: search read-only source files in the allowlisted repo paths. params: {query, limit?}\n"
        "- repo_file: read a snippet from an allowlisted source file. params: {path, start_line?, max_lines?}\n"
        "Use repo_search/repo_file for architecture, implementation, component, route, or code-flow questions.\n"
    )

def _tool_plan_prompt(max_steps: int) -> str:
    tables = ", ".join(EXPORT_TABLES)
    display_names = ", ".join(sorted(set(EXPORT_NAME_BY_TABLE.values())))
    return (
        "You are a planning assistant. Produce a multi-step tool plan to answer the user.\n"
        f"Return a JSON array of tool calls (max {max_steps}). Each item: "
        "{\"tool\": \"<name>\", \"params\": {...}}. Do NOT add extra text.\n"
        "If no tool is needed, return [].\n\n"
        "Available tools:\n"
        "- current_time (params: {timezone?})\n"
        "- tables_list\n"
        "- table_count (params: {table})\n"
        "- table_info (params: {table})\n"
        "- table_rows (params: {table, page, page_size, search_text, search_column, sort_by, sort_order, case_insensitive, use_fulltext, fulltext_index, filters})\n"
        "- table_stats (params: {table, stats, search_text, search_column, case_insensitive})\n"
        "- search_alignment (params: {query_seq, tables OR csv_paths, number, match, mismatch, gap_open, gap_extend, pmids, ensure_ids})\n"
        "- ensure_lookup (params: {ensure_id, tables?, limit_per_table?})\n"
        "- pubmed_search (params: {query OR term, retmax?, sort?, mindate?, maxdate?, pmids?})\n"
        "- docs_list\n"
        "- docs_search (params: {keyword, limit})\n"
        "- doc_get (params: {filename, max_len})\n"
        "- site_map\n"
        "- api_reference\n\n"
        "- repo_search (params: {query, limit?})\n"
        "- repo_file (params: {path, start_line?, max_lines?})\n\n"
        f"Known table names: {tables}\n"
        f"Display names: {display_names}\n\n"
        "Guidelines:\n"
        "- For questions about current time/date/day, include current_time.\n"
        "- If question mentions ENSURE IDs -> include ensure_lookup.\n"
        "- For exact row-count questions about a named public table, include table_count with that canonical table.\n"
        "- If question asks for counts + methods + examples -> include table_info, table_stats, table_rows.\n"
        "- For papers: if a PMID column likely exists, use table_stats distinct_count; for latest papers or literature queries, include pubmed_search.\n"
        "- For examples: use table_rows with small page_size (3-5).\n"
        "- For source code, frontend/backend architecture, file ownership, route flow, or implementation details -> include repo_search; if a file path/name is given, include repo_file.\n"
    )

def _parse_tool_plan(text: str) -> list:
    if not text:
        return []
    raw = text.strip()
    # direct JSON
    try:
        data = json.loads(raw)
    except Exception:
        # try extract JSON array or object
        match = re.search(r"(\[[\s\S]*\]|\{[\s\S]*\})", raw)
        if not match:
            return []
        try:
            data = json.loads(match.group(0))
        except Exception:
            return []
    if isinstance(data, dict):
        # allow {"tools": [...]} or a single tool dict
        if isinstance(data.get("tools"), list):
            return data.get("tools")
        return [data]
    if isinstance(data, list):
        return data
    return []

def _sanitize_tool_plan(plan: list, max_steps: int) -> list:
    if not isinstance(plan, list):
        return []
    cleaned = []
    seen = set()
    for item in plan:
        if not isinstance(item, dict):
            continue
        tool = (item.get("tool") or "").strip()
        if tool not in _TOOL_NAMES:
            continue
        params = item.get("params") or {}
        if not isinstance(params, dict):
            params = {}
        else:
            params = dict(params)
        if tool in {"table_count", "table_info", "table_rows", "table_stats"}:
            raw_table = params.get("table") or params.get("table_name") or params.get("dataset")
            table = _normalize_public_table_name(raw_table)
            if not table or table not in _AI_PUBLIC_TABLES:
                continue
            params["table"] = table
            params.pop("table_name", None)
            params.pop("dataset", None)
        elif tool == "tables_list":
            params = {}
        # Drop invalid ensure_lookup entries
        if tool == "ensure_lookup":
            ensure_id = str(params.get("ensure_id") or "").strip()
            if not re.fullmatch(r"(?i)ensure[-_ ]?\d+", ensure_id):
                continue
        if tool == "pubmed_search":
            query = str(params.get("query") or params.get("term") or "").strip()
            pmids = params.get("pmids") or []
            if isinstance(pmids, str):
                pmids = [p for p in pmids.replace(";", ",").split(",") if p.strip()]
            if not query and not pmids:
                continue
            if pmids:
                params["pmids"] = pmids
        if tool == "pubmed_fetch" and isinstance(params.get("pmids"), str):
            params["pmids"] = [
                item.strip()
                for item in params["pmids"].replace(";", ",").split(",")
                if item.strip()
            ]
        if tool in {"ensure_lookup", "search_alignment"} and params.get("tables"):
            raw_tables = params.get("tables")
            if isinstance(raw_tables, str):
                raw_tables = [item.strip() for item in raw_tables.split(",") if item.strip()]
            normalized_tables = []
            for raw_table in raw_tables or []:
                normalized_table = _normalize_public_table_name(raw_table)
                if normalized_table in _AI_PUBLIC_TABLES:
                    normalized_tables.append(normalized_table)
            if not normalized_tables:
                continue
            params["tables"] = list(dict.fromkeys(normalized_tables))
        try:
            params = validate_tool_params(tool, params)
        except ToolContractError:
            continue
        try:
            signature = json.dumps({"tool": tool, "params": params}, ensure_ascii=False, sort_keys=True)
        except Exception:
            signature = f"{tool}:{params}"
        if signature in seen:
            continue
        seen.add(signature)
        cleaned.append({"tool": tool, "params": params})
        if max_steps and len(cleaned) >= max_steps:
            break
    return cleaned

def _plan_tools(question: str, rag_context: str, max_steps: int):
    enable, _, router_model, router_timeout, _ = _get_tool_router_config()
    if not enable:
        return []
    ensure_ids = _extract_ensure_ids(question or "")
    if ensure_ids:
        return _sanitize_tool_plan(
            [
                {"tool": "ensure_lookup", "params": {"ensure_id": ensure_id}}
                for ensure_id in ensure_ids
            ],
            max_steps,
        )
    runtime = _get_llm_runtime(router_model)
    router_model = router_model or str(runtime.get("model") or "")
    messages = [{"role": "system", "content": _tool_plan_prompt(max_steps)}]
    if rag_context:
        messages.append({"role": "system", "content": "Context:\n" + rag_context})
    messages.append({"role": "user", "content": str(question or "")})
    try:
        reply = _llm_once(runtime, messages, model=router_model, timeout=router_timeout)
    except Exception:
        return []
    plan = _parse_tool_plan(reply)
    return _sanitize_tool_plan(plan, max_steps)

def _tool_cache_key(name: str, params: dict) -> str:
    try:
        payload = json.dumps(params or {}, ensure_ascii=False, sort_keys=True)
    except Exception:
        payload = str(params)
    return f"{name}:{payload}"

def _update_signals(name: str, result: dict, signals: dict):
    if not isinstance(result, dict):
        return
    if name == "table_rows":
        rows = result.get("rows") or []
        signals["rows"] = max(signals.get("rows", 0), len(rows))
    if name == "pubmed_search":
        items = result.get("items") or []
        signals["pubmed_items"] = max(signals.get("pubmed_items", 0), len(items))
    if name == "table_stats":
        signals["stats"] = signals.get("stats", 0) + 1
        if "pmid_distinct_count" in result and isinstance(result["pmid_distinct_count"], dict):
            signals["pmid_count"] = result["pmid_distinct_count"].get("count")
        if "design_methods" in result:
            signals["method_stats"] = True
    if name == "pubmed_fetch":
        items = result.get("items") or []
        signals["pubmed_abstracts"] = max(signals.get("pubmed_abstracts", 0), len(items))

def _execute_tool_cached(
    name: str,
    params: dict,
    cache: dict,
    context_lines: list,
    evidence_lines: list,
    signals: dict,
    max_chars: int,
    trace_sink: list | None = None,
):
    key = _tool_cache_key(name, params)
    if key in cache:
        return cache[key]
    result = _execute_tool(name, params)
    cache[key] = result
    summary = _tool_summary(name, result)
    evidence_lines.append(f"Tool `{name}` — {summary}")
    context_lines.append(_format_tool_context(name, result, max_chars))
    _update_signals(name, result, signals)
    if isinstance(trace_sink, list):
        trace_sink.append({"tool": name, "summary": summary})
    return result

def _execute_tool_plan(plan: list, max_chars: int, trace_sink: list | None = None):
    context_lines = []
    evidence_lines = []
    cache = {}
    signals = {"rows": 0, "stats": 0, "pmid_count": None, "method_stats": False, "pubmed_items": 0, "pubmed_abstracts": 0}
    steps = 0
    for item in plan:
        name = item.get("tool")
        params = item.get("params") or {}
        _execute_tool_cached(name, params, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
        steps += 1
    return "\n\n".join(context_lines), "\n".join(evidence_lines), signals, cache, steps

def _detect_table_from_question(question: str) -> str:
    q = str(question or "").lower()
    for table in EXPORT_TABLES:
        if table.lower() in q:
            return table
    for table, display in EXPORT_NAME_BY_TABLE.items():
        if display.lower() in q:
            return table
    if "engineered" in q and "sup" in q:
        return "Engineered_sup_tRNA"
    if "nonsense" in q and "sup" in q:
        return "nonsense_sup_rna"
    if "frameshift" in q and "sup" in q:
        return "frameshift_sup_trna"
    return ""

def _is_table_question(question: str) -> bool:
    return bool(_detect_table_from_question(question))

def _needs_examples(question: str) -> bool:
    return bool(re.search(r"举例|示例|例子|挑几篇|介绍几篇|examples?|cases?|pick|list some", str(question or ""), flags=re.IGNORECASE))

def _needs_papers(question: str) -> bool:
    return bool(re.search(r"论文|papers|publications|pmid|几篇|多少篇", str(question or ""), flags=re.IGNORECASE))

def _needs_methods(question: str) -> bool:
    return bool(re.search(r"方法|策略|设计|method|strategy|design", str(question or ""), flags=re.IGNORECASE))

def _needs_pubmed(question: str) -> bool:
    return bool(re.search(r"pubmed|文献|最新|recent|latest|review|综述|摘要|abstract", str(question or ""), flags=re.IGNORECASE))

def _extract_pmids_from_text(text: str) -> list:
    if not text:
        return []
    return re.findall(r"\b\d{6,9}\b", str(text))

def _check_answer_pmids(answer: str, evidence_text: str):
    answer_pmids = _extract_pmids_from_text(answer)
    evidence_pmids = set(_extract_pmids_from_text(evidence_text))
    invalid = [p for p in answer_pmids if p not in evidence_pmids]
    return answer_pmids, invalid

def _remove_invalid_pmids(text: str, invalid_pmids: list) -> str:
    cleaned = str(text or "")
    for pmid in invalid_pmids or []:
        cleaned = re.sub(rf"\b{re.escape(pmid)}\b", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned)
    cleaned = re.sub(r"（\s*）", "", cleaned)
    cleaned = cleaned.replace("（）", "")
    return cleaned.strip()

def _extract_pmids_from_text(text: str) -> list:
    return re.findall(r"\b\d{6,9}\b", str(text or ""))

def _extract_codons(text: str) -> list:
    tokens = re.findall(r"\b(?:UAG|UAA|UGA|TAG|TAA|TGA)\b", str(text or ""), flags=re.IGNORECASE)
    return [t.upper() for t in tokens]

def _extract_method_tags(text: str) -> list:
    return re.findall(r"\b[A-Za-z]\d{2,3}\b", str(text or ""))

def _extract_gene_symbols(text: str) -> list:
    raw = re.findall(r"\b[A-Z][A-Z0-9-]{1,7}\b", str(text or ""))
    stop = {"PMID", "ENSURE", "RNA", "TRNA", "DNA", "UAG", "UAA", "UGA", "TAG", "TAA", "TGA"}
    out = []
    for tok in raw:
        if tok in stop:
            continue
        out.append(tok)
    # dedupe, keep order
    seen = set()
    dedup = []
    for tok in out:
        if tok in seen:
            continue
        seen.add(tok)
        dedup.append(tok)
    return dedup

def _collect_candidate_pmids(question: str, cache: dict) -> list:
    pmids = []
    pmids.extend(_extract_pmids_from_text(question))
    for key, val in (cache or {}).items():
        if not isinstance(val, dict):
            continue
        if key.startswith("table_rows:"):
            rows = val.get("rows") or []
            pmids.extend(_extract_pmids_from_rows(rows, _find_column([k for k in (rows[0].keys() if rows else [])], ["pmid", "pubmed"])))
        if key.startswith("ensure_lookup:"):
            hits = val.get("hits") or []
            for hit in hits:
                rows = hit.get("rows") or []
                pmids.extend(_extract_pmids_from_rows(rows, _find_column([k for k in (rows[0].keys() if rows else [])], ["pmid", "pubmed"])))
        if key.startswith("pubmed_search:"):
            pmids.extend(val.get("pmids") or [])
            items = val.get("items") or []
            pmids.extend([it.get("pmid") for it in items if it.get("pmid")])
    # dedupe
    seen = set()
    dedup = []
    for p in pmids:
        if not p or p in seen:
            continue
        seen.add(p)
        dedup.append(p)
    return dedup

def _pmid_extractor_prompt() -> str:
    return (
        "You extract PubMed IDs from the given context.\n"
        "Return JSON only: {\"pmids\":[...]}\n"
        "Rules:\n"
        "- Use only PMIDs that appear in the provided context.\n"
        "- If none are present, return an empty list.\n"
    )

def _extract_candidate_pmids_by_model(question: str, cache: dict) -> list:
    enable, extractor_model, extractor_timeout = _get_pmid_extractor_config()
    if not enable:
        return _collect_candidate_pmids(question, cache)
    runtime = _get_llm_runtime(extractor_model)
    extractor_model = extractor_model or str(runtime.get("model") or "")
    context_chunks = []
    if question:
        context_chunks.append("Question:\n" + str(question))
    for key, val in (cache or {}).items():
        if not isinstance(val, dict):
            continue
        if key.startswith("table_rows:") or key.startswith("ensure_lookup:") or key.startswith("pubmed_search:") or key.startswith("doc_get:"):
            context_chunks.append(f"{key}:\n{_tool_summary(key.split(':',1)[0], val)}")
            # include small snippet of rows/items to expose PMIDs
            try:
                payload = json.dumps(val, ensure_ascii=False)
            except Exception:
                payload = str(val)
            context_chunks.append(payload[:1200])
    messages = [
        {"role": "system", "content": _pmid_extractor_prompt()},
        {"role": "system", "content": "\n\n".join(context_chunks)},
    ]
    try:
        reply = _llm_once(runtime, messages, model=extractor_model, timeout=extractor_timeout)
        data = json.loads(reply.strip())
    except Exception:
        return _collect_candidate_pmids(question, cache)
    pmids = data.get("pmids") or []
    if isinstance(pmids, str):
        pmids = [p for p in pmids.replace(";", ",").split(",") if p.strip()]
    pmids = [str(p).strip() for p in pmids if p is not None and str(p).strip()]
    # Filter: keep only those that actually appear in context (safety)
    context_text = "\n".join(context_chunks)
    pmids = [p for p in pmids if re.search(rf"\\b{re.escape(p)}\\b", context_text)]
    # Dedup
    seen = set()
    dedup = []
    for p in pmids:
        if p in seen:
            continue
        seen.add(p)
        dedup.append(p)
    return dedup

def _pubmed_router_prompt() -> str:
    return (
        "You are a tool router. Decide whether a PubMed fetch is needed.\n"
        "Return JSON only: {\"need_pubmed\":true|false,\"pmids\":[...],\"reason\":\"...\"}\n"
        "Rules:\n"
        "- Use only the provided candidate PMIDs; never invent new ones.\n"
        "- If no candidate PMIDs are relevant, set need_pubmed=false and pmids=[].\n"
        "- Prefer fetching when the question asks for papers, abstracts, or validation.\n"
    )

def _pubmed_router_decision(question: str, candidates: list, evidence_summaries: list) -> dict:
    enable, router_model, router_timeout = _get_pubmed_router_config()
    if not enable:
        return {"need_pubmed": False, "pmids": []}
    if not candidates:
        return {"need_pubmed": False, "pmids": []}
    runtime = _get_llm_runtime(router_model)
    router_model = router_model or str(runtime.get("model") or "")
    context = "\n".join(evidence_summaries or [])
    messages = [
        {"role": "system", "content": _pubmed_router_prompt()},
        {"role": "system", "content": "Question:\n" + str(question or "")},
        {"role": "system", "content": "Candidate PMIDs:\n" + ", ".join(candidates)},
    ]
    if context:
        messages.append({"role": "system", "content": "Evidence summaries:\n" + context})
    try:
        reply = _llm_once(runtime, messages, model=router_model, timeout=router_timeout)
    except Exception:
        return {"need_pubmed": False, "pmids": []}
    try:
        data = json.loads(reply.strip())
    except Exception:
        return {"need_pubmed": False, "pmids": []}
    need = bool(data.get("need_pubmed"))
    pmids = data.get("pmids") or []
    if isinstance(pmids, str):
        pmids = [p for p in pmids.replace(";", ",").split(",") if p.strip()]
    pmids = [str(p).strip() for p in pmids if p is not None and str(p).strip()]
    pmids = [p for p in pmids if p in set(candidates)]
    if not pmids:
        need = False
    return {"need_pubmed": need, "pmids": pmids}

def _smart_table_rows(
    table: str,
    question: str,
    columns: list,
    cache: dict,
    context_lines: list,
    evidence_lines: list,
    signals: dict,
    max_chars: int,
    steps_left: int,
    trace_sink: list | None = None,
):
    if not table or steps_left <= 0:
        return None, steps_left
    q = str(question or "")
    ensure_ids = _extract_ensure_ids(q)
    pmids = _extract_pmids_from_text(q)
    method_tags = _extract_method_tags(q)
    codons = _extract_codons(q)
    genes = _extract_gene_symbols(q)

    ensure_col = _find_column(columns, ["ensure_id", "ensureid", "ensure"])
    pmid_col = _find_column(columns, ["pmid", "pubmed"])
    method_col = _pick_method_column(columns)
    gene_col = _find_column(columns, ["ptc_gene", "gene", "target_gene"])
    disease_col = _find_column(columns, ["related_disease", "disease"])
    codon_col = _find_column(columns, ["ptc_codon", "codon", "stop_codon"])
    species_col = _find_column(columns, ["species", "organism"])

    attempts = []
    if ensure_ids and ensure_col:
        attempts.append({"search_column": ensure_col, "search_values": _expand_ensure_ids(ensure_ids), "use_fulltext": False})
    if pmids and pmid_col:
        attempts.append({"search_column": pmid_col, "search_values": pmids, "use_fulltext": False})
    if method_tags and method_col:
        attempts.append({"search_column": method_col, "search_values": method_tags, "use_fulltext": False})
    if codons and codon_col:
        attempts.append({"search_column": codon_col, "search_values": codons, "use_fulltext": False})
    if genes and gene_col:
        attempts.append({"search_column": gene_col, "search_values": genes, "use_fulltext": False})
    if disease_col and re.search(r"疾病|disease|syndrome|cancer", q, flags=re.IGNORECASE):
        attempts.append({"search_column": disease_col, "search_text": q, "use_fulltext": True})
    if species_col and re.search(r"物种|species|organism", q, flags=re.IGNORECASE):
        attempts.append({"search_column": species_col, "search_text": q, "use_fulltext": True})

    # Fallback: broad search over full text
    if not attempts:
        attempts.append({"search_text": _build_pubmed_query(q), "use_fulltext": True})

    last_result = None
    for attempt in attempts:
        if steps_left <= 0:
            break
        params = {
            "table": table,
            "page": 1,
            "page_size": 5,
            "case_insensitive": True,
            "use_fulltext": bool(attempt.get("use_fulltext", True)),
        }
        if attempt.get("search_column"):
            params["search_column"] = attempt.get("search_column")
        if attempt.get("search_values"):
            params["search_values"] = attempt.get("search_values")
        if attempt.get("search_text"):
            params["search_text"] = attempt.get("search_text")
        result = _execute_tool_cached("table_rows", params, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
        steps_left -= 1
        last_result = result
        if isinstance(result, dict) and (result.get("rows") or []):
            return result, steps_left

    return last_result, steps_left

def _classify_intent(question: str) -> str:
    q = str(question or "")
    qlow = q.lower()
    if _is_table_question(q) or _needs_papers(q) or _needs_methods(q) or _needs_examples(q) or _is_count_question(q):
        return "retrieval"
    if re.search(r"总结|概括|简述|概要|summary|brief|tl;dr", q, flags=re.IGNORECASE):
        return "summary"
    if re.search(r"建议|方案|如何做|怎么做|优化|改进|提升|troubleshoot|fix|recommend", q, flags=re.IGNORECASE):
        return "advice"
    if re.search(r"对比|比较|区别|差异|contrast|compare|difference", q, flags=re.IGNORECASE):
        return "compare"
    if re.search(r"原理|机制|为什么|为何|怎么|如何|是什么|定义|meaning|what is|how does|why", q, flags=re.IGNORECASE):
        return "explain"
    if re.search(r"介绍|讲讲|聊聊|overview|introduce", q, flags=re.IGNORECASE):
        return "explain"
    return "general"

def _style_prompt_for_intent(intent: str, lang: str) -> str:
    if lang == "zh":
        base = (
            "身份：您是 ENSURE 的 AI 助手荧荧（Yingying）。如果用户问您是谁，请明确回答“我是荧荧（Yingying），"
            "ENSURE 数据库的 AI 助手。”不要说自己是 DeepSeek、Ollama、ChatGPT、GPT 或任何模型/提供商。"
            "请优先使用与用户提问相同的主要语言回答；当前应使用中文。语气礼貌、专业，称呼用户为“您”。"
            "避免生硬模板化，用自然叙述表达。"
        )
    else:
        base = (
            "Identity: You are Yingying (荧荧), the AI assistant for ENSURE. If the user asks who you are, "
            "answer that you are Yingying, the AI assistant for ENSURE. Do not say you are DeepSeek, Ollama, "
            "ChatGPT, GPT, or any model/provider. Respond in the same primary language as the user; for this "
            "reply, use English. Use a polite, professional tone and avoid rigid templates; use natural narration."
        )
    if intent == "retrieval":
        return (
            base
            + " 先给直接结论，再解释含义与背景；把数字嵌入句子里，避免长列表或字段堆砌。"
            if lang == "zh"
            else base
            + " Start with the direct answer, then interpret its meaning; embed numbers in sentences and avoid long lists."
        )
    if intent == "summary":
        return (
            base + " 用3-5句给出精炼概述，覆盖关键结论与意义。"
            if lang == "zh"
            else base + " Provide a concise 3–5 sentence summary covering key results and meaning."
        )
    if intent == "advice":
        return (
            base + " 给出可执行建议，并简要解释原因；必要时用短段落代替清单。"
            if lang == "zh"
            else base + " Provide actionable guidance with brief rationale; use short paragraphs instead of long lists."
        )
    if intent == "compare":
        return (
            base + " 用2-3个对比点来解释差异，仍以叙述为主。"
            if lang == "zh"
            else base + " Explain differences with 2–3 contrasts in prose."
        )
    if intent == "explain":
        return (
            base + " 先给一句清晰定义，再用2-4句解释关键机制或背景，必要时举一例。"
            if lang == "zh"
            else base + " Start with a clear definition, then explain the key mechanism in 2–4 sentences with an example if available."
        )
    return base

def _build_pubmed_query(question: str) -> str:
    q = str(question or "")
    for table in EXPORT_TABLES:
        q = re.sub(re.escape(table), "", q, flags=re.IGNORECASE)
    for display in EXPORT_NAME_BY_TABLE.values():
        q = re.sub(re.escape(display), "", q, flags=re.IGNORECASE)
    q = re.sub(r"[\[\]{}()]", " ", q)
    q = re.sub(r"\s+", " ", q).strip()
    return q or str(question or "")

def _augment_plan_with_heuristics(plan: list, question: str, max_steps: int) -> list:
    plan = plan or []
    tools_in_plan = {p.get("tool") for p in plan if isinstance(p, dict)}
    q = str(question or "")
    generic_database_sample = bool(
        re.search(r"ENSURE|这个数据库|数据库|database", q, flags=re.IGNORECASE)
        and re.search(
            r"找(?:点|一条|几条)|介绍(?:一条|一些|点)?|随便|具体(?:记录|数据)|"
            r"show\s+(?:me\s+)?(?:a|some)|sample\s+(?:record|data)|introduce\s+(?:a|some)",
            q,
            flags=re.IGNORECASE,
        )
    )
    if generic_database_sample and not (tools_in_plan & {"table_rows", "ensure_lookup", "search_alignment"}):
        # A vague "show me something from the database" request must still
        # retrieve a real record. Put a small engineered sup-tRNA sample ahead
        # of a planner-produced tables_list call when the fast-mode budget is 1.
        plan.insert(0, {
            "tool": "table_rows",
            "params": {"table": "Engineered_sup_tRNA", "page": 1, "page_size": 3},
        })
        tools_in_plan.add("table_rows")
    if _needs_current_time(question) and "current_time" not in tools_in_plan:
        timezone_name = _extract_time_timezone(question or "")
        params = {"timezone": timezone_name} if timezone_name else {}
        plan.insert(0, {"tool": "current_time", "params": params})
        tools_in_plan.add("current_time")
    count_targets = _resolve_count_target_tables(question)
    if count_targets and "table_count" not in tools_in_plan:
        plan = [
            item
            for item in plan
            if not isinstance(item, dict) or item.get("tool") != "table_count"
        ]
        plan = [
            {"tool": "table_count", "params": {"table": table}}
            for table in reversed(count_targets)
        ] + plan
        tools_in_plan.add("table_count")
    path_hints = _extract_repo_path_hints(question or "")
    if path_hints and "repo_file" not in tools_in_plan:
        resolved = _resolve_repo_path_hint(path_hints[0])
        if resolved:
            plan.insert(0, {"tool": "repo_file", "params": {"path": resolved, "start_line": 1, "max_lines": 160}})
            tools_in_plan.add("repo_file")
    if _looks_like_repo_question(question) and "repo_search" not in tools_in_plan:
        insert_at = 1 if plan and plan[0].get("tool") == "repo_file" else 0
        plan.insert(insert_at, {"tool": "repo_search", "params": {"query": str(question or ""), "limit": 8}})
        tools_in_plan.add("repo_search")
    ensure_ids = _extract_ensure_ids(question or "")
    if ensure_ids:
        # Exact identifiers outrank probabilistic planner output. Put every
        # requested ENSURE row first and discard any planner-generated lookup
        # that may have lost or rewritten an identifier.
        plan = [
            item
            for item in plan
            if not isinstance(item, dict) or item.get("tool") != "ensure_lookup"
        ]
        plan = [
            {"tool": "ensure_lookup", "params": {"ensure_id": ensure_id}}
            for ensure_id in ensure_ids
        ] + plan
    if re.search(r"\bENSURE\b|trna\.lumoxuan\.cn", str(question or ""), flags=re.IGNORECASE):
        if re.search(r"发表|论文|publication|paper|pmid|doi|nar|nucleic acids research", str(question or ""), flags=re.IGNORECASE):
            if "doc_get" not in tools_in_plan:
                plan.append({"tool": "doc_get", "params": {"filename": "0-ENSURE-Overview.md", "max_len": 1200}})
    if _needs_pubmed(question) and not _is_table_question(question) and "pubmed_search" not in tools_in_plan:
        plan.append({"tool": "pubmed_search", "params": {"query": _build_pubmed_query(question), "retmax": 8, "sort": "date"}})
    return _sanitize_tool_plan(plan, max_steps)

def _evidence_gate(
    question: str,
    signals: dict,
    cache: dict,
    steps_used: int,
    max_steps: int,
    max_chars: int,
    trace_sink: list | None = None,
):
    if steps_used >= max_steps:
        return "", ""
    context_lines = []
    evidence_lines = []
    steps_left = max_steps - steps_used
    table = _detect_table_from_question(question)
    needs_examples = _needs_examples(question)
    needs_papers = _needs_papers(question)
    needs_methods = _needs_methods(question)
    needs_pubmed = _needs_pubmed(question)
    is_table_q = bool(table)

    info = None
    columns = []
    method_col = ""
    if table and steps_left > 0 and (needs_methods or needs_papers or needs_examples):
        info = _execute_tool_cached("table_info", {"table": table}, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
        columns = [c.get("name") for c in (info.get("columns") or [])] if isinstance(info, dict) else []
        method_col = _pick_method_column(columns)
        steps_left -= 1

    if table and needs_methods and steps_left > 0 and not signals.get("method_stats"):
        if method_col:
            params = {
                "table": table,
                "stats": [{
                    "type": "value_counts",
                    "name": "design_methods",
                    "column": method_col,
                    "split_regex": r"[;/|]",
                    "top_n": 50,
                }],
            }
            _execute_tool_cached("table_stats", params, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
            steps_left -= 1

    if table and needs_papers and steps_left > 0 and signals.get("pmid_count") is None:
        pmid_col = _find_column(columns, ["pmid", "pubmed"])
        if pmid_col:
            params = {
                "table": table,
                "stats": [{
                    "type": "distinct_count",
                    "name": "pmid_distinct_count",
                    "column": pmid_col,
                }],
            }
            _execute_tool_cached("table_stats", params, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
            steps_left -= 1

    rows_result = None
    if table and (needs_examples or needs_pubmed) and steps_left > 0 and signals.get("rows", 0) <= 0:
        rows_result, steps_left = _smart_table_rows(
            table,
            question,
            columns,
            cache,
            context_lines,
            evidence_lines,
            signals,
            max_chars,
            steps_left,
            trace_sink=trace_sink,
        )

    if needs_pubmed and not is_table_q and steps_left > 0 and signals.get("pubmed_items", 0) <= 0:
        params = {"query": _build_pubmed_query(question), "retmax": 8, "sort": "date"}
        _execute_tool_cached("pubmed_search", params, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
        steps_left -= 1

    if (needs_papers or needs_methods) and steps_left > 0 and signals.get("pubmed_items", 0) <= 0:
        if rows_result is None:
            # try to reuse cached table_rows if present
            for key, val in cache.items():
                if key.startswith("table_rows:") and isinstance(val, dict):
                    rows_result = val
                    break
        if isinstance(rows_result, dict):
            rows = rows_result.get("rows") or []
            pmids = _extract_pmids_from_rows(rows, _find_column([k for k in (rows[0].keys() if rows else [])], ["pmid", "pubmed"]))
            if pmids:
                params = {"pmids": pmids[:8]}
                _execute_tool_cached("pubmed_search", params, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
                steps_left -= 1

    if (needs_papers or needs_methods) and steps_left > 0 and signals.get("pubmed_items", 0) > 0 and signals.get("pubmed_abstracts", 0) <= 0:
        pmids = []
        for key, val in cache.items():
            if key.startswith("pubmed_search:") and isinstance(val, dict):
                pmids = val.get("pmids") or []
                if not pmids:
                    items = val.get("items") or []
                    pmids = [it.get("pmid") for it in items if it.get("pmid")]
                break
        if pmids:
            _execute_tool_cached("pubmed_fetch", {"pmids": pmids[:5]}, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
            steps_left -= 1

    # AI-driven PubMed fetch decision (no hard-coded trigger)
    if steps_left > 0 and signals.get("pubmed_abstracts", 0) <= 0:
        summaries = []
        for key, val in cache.items():
            name = key.split(":", 1)[0]
            if isinstance(val, dict):
                summaries.append(f"{name}: {_tool_summary(name, val)}")
        candidates = _extract_candidate_pmids_by_model(question, cache)
        decision = _pubmed_router_decision(question, candidates, summaries)
        if decision.get("need_pubmed") and decision.get("pmids"):
            _execute_tool_cached("pubmed_fetch", {"pmids": decision.get("pmids")[:5]}, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
            steps_left -= 1

    # If methods are requested for a table, try to fetch method-specific rows and PubMed abstracts
    if table and needs_methods and method_col and steps_left > 0:
        # Find design_methods stats from cache
        design_methods = None
        for key, val in cache.items():
            if key.startswith("table_stats:") and isinstance(val, dict) and val.get("design_methods"):
                design_methods = val.get("design_methods")
                break
        method_focus = _pick_method_focus(design_methods or [])
        if method_focus:
            params = {
                "table": table,
                "page": 1,
                "page_size": 5,
                "search_text": method_focus,
                "search_column": method_col,
                "case_insensitive": True,
                "use_fulltext": False,
            }
            rows_result = _execute_tool_cached("table_rows", params, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
            steps_left -= 1
            if isinstance(rows_result, dict):
                rows = rows_result.get("rows") or []
                pmids = _extract_pmids_from_rows(rows, _find_column([k for k in (rows[0].keys() if rows else [])], ["pmid", "pubmed"]))
                if pmids and steps_left > 0:
                    _execute_tool_cached("pubmed_fetch", {"pmids": pmids[:5]}, cache, context_lines, evidence_lines, signals, max_chars, trace_sink=trace_sink)
                    steps_left -= 1

    return "\n\n".join(context_lines), "\n".join(evidence_lines)

def _requires_strict_evidence(question: str) -> bool:
    if _needs_examples(question) or _needs_papers(question) or _needs_methods(question) or _needs_pubmed(question):
        return True
    return False

def _answer_prompt() -> str:
    return (
        "You are an expert assistant. Answer the user's question using ONLY the evidence provided. "
        "Retrieval is already complete and no tools are callable during this synthesis step. "
        "Do not request or simulate another tool call; answer from the Evidence or state that it is insufficient. "
        "Do not invent PMIDs, methods, counts, or claims. "
        "The evidence may include a structured source ledger with identifiers such as [S1]. "
        "For every factual claim supported by retrieved evidence, cite one or more exact ledger identifiers inline, for example [S1] or [S1][S2]. "
        "Never invent a source identifier and never cite an identifier that is absent from the structured source ledger. "
        "If no structured source ledger is provided, do not fabricate [S#] citations. "
        "Do NOT interpret method tags (e.g., T66) unless the evidence explicitly defines them. "
        "Avoid speculative language such as '可能', '推测', 'likely', 'suggests'. "
        "If abstracts are provided, summarize them accurately without adding new claims. "
        "For table-related questions, only cite PMIDs that appear in the table evidence. "
        "If evidence is insufficient, say exactly what is missing and suggest the smallest next lookup needed. "
        "Prefer natural, human conversational narration; avoid rigid templates or numbered lists unless the user asks. "
        "Be polite and respectful; if responding in Chinese, address the user as '您'. "
        "Do not mention tool names or JSON. Never output function, parameter, tool-call tags, raw SQL, "
        "or any internal invocation syntax. Use clear, concise language."
    )

def _build_answer_messages(system_prompt: str, session_messages: list, evidence_context: str, question: str, style_prompt: str = "") -> list:
    extra_system = "Evidence:\n" + (evidence_context or "None")
    if style_prompt:
        extra_system = extra_system + "\n\nStyle:\n" + style_prompt
    messages = _build_ollama_messages(session_messages, system_prompt, extra_system)
    messages.append({"role": "system", "content": _answer_prompt()})
    question_text = str(question or "").strip()
    if question_text:
        if not messages or messages[-1].get("role") != "user" or str(messages[-1].get("content") or "").strip() != question_text:
            messages.append({"role": "user", "content": question_text})
    return messages

def _critic_prompt() -> str:
    return (
        "You are a critic. Verify whether the answer is fully supported by the evidence.\n"
        "Return JSON only. Format:\n"
        "{\"verdict\":\"ok\"|\"need_more_evidence\"|\"revise\","
        "\"missing\":[...],"
        "\"tool_calls\":[{\"tool\":\"...\",\"params\":{...}}],"
        "\"revised_answer\":\"...\"}\n"
        "Rules:\n"
        "- If any claim is not supported, verdict must be need_more_evidence or revise.\n"
        "- If a structured source ledger is present, factual claims must use valid inline [S#] citations from that ledger.\n"
        "- Treat invented, missing, or mismatched [S#] citations as unsupported claims.\n"
        "- If the answer contains speculative words (可能/推测/likely/suggest), verdict must be revise or need_more_evidence.\n"
        "- If more evidence is needed and you can name the tools, include tool_calls.\n"
        "- If you can rewrite the answer using only evidence, set verdict=revise and provide revised_answer.\n"
    )

def _generate_answer(runtime: dict, system_prompt: str, session_messages: list, evidence_context: str, question: str, style_prompt: str = "") -> str:
    messages = _build_answer_messages(system_prompt, session_messages, evidence_context, question, style_prompt)
    return _llm_visible_once(runtime, messages, question)


def _generate_answer_stream(runtime: dict, system_prompt: str, session_messages: list, evidence_context: str, question: str, style_prompt: str = ""):
    messages = _build_answer_messages(system_prompt, session_messages, evidence_context, question, style_prompt)
    return _llm_stream(runtime, messages)


def _draft_preview_event(answer: str, label: str = "Draft answer preview") -> dict:
    text = str(answer or "").strip()
    if len(text) > 1600:
        text = text[:1597].rstrip() + "..."
    return {
        "type": "draft_preview",
        "label": str(label or "Draft answer preview"),
        "content": text,
    }


def _parse_critic_output(text: str) -> dict:
    if not text:
        return {}
    raw = text.strip()
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    match = re.search(r"\{[\s\S]*\}", raw)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, dict):
                return data
        except Exception:
            return {}
    return {}

def _critique_answer(runtime: dict, question: str, answer: str, evidence: str) -> dict:
    messages = [
        {"role": "system", "content": _critic_prompt()},
        {"role": "system", "content": "Evidence:\n" + (evidence or "None")},
        {"role": "user", "content": f"Question:\n{question}\n\nAnswer:\n{answer}"},
    ]
    try:
        critic_runtime = dict(runtime or {})
        # The critic returns a compact JSON verdict. Provider thinking tokens
        # add substantial latency here without improving the user-visible
        # synthesis, so reserve Thinking for the answer-generation call.
        critic_runtime["thinking_enabled"] = False
        reply = _llm_once(critic_runtime, messages)
    except Exception:
        return {}
    result = _parse_critic_output(reply)
    if not result:
        return {}
    # Keep critic provenance attached to its own result. It only becomes final
    # answer provenance if the caller actually adopts revised_answer.
    result["provider_execution"] = _provider_execution_metadata(critic_runtime)
    result["provider_fallback"] = _provider_fallback_metadata(critic_runtime)
    return result


def _finalize_answer(
    runtime: dict,
    system_prompt: str,
    session_messages: list,
    question: str,
    style_prompt: str,
    rag_context: str,
    rag_evidence: str,
    cache: dict,
    signals: dict,
    tool_trace: list,
    workflow: dict,
) -> dict:
    _, _, _, _, max_chars = _get_tool_router_config()
    context_local, evidence_local, _, _ = _compose_cached_context_and_evidence(
        rag_context,
        rag_evidence,
        cache,
        max_chars,
    )
    sources_local = _build_structured_sources(rag_evidence, cache, tool_trace)
    context_local = _attach_structured_sources(context_local, sources_local)
    review_enabled = bool(workflow.get("final_critic_enable", True))
    if not review_enabled:
        yield {
            "type": "status",
            "status": "Generating final answer",
            "detail": "Deep review is disabled for this request, so the assistant will generate one answer from the current evidence without a critic pass.",
        }
    else:
        yield {
            "type": "status",
            "status": "Generating reviewed answer",
            "detail": "Drafting an evidence-grounded final answer from the accumulated retrieval context.",
        }
    complete = _generate_answer(
        runtime,
        system_prompt,
        session_messages,
        context_local,
        question,
        style_prompt,
    ).strip()
    # Snapshot answer generation immediately. The critic uses an isolated
    # runtime copy and must never overwrite which endpoint produced the answer
    # that the user ultimately receives.
    answer_provider_execution = _provider_execution_metadata(runtime)
    answer_provider_fallback = _provider_fallback_metadata(runtime)
    if review_enabled:
        yield _draft_preview_event(complete, "Draft answer preview")
    answer_pmids = []
    invalid_pmids = []

    if review_enabled:
        yield {
            "type": "status",
            "status": "Reviewing answer",
            "detail": "Checking evidence coverage, unsupported claims, and whether one more lookup is needed before delivery.",
        }
        critic = _critique_answer(runtime, question, complete, context_local)
        verdict = (critic.get("verdict") or "").strip().lower()
        revised = critic.get("revised_answer") or ""
        tool_calls = critic.get("tool_calls") or []
        remaining_steps = max(0, int(workflow.get("max_total_tool_steps") or 1) - len(tool_trace))

        if verdict == "need_more_evidence" and tool_calls and remaining_steps > 0:
            round_budget = min(int(workflow.get("max_tool_steps_per_round") or 1), remaining_steps)
            tool_calls = _filter_tool_calls_for_workflow(tool_calls, workflow, round_budget)
            if tool_calls:
                yield {
                    "type": "status",
                    "status": "Collecting final evidence",
                    "detail": "The final critic requested one more targeted retrieval pass before the answer is released.",
                }
                trace_before = len(tool_trace)
                _execute_tool_plan_with_state(tool_calls, cache, signals, max_chars, trace_sink=tool_trace)
                for trace in tool_trace[trace_before:]:
                    yield {
                        "type": "tool",
                        "tool": _sanitize_outbound_tool_text(trace.get("tool") or "tool") or "tool",
                        "summary": _sanitize_outbound_tool_text(trace.get("summary") or ""),
                    }
                context_local, evidence_local, _, _ = _compose_cached_context_and_evidence(
                    rag_context,
                    rag_evidence,
                    cache,
                    max_chars,
                )
                sources_local = _build_structured_sources(rag_evidence, cache, tool_trace)
                context_local = _attach_structured_sources(context_local, sources_local)
                yield {
                    "type": "status",
                    "status": "Regenerating final answer",
                    "detail": "Rebuilding the answer after the final critic requested extra evidence.",
                }
                complete = _generate_answer(
                    runtime,
                    system_prompt,
                    session_messages,
                    context_local,
                    question,
                    style_prompt,
                ).strip()
                answer_provider_execution = _provider_execution_metadata(runtime)
                answer_provider_fallback = _provider_fallback_metadata(runtime)
                yield _draft_preview_event(complete, "Updated draft after final evidence")
                yield {
                    "type": "status",
                    "status": "Reviewing answer",
                    "detail": "Rechecking the revised answer against the expanded evidence before delivery.",
                }
                critic = _critique_answer(runtime, question, complete, context_local)
                verdict = (critic.get("verdict") or "").strip().lower()
                revised = critic.get("revised_answer") or ""

        if verdict == "revise" and revised and not _contains_internal_tool_markup(revised):
            complete = str(revised).strip()
            answer_provider_execution = critic.get("provider_execution")
            answer_provider_fallback = critic.get("provider_fallback")

    complete = _sanitize_visible_answer(complete, question)

    yield {
        "type": "status",
        "status": "Validating citations",
        "detail": "Checking that PMIDs and inline [S#] references resolve to the current evidence ledger.",
    }
    answer_pmids, invalid_pmids = _check_answer_pmids(complete, context_local)
    if invalid_pmids:
        # Citation validation after the critic must be deterministic. Calling
        # the model again here would discard the reviewed answer, add latency,
        # and incur a second synthesis charge.
        complete = _remove_invalid_pmids(complete, invalid_pmids)

    answer_pmids, invalid_pmids = _check_answer_pmids(complete, context_local)
    complete, answer_source_ids, invalid_source_ids = _validate_answer_source_citations(
        complete,
        sources_local,
        require_citation=bool(sources_local),
    )
    return {
        "answer": complete.strip(),
        "context": context_local,
        "evidence": evidence_local,
        "sources": sources_local,
        "answer_pmids": answer_pmids,
        "invalid_pmids": invalid_pmids,
        "answer_source_ids": answer_source_ids,
        "invalid_source_ids": invalid_source_ids,
        "provider_execution": answer_provider_execution,
        "provider_fallback": answer_provider_fallback,
    }


def _parse_tool_call(text: str) -> dict:
    if not text:
        return {"tool": "none"}
    raw = text.strip()
    # Try direct JSON
    try:
        data = json.loads(raw)
        if isinstance(data, dict):
            return data
    except Exception:
        pass
    # Try to extract JSON from code fences or surrounding text
    match = re.search(r"\{[\s\S]*\}", raw)
    if match:
        try:
            data = json.loads(match.group(0))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {"tool": "none"}

def _tool_summary(name: str, result: dict) -> str:
    if not isinstance(result, dict):
        return "no result"
    if result.get("error"):
        return _sanitize_outbound_tool_text("", is_error=True)
    if name == "current_time":
        return f"timezone={result.get('timezone')}, datetime={result.get('datetime')}"
    if name == "table_rows":
        return f"table={result.get('table')}, total={result.get('total')}, rows_shown={len(result.get('rows') or [])}"
    if name == "table_count":
        return f"table={result.get('table')}, total={result.get('total')}"
    if name == "table_info":
        cols = result.get("columns") or []
        return f"table={result.get('table')}, columns={len(cols)}"
    if name == "table_stats":
        keys = [k for k in result.keys() if k not in ("table", "error")]
        return f"table={result.get('table')}, stats={', '.join(keys) if keys else 'none'}"
    if name == "tables_list":
        return f"tables={len(result.get('tables') or [])}"
    if name == "docs_list":
        return f"docs={len(result.get('docs') or [])}"
    if name == "docs_search":
        return f"hits={len(result.get('hits') or [])}"
    if name == "doc_get":
        return f"doc={result.get('filename')}"
    if name == "repo_search":
        return f"hits={len(result.get('hits') or [])}"
    if name == "repo_file":
        return f"path={result.get('path')}, lines={result.get('start_line')}-{result.get('end_line')}"
    if name == "ensure_lookup":
        hits = result.get("hits") or []
        return f"ensure_id={result.get('ensure_id')}, tables_hit={len(hits)}"
    if name == "pubmed_search":
        items = result.get("items") or []
        return f"query={result.get('query') or ''}, items={len(items)}"
    if name == "pubmed_fetch":
        items = result.get("items") or []
        return f"abstracts={len(items)}"
    if name == "site_map":
        return "site map loaded"
    if name == "api_reference":
        return "api reference loaded"
    return "ok"

def _format_tool_context(name: str, result: dict, max_chars: int) -> str:
    if isinstance(result, dict) and result.get("error"):
        return f"Tool `{name}` error: {_sanitize_outbound_tool_text('', is_error=True)}"
    if name == "current_time":
        payload = (
            f"Current date/time in `{result.get('timezone')}`: "
            f"{result.get('datetime')} ({result.get('weekday_en')}, UTC{result.get('utc_offset')})"
        )
        return payload
    if name == "table_count":
        return f"Exact live row count for table `{result.get('table')}`: {result.get('total')}"
    if name == "repo_search":
        query = str(result.get("query") or "")
        hits = result.get("hits") or []
        lines = [f"Read-only source search for `{query}`:"]
        for item in hits[:8]:
            path = item.get("path") or ""
            line = item.get("line") or ""
            snippet = item.get("snippet") or ""
            lines.append(f"- {path}:{line} — {snippet}")
        payload = "\n".join(lines)
        if max_chars and len(payload) > max_chars:
            payload = payload[: max_chars - 3] + "..."
        return payload
    if name == "repo_file":
        path = str(result.get("path") or "")
        start_line = int(result.get("start_line") or 1)
        end_line = int(result.get("end_line") or start_line)
        content = str(result.get("content") or "")
        numbered = []
        for idx, line in enumerate(content.splitlines(), start=start_line):
            numbered.append(f"{idx}: {line}")
        body = "\n".join(numbered)
        payload = f"Read-only source file `{path}` lines {start_line}-{end_line}:\n{body}"
        if max_chars and len(payload) > max_chars:
            payload = payload[: max_chars - 3] + "..."
        return payload
    try:
        payload = json.dumps(result, ensure_ascii=False)
    except Exception:
        payload = str(result)
    if max_chars and len(payload) > max_chars:
        payload = payload[: max_chars - 3] + "..."
    return f"Tool `{name}` result: {payload}"

def _pick_method_column(columns: list) -> str:
    if not columns:
        return ""
    preferred = [
        "Modification",
        "Engineered_aaRS",
        "Delivery_as_vector_or_IVT_tRNA",
        "Promoter_for_vector-delivery",
        "Measuring_of_efficiency",
        "Supplenmentary_information_of_Measurement",
    ]
    for col in preferred:
        if col in columns:
            return col
    for col in columns:
        if re.search(r"method|strategy|design|modif|engineer|delivery|promoter", str(col), re.IGNORECASE):
            return col
    return ""

def _pick_method_focus(methods: list) -> str:
    for item in methods or []:
        name = str(item.get("name") or "").strip()
        low = name.lower()
        if not name:
            continue
        if low in ("unknown", "nan", "n/a", "na"):
            continue
        return name
    return ""

def _extract_pmids_from_rows(rows: list, pmid_col: str) -> list:
    pmids = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if pmid_col and pmid_col in row:
            vals = re.findall(r"\b\d{6,9}\b", str(row.get(pmid_col) or ""))
            pmids.extend(vals)
        else:
            for key, val in row.items():
                if "pmid" in str(key).lower():
                    vals = re.findall(r"\b\d{6,9}\b", str(val or ""))
                    pmids.extend(vals)
    # dedupe, keep order
    seen = set()
    dedup = []
    for p in pmids:
        if p in seen:
            continue
        seen.add(p)
        dedup.append(p)
    return dedup

def _heuristic_tool_call(question: str):
    q = str(question or "")
    if _needs_current_time(q):
        timezone_name = _extract_time_timezone(q)
        params = {"timezone": timezone_name} if timezone_name else {}
        return {"tool": "current_time", "params": params}
    count_target = _resolve_count_target_table(q)
    if count_target:
        return {"tool": "table_count", "params": {"table": count_target}}
    path_hints = _extract_repo_path_hints(q)
    if path_hints:
        resolved = _resolve_repo_path_hint(path_hints[0])
        if resolved:
            return {"tool": "repo_file", "params": {"path": resolved, "start_line": 1, "max_lines": 160}}
    if _looks_like_repo_question(q):
        return {"tool": "repo_search", "params": {"query": q, "limit": 8}}
    ensure_ids = _extract_ensure_ids(q)
    if ensure_ids:
        return {"tool": "ensure_lookup", "params": {"ensure_id": ensure_ids[0]}}
    if re.search(r"pubmed|pub-med|外网|联网|文献检索|查文献|最新论文|最新研究", q, flags=re.IGNORECASE):
        if not re.search(r"ENSURE|Engineered_sup_tRNA|数据库|table", q, flags=re.IGNORECASE):
            query = re.sub(r"(?i)pub[- ]?med", "", q).strip()
            query = query or q
            return {"tool": "pubmed_search", "params": {"query": query, "retmax": 8, "sort": "date"}}
    if re.search(r"网站结构|站点结构|页面|路由|sitemap|site map", q, flags=re.IGNORECASE):
        return {"tool": "site_map", "params": {}}
    if re.search(r"\bapi\b|接口|endpoint", q, flags=re.IGNORECASE):
        return {"tool": "api_reference", "params": {}}
    if re.search(r"有哪些表|表有哪些|tables list|list tables", q, flags=re.IGNORECASE):
        return {"tool": "tables_list", "params": {}}
    return None

def _execute_tool(name: str, params: dict):
    params = dict(params or {})
    if name in {"table_count", "table_info", "table_rows", "table_stats"}:
        raw_table = params.get("table")
        normalized_table = _normalize_public_table_name(raw_table)
        if not normalized_table:
            if name == "table_count":
                return _error_result("table must be one of the public count tables", 400)
            return _error_result("table must be one of the public AI tables", 400)
        if name != "table_count" and normalized_table not in _AI_PUBLIC_TABLES:
            return _error_result("table must be one of the public AI tables", 400)
        params["table"] = normalized_table
    try:
        params = validate_tool_params(name, params)
    except ToolContractError:
        return _error_result("tool parameters were rejected by the public contract", 400)
    if name == "current_time":
        return _current_time_tool(params)
    if name == "tables_list":
        insp = db.inspect(db.engine)
        existing = set(insp.get_table_names())
        tables = [table for table in PUBLIC_COUNT_TABLES if table in existing]
        return {"tables": tables}
    if name == "table_count":
        return _query_table_count(params)
    if name == "table_info":
        table = params.get("table")
        return _query_table_info(table)
    if name == "table_rows":
        safe = params.copy()
        try:
            safe["page_size"] = min(int(safe.get("page_size") or 10), 50)
        except Exception:
            safe["page_size"] = 10
        return _query_table_rows(safe)
    if name == "table_stats":
        return _query_table_stats(params)
    if name == "search_alignment":
        data = params.copy()
        try:
            if data.get("tables"):
                return {"results": _attach_alignment_result_media(search_in_mysql(data, db.engine))}
            return {"results": search_in_csvs(data)}
        except Exception as exc:
            return {"error": str(exc)}
    if name == "ensure_lookup":
        ensure_id = (params.get("ensure_id") or "").strip()
        if not ensure_id:
            return {"error": "ensure_id is required"}
        if not re.fullmatch(r"(?i)ensure[-_ ]?\d+", ensure_id):
            return {"error": "ensure_id must look like ENSURE_0001 / ensure-1"}
        tables = params.get("tables") or EXPORT_TABLES
        if isinstance(tables, str):
            tables = [t.strip() for t in tables.split(",") if t.strip()]
        limit_per_table = int(params.get("limit_per_table") or 5)
        limit_per_table = max(1, min(limit_per_table, 20))
        variants = _expand_ensure_ids([ensure_id])
        hits = []
        insp = db.inspect(db.engine)
        existing = set(insp.get_table_names())
        for table in tables:
            if table not in existing:
                continue
            cols = [c["name"] for c in insp.get_columns(table)]
            ensure_col = _find_column(cols, ["ensure_id", "ensureid", "ensure"])
            if not ensure_col:
                continue
            data = {
                "table": table,
                "page": 1,
                "page_size": limit_per_table,
                "search_column": ensure_col,
                "search_values": variants,
                "case_insensitive": True,
                "use_fulltext": False,
                "sort_by": ensure_col,
                "sort_order": "asc",
            }
            result = _query_table_rows(data)
            rows = result.get("rows") if isinstance(result, dict) else []
            if rows:
                hits.append({"table": table, "column": ensure_col, "rows": rows})
        return {"ensure_id": ensure_id, "variants": variants, "hits": hits}
    if name == "pubmed_search":
        return _pubmed_search_tool(params)
    if name == "pubmed_fetch":
        return _pubmed_fetch_tool(params)
    if name == "docs_list":
        return {"docs": _list_docs()}
    if name == "docs_search":
        keyword = (params.get("keyword") or "").strip()
        limit = int(params.get("limit") or 3)
        return {"hits": _docs_search(keyword, limit)}
    if name == "doc_get":
        filename = (params.get("filename") or "").strip()
        max_len = int(params.get("max_len") or 1200)
        return {"filename": filename, "content": _doc_get(filename, max_len)}
    if name == "repo_search":
        return _repo_search_tool(params)
    if name == "repo_file":
        return _repo_file_tool(params)
    if name == "site_map":
        content = _doc_get("99-Site-Map.md", 2000)
        return {"content": content}
    if name == "api_reference":
        content = _doc_get("98-API-Reference.md", 2000)
        return {"content": content}
    return {"error": f"unknown tool '{name}'"}

def _run_tool_pipeline(question: str, rag_context: str, trace_sink: list | None = None):
    enable, max_steps, _, _, max_chars = _get_tool_router_config()
    if not enable:
        return "", "", {}, {}, 0, max_steps, max_chars, trace_sink or []
    result = _orchestrate_retrieval(
        question,
        rag_context,
        "",
        {
            "workflow_enable": True,
            "max_retrieval_rounds": 1,
            "max_total_tool_steps": max_steps,
            "max_tool_steps_per_round": max_steps,
            "retrieval_judge_enable": False,
            "stop_on_no_new_evidence": True,
            "stop_on_repeated_plan": True,
            "allow_pubmed_deepen": True,
            "allow_table_deepen": True,
            "allow_doc_deepen": True,
        },
    )
    sink = trace_sink if isinstance(trace_sink, list) else []
    sink.extend(result.get("tool_trace") or [])
    return (
        result.get("context") or "",
        result.get("evidence") or "",
        result.get("cache") or {},
        result.get("signals") or _fresh_tool_signals(),
        len(result.get("tool_trace") or []),
        max_steps,
        max_chars,
        sink,
    )


def _fresh_tool_signals() -> dict:
    return {
        "rows": 0,
        "stats": 0,
        "pmid_count": None,
        "method_stats": False,
        "pubmed_items": 0,
        "pubmed_abstracts": 0,
    }


def _execute_tool_plan_with_state(
    plan: list,
    cache: dict,
    signals: dict,
    max_chars: int,
    trace_sink: list | None = None,
):
    context_lines = []
    evidence_lines = []
    executed_steps = 0
    for item in plan or []:
        if not isinstance(item, dict):
            continue
        name = item.get("tool")
        params = item.get("params") or {}
        before_size = len(cache)
        _execute_tool_cached(
            name,
            params,
            cache,
            context_lines,
            evidence_lines,
            signals,
            max_chars,
            trace_sink=trace_sink,
        )
        if len(cache) > before_size:
            executed_steps += 1
    return "\n\n".join(context_lines), "\n".join(evidence_lines), executed_steps


def _compose_cached_context_and_evidence(rag_context: str, rag_evidence: str, cache: dict, max_chars: int):
    context_lines = []
    evidence_lines = []
    for key, result in (cache or {}).items():
        name = key.split(":", 1)[0]
        context_lines.append(_format_tool_context(name, result, max_chars))
        evidence_lines.append(f"Tool `{name}` — {_tool_summary(name, result)}")
    tool_context = "\n\n".join([line for line in context_lines if line]).strip()
    tool_evidence = "\n".join([line for line in evidence_lines if line]).strip()
    merged_context = "\n\n".join([part for part in [rag_context, tool_context] if part]).strip()
    merged_evidence = "\n".join([part for part in [rag_evidence, tool_evidence] if part]).strip()
    return merged_context, merged_evidence, tool_context, tool_evidence


def _filter_tool_calls_for_workflow(plan: list, workflow: dict, max_steps: int) -> list:
    filtered = []
    for item in _sanitize_tool_plan(plan, max_steps):
        tool = item.get("tool")
        if tool in _PUBMED_DEEPEN_TOOLS and not workflow.get("allow_pubmed_deepen", True):
            continue
        if tool in _TABLE_DEEPEN_TOOLS and not workflow.get("allow_table_deepen", True):
            continue
        if tool in _DOC_DEEPEN_TOOLS and not workflow.get("allow_doc_deepen", True):
            continue
        filtered.append(item)
        if max_steps and len(filtered) >= max_steps:
            break
    return filtered


def _plan_signature(plan: list) -> str:
    try:
        return json.dumps(plan or [], ensure_ascii=False, sort_keys=True)
    except Exception:
        return ""


def _retrieval_judge_prompt(max_steps: int) -> str:
    tools = ", ".join(sorted(_TOOL_NAMES))
    known_tables = ", ".join(EXPORT_TABLES)
    display_names = ", ".join(sorted(set(EXPORT_NAME_BY_TABLE.values())))
    return (
        "You are a retrieval judge for ENSURE.\n"
        "Decide whether the current evidence is already sufficient to answer the user's question.\n"
        "Return JSON only in this format:\n"
        "{\"enough\":true|false,"
        "\"coverage_score\":0.0,"
        "\"missing_aspects\":[...],"
        "\"tool_calls\":[{\"tool\":\"...\",\"params\":{...}}],"
        "\"stop\":true|false,"
        "\"stop_reason\":\"...\"}\n"
        f"tool_calls must contain at most {max_steps} items.\n"
        f"Available tools: {tools}\n"
        f"Known canonical table names: {known_tables}\n"
        f"Known table display names: {display_names}\n"
        "Rules:\n"
        "- Prefer the smallest next lookup that would improve coverage.\n"
        "- If the evidence already supports the question, set enough=true and tool_calls=[].\n"
        "- If more retrieval would likely repeat existing evidence, set stop=true.\n"
        "- For exact counts, use table_count with one canonical public table name.\n"
        "- For table_info, table_rows, and table_stats, always include params.table using a concrete known canonical table name.\n"
        "- Never output table_info, table_rows, or table_stats without params.table.\n"
        "- Do not invent unsupported facts, PMIDs, or filenames.\n"
        "- Do not output any prose outside the JSON object.\n"
    )


def _parse_retrieval_judge_output(text: str) -> dict:
    data = _parse_critic_output(text)
    if not isinstance(data, dict):
        return {}
    missing = data.get("missing_aspects") or data.get("missing") or []
    if isinstance(missing, str):
        missing = [missing]
    normalized_missing = [str(item).strip() for item in missing if str(item).strip()]
    try:
        coverage_score = float(data.get("coverage_score"))
    except Exception:
        coverage_score = None
    return {
        "enough": bool(data.get("enough")),
        "coverage_score": coverage_score,
        "missing_aspects": normalized_missing,
        "tool_calls": data.get("tool_calls") or [],
        "stop": bool(data.get("stop")),
        "stop_reason": str(data.get("stop_reason") or "").strip(),
    }


def _judge_retrieval(question: str, evidence_context: str, evidence_summary: str, workflow: dict, trace: list | None = None) -> dict:
    max_steps = int(workflow.get("max_tool_steps_per_round") or 4)
    requested_model = str(workflow.get("retrieval_judge_model") or "").strip()
    runtime = _get_llm_runtime(requested_model)
    model = _select_chat_model(requested_model, str(runtime.get("model") or ""))
    trace_lines = []
    for item in (trace or [])[-8:]:
        tool = str(item.get("tool") or "tool")
        summary = str(item.get("summary") or "")
        trace_lines.append(f"- {tool}: {summary}")
    messages = [
        {"role": "system", "content": _retrieval_judge_prompt(max_steps)},
        {"role": "system", "content": "Question:\n" + str(question or "")},
        {"role": "system", "content": "Evidence context:\n" + (evidence_context or "None")},
        {"role": "system", "content": "Evidence summary:\n" + (evidence_summary or "None")},
    ]
    if trace_lines:
        messages.append({"role": "system", "content": "Recent tool trace:\n" + "\n".join(trace_lines)})
    try:
        reply = _llm_once(runtime, messages, model=model, timeout=float(runtime.get("timeout") or 20))
    except Exception:
        return {
            "enough": bool(evidence_summary),
            "coverage_score": 1.0 if evidence_summary else 0.0,
            "missing_aspects": [],
            "tool_calls": [],
            "stop": True,
            "stop_reason": "judge_unavailable",
        }
    parsed = _parse_retrieval_judge_output(reply)
    parsed["tool_calls"] = _sanitize_tool_plan(parsed.get("tool_calls") or [], max_steps)
    if parsed.get("coverage_score") is None:
        parsed["coverage_score"] = 1.0 if parsed.get("enough") else 0.0
    if not parsed.get("enough") and not parsed.get("tool_calls") and not parsed.get("stop"):
        parsed["stop"] = True
        parsed["stop_reason"] = parsed.get("stop_reason") or "judge_no_followup_plan"
    return parsed


def _judge_event_payload(judge: dict, judge_threshold: float) -> dict:
    missing = [str(item).strip() for item in (judge.get("missing_aspects") or []) if str(item).strip()]
    tool_calls = judge.get("tool_calls") or []
    next_tools = []
    for item in tool_calls:
        if not isinstance(item, dict):
            continue
        tool_name = str(item.get("tool") or "").strip()
        if tool_name:
            next_tools.append(tool_name)
    coverage_score = judge.get("coverage_score")
    try:
        coverage_value = float(coverage_score)
    except Exception:
        coverage_value = None
    enough = bool(judge.get("enough"))
    if coverage_value is not None:
        enough = enough or coverage_value >= float(judge_threshold)
    stop = bool(judge.get("stop"))
    stop_reason = str(judge.get("stop_reason") or "").strip()

    if enough:
        verdict = "enough"
        summary = (
            f"Judge accepted the current evidence"
            + (f" (coverage {coverage_value:.2f})." if coverage_value is not None else ".")
        )
    elif stop:
        verdict = "stop"
        summary = stop_reason or "Judge stopped further deepening because additional retrieval was unlikely to help."
    else:
        verdict = "continue"
        pieces = []
        if coverage_value is not None:
            pieces.append(f"coverage {coverage_value:.2f}")
        if missing:
            pieces.append("missing: " + "; ".join(missing[:3]))
        if next_tools:
            pieces.append("next: " + ", ".join(next_tools[:4]))
        summary = "Judge requested another retrieval pass"
        if pieces:
            summary += " (" + " | ".join(pieces) + ")"
        summary += "."

    return {
        "type": "judge",
        "verdict": verdict,
        "coverage_score": coverage_value,
        "missing_aspects": missing,
        "next_tools": next_tools,
        "stop_reason": stop_reason,
        "summary": summary,
    }


def _stream_text_chunks(text: str, chunk_size: int = 180):
    payload = str(text or "")
    if not payload:
        return
    for idx in range(0, len(payload), chunk_size):
        yield payload[idx: idx + chunk_size]


def _iter_orchestrate_retrieval(
    question: str,
    rag_context: str,
    rag_evidence: str,
    workflow: dict,
):
    _, _, _, _, max_chars = _get_tool_router_config()
    cache = {}
    signals = _fresh_tool_signals()
    tool_trace = []
    rounds = []
    max_rounds = int(workflow.get("max_retrieval_rounds") or 1)
    max_rounds = max(1, max_rounds)
    max_total_steps = int(workflow.get("max_total_tool_steps") or 1)
    max_total_steps = max(1, max_total_steps)
    per_round_steps = int(workflow.get("max_tool_steps_per_round") or 1)
    per_round_steps = max(1, per_round_steps)
    judge_threshold = float(workflow.get("retrieval_judge_threshold") or 0.8)
    workflow_enabled = bool(workflow.get("workflow_enable", True))
    judge_enabled = bool(workflow.get("retrieval_judge_enable", True)) and workflow_enabled and max_rounds > 1
    current_context = str(rag_context or "").strip()
    current_evidence = str(rag_evidence or "").strip()
    next_plan = None
    last_plan_sig = ""
    stop_reason = "workflow_disabled"

    for round_number in range(1, max_rounds + 1):
        total_used = len(tool_trace)
        budget_left = max_total_steps - total_used
        if budget_left <= 0:
            stop_reason = "max_total_tool_steps_reached"
            yield {
                "type": "status",
                "status": "Retrieval limit reached",
                "detail": "The workflow reached the configured total tool-step limit and will answer with the current evidence.",
            }
            break
        round_budget = min(per_round_steps, budget_left)
        yield {
            "type": "status",
            "status": "Searching ENSURE data" if round_number == 1 else "Deepening evidence",
            "detail": f"Round {round_number} of {max_rounds}: retrieving database, document, and literature evidence.",
        }

        round_cache_before = len(cache)
        round_trace_before = len(tool_trace)
        if next_plan is None:
            plan = _augment_plan_with_heuristics(
                _plan_tools(question, current_context or rag_context, round_budget),
                question,
                round_budget,
            )
        else:
            plan = list(next_plan)
        plan = _filter_tool_calls_for_workflow(plan, workflow, round_budget)

        _execute_tool_plan_with_state(plan, cache, signals, max_chars, trace_sink=tool_trace)
        _evidence_gate(question, signals, cache, len(tool_trace) - round_trace_before, round_budget, max_chars, trace_sink=tool_trace)

        round_trace = tool_trace[round_trace_before:]
        for trace in round_trace:
            yield {
                "type": "tool",
                "tool": _sanitize_outbound_tool_text(trace.get("tool") or "tool") or "tool",
                "summary": _sanitize_outbound_tool_text(trace.get("summary") or ""),
            }

        current_context, current_evidence, _, _ = _compose_cached_context_and_evidence(
            rag_context,
            rag_evidence,
            cache,
            max_chars,
        )
        new_cache_keys = len(cache) - round_cache_before
        rounds.append(
            {
                "round": round_number,
                "plan": plan,
                "new_cache_keys": new_cache_keys,
                "new_tool_steps": len(round_trace),
            }
        )

        if not workflow_enabled:
            stop_reason = "workflow_disabled"
            break
        if round_number >= max_rounds:
            stop_reason = "max_rounds_reached"
            break
        if round_number > 1 and workflow.get("stop_on_no_new_evidence", True) and new_cache_keys <= 0:
            stop_reason = "no_new_evidence"
            yield {
                "type": "status",
                "status": "Stopping retrieval",
                "detail": "The last retrieval pass did not add new evidence, so the assistant will finalize the answer now.",
            }
            break
        if not judge_enabled:
            stop_reason = "judge_disabled"
            break

        yield {
            "type": "status",
            "status": "Reviewing evidence",
            "detail": f"Round {round_number}: judging whether the current evidence is sufficient or needs another retrieval pass.",
        }
        judge = _judge_retrieval(question, current_context, current_evidence, workflow, trace=tool_trace)
        rounds[-1]["judge"] = judge
        yield _judge_event_payload(judge, judge_threshold)
        coverage_score = judge.get("coverage_score")
        enough = bool(judge.get("enough"))
        if coverage_score is not None:
            enough = enough or float(coverage_score) >= judge_threshold
        if enough:
            stop_reason = "judge_enough"
            yield {
                "type": "status",
                "status": "Evidence ready",
                "detail": "The retrieval judge determined that the current evidence is sufficient.",
            }
            break
        if judge.get("stop"):
            stop_reason = judge.get("stop_reason") or "judge_stop"
            yield {
                "type": "status",
                "status": "Stopping retrieval",
                "detail": str(
                    judge.get("stop_reason")
                    or "The retrieval judge stopped further deepening and will answer with the current evidence."
                ),
            }
            break

        next_plan = _filter_tool_calls_for_workflow(judge.get("tool_calls") or [], workflow, round_budget)
        if not next_plan:
            next_plan = _filter_tool_calls_for_workflow(
                _augment_plan_with_heuristics(_plan_tools(question, current_context, round_budget), question, round_budget),
                workflow,
                round_budget,
            )
        next_sig = _plan_signature(next_plan)
        if not next_plan:
            stop_reason = "judge_no_followup_plan"
            yield {
                "type": "status",
                "status": "Stopping retrieval",
                "detail": "No safe follow-up retrieval plan was produced, so the assistant will answer with the current evidence.",
            }
            break
        if workflow.get("stop_on_repeated_plan", True) and next_sig and next_sig == last_plan_sig:
            stop_reason = "repeated_plan"
            yield {
                "type": "status",
                "status": "Stopping retrieval",
                "detail": "The next retrieval plan repeated the previous one, so the assistant will finalize the answer now.",
            }
            break
        last_plan_sig = next_sig

    current_context, current_evidence, _, _ = _compose_cached_context_and_evidence(
        rag_context,
        rag_evidence,
        cache,
        max_chars,
    )
    return {
        "context": current_context,
        "evidence": current_evidence,
        "cache": cache,
        "signals": signals,
        "tool_trace": tool_trace,
        "rounds": rounds,
        "stop_reason": stop_reason,
    }


def _orchestrate_retrieval(
    question: str,
    rag_context: str,
    rag_evidence: str,
    workflow: dict,
    emit=None,
) -> dict:
    """Compatibility wrapper around the single retrieval-orchestration engine."""

    generator = _iter_orchestrate_retrieval(question, rag_context, rag_evidence, workflow)
    while True:
        try:
            event = next(generator)
        except StopIteration as stop:
            return stop.value or {}
        if callable(emit):
            emit(event)


def _count_table_rows(conn, table: str) -> int:
    sql = text(f"SELECT COUNT(*) FROM `{table}`")
    try:
        return int(conn.execute(sql).scalar() or 0)
    except Exception:
        return 0

def _rag_count(question: str):
    if not _is_count_question(question):
        return "", ""

    count_targets = _resolve_count_target_tables(question)
    if count_targets:
        counts = {}
        with db.engine.connect() as conn:
            for table in count_targets:
                counts[table] = _count_table_rows(conn, table)
        context_lines = [
            f"Exact live row count for `{table}` = {count}"
            for table, count in counts.items()
        ]
        evidence_lines = [
            f"Table `{table}` exact COUNT(*) = {count}"
            for table, count in counts.items()
        ]
        return (
            "Live counts from ENSURE database tables:\n" + "\n".join(context_lines),
            "\n".join(evidence_lines),
        )

    q = str(question or "").lower()
    targets = []
    include_natural = any(k in q for k in ["natural", "天然", "自然"])
    include_engineered = any(k in q for k in ["engineered", "工程", "人工", "设计"])
    include_nonsense = any(k in q for k in ["nonsense", "无义", "终止"])
    include_frameshift = any(k in q for k in ["frameshift", "移码"])

    if include_nonsense:
        targets.append("nonsense_sup_rna")
    if include_frameshift:
        targets.append("frameshift_sup_trna")
    if include_engineered:
        targets.append("Engineered_sup_tRNA")

    if include_natural and "nonsense_sup_rna" not in targets:
        targets.append("nonsense_sup_rna")
    if include_natural and "frameshift_sup_trna" not in targets:
        targets.append("frameshift_sup_trna")

    if ("sup-trna" in q or "sup trna" in q or "sup-tRNA".lower() in q) and not targets:
        targets = ["nonsense_sup_rna", "frameshift_sup_trna", "Engineered_sup_tRNA"]

    if not targets:
        return "", ""

    counts = {}
    with db.engine.connect() as conn:
        for table in targets:
            counts[table] = _count_table_rows(conn, table)

    context_lines = []
    evidence_lines = []

    if "nonsense_sup_rna" in counts or "frameshift_sup_trna" in counts:
        natural_total = counts.get("nonsense_sup_rna", 0) + counts.get("frameshift_sup_trna", 0)
        context_lines.append(f"Natural sup-tRNA total (nonsense + frameshift) = {natural_total}")
        evidence_lines.append(f"Natural sup-tRNA total = {natural_total} (nonsense_sup_rna + frameshift_sup_trna)")

    if "Engineered_sup_tRNA" in counts:
        context_lines.append(f"Engineered sup-tRNA total = {counts.get('Engineered_sup_tRNA', 0)}")
        evidence_lines.append(f"Table `Engineered_sup_tRNA` count = {counts.get('Engineered_sup_tRNA', 0)}")

    if len(counts) > 0:
        for table, count in counts.items():
            evidence_lines.append(f"Table `{table}` count = {count}")

    if not context_lines:
        return "", ""

    context = "Live counts from ENSURE database tables:\n" + "\n".join(context_lines)
    evidence = "\n".join(dict.fromkeys(evidence_lines))
    return context, evidence

def _parse_species_values(values: list):
    species = set()
    for val in values:
        if not val:
            continue
        raw = str(val)
        parts = re.split(r"[;,/|]|\\band\\b", raw, flags=re.IGNORECASE)
        for part in parts:
            name = part.strip()
            if not name:
                continue
            species.add(name)
    return sorted(species)

def _rag_species(question: str):
    if not re.search(r"物种|species", str(question or ""), flags=re.IGNORECASE):
        return "", ""
    if not re.search(r"natural|天然|sup-?trna|sup trna", str(question or ""), flags=re.IGNORECASE):
        return "", ""

    tables = ["nonsense_sup_rna", "frameshift_sup_trna"]
    max_items = int(current_app.config.get("RAG_SPECIES_MAX") or 30)
    all_species = set()
    evidence_lines = []

    with db.engine.connect() as conn:
        for table in tables:
            cols, col_names = _get_table_columns(table)
            if not col_names:
                continue
            col = _find_column(col_names, ["species", "organism"])
            if not col:
                continue
            sql = text(
                f"SELECT DISTINCT `{col}` FROM `{table}` "
                f"WHERE `{col}` IS NOT NULL AND `{col}` <> '' LIMIT 500"
            )
            try:
                rows = conn.execute(sql).fetchall()
            except Exception:
                continue
            values = [r[0] for r in rows]
            species = _parse_species_values(values)
            for s in species:
                all_species.add(s)
            sample = ", ".join(species[: min(len(species), max_items)])
            evidence_lines.append(f"Table `{table}` column `{col}` sample species: {sample}")

    if not all_species:
        return "", ""

    species_list = sorted(all_species)
    shown = species_list[: max_items]
    context = (
        "Species list for natural sup-tRNAs (sample):\n"
        + ", ".join(shown)
    )
    evidence = "\n".join(evidence_lines)
    return context, evidence

def _pick_row_fields(row, columns: list, max_fields: int, max_len: int):
    row_map = dict(row._mapping) if hasattr(row, "_mapping") else dict(row)
    priority = [
        "ENSURE_ID",
        "PMID",
        "PTC_gene",
        "PTC_codon",
        "aa_and_anticodon_of_sup-tRNA",
        "Species_source_of_origin_tRNA",
        "Reaction_system",
        "Reading_through_efficiency",
        "Species_source_of_PTC_gene",
        "aa_and_anticodon_of_origin_tRNA",
        "Gene",
        "GENE",
        "GENE_NAME",
        "Variant",
        "VARIANT",
        "Mutation",
        "MUTATION",
        "Disease",
        "DISEASE",
        "Cancer",
        "CANCER",
        "Organism",
        "ORGANISM",
        "Species",
        "SPECIES",
        "tRNA",
        "TRNA",
        "AA",
        "Amino",
    ]
    picked = []
    seen = set()

    for key in priority:
        for col in columns:
            if col in seen:
                continue
            if str(col).lower() == str(key).lower() and row_map.get(col) not in (None, ""):
                picked.append((col, row_map.get(col)))
                seen.add(col)
        if len(picked) >= max_fields:
            break

    if len(picked) < max_fields:
        for col in columns:
            if col in seen:
                continue
            val = row_map.get(col)
            if val in (None, ""):
                continue
            picked.append((col, val))
            seen.add(col)
            if len(picked) >= max_fields:
                break

    return [(k, _compact_value(v, max_len)) for k, v in picked]

def _rag_retrieve(question: str, include_status: bool = False):
    retrieval_status = {
        "status": "not_run",
        "degraded": False,
        "message": "",
        "deterministic_channels": [],
        "semantic": {},
    }

    def finish(context_value: str, evidence_value: str):
        if include_status:
            return context_value, evidence_value, retrieval_status
        return context_value, evidence_value

    if not current_app.config.get("RAG_ENABLE", True):
        retrieval_status.update(
            {
                "status": "rag_disabled",
                "degraded": True,
                "message": "RAG is disabled; only tool retrieval can provide evidence.",
            }
        )
        return finish("", "")

    count_context, count_evidence = _rag_count(question)
    paper_context, paper_evidence = _paper_meta_context(question)
    natural_context, natural_evidence = _natural_doc_context(question)
    species_context, species_evidence = _rag_species(question)
    semantic_context, semantic_evidence, semantic_status = _semantic_retrieve_with_status(question)
    retrieval_status["semantic"] = semantic_status
    retrieval_status["status"] = semantic_status.get("status") or "unknown"
    retrieval_status["degraded"] = bool(semantic_status.get("degraded"))
    retrieval_status["message"] = str(semantic_status.get("message") or "")
    search_text_raw = _normalize_query_text(question, 200)
    retrieval_status["deterministic_channels"] = [
        name
        for name, value in (
            ("exact_count", count_context),
            ("paper_metadata", paper_context),
            ("document_topic", natural_context),
            ("species_distinct", species_context),
            ("sql_fulltext", search_text_raw),
        )
        if value
    ]

    search_text = _expand_query_text(search_text_raw)
    if not search_text_raw:
        context_parts = [
            c for c in [
                paper_context,
                count_context,
                natural_context,
                species_context,
                semantic_context
            ] if c
        ]
        evidence_parts = [
            e for e in [
                paper_evidence,
                count_evidence,
                natural_evidence,
                species_evidence,
                semantic_evidence
            ] if e
        ]
        return finish("\n\n".join(context_parts), "\n".join(evidence_parts))

    rag_tables = current_app.config.get("RAG_TABLES") or ""
    if rag_tables:
        tables = [t.strip() for t in rag_tables.split(",") if t.strip()]
    else:
        tables = list(EXPORT_TABLES)

    max_results = int(current_app.config.get("RAG_MAX_RESULTS") or 6)
    per_table = int(current_app.config.get("RAG_PER_TABLE") or 2)
    max_len = int(current_app.config.get("RAG_MAX_FIELD_LEN") or 160)
    max_fields = 6

    ensure_ids = _extract_ensure_ids(search_text_raw)
    ensure_variants = _expand_ensure_ids(ensure_ids) if ensure_ids else []
    pmids = re.findall(r"\b\d{6,9}\b", search_text_raw)

    results = []
    context_lines = []

    with db.engine.connect() as conn:
        for table in tables:
            cols, col_names = _get_table_columns(table)
            if not col_names:
                continue

            search_column = ""
            search_values = None
            if ensure_variants:
                ensure_col = _find_column(col_names, ["ensure_id", "ensureid", "ensure"])
                if ensure_col:
                    search_column = ensure_col
                    search_values = ensure_variants
            if not search_column and pmids:
                pmid_col = _find_column(col_names, ["pmid", "pubmed"])
                if pmid_col:
                    search_column = pmid_col
                    search_values = pmids

            use_fulltext = True
            fulltext_cols = _get_fulltext_columns(table, "ft_all") if use_fulltext else []

            where_sql, params, used_fulltext = _build_search_filter(
                search_text,
                search_column,
                col_names,
                True,
                use_fulltext,
                fulltext_cols,
                search_values=search_values,
            )
            if not where_sql:
                continue

            order_sql = ""
            if used_fulltext and fulltext_cols:
                cols_sql = ", ".join(f"`{c}`" for c in fulltext_cols)
                order_sql = f" ORDER BY MATCH({cols_sql}) AGAINST (:ft IN BOOLEAN MODE) DESC"

            limit = max(1, per_table)
            sql = text(f"SELECT * FROM `{table}` {where_sql}{order_sql} LIMIT {limit}")
            try:
                rows = conn.execute(sql, params).fetchall()
            except Exception:
                continue

            for row in rows:
                fields = _pick_row_fields(row, col_names, max_fields, max_len)
                if not fields:
                    continue
                results.append({"table": table, "fields": fields})
                context_lines.append(
                    f"[{len(results)}] table: {table}; "
                    + "; ".join(f"{k}: {v}" for k, v in fields)
                )
                if len(results) >= max_results:
                    break
            if len(results) >= max_results:
                break

    if not results:
        context_parts = [
            c for c in [
                paper_context,
                count_context,
                natural_context,
                species_context,
                semantic_context
            ] if c
        ]
        evidence_parts = [
            e for e in [
                paper_evidence,
                count_evidence,
                natural_evidence,
                species_evidence,
                semantic_evidence
            ] if e
        ]
        return finish("\n\n".join(context_parts), "\n".join(evidence_parts))

    context = "Retrieved records (may be partial):\n" + "\n".join(context_lines)
    evidence_lines = [
        f"{idx}. Table `{item['table']}` — "
        + "; ".join(f"{k}: {v}" for k, v in item["fields"])
        for idx, item in enumerate(results, 1)
    ]
    evidence = "\n".join(evidence_lines)

    merged_contexts = [
        c for c in [
            paper_context,
            count_context,
            natural_context,
            species_context,
            semantic_context,
            context
        ] if c
    ]
    merged_evidence = [
        e for e in [
            paper_evidence,
            count_evidence,
            natural_evidence,
            species_evidence,
            semantic_evidence,
            evidence
        ] if e
    ]
    context = "\n\n".join(merged_contexts)
    evidence = "\n".join(merged_evidence)
    return finish(context, evidence)


def _rag_retrieve_for_request(question: str):
    """Call the current RAG implementation while preserving test/mocking seams."""

    try:
        supports_status = "include_status" in inspect.signature(_rag_retrieve).parameters
    except (TypeError, ValueError):
        supports_status = False
    if supports_status:
        result = _rag_retrieve(question, include_status=True)
        if isinstance(result, tuple) and len(result) == 3:
            return result
    context, evidence = _rag_retrieve(question)
    _, _, semantic_status = _semantic_retrieve_with_status(question)
    return (
        context,
        evidence,
        {
            "status": semantic_status.get("status") or "unknown",
            "degraded": bool(semantic_status.get("degraded")),
            "message": str(semantic_status.get("message") or ""),
            "deterministic_channels": ["legacy_rag"],
            "semantic": semantic_status,
        },
    )

# ---------------------- 通用工具 ----------------------

def _get_table_columns(table: str):
    insp = db.inspect(db.engine)
    if table not in insp.get_table_names():
        return None, None
    cols = insp.get_columns(table)  # [{'name':..., 'type':...}, ...]
    col_names = [c["name"] for c in cols]
    return cols, col_names

def _get_export_cache_dir() -> str:
    cache_dir = current_app.config.get("EXPORT_CACHE_DIR")
    if not cache_dir:
        cache_dir = os.path.join(os.path.dirname(__file__), "cache", "exports")
    return cache_dir

def _normalize_minio_endpoint(endpoint: str) -> str:
    if not endpoint:
        return ""
    return (
        endpoint.replace("https://", "")
        .replace("http://", "")
        .rstrip("/")
    )

def _get_minio_client():
    endpoint = current_app.config.get("MINIO_ENDPOINT") or ""
    access_key = current_app.config.get("MINIO_ACCESS_KEY") or ""
    secret_key = current_app.config.get("MINIO_SECRET_KEY") or ""
    if not (endpoint and access_key and secret_key):
        return None
    try:
        from minio import Minio
    except Exception as exc:  # pragma: no cover - environment-specific
        raise RuntimeError("minio package is not installed") from exc
    secure = current_app.config.get("MINIO_SECURE")
    if secure is None:
        secure = str(endpoint).startswith("https://")
    endpoint = _normalize_minio_endpoint(endpoint)
    return Minio(endpoint, access_key=access_key, secret_key=secret_key, secure=secure)

def _minio_object_key(table: str, fmt: str, signature: str) -> str:
    prefix = current_app.config.get("MINIO_EXPORT_PREFIX") or "exports"
    prefix = prefix.strip("/")
    return f"{prefix}/{table}/{table}_{fmt}_{signature}.{fmt}"

def _get_minio_public_base() -> str:
    base = str(current_app.config.get("MINIO_PUBLIC_BASE") or "").strip()
    if not base:
        return "/media/ensure"
    parsed = urlsplit(base)
    if parsed.scheme or parsed.netloc:
        current_app.logger.error(
            "MINIO_PUBLIC_BASE must be same-origin; using /media/ensure"
        )
        return "/media/ensure"
    return f"/{base.strip('/')}"

def _minio_public_url(key: str) -> str:
    base = _get_minio_public_base()
    normalized_key = str(key or "").strip().lstrip("/")
    if not base or not normalized_key:
        return ""
    return f"{base}/{quote(normalized_key, safe='/')}"


_MEDIA_FORMAT_INFO = {
    "PNG": (".png", "image/png"),
    "JPEG": (".jpg", "image/jpeg"),
    "WEBP": (".webp", "image/webp"),
    "GIF": (".gif", "image/gif"),
}


def _safe_media_source_type(value: str) -> str:
    source_type = re.sub(r"[^a-z0-9_-]+", "-", str(value or "").strip().lower()).strip("-")
    return source_type or "library"


def _minio_media_object_key(source_type: str, sha256_hex: str, file_ext: str) -> str:
    prefix = str(current_app.config.get("MINIO_MEDIA_PREFIX") or "media").strip("/")
    now = datetime.utcnow()
    return f"{prefix}/{_safe_media_source_type(source_type)}/{now:%Y/%m}/{sha256_hex}{file_ext}"


def _serialize_media_asset(asset: MediaAsset) -> dict:
    return {
        "id": int(asset.id),
        "bucket": str(asset.bucket or ""),
        "object_key": str(asset.object_key or ""),
        "public_url": str(asset.public_url or ""),
        "mime_type": str(asset.mime_type or ""),
        "file_ext": str(asset.file_ext or ""),
        "size_bytes": int(asset.size_bytes or 0),
        "width": int(asset.width or 0) if asset.width else None,
        "height": int(asset.height or 0) if asset.height else None,
        "sha256": str(asset.sha256 or ""),
        "title": str(asset.title or ""),
        "alt_text": str(asset.alt_text or ""),
        "original_filename": str(asset.original_filename or ""),
        "source_type": str(asset.source_type or "library"),
        "created_by": int(asset.created_by or 0) if asset.created_by else None,
        "created_by_username": str(asset.created_by_username or ""),
        "created_at": asset.created_at.isoformat() if asset.created_at else None,
        "markdown": f"![{str(asset.alt_text or asset.title or '').strip()}]({str(asset.public_url or '').strip()})",
    }


_MEDIA_BINDING_TYPES = {
    "table_field",
    "table_record_slot",
    "doc_image",
    "site_asset",
    "manual_attachment",
}


def _safe_media_binding_type(value: str) -> str:
    binding_type = str(value or "").strip().lower()
    if binding_type in _MEDIA_BINDING_TYPES:
        return binding_type
    return "manual_attachment"


def _clean_media_binding_value(value, limit: int = 255) -> str:
    return str(value or "").strip()[:limit]


def _media_binding_key(
    binding_type: str,
    resource_name: str,
    field_name: str = "",
    record_key: str = "",
    slot_key: str = "",
) -> str:
    raw = "|".join(
        [
            str(binding_type or "").strip(),
            str(resource_name or "").strip(),
            str(field_name or "").strip(),
            str(record_key or "").strip(),
            str(slot_key or "").strip(),
        ]
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


_DOC_MARKDOWN_IMAGE_RE = re.compile(
    r'!\[(?P<alt>[^\]]*)\]\(\s*(?P<src>[^)\s]+)(?:\s+"(?P<title>[^"]*)")?\s*\)'
)


def _json_object(value) -> dict:
    if isinstance(value, dict):
        return value
    try:
        parsed = json.loads(str(value or "").strip() or "{}")
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_markdown_image_refs(markdown: str) -> list[dict]:
    refs: list[dict] = []
    for index, match in enumerate(_DOC_MARKDOWN_IMAGE_RE.finditer(str(markdown or ""))):
        refs.append(
            {
                "index": int(index),
                "raw": str(match.group(0) or ""),
                "alt": str(match.group("alt") or ""),
                "src": str(match.group("src") or "").strip(),
                "title": str(match.group("title") or ""),
                "start": int(match.start()),
                "end": int(match.end()),
            }
        )
    return refs


def _find_media_asset_for_doc_src(src: str) -> MediaAsset | None:
    normalized = str(src or "").strip()
    if not normalized:
        return None
    asset = MediaAsset.query.filter_by(public_url=normalized).order_by(MediaAsset.id.desc()).first()
    if asset:
        return asset
    parsed = urlsplit(normalized)
    path = unquote(parsed.path or "")
    object_key = ""
    public_base = _get_minio_public_base()
    for prefix in (
        f"{public_base.rstrip('/')}/",
        "/media/ensure/",
        "/ensure/",
    ):
        if path.startswith(prefix):
            object_key = path[len(prefix) :]
            break
    if object_key:
        asset = MediaAsset.query.filter_by(object_key=object_key).order_by(MediaAsset.id.desc()).first()
        if asset:
            return asset
    return None


def _clear_doc_image_bindings(filename: str) -> None:
    resource_name = _clean_media_binding_value(filename, 255)
    if not resource_name:
        return
    existing = MediaBinding.query.filter_by(binding_type="doc_image", resource_name=resource_name).all()
    for binding in existing:
        db.session.delete(binding)


def _sync_doc_image_bindings(filename: str, markdown: str, actor=None) -> list[dict]:
    resource_name = _clean_media_binding_value(filename, 255)
    if not resource_name:
        return []
    refs = _extract_markdown_image_refs(markdown)
    try:
        _clear_doc_image_bindings(resource_name)
        db.session.flush()
        created: list[MediaBinding] = []
        for ref in refs:
            asset = _find_media_asset_for_doc_src(ref.get("src") or "")
            if not asset:
                continue
            slot_key = f"image_{int(ref.get('index') or 0) + 1:03d}"
            extra = {
                "src": str(ref.get("src") or ""),
                "alt": str(ref.get("alt") or ""),
                "title": str(ref.get("title") or ""),
            }
            binding = MediaBinding(
                asset_id=int(asset.id),
                binding_type="doc_image",
                binding_key=_media_binding_key("doc_image", resource_name, "", "", slot_key),
                resource_name=resource_name,
                slot_key=slot_key,
                extra_json=json.dumps(extra, ensure_ascii=False),
                created_by=int(actor.id) if actor else None,
                created_by_username=str(actor.username) if actor else "",
            )
            db.session.add(binding)
            created.append(binding)
        db.session.commit()
        return [_serialize_media_binding(binding) for binding in created]
    except Exception:
        db.session.rollback()
        raise


def _serialize_media_binding(binding: MediaBinding) -> dict:
    return {
        "id": int(binding.id),
        "asset_id": int(binding.asset_id),
        "binding_type": str(binding.binding_type or ""),
        "resource_name": str(binding.resource_name or ""),
        "field_name": str(binding.field_name or ""),
        "record_key": str(binding.record_key or ""),
        "slot_key": str(binding.slot_key or ""),
        "extra": _json_object(binding.extra_json),
        "created_by": int(binding.created_by or 0) if binding.created_by else None,
        "created_by_username": str(binding.created_by_username or ""),
        "created_at": binding.created_at.isoformat() if binding.created_at else None,
    }


def _reference_payload(
    ref_type: str,
    resource: str,
    *,
    field_name: str = "",
    record_key: str = "",
    slot_key: str = "",
    source: str = "binding",
    binding_id: int | None = None,
    created_at: str | None = None,
) -> dict:
    return {
        "type": str(ref_type or "").strip(),
        "resource": str(resource or "").strip(),
        "field_name": str(field_name or "").strip(),
        "record_key": str(record_key or "").strip(),
        "slot_key": str(slot_key or "").strip(),
        "source": str(source or "").strip(),
        "binding_id": int(binding_id) if binding_id else None,
        "created_at": created_at,
    }


def _read_uploaded_media_image(file_storage):
    if file_storage is None:
        raise ValueError("file is required")
    max_bytes = int(current_app.config.get("MEDIA_UPLOAD_MAX_BYTES") or 0) or (10 * 1024 * 1024)
    original_name = secure_filename(str(getattr(file_storage, "filename", "") or "").strip())
    if not original_name:
        raise ValueError("filename is required")
    payload = file_storage.read()
    if not payload:
        raise ValueError("uploaded file is empty")
    if len(payload) > max_bytes:
        raise ValueError(f"file exceeds {max_bytes // (1024 * 1024)} MB limit")
    try:
        with Image.open(io.BytesIO(payload)) as image:
            image.load()
            fmt = str(image.format or "").upper()
            width, height = image.size
    except Exception as exc:
        raise ValueError("only PNG/JPG/WEBP/GIF images are supported") from exc
    if fmt not in _MEDIA_FORMAT_INFO:
        raise ValueError("only PNG/JPG/WEBP/GIF images are supported")
    file_ext, mime_type = _MEDIA_FORMAT_INFO[fmt]
    guessed_mime = str(getattr(file_storage, "mimetype", "") or "").strip().lower()
    if guessed_mime and guessed_mime not in {mime_type, "image/jpg"}:
        raise ValueError("uploaded image type does not match file content")
    guessed_ext = (Path(original_name).suffix or "").lower()
    if guessed_ext and guessed_ext not in {file_ext, ".jpeg" if file_ext == ".jpg" else file_ext}:
        raise ValueError("uploaded image extension does not match file content")
    return {
        "payload": payload,
        "size_bytes": len(payload),
        "width": int(width or 0),
        "height": int(height or 0),
        "mime_type": mime_type,
        "file_ext": file_ext,
        "original_filename": original_name,
        "sha256": hashlib.sha256(payload).hexdigest(),
    }


def _media_asset_query():
    return MediaAsset.query.order_by(MediaAsset.created_at.desc(), MediaAsset.id.desc())


def _safe_media_binding_status(value: str) -> str:
    status = str(value or "").strip().lower()
    if status in {"all", "bound", "unbound"}:
        return status
    return ""


def _filter_media_query_by_binding_status(query, binding_status: str):
    status = _safe_media_binding_status(binding_status)
    if not status or status == "all":
        return query
    bound_asset_ids = db.session.query(MediaBinding.asset_id).distinct()
    if status == "bound":
        return query.filter(MediaAsset.id.in_(bound_asset_ids))
    return query.filter(~MediaAsset.id.in_(bound_asset_ids))


def _binding_counts_for_asset_ids(asset_ids: list[int]) -> dict[int, int]:
    normalized_ids = []
    for asset_id in asset_ids or []:
        try:
            normalized_ids.append(int(asset_id))
        except Exception:
            continue
    if not normalized_ids:
        return {}
    rows = (
        db.session.query(MediaBinding.asset_id, db.func.count(MediaBinding.id))
        .filter(MediaBinding.asset_id.in_(normalized_ids))
        .group_by(MediaBinding.asset_id)
        .all()
    )
    return {
        int(asset_id): int(binding_count or 0)
        for asset_id, binding_count in rows
        if asset_id is not None
    }


def _find_media_asset_references(asset: MediaAsset) -> list[dict]:
    references: list[dict] = []
    seen: set[tuple] = set()

    def add_reference(payload: dict):
        key = (
            str(payload.get("type") or ""),
            str(payload.get("resource") or ""),
            str(payload.get("field_name") or ""),
            str(payload.get("record_key") or ""),
            str(payload.get("slot_key") or ""),
            str(payload.get("source") or ""),
        )
        if key in seen:
            return
        seen.add(key)
        references.append(payload)

    binding_rows = (
        MediaBinding.query.filter_by(asset_id=int(asset.id))
        .order_by(MediaBinding.created_at.desc(), MediaBinding.id.desc())
        .all()
    )
    for binding in binding_rows:
        add_reference(
            _reference_payload(
                str(binding.binding_type or ""),
                str(binding.resource_name or ""),
                field_name=str(binding.field_name or ""),
                record_key=str(binding.record_key or ""),
                slot_key=str(binding.slot_key or ""),
                source="binding",
                binding_id=int(binding.id),
                created_at=binding.created_at.isoformat() if binding.created_at else None,
            )
        )

    public_url = str(asset.public_url or "").strip()
    object_key = str(asset.object_key or "").strip()
    asset_id = int(asset.id or 0)

    site_slots = _json_object(get_setting("site_asset_slots_json", "{}"))
    for slot_key, payload in site_slots.items():
        if not isinstance(payload, dict):
            continue
        slot_asset_id = payload.get("asset_id")
        slot_url = str(payload.get("public_url") or "").strip()
        slot_key_value = str(payload.get("object_key") or "").strip()
        if (
            (slot_asset_id and int(slot_asset_id) == asset_id)
            or (public_url and slot_url == public_url)
            or (object_key and slot_key_value == object_key)
        ):
            add_reference(
                _reference_payload(
                    "site_asset",
                    "site_asset_slots_json",
                    slot_key=str(slot_key or ""),
                    source="settings",
                )
            )

    if not public_url and not object_key:
        return references

    for doc in _admin_list_docs():
        try:
            path = _admin_doc_allowed(doc.get("filename") or "")
            with open(path, "r", encoding="utf-8") as handle:
                content = handle.read()
            if (public_url and public_url in content) or (object_key and object_key in content):
                add_reference(
                    _reference_payload(
                        "doc_image",
                        str(doc.get("filename") or ""),
                        source="scan",
                    )
                )
        except Exception:
            continue

    scan_tables = _admin_all_tables(include_internal=False)
    for table_name in scan_tables:
        cols, _ = _get_table_columns(table_name)
        if not cols:
            continue
        text_columns = [
            str(column.get("name"))
            for column in cols
            if any(token in str(column.get("type") or "").lower() for token in ("char", "text", "json"))
        ]
        if not text_columns:
            continue
        clauses = []
        params = {}
        idx = 0
        for column_name in text_columns:
            if public_url:
                params[f"u{idx}"] = f"%{public_url}%"
                clauses.append(f"CAST(`{column_name}` AS CHAR) LIKE :u{idx}")
                idx += 1
            if object_key:
                params[f"k{idx}"] = f"%{object_key}%"
                clauses.append(f"CAST(`{column_name}` AS CHAR) LIKE :k{idx}")
                idx += 1
        if not clauses:
            continue
        sql = text(f"SELECT 1 FROM `{table_name}` WHERE {' OR '.join(clauses)} LIMIT 1")
        try:
            with db.engine.connect() as conn:
                hit = conn.execute(sql, params).first()
            if hit:
                add_reference(
                    _reference_payload(
                        "table_field",
                        table_name,
                        source="scan",
                    )
                )
        except Exception:
            continue

    references.sort(
        key=lambda item: (
            str(item.get("source") or ""),
            str(item.get("type") or ""),
            str(item.get("resource") or ""),
            str(item.get("field_name") or ""),
            str(item.get("record_key") or ""),
            str(item.get("slot_key") or ""),
        )
    )
    return references


_LEGACY_PICTUREID_FIELD = "pictureid"
_LEGACY_PICTUREID_SOURCE_TYPE = "legacy_pictureid"
_LEGACY_PICTUREID_CAPTION_COLUMNS = (
    "Notes",
    "notes",
    "Caption",
    "caption",
    "Title",
    "title",
    "Description",
    "description",
    "Name",
    "name",
)


def _legacy_pictureid_safe_value(value) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value or "").strip()).strip("-")
    return cleaned[:255]


def _legacy_pictureid_asset_object_key(pictureid: str) -> str:
    return f"picture/{pictureid}.png"


def _legacy_pictureid_caption(row: dict) -> str:
    if not isinstance(row, dict):
        return ""
    for column in _LEGACY_PICTUREID_CAPTION_COLUMNS:
        value = str(row.get(column) or "").strip()
        if value:
            return value[:255]
    return ""


def _legacy_pictureid_row_summary(table: str, row: dict, col_names: list[str]) -> dict | None:
    pictureid_raw = str(row.get(_LEGACY_PICTUREID_FIELD) or "").strip()
    pictureid = _legacy_pictureid_safe_value(pictureid_raw)
    if not pictureid:
        return None
    record_key, match_columns = _admin_build_record_key(table, row, col_names)
    caption = _legacy_pictureid_caption(row)
    object_key = _legacy_pictureid_asset_object_key(pictureid)
    public_url = _minio_public_url(object_key)
    return {
        "pictureid": pictureid_raw,
        "pictureid_normalized": pictureid,
        "record_key": record_key,
        "match_columns": match_columns,
        "caption": caption,
        "object_key": object_key,
        "public_url": public_url,
        "source_field": _LEGACY_PICTUREID_FIELD,
    }


def _legacy_pictureid_sync_asset(summary: dict, actor=None) -> MediaAsset | None:
    pictureid = str((summary or {}).get("pictureid_normalized") or "").strip()
    object_key = str((summary or {}).get("object_key") or "").strip()
    public_url = str((summary or {}).get("public_url") or "").strip()
    caption = str((summary or {}).get("caption") or "").strip()
    table = str((summary or {}).get("table") or "").strip()
    if not pictureid or not object_key or not public_url:
        return None

    asset = (
        MediaAsset.query.filter_by(object_key=object_key)
        .order_by(MediaAsset.id.desc())
        .first()
    )
    if asset:
        return asset

    bucket = str(current_app.config.get("MINIO_BUCKET") or "").strip()
    if not bucket:
        return None

    actor = actor or current_admin()
    asset = MediaAsset(
        bucket=bucket,
        object_key=object_key,
        public_url=public_url,
        mime_type="image/png",
        file_ext=".png",
        size_bytes=0,
        title=caption or f"{_admin_display_name(table)} {pictureid}",
        alt_text=caption,
        original_filename=f"{pictureid}.png",
        source_type=_LEGACY_PICTUREID_SOURCE_TYPE,
        created_by=int(actor.id) if actor else None,
        created_by_username=str(actor.username) if actor else "",
    )
    db.session.add(asset)
    db.session.flush()
    return asset


def _sync_legacy_pictureid_field_binding(table: str, row: dict, col_names: list[str], actor=None) -> None:
    if _LEGACY_PICTUREID_FIELD not in set(col_names or []):
        return
    if not isinstance(row, dict) or not row:
        return

    try:
        summary = _legacy_pictureid_row_summary(table, row, col_names)
        record_key, _ = _admin_build_record_key(table, row, col_names)
        if not record_key:
            return

        existing_bindings = (
            MediaBinding.query.filter_by(
                binding_type="table_field",
                resource_name=table,
                field_name=_LEGACY_PICTUREID_FIELD,
                record_key=record_key,
                slot_key="",
            )
            .order_by(MediaBinding.id.asc())
            .all()
        )

        if not summary:
            if existing_bindings:
                for binding in existing_bindings:
                    db.session.delete(binding)
                db.session.commit()
            return

        asset = _legacy_pictureid_sync_asset(summary, actor=actor)
        if asset is None:
            return

        asset_id = int(getattr(asset, "id", 0) or 0)
        if asset_id <= 0:
            return

        target_binding = None
        stale_bindings: list[MediaBinding] = []
        for binding in existing_bindings:
            if int(getattr(binding, "asset_id", 0) or 0) == asset_id and target_binding is None:
                target_binding = binding
            else:
                stale_bindings.append(binding)

        extra_payload = json.dumps(
            {
                "legacy_pictureid": str(summary.get("pictureid") or ""),
                "legacy_url": str(summary.get("public_url") or ""),
                "source_field": _LEGACY_PICTUREID_FIELD,
                "caption": str(summary.get("caption") or ""),
            },
            ensure_ascii=False,
        )

        actor = actor or current_admin()
        if target_binding is None:
            target_binding = MediaBinding(
                asset_id=asset_id,
                binding_type="table_field",
                binding_key=_media_binding_key("table_field", table, _LEGACY_PICTUREID_FIELD, record_key, ""),
                resource_name=table,
                field_name=_LEGACY_PICTUREID_FIELD,
                record_key=record_key,
                slot_key="",
                extra_json=extra_payload,
                created_by=int(actor.id) if actor else None,
                created_by_username=str(actor.username) if actor else "",
            )
            db.session.add(target_binding)
        else:
            target_binding.extra_json = extra_payload

        for binding in stale_bindings:
            db.session.delete(binding)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Failed to sync legacy pictureid media binding for %s", table)


def _clear_record_media_bindings(table: str, row: dict, col_names: list[str]) -> None:
    if not isinstance(row, dict) or not row:
        return

    try:
        record_key, _ = _admin_build_record_key(table, row, col_names)
        if not record_key:
            return

        binding_rows = (
            MediaBinding.query.filter_by(
                resource_name=table,
                record_key=record_key,
            )
            .order_by(MediaBinding.id.asc())
            .all()
        )
        if not binding_rows:
            return

        removed = False
        for binding in binding_rows:
            binding_type = str(getattr(binding, "binding_type", "") or "").strip()
            if binding_type not in {"table_field", "table_record_slot"}:
                continue
            db.session.delete(binding)
            removed = True
        if removed:
            db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Failed to clear media bindings for %s", table)

def _minio_stream_response(client, bucket: str, key: str, table: str, fmt: str):
    obj = client.get_object(bucket, key)

    def generate():
        try:
            for data in obj.stream(32 * 1024):
                yield data
        finally:
            obj.close()
            obj.release_conn()

    mimetype = (
        "text/csv; charset=utf-8"
        if fmt == "csv"
        else "text/tab-separated-values; charset=utf-8"
    )
    headers = {
        "Content-Disposition": f'attachment; filename="{table}.{fmt}"'
    }
    return Response(stream_with_context(generate()), mimetype=mimetype, headers=headers)

def _minio_object_status(client, bucket: str, key: str):
    try:
        client.stat_object(bucket, key)
        return True, None
    except Exception as exc:
        try:
            from minio.error import S3Error
            if isinstance(exc, S3Error):
                if exc.code in ("NoSuchKey", "NoSuchObject", "NoSuchBucket"):
                    return False, None
        except Exception:
            pass
        return False, str(exc)


_MEDIA_BYTE_RANGE_RE = re.compile(r"^bytes=(\d*)-(\d*)$")


def _minio_error_code(exc: Exception) -> str:
    try:
        from minio.error import S3Error

        if isinstance(exc, S3Error):
            return str(exc.code or "")
    except Exception:
        pass
    return ""


def _safe_public_media_key(value: str) -> str:
    key = str(value or "").strip().lstrip("/")
    if not key or "\x00" in key or "\\" in key:
        return ""
    if any(part in {".", ".."} for part in key.split("/")):
        return ""
    return key


def _parse_byte_range(range_header: str, size: int) -> tuple[int, int] | None:
    value = str(range_header or "").strip()
    if not value:
        return None
    match = _MEDIA_BYTE_RANGE_RE.fullmatch(value)
    if not match or int(size or 0) <= 0:
        raise ValueError("unsupported byte range")

    start_text, end_text = match.groups()
    if not start_text and not end_text:
        raise ValueError("empty byte range")

    if start_text:
        start = int(start_text)
        if start >= size:
            raise ValueError("byte range starts after object")
        end = min(int(end_text), size - 1) if end_text else size - 1
        if end < start:
            raise ValueError("byte range end precedes start")
        return start, end

    suffix_length = int(end_text)
    if suffix_length <= 0:
        raise ValueError("invalid suffix byte range")
    return max(size - suffix_length, 0), size - 1


def _etag_matches(if_none_match: str, etag: str) -> bool:
    expected = str(etag or "").strip()
    if not expected:
        return False
    normalized_expected = expected.removeprefix("W/")
    for candidate in str(if_none_match or "").split(","):
        normalized_candidate = candidate.strip()
        if normalized_candidate == "*":
            return True
        if normalized_candidate.removeprefix("W/") == normalized_expected:
            return True
    return False


def _public_media_content_type(key: str, value) -> str:
    content_type = str(value or "").strip()
    if content_type and content_type.lower() != "application/octet-stream":
        return content_type
    guessed, _ = mimetypes.guess_type(key)
    return guessed or "application/octet-stream"


@bp.route("/media/ensure/<path:object_key>", methods=["GET", "HEAD"])
def public_ensure_media(object_key: str):
    key = _safe_public_media_key(object_key)
    if not key:
        return Response("Not found", status=404, content_type="text/plain; charset=utf-8")

    bucket = str(current_app.config.get("MINIO_BUCKET") or "").strip()
    client = _get_minio_client()
    if not bucket or not client:
        current_app.logger.error("MinIO media proxy is not configured")
        return Response(
            "Media storage unavailable",
            status=503,
            content_type="text/plain; charset=utf-8",
        )

    try:
        stat = client.stat_object(bucket, key)
    except Exception as exc:
        if _minio_error_code(exc) in ("NoSuchKey", "NoSuchObject", "NoSuchBucket"):
            return Response("Not found", status=404, content_type="text/plain; charset=utf-8")
        current_app.logger.exception("Failed to stat MinIO media object %s", key)
        return Response(
            "Media storage unavailable",
            status=503,
            content_type="text/plain; charset=utf-8",
        )

    size = max(int(getattr(stat, "size", 0) or 0), 0)
    content_type = _public_media_content_type(
        key,
        getattr(stat, "content_type", ""),
    )
    etag = str(getattr(stat, "etag", "") or "").strip()
    if etag and not etag.startswith('"'):
        etag = f'"{etag}"'
    last_modified = getattr(stat, "last_modified", None)

    headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "public, max-age=3600",
        "Content-Type": content_type,
        "X-Content-Type-Options": "nosniff",
    }
    if etag:
        headers["ETag"] = etag
    if last_modified:
        headers["Last-Modified"] = http_date(last_modified.timestamp())

    if _etag_matches(request.headers.get("If-None-Match", ""), etag):
        headers.pop("Content-Type", None)
        return Response(status=304, headers=headers)

    range_header = request.headers.get("Range", "")
    if_range = request.headers.get("If-Range", "").strip()
    if if_range and if_range not in {etag, headers.get("Last-Modified", "")}:
        range_header = ""

    try:
        byte_range = _parse_byte_range(range_header, size)
    except ValueError:
        headers["Content-Range"] = f"bytes */{size}"
        return Response(status=416, headers=headers)

    if byte_range:
        start, end = byte_range
        length = end - start + 1
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(length)
        status = 206
    else:
        start = 0
        length = size
        headers["Content-Length"] = str(size)
        status = 200

    if request.method == "HEAD":
        return Response(status=status, headers=headers)

    try:
        obj = client.get_object(bucket, key, offset=start, length=length)
    except Exception as exc:
        if _minio_error_code(exc) in ("NoSuchKey", "NoSuchObject", "NoSuchBucket"):
            return Response("Not found", status=404, content_type="text/plain; charset=utf-8")
        current_app.logger.exception("Failed to open MinIO media object %s", key)
        return Response(
            "Media storage unavailable",
            status=503,
            content_type="text/plain; charset=utf-8",
        )

    def generate():
        try:
            for data in obj.stream(64 * 1024):
                yield data
        finally:
            obj.close()
            obj.release_conn()

    return Response(stream_with_context(generate()), status=status, headers=headers)


def _get_table_signature(table: str) -> str:
    with db.engine.connect() as conn:
        try:
            meta = conn.execute(
                text("SELECT updated_at FROM table_meta WHERE table_name = :table"),
                {"table": table},
            ).fetchone()
            if meta and meta[0]:
                return hashlib.sha1(
                    f"{table}|{meta[0]}".encode("utf-8")
                ).hexdigest()
        except Exception:
            pass

        db_name = db.engine.url.database
        sql = text(
            "SELECT UPDATE_TIME, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH "
            "FROM information_schema.tables "
            "WHERE TABLE_SCHEMA = :db AND TABLE_NAME = :table"
        )
        row = conn.execute(sql, {"db": db_name, "table": table}).fetchone()
    if not row:
        return ""
    parts = [
        table,
        str(row[0] or ""),
        str(row[1] or 0),
        str(row[2] or 0),
        str(row[3] or 0),
    ]
    return hashlib.sha1("|".join(parts).encode("utf-8")).hexdigest()

def _csv_safe(value):
    if value is None:
        return ""
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", errors="replace")
    return value

def _export_table_to_local(
    table: str,
    fmt: str,
    signature: str,
    export_dir: str,
    task_key: str = None,
) -> str:
    os.makedirs(export_dir, exist_ok=True)
    cache_name = f"{table}_{fmt}_{signature}.{fmt}"
    cache_path = os.path.join(export_dir, cache_name)
    delimiter = "," if fmt == "csv" else "\t"
    tmp_path = f"{cache_path}.tmp-{os.getpid()}"
    sql = text(f"SELECT * FROM `{table}`")
    total = None
    if task_key:
        try:
            with db.engine.connect() as conn:
                total = conn.execute(text(f"SELECT COUNT(*) FROM `{table}`")).scalar() or 0
            _update_task(task_key, progress=1, message="exporting rows")
        except Exception:
            total = None
    with db.engine.connect() as conn:
        result = conn.execution_options(stream_results=True).execute(sql)
        with open(tmp_path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter=delimiter, lineterminator="\n")
            writer.writerow(result.keys())
            row_count = 0
            for row in result:
                writer.writerow([_csv_safe(v) for v in row])
                row_count += 1
                if task_key and total:
                    if row_count % 1000 == 0 or row_count == total:
                        progress = int((row_count / total) * 90)
                        _update_task(task_key, progress=progress)
    os.replace(tmp_path, cache_path)
    return cache_path

def _ensure_table_export(
    table: str,
    fmt: str,
    signature: str = None,
    task_key: str = None,
) -> str:
    if signature is None:
        signature = _get_table_signature(table)
    if not signature:
        raise RuntimeError("could not determine table signature")
    export_dir = _get_export_cache_dir()
    minio_client = _get_minio_client()
    bucket = current_app.config.get("MINIO_BUCKET")
    minio_key = _minio_object_key(table, fmt, signature)
    public_url = _minio_public_url(minio_key)
    if minio_client and bucket and public_url:
        exists, err = _minio_object_status(minio_client, bucket, minio_key)
        if err:
            raise RuntimeError(f"minio stat failed: {err}")
        if exists:
            if task_key:
                _update_task(task_key, progress=100, message="ready")
            return public_url
    cache_path = _export_table_to_local(table, fmt, signature, export_dir, task_key=task_key)
    if minio_client and bucket and public_url:
        if task_key:
            _update_task(task_key, progress=95, message="uploading")
        minio_client.fput_object(
            bucket,
            minio_key,
            cache_path,
            content_type="text/csv" if fmt == "csv" else "text/tab-separated-values",
        )
        try:
            os.remove(cache_path)
        except OSError:
            pass
        if task_key:
            _update_task(task_key, progress=100, message="ready")
        return public_url
    return cache_path

def _get_table_signature_map(tables: list) -> dict:
    signatures = {}
    for table in tables:
        signatures[table] = _get_table_signature(table)
    return signatures

def _bundle_signature_from_map(signature_map: dict, fmt: str) -> str:
    parts = [f"{table}:{signature_map[table]}" for table in sorted(signature_map)]
    raw = "|".join(parts + [fmt])
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()

def _get_bundle_signature(tables: list, fmt: str) -> str:
    signature_map = _get_table_signature_map(tables)
    return _bundle_signature_from_map(signature_map, fmt)

def _bundle_object_key(fmt: str, signature: str) -> str:
    prefix = current_app.config.get("MINIO_EXPORT_PREFIX") or "exports"
    prefix = prefix.strip("/")
    return f"{prefix}/bundles/all_{fmt}_{signature}.zip"

def _ensure_bundle_export(
    fmt: str,
    signature_map: dict = None,
    task_key: str = None,
) -> str:
    if signature_map is None:
        signature_map = _get_table_signature_map(EXPORT_TABLES)
    signature = _bundle_signature_from_map(signature_map, fmt)
    export_dir = _get_export_cache_dir()
    minio_client = _get_minio_client()
    bucket = current_app.config.get("MINIO_BUCKET")
    bundle_key = _bundle_object_key(fmt, signature)
    public_url = _minio_public_url(bundle_key)
    if minio_client and bucket and public_url:
        exists, err = _minio_object_status(minio_client, bucket, bundle_key)
        if err:
            raise RuntimeError(f"minio stat failed: {err}")
        if exists:
            if task_key:
                _update_task(task_key, progress=100, message="ready")
            return public_url
    os.makedirs(export_dir, exist_ok=True)
    zip_path = os.path.join(export_dir, f"all_{fmt}_{signature}.zip")
    tmp_zip = f"{zip_path}.tmp-{os.getpid()}"
    with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        total_tables = len(EXPORT_TABLES)
        for idx, table in enumerate(EXPORT_TABLES, start=1):
            if task_key:
                progress = int((idx - 1) / total_tables * 80)
                _update_task(task_key, progress=progress, message=f"exporting {table}")
            url_or_path = _ensure_table_export(table, fmt, signature_map.get(table))
            if url_or_path.startswith("http"):
                if not minio_client or not bucket:
                    raise RuntimeError("minio client not available for bundle")
                table_sig = signature_map.get(table)
                if not table_sig:
                    raise RuntimeError(f"missing signature for {table}")
                obj_key = _minio_object_key(table, fmt, table_sig)
                tmp_file = os.path.join(export_dir, f"{table}_{fmt}_{table_sig}.tmp")
                minio_client.fget_object(bucket, obj_key, tmp_file)
                name = EXPORT_NAME_BY_TABLE.get(table, table)
                bundle.write(tmp_file, arcname=f"{name}.{fmt}")
                try:
                    os.remove(tmp_file)
                except OSError:
                    pass
            else:
                name = EXPORT_NAME_BY_TABLE.get(table, table)
                bundle.write(url_or_path, arcname=f"{name}.{fmt}")
                try:
                    os.remove(url_or_path)
                except OSError:
                    pass
    os.replace(tmp_zip, zip_path)
    if minio_client and bucket and public_url:
        if task_key:
            _update_task(task_key, progress=95, message="uploading bundle")
        minio_client.fput_object(
            bucket,
            bundle_key,
            zip_path,
            content_type="application/zip",
        )
        try:
            os.remove(zip_path)
        except OSError:
            pass
        if task_key:
            _update_task(task_key, progress=100, message="ready")
        return public_url
    return zip_path

def _start_task(task_key: str, target, *args):
    with _EXPORT_TASK_LOCK:
        state = _EXPORT_TASKS.get(task_key)
        if state and state.get("status") == "running":
            return False
        _EXPORT_TASKS[task_key] = {
            "status": "running",
            "error": None,
            "progress": 0,
            "message": "starting",
        }
    thread = threading.Thread(target=target, args=args, daemon=True)
    thread.start()
    return True

def _update_task(task_key: str, progress: int = None, message: str = None):
    with _EXPORT_TASK_LOCK:
        state = _EXPORT_TASKS.get(task_key) or {}
        if progress is not None:
            state["progress"] = max(0, min(100, int(progress)))
        if message is not None:
            state["message"] = message
        _EXPORT_TASKS[task_key] = state

def _mark_task_done(task_key: str, status: str, error: str = None):
    with _EXPORT_TASK_LOCK:
        state = _EXPORT_TASKS.get(task_key) or {}
        state["status"] = status
        state["error"] = error
        if status == "done":
            state["progress"] = 100
            state["message"] = "ready"
        _EXPORT_TASKS[task_key] = state

def _run_table_export(app, table: str, fmt: str, signature: str, task_key: str):
    with app.app_context():
        try:
            _ensure_table_export(table, fmt, signature, task_key=task_key)
            _mark_task_done(task_key, "done")
        except Exception as exc:
            app.logger.exception("table export failed: %s %s", table, fmt)
            _mark_task_done(task_key, "error", str(exc))

def _run_bundle_export(app, fmt: str, signature_map: dict, task_key: str):
    with app.app_context():
        try:
            _ensure_bundle_export(fmt, signature_map, task_key=task_key)
            _mark_task_done(task_key, "done")
        except Exception as exc:
            app.logger.exception("bundle export failed: %s", fmt)
            _mark_task_done(task_key, "error", str(exc))

def start_export_warmup(app, tables=None, formats=None):
    tables = tables or EXPORT_TABLES
    formats = formats or ["csv"]

    def _warm():
        with app.app_context():
            for fmt in formats:
                for table in tables:
                    try:
                        _ensure_table_export(table, fmt)
                    except Exception:
                        continue
                try:
                    _ensure_bundle_export(fmt)
                except Exception:
                    continue

    threading.Thread(target=_warm, daemon=True).start()

# ---------------------- 搜索/分页辅助 ----------------------

def _escape_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

def _normalize_sort_order(order: str) -> str:
    o = str(order or "").lower()
    if o in ("desc", "descend", "descending"):
        return "desc"
    return "asc"

def _build_search_clause(search_text: str, search_column: str, columns: list, ci: bool):
    if not search_text:
        return "", {}
    collate = " COLLATE utf8mb4_general_ci" if ci else ""
    like_val = f"%{_escape_like(str(search_text))}%"
    if search_column:
        clauses = [
            f"CAST(`{search_column}` AS CHAR){collate} LIKE :search ESCAPE '\\\\'"
        ]
    else:
        clauses = [
            f"CAST(`{col}` AS CHAR){collate} LIKE :search ESCAPE '\\\\'"
            for col in columns
        ]
    if not clauses:
        return "", {}
    return "WHERE " + " OR ".join(clauses), {"search": like_val}

def _build_search_clause_values(
    search_values: list,
    search_column: str,
    columns: list,
    ci: bool,
):
    if not search_values:
        return "", {}
    collate = " COLLATE utf8mb4_general_ci" if ci else ""
    if not search_column:
        return "", {}
    clauses = []
    params = {}
    for idx, value in enumerate(search_values):
        like_val = f"%{_escape_like(str(value))}%"
        clauses.append(
            f"CAST(`{search_column}` AS CHAR){collate} LIKE :search{idx} ESCAPE '\\\\'"
        )
        params[f"search{idx}"] = like_val
    if not clauses:
        return "", {}
    return "WHERE " + " OR ".join(clauses), params

def _build_fulltext_query(search_text: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+", str(search_text))
    tokens = [t for t in tokens if len(t) >= 3]
    if not tokens:
        return ""
    return " ".join(f"+{t}*" for t in tokens)

def _get_fulltext_columns(table: str, index_name: str = "ft_all"):
    db_name = db.engine.url.database
    sql = text(
        "SELECT INDEX_NAME, COLUMN_NAME, SEQ_IN_INDEX "
        "FROM information_schema.statistics "
        "WHERE TABLE_SCHEMA = :db AND TABLE_NAME = :table "
        "AND INDEX_TYPE = 'FULLTEXT'"
    )
    with db.engine.connect() as conn:
        rows = conn.execute(sql, {"db": db_name, "table": table}).fetchall()
    if not rows:
        return []
    # Prefer a named index if present; otherwise take the first fulltext index.
    by_index = {}
    for idx_name, col, seq in rows:
        by_index.setdefault(idx_name, []).append((seq, col))
    if index_name in by_index:
        cols = by_index[index_name]
    else:
        first = next(iter(by_index.values()))
        cols = first
    return [col for seq, col in sorted(cols)]

def _build_search_filter(
    search_text: str,
    search_column: str,
    columns: list,
    ci: bool,
    use_fulltext: bool,
    fulltext_columns: list,
    search_values=None,
):
    if not search_text:
        if not search_values:
            return "", {}, False
    if search_text and search_column:
        if search_column.lower() == "id" and re.fullmatch(r"\d+", str(search_text)):
            return (
                f"WHERE `{search_column}` = :search_exact",
                {"search_exact": int(search_text)},
                False,
            )
    if search_values and search_column:
        where_sql, params = _build_search_clause_values(
            search_values, search_column, columns, ci
        )
        return where_sql, params, False
    if use_fulltext and not search_column and fulltext_columns:
        ft_query = _build_fulltext_query(search_text)
        if ft_query:
            cols_sql = ", ".join(f"`{c}`" for c in fulltext_columns)
            return (
                f"WHERE MATCH({cols_sql}) AGAINST (:ft IN BOOLEAN MODE)",
                {"ft": ft_query},
                True,
            )
    where_sql, params = _build_search_clause(search_text, search_column, columns, ci)
    return where_sql, params, False

def _merge_where(where_sql: str, extra: str) -> str:
    if not extra:
        return where_sql
    if where_sql:
        return f"{where_sql} AND {extra}"
    return f"WHERE {extra}"

def _build_filters_clause(filters, columns: list, ci: bool):
    if not filters:
        return "", {}
    collate = " COLLATE utf8mb4_general_ci" if ci else ""
    clauses = []
    params = {}
    for idx, f in enumerate(filters):
        col = f.get("column")
        values = f.get("values") or []
        if not col or col not in columns or not values:
            continue
        sub_clauses = []
        for jdx, value in enumerate(values):
            key = f"fv{idx}_{jdx}"
            like_val = f"%{_escape_like(str(value))}%"
            sub_clauses.append(
                f"CAST(`{col}` AS CHAR){collate} LIKE :{key} ESCAPE '\\\\'"
            )
            params[key] = like_val
        if sub_clauses:
            clauses.append("(" + " OR ".join(sub_clauses) + ")")
    if not clauses:
        return "", {}
    return " AND ".join(clauses), params

def _build_stat_filters(filters, columns: list, ci: bool):
    clauses = []
    params = {}
    if not filters:
        return "", params
    for idx, f in enumerate(filters):
        col = f.get("column")
        op = (f.get("op") or "eq").lower()
        val = f.get("value")
        if not col or col not in columns:
            raise ValueError(f"Invalid filter column '{col}'")
        collate = " COLLATE utf8mb4_general_ci" if ci else ""
        if op == "eq":
            clauses.append(f"CAST(`{col}` AS CHAR){collate} = :f{idx}")
            params[f"f{idx}"] = val
        elif op == "neq":
            clauses.append(f"CAST(`{col}` AS CHAR){collate} <> :f{idx}")
            params[f"f{idx}"] = val
        else:
            raise ValueError(f"Unsupported filter op '{op}'")
    return " AND ".join(clauses), params

def _value_counts(
    conn,
    table: str,
    column: str,
    where_sql: str,
    params: dict,
    split_regex: str = "",
    top_n: int = 0,
):
    if split_regex:
        sql = text(f"SELECT `{column}` FROM `{table}` {where_sql}")
        rows = conn.execute(sql, params).fetchall()
        counter = {}
        for row in rows:
            cell = row[0]
            if cell is None or cell == "":
                continue
            for part in re.split(split_regex, str(cell)):
                name = part.strip()
                if not name:
                    continue
                counter[name] = counter.get(name, 0) + 1
        items = sorted(counter.items(), key=lambda x: x[1], reverse=True)
        if top_n:
            items = items[:top_n]
        return [{"name": k, "value": int(v)} for k, v in items]

    sql = text(
        f"SELECT `{column}` AS name, COUNT(*) AS cnt "
        f"FROM `{table}` {where_sql} "
        f"GROUP BY `{column}`"
    )
    rows = conn.execute(sql, params).fetchall()
    items = sorted(((r[0] or "Unknown"), int(r[1])) for r in rows if r[0] not in (None, ""))
    if top_n:
        items = sorted(items, key=lambda x: x[1], reverse=True)[:top_n]
    return [{"name": k, "value": int(v)} for k, v in items]

def _matrix_counts(
    conn,
    table: str,
    x_column: str,
    y_column: str,
    where_sql: str,
    params: dict,
):
    sql = text(
        f"SELECT `{x_column}` AS x, `{y_column}` AS y, COUNT(*) AS cnt "
        f"FROM `{table}` {where_sql} "
        f"GROUP BY `{x_column}`, `{y_column}`"
    )
    rows = conn.execute(sql, params).fetchall()
    return [
        {"x": r[0], "y": r[1], "count": int(r[2])}
        for r in rows
        if r[0] not in (None, "") and r[1] not in (None, "")
    ]

def _codon_change_heatmap(
    conn,
    table: str,
    column: str,
    where_sql: str,
    params: dict,
    exclude_mut_regex: str = "",
):
    sql = text(f"SELECT `{column}` FROM `{table}` {where_sql}")
    rows = conn.execute(sql, params).fetchall()
    counter = {}
    for row in rows:
        cell = row[0]
        if cell is None or cell == "":
            continue
        parts = str(cell).split("-")
        if len(parts) < 2:
            continue
        orig = parts[0].strip()
        mut = parts[1].strip()
        if not orig or not mut:
            continue
        if exclude_mut_regex and re.search(exclude_mut_regex, mut):
            continue
        counter.setdefault(orig, {})
        counter[orig][mut] = counter[orig].get(mut, 0) + 1
    data = []
    for orig, row in counter.items():
        for mut, cnt in row.items():
            data.append({"orig": orig, "mut": mut, "count": int(cnt)})
    return data


def _fetch_engineered_row(conn, ensure_id: str):
    sql = text(f"SELECT * FROM `{ENGINEERED_TABLE}` WHERE `ENSURE_ID` = :pk LIMIT 1")
    row = conn.execute(sql, {"pk": ensure_id}).fetchone()
    if not row:
        return None
    try:
        return dict(row._mapping)
    except AttributeError:
        return dict(row)

_ADMIN_INTERNAL_TABLES = {
    "admin_users",
    "admin_audit_logs",
    "ai_quota_windows",
    "ai_request_traces",
    "alembic_version",
    "app_settings",
    "chat_messages",
    "chat_sessions",
    "runtime_prompt_settings",
    "table_meta",
}
_ADMIN_READ_ONLY_TABLES = {
    "alignment_sessions",
    "engineered_sup_trna_perpos_counts",
    "pmid_article_info_extended",
    "runtime_prompt_settings",
    "table_meta",
}
_ADMIN_TABLE_LABELS = {
    "coding_variation_cancer": "Coding Variation in Cancer",
    "coding_variation_genetic_disease": "Coding Variation in Genetic Disease",
    "nonsense_sup_rna": "Natural Nonsense sup-tRNA",
    "frameshift_sup_trna": "Natural Frameshift sup-tRNA",
    "Engineered_sup_tRNA": "Engineered sup-tRNA",
    "function_and_modification": "Modification with Function",
    "aars_recognition": "aaRS Recognition",
    "ef_tu": "EF-Tu Recognition",
    "trna_records": "tRNA Records",
    "trna_ribosome_interactions": "tRNA-Ribosome Interactions",
    "genomes": "Genomes",
    "alignment_sessions": "Alignment Sessions",
    "engineered_sup_trna_perpos_counts": "Engineered Per-position Counts",
    "pmid_article_info_extended": "PMID Article Cache",
}
_ADMIN_TABLE_CATEGORIES = {
    "coding_variation_cancer": "disease",
    "coding_variation_genetic_disease": "disease",
    "nonsense_sup_rna": "natural",
    "frameshift_sup_trna": "natural",
    "Engineered_sup_tRNA": "engineered",
    "function_and_modification": "elements",
    "aars_recognition": "elements",
    "ef_tu": "elements",
    "trna_records": "records",
    "trna_ribosome_interactions": "records",
    "genomes": "records",
    "alignment_sessions": "system",
    "engineered_sup_trna_perpos_counts": "system",
    "pmid_article_info_extended": "system",
}

def _admin_display_name(table: str) -> str:
    if table in _ADMIN_TABLE_LABELS:
        return _ADMIN_TABLE_LABELS[table]
    pretty = str(table or "").replace("_", " ").strip()
    return pretty[:1].upper() + pretty[1:] if pretty else str(table or "")

def _admin_all_tables(include_internal: bool = False) -> list:
    insp = db.inspect(db.engine)
    tables = [t for t in insp.get_table_names() if t not in {"sqlite_sequence"}]
    if not include_internal:
        tables = [t for t in tables if t not in _ADMIN_INTERNAL_TABLES]
    preferred = [t for t in EXPORT_TABLES if t in tables]
    extras = sorted(
        [t for t in tables if t not in preferred],
        key=lambda item: (_ADMIN_TABLE_CATEGORIES.get(item, "zzz"), item.lower()),
    )
    return preferred + extras

def _admin_table_allowed(table: str, include_internal: bool = False) -> bool:
    if not table:
        return False
    return table in _admin_all_tables(include_internal=include_internal)

def _admin_table_read_only(table: str) -> bool:
    return table in _ADMIN_READ_ONLY_TABLES

def _admin_table_primary_columns(table: str) -> list:
    insp = db.inspect(db.engine)
    try:
        pk = insp.get_pk_constraint(table) or {}
    except Exception:
        pk = {}
    cols = pk.get("constrained_columns") or []
    return [str(col) for col in cols if col]

def _admin_table_match_columns(table: str, original_row: dict, col_names: list) -> list:
    if not isinstance(original_row, dict):
        return []
    pk_cols = [col for col in _admin_table_primary_columns(table) if col in original_row]
    if pk_cols:
        return pk_cols
    preferred = ["ENSURE_ID", "ensure_id", "id", "ID", "Index", "PMID", "pmid"]
    chosen = [col for col in preferred if col in col_names and col in original_row and original_row.get(col) not in ("", None)]
    if chosen:
        return chosen
    fallback = [col for col in col_names if col in original_row]
    return fallback[: min(len(fallback), 12)]

def _admin_build_row_where(table: str, original_row: dict, col_names: list):
    match_columns = _admin_table_match_columns(table, original_row, col_names)
    if not match_columns:
        return "", {}, []
    where_parts = []
    params = {}
    for idx, column in enumerate(match_columns):
        value = original_row.get(column)
        if value is None:
            where_parts.append(f"`{column}` IS NULL")
            continue
        key = f"w{idx}"
        where_parts.append(f"`{column}` = :{key}")
        params[key] = value
    return " AND ".join(where_parts), params, match_columns

def _admin_fetch_row(conn, table: str, original_row: dict, col_names: list):
    where_sql, params, _ = _admin_build_row_where(table, original_row, col_names)
    if not where_sql:
        return None
    sql = text(f"SELECT * FROM `{table}` WHERE {where_sql} LIMIT 1")
    row = conn.execute(sql, params).fetchone()
    if not row:
        return None
    try:
        return dict(row._mapping)
    except AttributeError:
        return dict(row)


def _admin_build_record_key(table: str, original_row: dict, col_names: list):
    match_columns = _admin_table_match_columns(table, original_row, col_names)
    if not match_columns:
        return "", []
    parts: list[str] = []
    for column in match_columns:
        value = original_row.get(column)
        if value is None:
            text_value = "null"
        elif isinstance(value, (dict, list)):
            try:
                text_value = json.dumps(value, ensure_ascii=False, sort_keys=True)
            except Exception:
                text_value = str(value)
        else:
            text_value = str(value)
        text_value = text_value.strip() or "''"
        if len(text_value) > 160:
            text_value = f"{text_value[:157]}..."
        parts.append(f"{column}={text_value}")
    return " | ".join(parts), match_columns


def _attach_public_row_media_bindings(table: str, rows: list[dict], col_names: list[str]) -> list[dict]:
    if not table or not rows or not col_names:
        return rows

    keyed_rows: list[tuple[dict, str, list[str]]] = []
    seen_record_keys: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        record_key, match_columns = _admin_build_record_key(table, row, col_names)
        media_payload = {
            "record_key": record_key,
            "match_columns": list(match_columns or []),
            "fields": {},
            "slots": {},
        }
        row["__media"] = media_payload
        if not record_key:
            continue
        keyed_rows.append((row, record_key, list(match_columns or [])))
        if record_key not in seen_record_keys:
            seen_record_keys.append(record_key)

    if not seen_record_keys:
        return rows

    binding_rows = (
        MediaBinding.query.filter(
            MediaBinding.resource_name == table,
            MediaBinding.record_key.in_(seen_record_keys),
            MediaBinding.binding_type.in_(["table_field", "table_record_slot"]),
        )
        .order_by(MediaBinding.created_at.asc(), MediaBinding.id.asc())
        .all()
    )
    if not binding_rows:
        return rows

    asset_map: dict[int, dict] = {}
    for binding in binding_rows:
        try:
            asset_id = int(getattr(binding, "asset_id", 0) or 0)
        except Exception:
            asset_id = 0
        if asset_id <= 0 or asset_id in asset_map:
            continue
        asset = db.session.get(MediaAsset, asset_id)
        if asset:
            asset_map[asset_id] = _serialize_media_asset(asset)

    bindings_by_record: dict[str, list[MediaBinding]] = {}
    for binding in binding_rows:
        record_key = str(getattr(binding, "record_key", "") or "").strip()
        if not record_key:
            continue
        bindings_by_record.setdefault(record_key, []).append(binding)

    for row, record_key, match_columns in keyed_rows:
        media_payload = row.get("__media") or {}
        media_payload["record_key"] = record_key
        media_payload["match_columns"] = list(match_columns or [])
        field_entries: dict[str, list[dict]] = {}
        slot_entries: dict[str, list[dict]] = {}
        for binding in bindings_by_record.get(record_key, []):
            payload = {
                "binding": _serialize_media_binding(binding),
                "asset": asset_map.get(int(getattr(binding, "asset_id", 0) or 0)),
            }
            binding_type = str(getattr(binding, "binding_type", "") or "").strip()
            if binding_type == "table_record_slot":
                slot_key = str(getattr(binding, "slot_key", "") or "").strip()
                if slot_key:
                    slot_entries.setdefault(slot_key, []).append(payload)
                continue
            field_name = str(getattr(binding, "field_name", "") or "").strip()
            if field_name:
                field_entries.setdefault(field_name, []).append(payload)
        media_payload["fields"] = field_entries
        media_payload["slots"] = slot_entries
        row["__media"] = media_payload

    return rows


def _attach_alignment_result_media(results: list[dict]) -> list[dict]:
    if not isinstance(results, list) or not results:
        return results

    grouped_rows: dict[tuple[str, tuple[str, ...]], list[dict]] = {}
    for item in results:
        if not isinstance(item, dict):
            continue
        table = str(item.get("file") or "").strip()
        row_data = item.get("row_data")
        if not table or not isinstance(row_data, dict):
            continue
        raw_columns = item.get("columns")
        if isinstance(raw_columns, list) and raw_columns:
            col_names = tuple(str(col).strip() for col in raw_columns if str(col).strip())
        else:
            col_names = tuple(str(col).strip() for col in row_data.keys() if str(col).strip())
        if not col_names:
            continue
        grouped_rows.setdefault((table, col_names), []).append(row_data)

    for (table, col_names), rows in grouped_rows.items():
        _attach_public_row_media_bindings(table, rows, list(col_names))

    return results


def _serialize_virtual_media_fields(fields: list[dict[str, object]] | None) -> list[dict[str, object]]:
    safe_fields: list[dict[str, object]] = []
    for field in fields or []:
        if not isinstance(field, dict):
            continue
        safe_fields.append(
            {
                "key": str(field.get("key") or "").strip(),
                "label": str(field.get("label") or "").strip(),
                "multiple": bool(field.get("multiple")),
                "placement": str(field.get("placement") or "record").strip() or "record",
                "required": bool(field.get("required")),
                "sort_order": int(field.get("sort_order") or 0),
            }
        )
    return safe_fields

def _admin_table_summary(table: str) -> dict:
    cols, col_names = _get_table_columns(table)
    if not cols:
        return {}
    try:
        with db.engine.connect() as conn:
            count = _count_table_rows(conn, table)
    except Exception:
        count = 0
    return {
        "name": table,
        "label": _admin_display_name(table),
        "category": _ADMIN_TABLE_CATEGORIES.get(table, "records"),
        "row_count": int(count),
        "column_count": len(col_names or []),
        "primary_columns": _admin_table_primary_columns(table),
        "read_only": _admin_table_read_only(table),
    }

def _admin_doc_allowed(filename: str, allow_create: bool = False) -> str:
    docs_dir = _docs_dir()
    if not docs_dir or not os.path.isdir(docs_dir):
        raise FileNotFoundError("docs directory not found")
    safe = os.path.basename(str(filename or "").strip())
    if not safe:
        raise ValueError("filename is required")
    if allow_create and not safe.lower().endswith(".md"):
        raise ValueError("only .md files can be created")
    path = os.path.abspath(os.path.join(docs_dir, safe))
    root = os.path.abspath(docs_dir)
    if not path.startswith(root + os.sep) and path != root:
        raise ValueError("invalid filename")
    if not allow_create and not os.path.isfile(path):
        raise FileNotFoundError("document does not exist")
    return path

def _admin_list_docs() -> list:
    docs = []
    for fname in _list_docs():
        path = _admin_doc_allowed(fname)
        ext = os.path.splitext(fname)[1].lower()
        try:
            size = os.path.getsize(path)
        except Exception:
            size = 0
        docs.append({
            "filename": fname,
            "type": ext.lstrip(".") or "file",
            "editable": ext == ".md",
            "size": int(size),
        })
    return docs

def _admin_read_doc(filename: str) -> dict:
    path = _admin_doc_allowed(filename)
    ext = os.path.splitext(path)[1].lower()
    if ext == ".pdf":
        content = _read_pdf_text(path)
    else:
        with open(path, "r", encoding="utf-8") as handle:
            content = handle.read()
    return {
        "filename": os.path.basename(path),
        "editable": ext == ".md",
        "type": ext.lstrip(".") or "file",
        "content": content,
    }

# 针对 Engineered_sup_tRNA 提供简化 CRUD（行级编辑）
ENGINEERED_TABLE = "Engineered_sup_tRNA"

@bp.route("/engineered_sup_trna/columns", methods=["GET"])
def engineered_columns():
    cols, col_names = _get_table_columns(ENGINEERED_TABLE)
    if not cols:
        return jsonify({"error": f"Table '{ENGINEERED_TABLE}' does not exist"}), 400
    return jsonify({
        "table": ENGINEERED_TABLE,
        "columns": [{"name": c["name"], "type": str(c["type"])} for c in cols]
    })

@bp.route("/engineered_sup_trna/create", methods=["POST"])
@admin_write_required
def engineered_create():
    """
    JSON: {<column>: <value>, ...}
    必须包含 ENSURE_ID（作为逻辑唯一键），其他字段可选。
    """
    payload = request.get_json(silent=True) or {}
    cols, col_names = _get_table_columns(ENGINEERED_TABLE)
    if not cols:
        return jsonify({"error": f"Table '{ENGINEERED_TABLE}' does not exist"}), 400

    if "ENSURE_ID" not in payload:
        return jsonify({"error": "ENSURE_ID is required"}), 400

    # 仅保留表中存在的字段
    data = {k: v for k, v in payload.items() if k in col_names}
    if not data:
        return jsonify({"error": "No valid columns to insert"}), 400

    col_sql = ", ".join(f"`{k}`" for k in data.keys())
    placeholders = []
    params = {}
    for idx, (k, v) in enumerate(data.items()):
        ph = f"p{idx}"
        placeholders.append(f":{ph}")
        params[ph] = v
    val_sql = ", ".join(placeholders)
    sql = text(f"INSERT INTO `{ENGINEERED_TABLE}` ({col_sql}) VALUES ({val_sql})")

    try:
        with db.engine.begin() as conn:
            conn.execute(sql, params)
        audit_admin_action(
            action="create",
            table_name=ENGINEERED_TABLE,
            record_pk=str(payload.get("ENSURE_ID") or ""),
            after=data,
        )
        return jsonify({"ok": True, "inserted": 1}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@bp.route("/engineered_sup_trna/update", methods=["POST"])
@admin_write_required
def engineered_update():
    """
    JSON:
    {
      "ENSURE_ID": "...",   # 必填，作为更新条件
      "updates": { <column>: <value>, ... }  # 需要更新的字段
    }
    """
    payload = request.get_json(silent=True) or {}
    ensure_id = payload.get("ENSURE_ID")
    updates = payload.get("updates") or {}
    cols, col_names = _get_table_columns(ENGINEERED_TABLE)
    if not cols:
        return jsonify({"error": f"Table '{ENGINEERED_TABLE}' does not exist"}), 400
    if not ensure_id:
        return jsonify({"error": "ENSURE_ID is required"}), 400

    updates = {k: v for k, v in updates.items() if k in col_names}
    if not updates:
        return jsonify({"error": "No valid columns to update"}), 400

    set_parts = []
    params = {}
    for idx, (k, v) in enumerate(updates.items()):
        ph = f"p{idx}"
        set_parts.append(f"`{k}` = :{ph}")
        params[ph] = v
    params["pk"] = ensure_id
    sql = text(f"UPDATE `{ENGINEERED_TABLE}` SET {', '.join(set_parts)} WHERE `ENSURE_ID` = :pk")

    try:
        with db.engine.begin() as conn:
            before_row = _fetch_engineered_row(conn, ensure_id)
            res = conn.execute(sql, params)
            after_row = _fetch_engineered_row(conn, ensure_id)
        audit_admin_action(
            action="update",
            table_name=ENGINEERED_TABLE,
            record_pk=str(ensure_id),
            before=before_row,
            after=after_row or updates,
        )
        return jsonify({"ok": True, "updated": res.rowcount}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@bp.route("/engineered_sup_trna/delete", methods=["POST"])
@admin_write_required
def engineered_delete():
    """
    JSON: { "ENSURE_ID": "..." }
    """
    payload = request.get_json(silent=True) or {}
    ensure_id = payload.get("ENSURE_ID")
    if not ensure_id:
        return jsonify({"error": "ENSURE_ID is required"}), 400

    sql = text(f"DELETE FROM `{ENGINEERED_TABLE}` WHERE `ENSURE_ID` = :ENSURE_ID")
    try:
        with db.engine.begin() as conn:
            before_row = _fetch_engineered_row(conn, ensure_id)
            res = conn.execute(sql, {"ENSURE_ID": ensure_id})
        audit_admin_action(
            action="delete",
            table_name=ENGINEERED_TABLE,
            record_pk=str(ensure_id),
            before=before_row,
        )
        return jsonify({"ok": True, "deleted": res.rowcount}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 400

@bp.route("/", methods=["GET"])
def index():
    return "OK", 200

@bp.route("/health", methods=["GET"])
def health():
    return "OK", 200


@bp.route("/admin/api/login", methods=["POST"])
def admin_login():
    payload = request.get_json(silent=True) or {}
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    user = verify_admin_credentials(username, password)
    if not user:
        return jsonify({"error": "Invalid username or password"}), 401

    csrf_token = login_admin_session(user)
    audit_admin_action(
        action="login",
        table_name="admin_users",
        record_pk=str(user.id),
        user=user,
    )
    return jsonify(
        {
            "ok": True,
            "authenticated": True,
            "user": serialize_admin_user(user),
            "csrf_token": csrf_token,
        }
    )


@bp.route("/admin/api/me", methods=["GET"])
@admin_required
def admin_me():
    user = current_admin()
    return jsonify(
        {
            "authenticated": True,
            "user": serialize_admin_user(user),
            "csrf_token": get_csrf_token(),
        }
    )


@bp.route("/admin/api/logout", methods=["POST"])
@admin_required
def admin_logout():
    user = current_admin()
    audit_admin_action(
        action="logout",
        table_name="admin_users",
        record_pk=str(user.id),
        user=user,
    )
    logout_admin_session()
    return jsonify({"ok": True})


@bp.route("/admin/api/audit_logs", methods=["GET"])
@admin_required
def admin_audit_logs():
    try:
        limit = int(request.args.get("limit", 20))
    except Exception:
        limit = 20
    limit = max(1, min(limit, 200))

    rows = AdminAuditLog.query.order_by(AdminAuditLog.id.desc()).limit(limit).all()
    return jsonify(
        {
            "rows": [
                {
                    "id": int(row.id),
                    "username": row.username,
                    "role": row.role,
                    "action": row.action,
                    "table_name": row.table_name,
                    "record_pk": row.record_pk,
                    "created_at": row.created_at.isoformat() if row.created_at else None,
                    "ip_address": row.ip_address,
                    "before_json": row.before_json,
                    "after_json": row.after_json,
                }
                for row in rows
            ]
        }
    )


@bp.route("/admin/api/llm_settings", methods=["GET"])
@admin_required
def admin_llm_settings_get():
    return jsonify(get_llm_settings(include_secrets=True))


@bp.route("/admin/api/llm_settings", methods=["POST"])
@admin_write_required
def admin_llm_settings_update():
    payload = request.get_json(silent=True) or {}
    before, after = save_llm_settings(payload)
    audit_admin_action(
        action="update_llm_settings",
        table_name="app_settings",
        record_pk="llm",
        before=redact_llm_settings_for_audit(before),
        after=redact_llm_settings_for_audit(after),
    )
    return jsonify({"ok": True, "settings": get_llm_settings(include_secrets=True)})


@bp.route("/admin/api/ai_workflow_settings", methods=["GET"])
@admin_required
def admin_ai_workflow_settings_get():
    return jsonify(get_ai_workflow_settings())


@bp.route("/admin/api/ai_workflow_settings", methods=["POST"])
@admin_write_required
def admin_ai_workflow_settings_update():
    payload = request.get_json(silent=True) or {}
    before, after = save_ai_workflow_settings(payload)
    audit_admin_action(
        action="update_ai_workflow_settings",
        table_name="app_settings",
        record_pk="ai_workflow",
        before=before,
        after=after,
    )
    return jsonify({"ok": True, "settings": get_ai_workflow_settings()})

@bp.route("/admin/api/resources", methods=["GET"])
@admin_required
def admin_resources():
    tables = [_admin_table_summary(table) for table in _admin_all_tables(include_internal=False)]
    tables = [item for item in tables if item]
    docs = _admin_list_docs()
    total_rows = sum(int(item.get("row_count") or 0) for item in tables)
    media_count = int(MediaAsset.query.count())
    return jsonify(
        {
            "tables": tables,
            "docs": docs,
            "overview": {
                "table_count": len(tables),
                "editable_table_count": len([item for item in tables if not item.get("read_only")]),
                "doc_count": len(docs),
                "total_rows": int(total_rows),
                "media_count": media_count,
            },
        }
    )

@bp.route("/admin/api/tables/<table>/meta", methods=["GET"])
@admin_required
def admin_table_meta(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    cols, _ = _get_table_columns(table)
    if not cols:
        return jsonify({"error": f"Table '{table}' does not exist"}), 404
    summary = _admin_table_summary(table)
    label_overrides = get_table_column_labels(table)
    default_visible_columns = get_table_default_visible_columns(table)
    media_fields = get_table_media_field_config(table)
    virtual_media_fields = get_table_virtual_media_fields(table)
    return jsonify(
        {
            **summary,
            "default_visible_columns": default_visible_columns,
            "media_fields": media_fields,
            "virtual_media_fields": virtual_media_fields,
            "columns": [
                {
                    "name": c["name"],
                    "type": str(c["type"]),
                    "label_override": label_overrides.get(str(c["name"]), ""),
                }
                for c in cols
            ],
        }
    )


@bp.route("/admin/api/tables/<table>/labels", methods=["POST"])
@admin_write_required
def admin_table_labels_update(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    cols, col_names = _get_table_columns(table)
    if not cols:
        return jsonify({"error": f"Table '{table}' does not exist"}), 404
    payload = request.get_json(silent=True) or {}
    raw_labels = payload.get("labels") or {}
    safe_labels = {
        str(column): str(label or "").strip()
        for column, label in (raw_labels.items() if isinstance(raw_labels, dict) else [])
        if str(column) in col_names
    }
    before, after = save_table_column_labels(table, safe_labels)
    audit_admin_action(
        action="update_column_labels",
        table_name="app_settings",
        record_pk=f"column_labels:{table}",
        before=before,
        after=after,
    )
    return jsonify({"ok": True, "table": table, "labels": after})


@bp.route("/admin/api/tables/<table>/visible_columns", methods=["POST"])
@admin_write_required
def admin_table_visible_columns_update(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    cols, col_names = _get_table_columns(table)
    if not cols:
        return jsonify({"error": f"Table '{table}' does not exist"}), 404
    payload = request.get_json(silent=True) or {}
    raw_columns = payload.get("columns") or []
    safe_columns = [str(column) for column in raw_columns if str(column) in col_names]
    before, after = save_table_default_visible_columns(table, safe_columns)
    audit_admin_action(
        action="update_default_visible_columns",
        table_name="app_settings",
        record_pk=f"default_visible_columns:{table}",
        before=before,
        after=after,
    )
    return jsonify({"ok": True, "table": table, "columns": after})


@bp.route("/admin/api/tables/<table>/media_fields", methods=["POST"])
@admin_write_required
def admin_table_media_fields_update(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    cols, col_names = _get_table_columns(table)
    if not cols:
        return jsonify({"error": f"Table '{table}' does not exist"}), 404
    payload = request.get_json(silent=True) or {}
    raw_fields = payload.get("fields") or {}
    safe_fields = {
        str(column): config
        for column, config in (raw_fields.items() if isinstance(raw_fields, dict) else [])
        if str(column) in col_names
    }
    before, after = save_table_media_field_config(table, safe_fields)
    audit_admin_action(
        action="update_media_fields",
        table_name="app_settings",
        record_pk=f"media_fields:{table}",
        before=before,
        after=after,
    )
    return jsonify({"ok": True, "table": table, "fields": after})


@bp.route("/admin/api/tables/<table>/virtual_media_fields", methods=["POST"])
@admin_write_required
def admin_table_virtual_media_fields_update(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    cols, _ = _get_table_columns(table)
    if not cols:
        return jsonify({"error": f"Table '{table}' does not exist"}), 404
    payload = request.get_json(silent=True) or {}
    raw_fields = payload.get("fields") or []
    before, after = save_table_virtual_media_fields(table, raw_fields)
    audit_admin_action(
        action="update_virtual_media_fields",
        table_name="app_settings",
        record_pk=f"virtual_media_fields:{table}",
        before=before,
        after=after,
    )
    return jsonify({"ok": True, "table": table, "virtual_media_fields": after})


@bp.route("/api/tables/<table>/column_labels", methods=["GET"])
def public_table_column_labels(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not public"}), 404
    return jsonify({"table": table, "labels": get_table_column_labels(table)})


@bp.route("/api/tables/<table>/default_columns", methods=["GET"])
def public_table_default_columns(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not public"}), 404
    return jsonify({"table": table, "columns": get_table_default_visible_columns(table)})


@bp.route("/api/tables/<table>/media_fields", methods=["GET"])
def public_table_media_fields(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not public"}), 404
    return jsonify({"table": table, "fields": get_table_media_field_config(table)})


@bp.route("/api/tables/<table>/virtual_media_fields", methods=["GET"])
def public_table_virtual_media_fields(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not public"}), 404
    return jsonify({"table": table, "virtual_media_fields": get_table_virtual_media_fields(table)})

@bp.route("/admin/api/tables/<table>/rows", methods=["POST"])
@admin_required
def admin_table_rows(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    payload = request.get_json(silent=True) or {}
    payload["table"] = table
    result = _query_table_rows(payload)
    if result.get("error"):
        status = result.pop("status", 400)
        return jsonify(result), status
    return jsonify(result)


def _admin_table_record_slot_payloads(table: str, original_row: dict):
    cols, col_names = _get_table_columns(table)
    if not cols:
        return None, None, (jsonify({"error": f"Table '{table}' does not exist"}), 404)
    if not isinstance(original_row, dict) or not original_row:
        return None, None, (jsonify({"error": "original_row is required"}), 400)

    record_key, match_columns = _admin_build_record_key(table, original_row, col_names)
    if not record_key:
        return None, None, (jsonify({"error": "Unable to identify record"}), 400)

    with db.engine.connect() as conn:
        row = _admin_fetch_row(conn, table, original_row, col_names)
    if not row:
        return None, None, (jsonify({"error": "record not found"}), 404)

    configured_slots = _serialize_virtual_media_fields(get_table_virtual_media_fields(table))
    configured_slot_map = {str(item.get("key") or ""): item for item in configured_slots}
    binding_rows = (
        MediaBinding.query.filter_by(
            binding_type="table_record_slot",
            resource_name=table,
            record_key=record_key,
        )
        .order_by(MediaBinding.created_at.asc(), MediaBinding.id.asc())
        .all()
    )
    asset_ids = [int(binding.asset_id) for binding in binding_rows if getattr(binding, "asset_id", None)]
    asset_map: dict[int, dict] = {}
    if asset_ids:
        for asset in MediaAsset.query.filter(MediaAsset.id.in_(asset_ids)).all():
            asset_map[int(asset.id)] = _serialize_media_asset(asset)

    slot_bindings: dict[str, list[dict]] = {}
    orphan_slots: dict[str, dict[str, object]] = {}
    for binding in binding_rows:
        slot_key = str(binding.slot_key or "").strip()
        if not slot_key:
            continue
        binding_payload = _serialize_media_binding(binding)
        slot_bindings.setdefault(slot_key, []).append(
            {
                "binding": binding_payload,
                "asset": asset_map.get(int(binding.asset_id)),
            }
        )
        if slot_key not in configured_slot_map:
            orphan_slots[slot_key] = {
                "key": slot_key,
                "label": slot_key,
                "multiple": True,
                "placement": "record",
                "required": False,
                "sort_order": 9999,
                "orphan": True,
            }

    slots = configured_slots + list(orphan_slots.values())
    slot_payloads = []
    for slot in slots:
        slot_key = str(slot.get("key") or "").strip()
        slot_payloads.append(
            {
                **slot,
                "bindings": slot_bindings.get(slot_key, []),
            }
        )

    return {
        "table": table,
        "record_key": record_key,
        "match_columns": match_columns,
        "row": row,
        "slots": slot_payloads,
    }, configured_slot_map, None


@bp.route("/admin/api/tables/<table>/record_media_slots", methods=["POST"])
@admin_required
def admin_table_record_media_slots(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    payload = request.get_json(silent=True) or {}
    result, _, error_response = _admin_table_record_slot_payloads(table, payload.get("original_row"))
    if error_response:
        return error_response
    return jsonify(result)


@bp.route("/admin/api/tables/<table>/record_media_slots/bind", methods=["POST"])
@admin_write_required
def admin_table_record_media_slot_bind(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    payload = request.get_json(silent=True) or {}
    result, configured_slot_map, error_response = _admin_table_record_slot_payloads(table, payload.get("original_row"))
    if error_response:
        return error_response

    slot_key = _clean_media_binding_value(payload.get("slot_key"), 255)
    if not slot_key:
        return jsonify({"error": "slot_key is required"}), 400
    slot = configured_slot_map.get(slot_key)
    if not slot:
        return jsonify({"error": "slot_key is not configured for this table"}), 400

    try:
        asset_id = int(payload.get("asset_id") or 0)
    except Exception:
        asset_id = 0
    if asset_id <= 0:
        return jsonify({"error": "asset_id is required"}), 400
    asset = db.session.get(MediaAsset, asset_id)
    if not asset:
        return jsonify({"error": "media asset not found"}), 404

    record_key = str(result.get("record_key") or "")
    replace_existing = bool(payload.get("replace_existing"))
    actor = current_admin()

    same_binding = (
        MediaBinding.query.filter_by(
            asset_id=asset_id,
            binding_type="table_record_slot",
            resource_name=table,
            record_key=record_key,
            slot_key=slot_key,
        )
        .order_by(MediaBinding.id.asc())
        .first()
    )
    if same_binding:
        return jsonify({"ok": True, "binding": _serialize_media_binding(same_binding), "record_key": record_key})

    slot_existing = (
        MediaBinding.query.filter_by(
            binding_type="table_record_slot",
            resource_name=table,
            record_key=record_key,
            slot_key=slot_key,
        )
        .order_by(MediaBinding.id.asc())
        .all()
    )
    if slot_existing and not bool(slot.get("multiple")) and not replace_existing:
        return jsonify({"error": "slot already has a bound image", "record_key": record_key}), 409

    try:
        if slot_existing and not bool(slot.get("multiple")) and replace_existing:
            for existing in slot_existing:
                db.session.delete(existing)

        binding = MediaBinding(
            asset_id=asset_id,
            binding_type="table_record_slot",
            binding_key=_media_binding_key("table_record_slot", table, "", record_key, slot_key),
            resource_name=table,
            record_key=record_key,
            slot_key=slot_key,
            created_by=int(actor.id) if actor else None,
            created_by_username=str(actor.username) if actor else "",
        )
        db.session.add(binding)
        db.session.commit()
        payload = _serialize_media_binding(binding)
        audit_admin_action(
            action="bind_record_media_slot",
            table_name="media_bindings",
            record_pk=str(binding.id),
            after=payload,
        )
        return jsonify({"ok": True, "binding": payload, "record_key": record_key}), 200
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400

@bp.route("/admin/api/tables/<table>/create", methods=["POST"])
@admin_write_required
def admin_table_create(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    if _admin_table_read_only(table):
        return jsonify({"error": f"Table '{table}' is read-only"}), 400
    payload = request.get_json(silent=True) or {}
    cols, col_names = _get_table_columns(table)
    if not cols:
        return jsonify({"error": f"Table '{table}' does not exist"}), 404
    data = {k: v for k, v in payload.items() if k in col_names}
    if not data:
        return jsonify({"error": "No valid columns to insert"}), 400
    columns_sql = ", ".join(f"`{name}`" for name in data.keys())
    values_sql = []
    params = {}
    for idx, (name, value) in enumerate(data.items()):
        key = f"v{idx}"
        values_sql.append(f":{key}")
        params[key] = value
    sql = text(f"INSERT INTO `{table}` ({columns_sql}) VALUES ({', '.join(values_sql)})")
    try:
        inserted_row = None
        with db.engine.begin() as conn:
            conn.execute(sql, params)
            inserted_row = _admin_fetch_row(conn, table, data, col_names)
        _sync_legacy_pictureid_field_binding(table, inserted_row or data, col_names, actor=current_admin())
        record_pk = next((str(data.get(col)) for col in _admin_table_match_columns(table, data, col_names) if data.get(col) not in (None, "")), "")
        audit_admin_action(action="create", table_name=table, record_pk=record_pk, after=data)
        return jsonify({"ok": True, "inserted": 1}), 200
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

@bp.route("/admin/api/tables/<table>/update", methods=["POST"])
@admin_write_required
def admin_table_update(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    if _admin_table_read_only(table):
        return jsonify({"error": f"Table '{table}' is read-only"}), 400
    payload = request.get_json(silent=True) or {}
    original_row = payload.get("original_row") or {}
    updates = payload.get("updates") or {}
    cols, col_names = _get_table_columns(table)
    if not cols:
        return jsonify({"error": f"Table '{table}' does not exist"}), 404
    if not isinstance(original_row, dict) or not original_row:
        return jsonify({"error": "original_row is required"}), 400
    updates = {k: v for k, v in updates.items() if k in col_names}
    if not updates:
        return jsonify({"error": "No valid columns to update"}), 400
    where_sql, where_params, match_columns = _admin_build_row_where(table, original_row, col_names)
    if not where_sql:
        return jsonify({"error": "Unable to identify the original row"}), 400
    set_parts = []
    params = dict(where_params)
    for idx, (name, value) in enumerate(updates.items()):
        key = f"s{idx}"
        set_parts.append(f"`{name}` = :{key}")
        params[key] = value
    sql = text(f"UPDATE `{table}` SET {', '.join(set_parts)} WHERE {where_sql} LIMIT 1")
    merged_row = dict(original_row)
    merged_row.update(updates)
    try:
        after_row = None
        before_row = None
        with db.engine.begin() as conn:
            before_row = _admin_fetch_row(conn, table, original_row, col_names)
            result = conn.execute(sql, params)
            after_row = _admin_fetch_row(conn, table, merged_row, col_names) or _admin_fetch_row(conn, table, original_row, col_names)
        _sync_legacy_pictureid_field_binding(table, after_row or merged_row, col_names, actor=current_admin())
        record_pk = next((str(original_row.get(col)) for col in match_columns if original_row.get(col) not in (None, "")), "")
        audit_admin_action(action="update", table_name=table, record_pk=record_pk, before=before_row or original_row, after=after_row or merged_row)
        return jsonify({"ok": True, "updated": int(result.rowcount or 0)}), 200
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

@bp.route("/admin/api/tables/<table>/delete", methods=["POST"])
@admin_write_required
def admin_table_delete(table):
    if not _admin_table_allowed(table):
        return jsonify({"error": f"Table '{table}' is not manageable"}), 404
    if _admin_table_read_only(table):
        return jsonify({"error": f"Table '{table}' is read-only"}), 400
    payload = request.get_json(silent=True) or {}
    original_row = payload.get("original_row") or {}
    cols, col_names = _get_table_columns(table)
    if not cols:
        return jsonify({"error": f"Table '{table}' does not exist"}), 404
    if not isinstance(original_row, dict) or not original_row:
        return jsonify({"error": "original_row is required"}), 400
    where_sql, params, match_columns = _admin_build_row_where(table, original_row, col_names)
    if not where_sql:
        return jsonify({"error": "Unable to identify the row to delete"}), 400
    sql = text(f"DELETE FROM `{table}` WHERE {where_sql} LIMIT 1")
    try:
        before_row = None
        with db.engine.begin() as conn:
            before_row = _admin_fetch_row(conn, table, original_row, col_names)
            result = conn.execute(sql, params)
        _clear_record_media_bindings(table, before_row or original_row, col_names)
        record_pk = next((str(original_row.get(col)) for col in match_columns if original_row.get(col) not in (None, "")), "")
        audit_admin_action(action="delete", table_name=table, record_pk=record_pk, before=before_row or original_row)
        return jsonify({"ok": True, "deleted": int(result.rowcount or 0)}), 200
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

@bp.route("/admin/api/docs", methods=["GET"])
@admin_required
def admin_docs_list():
    return jsonify({"docs": _admin_list_docs()})

@bp.route("/admin/api/docs", methods=["POST"])
@admin_write_required
def admin_docs_create():
    payload = request.get_json(silent=True) or {}
    filename = str(payload.get("filename") or "").strip()
    content = str(payload.get("content") or "")
    try:
        path = _admin_doc_allowed(filename, allow_create=True)
        if os.path.exists(path):
            return jsonify({"error": "document already exists"}), 400
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        _sync_doc_image_bindings(filename, content, actor=current_admin())
        audit_admin_action(action="create_doc", table_name="public_docs", record_pk=filename, after={"filename": filename})
        return jsonify({"ok": True, "doc": _admin_read_doc(filename)}), 200
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

@bp.route("/admin/api/docs/<path:filename>", methods=["GET"])
@admin_required
def admin_docs_get(filename):
    try:
        return jsonify(_admin_read_doc(filename))
    except FileNotFoundError:
        return jsonify({"error": "document not found"}), 404
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

@bp.route("/admin/api/docs/<path:filename>", methods=["POST"])
@admin_write_required
def admin_docs_save(filename):
    payload = request.get_json(silent=True) or {}
    content = str(payload.get("content") or "")
    try:
        path = _admin_doc_allowed(filename)
        if not path.lower().endswith(".md"):
            return jsonify({"error": "only markdown documents are editable"}), 400
        before = _admin_read_doc(filename)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(content)
        _sync_doc_image_bindings(filename, content, actor=current_admin())
        after = _admin_read_doc(filename)
        audit_admin_action(action="update_doc", table_name="public_docs", record_pk=filename, before={"content": before.get("content", "")[:1000]}, after={"content": after.get("content", "")[:1000]})
        return jsonify({"ok": True, "doc": after}), 200
    except FileNotFoundError:
        return jsonify({"error": "document not found"}), 404
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400

@bp.route("/admin/api/docs/<path:filename>", methods=["DELETE"])
@admin_write_required
def admin_docs_delete(filename):
    try:
        path = _admin_doc_allowed(filename)
        if not path.lower().endswith(".md"):
            return jsonify({"error": "only markdown documents can be deleted"}), 400
        before = _admin_read_doc(filename)
        os.remove(path)
        _clear_doc_image_bindings(filename)
        db.session.commit()
        audit_admin_action(action="delete_doc", table_name="public_docs", record_pk=filename, before={"content": before.get("content", "")[:1000]})
        return jsonify({"ok": True}), 200
    except FileNotFoundError:
        return jsonify({"error": "document not found"}), 404
    except Exception as exc:
        return jsonify({"error": str(exc)}), 400


@bp.route("/admin/api/media", methods=["GET"])
@admin_required
def admin_media_list():
    search = str(request.args.get("search") or "").strip()
    source_type_raw = str(request.args.get("source_type") or "").strip()
    source_type = _safe_media_source_type(source_type_raw) if source_type_raw else ""
    binding_status = _safe_media_binding_status(request.args.get("binding_status") or "")
    try:
        page = max(int(request.args.get("page") or 1), 1)
    except Exception:
        page = 1
    try:
        page_size = min(max(int(request.args.get("page_size") or 24), 1), 100)
    except Exception:
        page_size = 24
    query = _media_asset_query()
    if search:
        needle = f"%{search}%"
        query = query.filter(
            or_(
                MediaAsset.title.ilike(needle),
                MediaAsset.alt_text.ilike(needle),
                MediaAsset.original_filename.ilike(needle),
                MediaAsset.object_key.ilike(needle),
                MediaAsset.public_url.ilike(needle),
            )
        )
    if source_type and source_type != "all":
        query = query.filter(MediaAsset.source_type == source_type)
    query = _filter_media_query_by_binding_status(query, binding_status)
    total = int(query.count())
    items = query.offset((page - 1) * page_size).limit(page_size).all()
    binding_counts = _binding_counts_for_asset_ids([getattr(item, "id", 0) for item in items])
    payload_items = []
    for item in items:
        payload = _serialize_media_asset(item)
        payload["binding_count"] = int(binding_counts.get(int(getattr(item, "id", 0) or 0), 0))
        payload_items.append(payload)
    return jsonify(
        {
            "page": page,
            "page_size": page_size,
            "total": total,
            "items": payload_items,
        }
    )

@bp.route("/admin/api/media/<int:asset_id>", methods=["GET"])
@admin_required
def admin_media_detail(asset_id: int):
    asset = db.session.get(MediaAsset, int(asset_id))
    if not asset:
        return jsonify({"error": "media asset not found"}), 404
    payload = _serialize_media_asset(asset)
    payload["binding_count"] = int(_binding_counts_for_asset_ids([asset.id]).get(int(asset.id), 0))
    references = _find_media_asset_references(asset)
    payload["reference_count"] = len(references)
    return jsonify({"asset": payload, "references": references}), 200


@bp.route("/admin/api/media/upload", methods=["POST"])
@admin_write_required
def admin_media_upload():
    bucket = str(current_app.config.get("MINIO_BUCKET") or "").strip()
    minio_client = _get_minio_client()
    if not bucket or not minio_client:
        return jsonify({"error": "MinIO is not configured"}), 400
    try:
        uploaded = request.files.get("file")
        source_type = _safe_media_source_type(request.form.get("source_type") or "library")
        title = str(request.form.get("title") or "").strip()
        alt_text = str(request.form.get("alt_text") or "").strip()
        image_info = _read_uploaded_media_image(uploaded)
        existing = MediaAsset.query.filter_by(
            sha256=image_info["sha256"],
            size_bytes=image_info["size_bytes"],
        ).order_by(MediaAsset.id.desc()).first()
        if existing:
            payload = _serialize_media_asset(existing)
            payload["binding_count"] = int(
                _binding_counts_for_asset_ids([existing.id]).get(int(existing.id), 0)
            )
            return jsonify({"ok": True, "asset": payload, "deduped": True}), 200

        object_key = _minio_media_object_key(source_type, image_info["sha256"], image_info["file_ext"])
        public_url = _minio_public_url(object_key)
        if not public_url:
            return jsonify({"error": "MinIO public base is not configured"}), 400

        minio_client.put_object(
            bucket,
            object_key,
            io.BytesIO(image_info["payload"]),
            length=image_info["size_bytes"],
            content_type=image_info["mime_type"],
        )
        actor = current_admin()
        asset = MediaAsset(
            bucket=bucket,
            object_key=object_key,
            public_url=public_url,
            mime_type=image_info["mime_type"],
            file_ext=image_info["file_ext"],
            size_bytes=image_info["size_bytes"],
            width=image_info["width"],
            height=image_info["height"],
            sha256=image_info["sha256"],
            title=title or Path(image_info["original_filename"]).stem,
            alt_text=alt_text,
            original_filename=image_info["original_filename"],
            source_type=source_type,
            created_by=int(actor.id) if actor else None,
            created_by_username=str(actor.username) if actor else "",
        )
        db.session.add(asset)
        db.session.commit()
        payload = _serialize_media_asset(asset)
        payload["binding_count"] = 0
        audit_admin_action(
            action="upload_media",
            table_name="media_assets",
            record_pk=str(asset.id),
            after=payload,
            user=actor,
        )
        return jsonify({"ok": True, "asset": payload, "deduped": False}), 200
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400


@bp.route("/admin/api/media/<int:asset_id>", methods=["POST"])
@admin_write_required
def admin_media_update(asset_id: int):
    asset = db.session.get(MediaAsset, int(asset_id))
    if not asset:
        return jsonify({"error": "media asset not found"}), 404
    payload = request.get_json(silent=True) or {}
    title = _clean_media_binding_value(payload.get("title"), 255)
    alt_text = _clean_media_binding_value(payload.get("alt_text"), 255)
    source_type = _safe_media_source_type(payload.get("source_type") or asset.source_type or "library")
    before = _serialize_media_asset(asset)
    try:
        asset.title = title or asset.title or Path(str(asset.original_filename or "")).stem
        asset.alt_text = alt_text
        asset.source_type = source_type
        db.session.add(asset)
        db.session.commit()
        after = _serialize_media_asset(asset)
        audit_admin_action(
            action="update_media",
            table_name="media_assets",
            record_pk=str(asset.id),
            before=before,
            after=after,
        )
        references = _find_media_asset_references(asset)
        after["binding_count"] = int(_binding_counts_for_asset_ids([asset.id]).get(int(asset.id), 0))
        after["reference_count"] = len(references)
        return jsonify({"ok": True, "asset": after, "references": references}), 200
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400


@bp.route("/admin/api/media/<int:asset_id>/bindings", methods=["POST"])
@admin_write_required
def admin_media_binding_create(asset_id: int):
    asset = db.session.get(MediaAsset, int(asset_id))
    if not asset:
        return jsonify({"error": "media asset not found"}), 404
    payload = request.get_json(silent=True) or {}
    binding_type = _safe_media_binding_type(payload.get("binding_type") or "")
    resource_name = _clean_media_binding_value(payload.get("resource_name"), 255)
    field_name = _clean_media_binding_value(payload.get("field_name"), 255)
    record_key = _clean_media_binding_value(payload.get("record_key"), 255)
    slot_key = _clean_media_binding_value(payload.get("slot_key"), 255)
    extra = payload.get("extra")

    if not resource_name:
        return jsonify({"error": "resource_name is required"}), 400
    if binding_type == "table_record_slot" and not slot_key:
        return jsonify({"error": "slot_key is required for table_record_slot"}), 400
    if binding_type == "site_asset" and not slot_key:
        return jsonify({"error": "slot_key is required for site_asset"}), 400

    actor = current_admin()
    binding = MediaBinding(
        asset_id=int(asset.id),
        binding_type=binding_type,
        binding_key=_media_binding_key(binding_type, resource_name, field_name, record_key, slot_key),
        resource_name=resource_name,
        field_name=field_name,
        record_key=record_key,
        slot_key=slot_key,
        extra_json=json.dumps(extra, ensure_ascii=False) if isinstance(extra, dict) else None,
        created_by=int(actor.id) if actor else None,
        created_by_username=str(actor.username) if actor else "",
    )
    try:
        db.session.add(binding)
        db.session.commit()
        payload = _serialize_media_binding(binding)
        audit_admin_action(
            action="create_media_binding",
            table_name="media_bindings",
            record_pk=str(binding.id),
            after=payload,
        )
        return jsonify({"ok": True, "binding": payload}), 200
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400


@bp.route("/admin/api/media/bindings/<int:binding_id>", methods=["DELETE"])
@admin_write_required
def admin_media_binding_delete(binding_id: int):
    binding = db.session.get(MediaBinding, int(binding_id))
    if not binding:
        return jsonify({"error": "media binding not found"}), 404
    before = _serialize_media_binding(binding)
    try:
        db.session.delete(binding)
        db.session.commit()
        audit_admin_action(
            action="delete_media_binding",
            table_name="media_bindings",
            record_pk=str(binding.id),
            before=before,
        )
        return jsonify({"ok": True}), 200
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400


@bp.route("/admin/api/media/<int:asset_id>", methods=["DELETE"])
@admin_write_required
def admin_media_delete(asset_id: int):
    asset = db.session.get(MediaAsset, int(asset_id))
    if not asset:
        return jsonify({"error": "media asset not found"}), 404
    references = _find_media_asset_references(asset)
    if references:
        return jsonify({"error": "media asset is still referenced", "references": references}), 409
    minio_client = _get_minio_client()
    bucket = str(current_app.config.get("MINIO_BUCKET") or "").strip()
    payload = _serialize_media_asset(asset)
    try:
        if minio_client and bucket and asset.object_key:
            try:
                minio_client.remove_object(bucket, asset.object_key)
            except Exception:
                pass
        db.session.delete(asset)
        db.session.commit()
        audit_admin_action(
            action="delete_media",
            table_name="media_assets",
            record_pk=str(asset_id),
            before=payload,
        )
        return jsonify({"ok": True}), 200
    except Exception as exc:
        db.session.rollback()
        return jsonify({"error": str(exc)}), 400


@bp.route("/api/media/<int:asset_id>", methods=["GET"])
def public_media_detail(asset_id: int):
    asset = db.session.get(MediaAsset, int(asset_id))
    if not asset:
        return jsonify({"error": "media asset not found"}), 404
    return jsonify(_serialize_media_asset(asset))


@bp.route("/chat/api/models", methods=["GET"])
def chat_model_options():
    settings = get_llm_settings(include_secrets=False)
    return jsonify(
        {
            "active_provider": settings.get("active_provider"),
            "active_model": settings.get("active_model"),
            "model_options": settings.get("model_options") or [],
            "ollama_models": settings.get("ollama_models") or [],
            "deepseek_models": settings.get("deepseek_models") or [],
            "xiaomi_models": settings.get("xiaomi_models") or [],
            "workbuddy_models": settings.get("workbuddy_models") or [],
        }
    )


@bp.route("/chat/api/application/profile", methods=["GET"])
def chat_application_profile():
    settings = get_llm_settings(include_secrets=False)
    visitor_id, created = _chat_visitor_id(create=True)
    response = jsonify(
        {
            "data": {
                "id": "ensure-chat",
                "storage_namespace": _chat_storage_namespace(visitor_id),
                "active_provider": settings.get("active_provider"),
                "active_model": settings.get("active_model"),
                "model_options": settings.get("model_options") or [],
            }
        }
    )
    if created:
        _set_chat_visitor_cookie(response, visitor_id)
    _disable_identity_caching(response)
    return response, 200


@bp.route("/chat/api/identity", methods=["GET"])
def chat_identity():
    visitor_id, created = _chat_visitor_id(create=True)
    response = jsonify(
        {
            "data": {
                "storage_namespace": _chat_storage_namespace(visitor_id),
            }
        }
    )
    if created:
        _set_chat_visitor_cookie(response, visitor_id)
    _disable_identity_caching(response)
    return response, 200


@bp.route("/chat/api/open", methods=["GET"])
def chat_open():
    visitor_id, created = _chat_visitor_id(create=True)
    chat_id = _create_chat_id(visitor_id)
    runtime_create_session(chat_id, _chat_storage_namespace(visitor_id))
    response = jsonify({"data": chat_id})
    if created:
        _set_chat_visitor_cookie(response, visitor_id)
    _disable_identity_caching(response)
    return response, 200


@bp.route("/chat/api/title", methods=["POST"])
def chat_title():
    payload = request.get_json(silent=True) or {}
    items = payload.get("messages") or []
    if not isinstance(items, list):
        items = []

    parts = []
    user_parts = []
    for item in items:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or item.get("text") or "").strip()[:_CHAT_MESSAGE_MAX_CHARS]
        if not content:
            continue
        role = item.get("role") or item.get("sender") or "user"
        role = "User" if role == "user" else "Assistant"
        if role == "Assistant" and _contains_internal_tool_markup(content):
            continue
        if role == "User":
            user_parts.append(content)
        parts.append(f"{role}: {content}")
        if len(parts) >= 10:
            break

    summary_input = "\n".join(parts).strip()
    if not summary_input:
        return jsonify({"title": "New chat"}), 200

    # Title generation is an internal helper call: always the active model,
    # never a client-supplied one.
    runtime = _get_llm_runtime()
    model = str(runtime.get("model") or "")
    user_text = " ".join(user_parts).strip()
    sample = user_text if user_text else summary_input
    cjk_count = len(re.findall(r"[\u4e00-\u9fff]", sample))
    latin_count = len(re.findall(r"[A-Za-z]", sample))
    use_chinese = cjk_count >= 6 and cjk_count >= latin_count
    if use_chinese:
        system_prompt = (
            "You generate conversation titles for ENSURE, the Encyclopedia of Suppressor tRNA research database. "
            "Do not answer the user's question or reinterpret ENSURE as a consumer brand. "
            "Summarize only the conversation topic. Use Chinese only. "
            "Return only a short title (max 14 Chinese characters). No quotes or explanations."
        )
    else:
        system_prompt = (
            "You generate conversation titles for ENSURE, the Encyclopedia of Suppressor tRNA research database. "
            "Do not answer the user's question or reinterpret ENSURE as a consumer brand. "
            "Summarize only the conversation topic. Use English only. "
            "Return only a short title (max 10 words). No quotes or explanations."
        )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": summary_input},
    ]
    title = ""
    try:
        for chunk, done in _llm_stream(runtime, messages, model=model):
            if chunk:
                title += chunk
            if done:
                break
    except Exception:
        title = ""

    title = title.replace("\n", " ").strip().strip('"').strip()
    if _contains_internal_tool_markup(title):
        title = ""
    if len(title) > 60:
        title = title[:60].rstrip() + "..."
    if not title:
        title = "New chat"
    return jsonify({"title": title}), 200


# ─────────────────────────────────────────────────────────────────────────────
# 当前页面感知（Current-page awareness）
#
# 前端随每次提问上报用户正在浏览的路由（``page_context``）。这属于客户端上报
# 的数据：必须做清洗与截断，只能用于给助手提供「用户在看什么」的情境信息，
# 永远不能当成可引用的文献/数据库证据（访客可以伪造它）。详情页会顺带从数据库
# 取出该条记录的字段，让助手真正能介绍页面内容。
# ─────────────────────────────────────────────────────────────────────────────
_PAGE_CONTEXT_MAX_CHARS = 4000
_PAGE_CONTEXT_QUERY_KEYS = 12
_PAGE_CONTEXT_RECORD_FIELDS = 18
_PAGE_CONTEXT_SKIP_FIELDS = {"js_origin_tRNA", "js_sup_tRNA", "pairwise_score", "Alignment"}

_PAGE_CONTEXT_ROUTES = {
    "/": "首页 Home：ENSURE 数据库入口，包含各模块导航与数据库概览。",
    "/codingvariationdisease": "列表页 Mutation-induced Disease：疾病与癌症相关的编码变异（missense / nonsense / frameshift）。",
    "/naturalsuptrna": "列表页 Natural sup-tRNA：实验验证的天然 suppressor tRNA。",
    "/trnatherapeutics": "列表页 Engineered sup-tRNA：工程化 suppressor tRNA 与治疗策略条目。",
    "/trnaelements": "列表页 tRNA Elements：tRNA modification/function、aaRS recognition、EF-Tu recognition 等功能元件。",
    "/blast": "工具页 Blast Search：按序列比对检索 tRNA。",
    "/download": "数据下载页 Download：导出单表或整站数据集。",
    "/aiyingying": "AI Assistant 对话页（荧荧助手）。",
    "/about": "About 页面：项目与团队信息。",
    "/audio": "Audio 页面：音视频/教学资源。",
    "/display": "结构展示页 Display：查看某条 tRNA 的二维/三维结构。",
}


def _clean_page_text(value, limit: int = 200) -> str:
    """清洗客户端上报的文本：去控制字符、压平换行、限长。"""
    raw = str(value if value is not None else "")
    raw = re.sub(r"[\x00-\x1f\x7f]+", " ", raw)
    return raw.strip()[:limit]


def _page_context_route_note(path: str) -> str:
    lowered = (path or "").strip().rstrip("/").lower() or "/"
    if lowered.startswith("/expanded/"):
        return (
            "条目详情页 Expanded：某一条 ENSURE 记录的完整信息，"
            "含序列、二级结构、结构可视化、逐位置对齐（Alignment）与参考文献。"
        )
    if lowered.startswith("/help"):
        return "帮助文档页 Help：使用说明、API 参考与站点地图。"
    for prefix, note in _PAGE_CONTEXT_ROUTES.items():
        if lowered == prefix or (prefix != "/" and lowered.startswith(prefix + "/")):
            return note
    return ""


def _page_context_record_lines(path: str) -> list:
    """详情页（/expanded/<key>）从数据库取出该条记录的关键字段。"""
    match = re.match(r"^/expanded/([^/?#]+)", path or "", flags=re.IGNORECASE)
    if not match:
        return []
    key = _clean_page_text(unquote(match.group(1)), 64)
    if not key:
        return []
    try:
        result = _query_table_rows(
            {
                "table": "Engineered_sup_tRNA",
                "search_column": "ENSURE_ID",
                "search_text": key,
                "page": 1,
                "page_size": 1,
            }
        )
    except Exception:
        return []
    rows = result.get("rows") if isinstance(result, dict) else None
    if not rows:
        return []
    row = rows[0] or {}
    lines = [f"- 该页面记录的数据库字段（表 Engineered_sup_tRNA，ENSURE_ID={key}）："]
    used = 0
    for field, value in row.items():
        if value is None or str(value).strip() == "":
            continue
        if field in _PAGE_CONTEXT_SKIP_FIELDS:
            continue
        text_value = _clean_page_text(value, 240)
        if not text_value:
            continue
        lines.append(f"  - {field}: {text_value}")
        used += 1
        if used >= _PAGE_CONTEXT_RECORD_FIELDS:
            break
    return lines


def _build_page_context_block(page_context) -> str:
    """把前端上报的当前页面整理成一段系统提示（不可作为证据引用）。"""
    if not isinstance(page_context, dict):
        return ""
    path = _clean_page_text(page_context.get("path"), 200)
    title = _clean_page_text(page_context.get("title"), 200)
    if not path and not title:
        return ""

    lines = ["## 用户当前浏览的页面（由网页前端上报，仅作情境信息，不是可引用证据）"]
    if title:
        lines.append(f"- 浏览器标题: {title}")
    if path:
        lines.append(f"- 路由路径: {path}")
    note = _page_context_route_note(path)
    if note:
        lines.append(f"- 页面类型: {note}")

    query = page_context.get("query")
    if isinstance(query, dict):
        pairs = []
        for key, value in list(query.items())[:_PAGE_CONTEXT_QUERY_KEYS]:
            key_text = _clean_page_text(key, 40)
            value_text = _clean_page_text(value, 120)
            if key_text and value_text:
                pairs.append(f"{key_text}={value_text}")
        if pairs:
            lines.append("- URL 查询参数: " + "; ".join(pairs))

    lines.extend(_page_context_record_lines(path))
    lines.append(
        "当用户询问「这个页面 / 当前页面 / 这一页」时，请结合上述信息介绍该页面及其内容；"
        "这些信息来自前端上报，不能作为文献或数据库证据引用（不要为它生成 [S] 引用）。"
    )
    return "\n".join(lines)[:_PAGE_CONTEXT_MAX_CHARS]


@bp.route("/chat/api/chat_message/<chat_id>", methods=["POST"])
def chat_message(chat_id):
    visitor_id, _ = _chat_visitor_id(create=False)
    if not _chat_id_belongs_to_visitor(chat_id, visitor_id):
        # Use 404 rather than 403 so a visitor cannot probe whether another
        # visitor's opaque chat identifier exists.
        return jsonify({"error": "chat session not found"}), 404
    payload = request.get_json(silent=True) or {}
    message = str(payload.get("message") or "").strip()
    if not message:
        return jsonify({"error": "missing message"}), 400
    if len(message) > _CHAT_MESSAGE_MAX_CHARS:
        return jsonify({"error": "message is too long"}), 413
    stream_requested = bool(payload.get("stream", True))
    visitor_namespace = _chat_storage_namespace(visitor_id)

    if bool(current_app.config.get("AI_RATE_LIMIT_ENABLE", True)):
        rate_decision = check_rate_limit(
            visitor_id,
            minute_limit=int(current_app.config.get("AI_REQUESTS_PER_MINUTE", 12)),
            day_limit=int(current_app.config.get("AI_REQUESTS_PER_DAY", 300)),
        )
        if not rate_decision.allowed:
            rate_trace = begin_request_trace(
                chat_id=chat_id,
                visitor_namespace=visitor_namespace,
                question=message,
                provider="",
                model="",
            )
            rate_trace.route = "rate_limit"
            rate_trace.mark("rate_limited", **rate_decision.public_metadata())
            rate_trace.finish(
                status="rate_limited",
                error_code=rate_decision.reason,
            )
            reset_request_trace()
            response = jsonify(
                {
                    "error": "AI request limit exceeded. 请求过于频繁，请稍后重试。",
                    "request_id": rate_trace.request_id,
                    "retry_after": rate_decision.retry_after,
                }
            )
            response.status_code = 429
            response.headers["Retry-After"] = str(rate_decision.retry_after)
            response.headers["X-Request-ID"] = rate_trace.request_id
            response.headers["Cache-Control"] = "no-store"
            return response

    security = detect_prompt_injection(message)

    # Visitor-facing chat has no model picker: the backend resolves the active
    # provider and rotates through its configured models. A client-supplied
    # model is deliberately ignored so nobody can pin the provider either.
    runtime = _apply_model_rotation(_apply_deepseek_thinking(_get_llm_runtime(), payload))
    model = str(runtime.get("model") or "")
    system_prompt = str(runtime.get("system_prompt") or "")
    page_context_block = _build_page_context_block(payload.get("page_context"))
    if page_context_block:
        system_prompt = f"{system_prompt}\n\n{page_context_block}"
    max_messages = int(runtime.get("max_messages") or 20)
    max_output_chars = max(1000, int(current_app.config.get("AI_MAX_OUTPUT_CHARS", 50000)))
    lang_detect = bool(current_app.config.get("LANG_DETECT_ENABLE", True))
    intent_router = bool(current_app.config.get("INTENT_ROUTER_ENABLE", True))
    lang = _detect_language(message) if lang_detect else "zh"
    intent = _classify_intent(message) if intent_router else "general"
    style_prompt = _style_prompt_for_intent(intent, lang)

    if not security.blocked:
        history = _normalize_client_history(payload.get("history"), max_messages)
        if history:
            _replace_chat_history(chat_id, history, max_messages)
        should_append_user = True
        if history:
            last = history[-1]
            if (
                str(last.get("role") or "") == "user"
                and str(last.get("content") or "").strip() == message
            ):
                should_append_user = False
        if should_append_user:
            _append_chat_message(chat_id, "user", message, max_messages)

    strict_evidence = bool(current_app.config.get("STRICT_EVIDENCE_MODE", False))
    force_evidence = _requires_strict_evidence(message)
    route_requires_retrieval = force_evidence or _evidence_required(message)
    session = _get_chat_session(chat_id)
    workflow = _apply_request_workflow_overrides(_get_ai_workflow_config(), payload)

    trace = begin_request_trace(
        chat_id=chat_id,
        visitor_namespace=visitor_namespace,
        question=message,
        provider=str(runtime.get("provider") or ""),
        model=model,
    )
    begin_model_budget(
        int(current_app.config.get("AI_MAX_MODEL_CALLS_PER_REQUEST", 20))
    )

    def _sse(payload_value: dict):
        event = {"request_id": trace.request_id}
        event.update(payload_value)
        return f"data: {json.dumps(event, ensure_ascii=False)}\n\n"

    def _bounded_answer(value: str) -> str:
        answer = str(value or "").strip()
        if len(answer) > max_output_chars:
            trace.mark("output_truncated", original_chars=len(answer), limit=max_output_chars)
            return answer[: max_output_chars - 3].rstrip() + "..."
        return answer

    def generate():
        complete = ""
        answer_pmids = []
        invalid_pmids = []
        final_status = "completed"
        error_code = ""
        provider_execution = None
        provider_fallback = None
        try:
            yield _sse({"type": "request", "status": "accepted"})
            trace.mark("stream_opened", security=security.public_metadata())

            if security.blocked:
                complete = fixed_security_refusal(message)
                trace.route = "security_block"
                trace.mark("security_blocked", categories=list(security.categories))
                yield _sse(
                    {
                        "type": "security",
                        "blocked": True,
                        "categories": list(security.categories),
                    }
                )
                yield _sse(
                    {
                        "type": "status",
                        "status": "Safety policy applied",
                        "detail": "The request was blocked before any model, database, file, or network access.",
                    }
                )
                yield _sse({"type": "content", "content": complete})
                yield _sse(
                    {
                        "type": "evidence",
                        "content": "No external retrieval was used.\n- Route: security_block\n- Basis: deterministic prompt-injection policy",
                        "sources": [],
                        "provider_execution": None,
                        "provider_fallback": None,
                    }
                )
                yield "data: [DONE]\n\n"
                return

            yield _sse(
                {
                    "type": "status",
                    "status": "Analyzing question",
                    "detail": "Checking the language, intent, and evidence requirements for your request.",
                }
            )
            yield _sse(
                {
                    "type": "status",
                    "status": "Routing request",
                    "detail": "Letting the conversation router decide whether this request should transform prior chat content, answer directly, or retrieve new evidence.",
                }
            )
            if not workflow.get("request_deep_review", True):
                yield _sse(
                    {
                        "type": "status",
                        "status": "Fast response mode",
                        "detail": "Deep retrieval review is disabled for this request. The assistant will use a single retrieval pass and skip the final critic.",
                    }
                )

            route_decision = _route_conversation_request(
                runtime,
                model,
                session.get("messages") or [],
                message,
                workflow,
                intent,
                route_requires_retrieval,
            )
            route_name = str(route_decision.get("route") or "knowledge_retrieval").strip().lower()
            trace.route = route_name
            trace.mark("route_decided", route=route_name)

            if route_name == "history_transform":
                transform_request = {
                    "type": str(route_decision.get("transform_type") or "rewrite"),
                    "source_text": str(route_decision.get("source_text") or "").strip(),
                    "target_language": str(route_decision.get("target_language") or "").strip(),
                    "reference_text": message,
                }
                source_role = str(route_decision.get("target_message_role") or "assistant").strip().lower()
                status_label = (
                    "Rewriting previous answer"
                    if source_role == "assistant"
                    else "Rewriting previous message"
                )
                yield _sse(
                    {
                        "type": "status",
                        "status": status_label,
                        "detail": "Using the routed conversation history target as the only source, without running database or literature retrieval.",
                    }
                )
                complete = _run_history_transform(
                    runtime, model, system_prompt, transform_request, message
                )
                if not complete:
                    complete = str(transform_request.get("source_text") or "").strip()
                complete = _bounded_answer(_sanitize_visible_answer(complete, message))
                if complete:
                    _append_chat_message(chat_id, "assistant", complete, max_messages)
                provider_execution = _provider_execution_metadata(runtime)
                provider_fallback = _provider_fallback_metadata(runtime)
                yield _sse(
                    {
                        "type": "status",
                        "status": "Delivering final answer",
                        "detail": "Returning the transformed answer directly from conversation history.",
                    }
                )
                if stream_requested:
                    for chunk in _stream_text_chunks(complete):
                        yield _sse({"type": "content", "content": chunk})
                else:
                    yield _sse({"type": "content", "content": complete})
                yield _sse(
                    {
                        "type": "evidence",
                        "content": _non_retrieval_evidence_text("history_transform", source_role),
                        "sources": [],
                        "provider_execution": provider_execution,
                        "provider_fallback": provider_fallback,
                    }
                )
                yield "data: [DONE]\n\n"
                return

            if route_name == "clarify":
                complete = str(route_decision.get("clarification_question") or "").strip()
                complete = complete or _default_clarification_question(message)
                _append_chat_message(chat_id, "assistant", complete, max_messages)
                yield _sse(
                    {
                        "type": "status",
                        "status": "Asking for clarification",
                        "detail": "The conversation router could not safely identify the exact target or evidence need, so the assistant is asking a focused follow-up question.",
                    }
                )
                yield _sse(
                    {
                        "type": "status",
                        "status": "Delivering final answer",
                        "detail": "Returning a clarification request before any retrieval is attempted.",
                    }
                )
                if stream_requested:
                    for chunk in _stream_text_chunks(complete):
                        yield _sse({"type": "content", "content": chunk})
                else:
                    yield _sse({"type": "content", "content": complete})
                yield _sse(
                    {
                        "type": "evidence",
                        "content": _non_retrieval_evidence_text("clarify"),
                        "sources": [],
                        "provider_execution": None,
                        "provider_fallback": None,
                    }
                )
                yield "data: [DONE]\n\n"
                return

            if route_name == "direct_answer":
                yield _sse(
                    {
                        "type": "status",
                        "status": "Drafting final answer",
                        "detail": "Answering directly from the conversation context without starting retrieval.",
                    }
                )
                yield _sse(
                    {
                        "type": "status",
                        "status": "Delivering final answer",
                        "detail": "Streaming provider deltas from the direct-answer path.",
                    }
                )
                if stream_requested:
                    for chunk in _run_direct_answer_stream(
                        runtime,
                        system_prompt,
                        session.get("messages") or [],
                        style_prompt,
                        message,
                        model=model,
                    ):
                        complete += chunk
                        yield _sse({"type": "content", "content": chunk})
                else:
                    complete = _run_direct_answer(
                        runtime,
                        system_prompt,
                        session.get("messages") or [],
                        style_prompt,
                        message,
                        model=model,
                    )
                    yield _sse({"type": "content", "content": complete})
                complete = _bounded_answer(_sanitize_visible_answer(complete, message))
                if not complete:
                    raise RuntimeError("empty direct answer")
                _append_chat_message(chat_id, "assistant", complete, max_messages)
                provider_execution = _provider_execution_metadata(runtime)
                provider_fallback = _provider_fallback_metadata(runtime)
                yield _sse(
                    {
                        "type": "evidence",
                        "content": _non_retrieval_evidence_text("direct_answer"),
                        "sources": [],
                        "provider_execution": provider_execution,
                        "provider_fallback": provider_fallback,
                    }
                )
                yield "data: [DONE]\n\n"
                return

            rag_context, rag_evidence, retrieval_status = _rag_retrieve_for_request(
                message
            )
            trace.semantic_status = str(retrieval_status.get("status") or "")
            trace.mark(
                "retrieval_status",
                status=trace.semantic_status,
                degraded=bool(retrieval_status.get("degraded")),
                channels=retrieval_status.get("deterministic_channels") or [],
            )
            yield _sse({"type": "retrieval_status", **retrieval_status})

            orchestration = _iter_orchestrate_retrieval(
                message,
                rag_context,
                rag_evidence,
                workflow,
            )
            orchestration_result = {}
            while True:
                try:
                    orchestration_event = next(orchestration)
                except StopIteration as stop:
                    orchestration_result = stop.value or {}
                    break
                if orchestration_event.get("type") == "tool":
                    trace.tool_steps += 1
                yield _sse(orchestration_event)

            tool_cache = orchestration_result.get("cache") or {}
            tool_signals = orchestration_result.get("signals") or _fresh_tool_signals()
            tool_trace = orchestration_result.get("tool_trace") or []
            trace.tool_steps = len(tool_trace)
            trace.mark(
                "retrieval_complete",
                stop_reason=orchestration_result.get("stop_reason"),
                tool_steps=len(tool_trace),
                rounds=len(orchestration_result.get("rounds") or []),
            )

            context_local = str(orchestration_result.get("context") or "").strip()
            evidence_local = str(orchestration_result.get("evidence") or "").strip()
            if ((strict_evidence and _evidence_required(message)) or force_evidence) and not evidence_local:
                allowed = _strict_allowed_response(message)
                complete = allowed or "当前数据中找不到"
                _append_chat_message(chat_id, "assistant", complete, max_messages)
                yield _sse({"type": "content", "content": complete})
                yield _sse(
                    {
                        "type": "evidence",
                        "content": _format_evidence_block(evidence_local),
                        "sources": [],
                        "provider_execution": None,
                        "provider_fallback": None,
                        "retrieval_status": retrieval_status,
                    }
                )
                yield "data: [DONE]\n\n"
                return

            yield _sse(
                {
                    "type": "status",
                    "status": "Drafting final answer",
                    "detail": "Synthesizing the accumulated evidence into a single grounded final answer.",
                }
            )
            finalizer = _finalize_answer(
                runtime,
                system_prompt,
                session.get("messages") or [],
                message,
                style_prompt,
                rag_context,
                rag_evidence,
                tool_cache,
                tool_signals,
                tool_trace,
                workflow,
            )
            final_result = {}
            while True:
                try:
                    yield _sse(next(finalizer))
                except StopIteration as stop:
                    final_result = stop.value or {}
                    break

            complete = str(final_result.get("answer") or "").strip()
            context_local = str(final_result.get("context") or context_local).strip()
            evidence_local = str(final_result.get("evidence") or evidence_local).strip()
            sources_local = final_result.get("sources") or []
            if not isinstance(sources_local, list):
                sources_local = []
            if not sources_local:
                sources_local = _build_structured_sources(
                    rag_evidence, tool_cache, tool_trace
                )
            provider_execution = final_result.get("provider_execution")
            provider_fallback = final_result.get("provider_fallback")
            if not complete:
                complete = "No answer could be generated from the available evidence."
            complete = _bounded_answer(complete)

            complete, answer_source_ids, removed_source_ids = (
                _validate_answer_source_citations(
                    complete,
                    sources_local,
                    require_citation=bool(sources_local),
                )
            )
            answer_pmids, invalid_pmids = _check_answer_pmids(complete, context_local)
            removed_pmids = list(invalid_pmids)
            if invalid_pmids:
                complete = _remove_invalid_pmids(complete, invalid_pmids)
                answer_pmids, invalid_pmids = _check_answer_pmids(
                    complete, context_local
                )
            complete = _bounded_answer(complete)
            _append_chat_message(chat_id, "assistant", complete, max_messages)

            yield _sse(
                {
                    "type": "status",
                    "status": "Delivering final answer",
                    "detail": "Streaming the final reviewed answer and packaging the supporting evidence trace.",
                }
            )
            if stream_requested:
                for chunk in _stream_text_chunks(complete):
                    yield _sse({"type": "content", "content": chunk})
            else:
                yield _sse({"type": "content", "content": complete})
            evidence_text = _format_evidence_block(evidence_local, sources_local)
            if answer_pmids:
                evidence_text += "\n\nAnswer PMIDs: " + ", ".join(answer_pmids)
            if removed_pmids:
                evidence_text += "\nInvalid PMIDs removed: " + ", ".join(removed_pmids)
            if removed_source_ids:
                evidence_text += "\nInvalid source citations removed: " + ", ".join(
                    removed_source_ids
                )
            yield _sse(
                {
                    "type": "evidence",
                    "content": evidence_text,
                    "sources": sources_local,
                    "provider_execution": provider_execution,
                    "provider_fallback": provider_fallback,
                    "citation_validation": {
                        "cited_source_ids": answer_source_ids,
                        "removed_source_ids": removed_source_ids,
                    },
                    "retrieval_status": retrieval_status,
                }
            )
        except ModelBudgetExceeded:
            final_status = "budget_exhausted"
            error_code = "model_budget_exceeded"
            trace.mark("model_budget_exceeded")
            yield _sse(
                {
                    "type": "error",
                    "code": "model_budget_exceeded",
                    "content": "本次请求的模型调用预算已用完，请缩小问题范围后重试。",
                }
            )
        except Exception:
            final_status = "failed"
            error_code = "unhandled_stream_error"
            current_app.logger.exception("Unhandled assistant chat stream failure")
            yield _sse(
                {
                    "type": "error",
                    "content": "Unable to complete this request safely. Please try again later. 暂时无法安全完成此请求，请稍后重试。",
                }
            )
        finally:
            trace.finish(
                status=final_status,
                output_chars=len(complete),
                error_code=error_code,
                provider_execution=provider_execution,
                provider_fallback=provider_fallback,
            )
            reset_request_trace()
            reset_model_budget()
        yield "data: [DONE]\n\n"

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "X-Request-ID": trace.request_id,
    }
    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers=headers,
    )


@bp.route("/embedding/rebuild", methods=["POST"])
@admin_write_required
def embedding_rebuild():
    cfg = _get_embedding_config()
    enable = cfg["enable"]
    model = cfg["model"]
    index_path = cfg["index_path"]
    if not enable:
        return jsonify({"error": "embedding disabled"}), 400
    items = _build_embedding_index(
        cfg["service_url"],
        model,
        cfg["timeout"],
    )
    return jsonify({"ok": True, "count": len(items), "index_path": index_path}), 200

@bp.route("/search", methods=["GET", "POST"])
@bp.route("/search/", methods=["GET", "POST"])
def search():
    # 健康检查或简单监控
    if request.method == "GET":
        return "OK", 200

    # POST：实际搜索
    data = request.get_json(silent=True) or {}

    try:
        if data.get("tables"):
            topn = _attach_alignment_result_media(search_in_mysql(data, db.engine))
        else:
            topn = search_in_csvs(data)
        return jsonify(topn), 200
    except Exception as e:
        # 尽量返回可读错误
        return jsonify({"error": str(e)}), 400


def _error_result(message: str, status: int = 400) -> dict:
    return {"error": message, "status": status}

def _query_table_info(table: str) -> dict:
    if not table:
        return _error_result("missing table", 400)
    insp = db.inspect(db.engine)
    if table not in insp.get_table_names():
        return _error_result(f"Table '{table}' does not exist", 400)
    cols = insp.get_columns(table)
    return {
        "table": table,
        "columns": [{"name": c["name"], "type": str(c["type"])} for c in cols],
    }


def _query_table_count(data: dict) -> dict:
    data = data or {}
    table = _normalize_public_table_name(data.get("table"))
    if not table:
        return _error_result("table must be one of the public count tables", 400)
    insp = db.inspect(db.engine)
    if table not in insp.get_table_names():
        return _error_result(f"Table '{table}' does not exist", 404)
    try:
        with db.engine.connect() as conn:
            total = conn.execute(text(f"SELECT COUNT(*) FROM `{table}`")).scalar()
    except Exception as exc:
        return _error_result(str(exc), 500)
    return {"table": table, "total": int(total or 0)}


def _query_table_rows(data: dict) -> dict:
    data = data or {}
    table = data.get("table")
    if not table:
        return _error_result("missing table", 400)

    page = int(data.get("page") or 1)
    page_size = int(data.get("page_size") or 10)
    page = max(1, page)
    page_size = max(1, min(page_size, 500))

    search_text = (data.get("search_text") or "").strip()
    search_column = data.get("search_column") or ""
    search_values = data.get("search_values") or []
    if isinstance(search_values, str):
        search_values = [v for v in search_values.split(",") if v.strip()]
    search_values = [str(v) for v in search_values if v is not None and str(v).strip()]
    sort_by = data.get("sort_by") or ""
    sort_order = _normalize_sort_order(data.get("sort_order"))
    ci = bool(data.get("case_insensitive", True))
    use_fulltext = bool(data.get("use_fulltext", True))
    fulltext_index = data.get("fulltext_index") or "ft_all"

    insp = db.inspect(db.engine)
    if table not in insp.get_table_names():
        return _error_result(f"Table '{table}' does not exist", 400)

    columns = [c["name"] for c in insp.get_columns(table)]
    if not columns:
        return _error_result(f"Table '{table}' has no columns", 400)
    if search_column and search_column not in columns:
        return _error_result(f"Column '{search_column}' not in table '{table}'", 400)
    if sort_by and sort_by not in columns:
        return _error_result(f"Column '{sort_by}' not in table '{table}'", 400)
    if not sort_by:
        sort_by = columns[0]

    # ENSURE_ID normalization: allow ENSURE_0001 to match ensure-1, etc.
    ensure_ids = _extract_ensure_ids(search_text)
    ensure_col = _find_column(columns, ["ensure_id", "ensureid", "ensure"])
    if ensure_ids and ensure_col and (not search_column or search_column == ensure_col):
        search_column = ensure_col
        variants = _expand_ensure_ids(ensure_ids)
        if variants:
            search_values = variants
            search_text = ""
    if search_column and "ensure" in str(search_column).lower() and search_values:
        variants = _expand_ensure_ids(search_values)
        if variants:
            search_values = variants

    fulltext_columns = _get_fulltext_columns(table, fulltext_index) if use_fulltext else []
    where_sql, params, _ = _build_search_filter(
        search_text,
        search_column,
        columns,
        ci,
        use_fulltext,
        fulltext_columns,
        search_values,
    )
    filters = data.get("filters") or []
    if not isinstance(filters, list):
        return _error_result("filters must be a list", 400)
    for f in filters:
        col = f.get("column")
        if col and col not in columns:
            return _error_result(f"Column '{col}' not in table '{table}'", 400)
    filter_sql, filter_params = _build_filters_clause(filters, columns, ci)
    where_sql = _merge_where(where_sql, filter_sql)
    params = {**params, **filter_params}
    count_sql = text(f"SELECT COUNT(*) AS total FROM `{table}` {where_sql}")
    row_offset = (page - 1) * page_size
    query_sql = (
        text(
            f"SELECT * FROM `{table}` {where_sql} "
            f"ORDER BY `{sort_by}` {sort_order} "
            f"LIMIT :limit OFFSET :offset"
        )
        .bindparams(bindparam("limit", type_=Integer))
        .bindparams(bindparam("offset", type_=Integer))
    )

    try:
        with db.engine.connect() as conn:
            total = conn.execute(count_sql, params).scalar() or 0
            rows = conn.execute(
                query_sql,
                {**params, "limit": page_size, "offset": row_offset},
            ).fetchall()
    except Exception as e:
        return _error_result(str(e), 500)

    try:
        results = [dict(r._mapping) for r in rows]
    except AttributeError:
        results = [dict(r) for r in rows]

    for idx, row in enumerate(results):
        if "__rowid" not in row:
            row["__rowid"] = row_offset + idx + 1

    results = _attach_public_row_media_bindings(table, results, columns)

    return {
        "table": table,
        "page": page,
        "page_size": page_size,
        "total": int(total),
        "rows": results,
    }

def _query_table_stats(data: dict) -> dict:
    data = data or {}
    table = data.get("table")
    if not table:
        return _error_result("missing table", 400)

    stats = data.get("stats") or []
    if isinstance(stats, str):
        stats = [stats]
    if not stats:
        return _error_result("stats is required", 400)

    search_text = (data.get("search_text") or "").strip()
    search_column = data.get("search_column") or ""
    search_values = data.get("search_values") or []
    if isinstance(search_values, str):
        search_values = [v for v in search_values.split(",") if v.strip()]
    search_values = [str(v) for v in search_values if v is not None and str(v).strip()]
    ci = bool(data.get("case_insensitive", True))
    use_fulltext = bool(data.get("use_fulltext", True))
    fulltext_index = data.get("fulltext_index") or "ft_all"

    insp = db.inspect(db.engine)
    if table not in insp.get_table_names():
        return _error_result(f"Table '{table}' does not exist", 400)

    columns = [c["name"] for c in insp.get_columns(table)]
    if search_column and search_column not in columns:
        return _error_result(f"Column '{search_column}' not in table '{table}'", 400)

    fulltext_columns = _get_fulltext_columns(table, fulltext_index) if use_fulltext else []
    where_sql, params, _ = _build_search_filter(
        search_text,
        search_column,
        columns,
        ci,
        use_fulltext,
        fulltext_columns,
        search_values,
    )
    filters = data.get("filters") or []
    if not isinstance(filters, list):
        return _error_result("filters must be a list", 400)
    for f in filters:
        col = f.get("column")
        if col and col not in columns:
            return _error_result(f"Column '{col}' not in table '{table}'", 400)
    filter_sql, filter_params = _build_filters_clause(filters, columns, ci)
    where_sql = _merge_where(where_sql, filter_sql)
    params = {**params, **filter_params}
    result = {"table": table}

    try:
        with db.engine.connect() as conn:
            # Backward-compatible string stats
            if "allele_heatmap" in stats:
                required_cols = ["GENOMIC_REF_ALLELE", "GENOMIC_MUT_ALLELE"]
                for col in required_cols:
                    if col not in columns:
                        return _error_result(f"Column '{col}' not in table '{table}'", 400)
                extra = (
                    "`GENOMIC_REF_ALLELE` IS NOT NULL AND `GENOMIC_REF_ALLELE` <> '' "
                    "AND `GENOMIC_MUT_ALLELE` IS NOT NULL AND `GENOMIC_MUT_ALLELE` <> ''"
                )
                heatmap_where = where_sql
                if heatmap_where:
                    heatmap_where = f"{heatmap_where} AND {extra}"
                else:
                    heatmap_where = f"WHERE {extra}"
                sql = text(
                    f"SELECT `GENOMIC_REF_ALLELE` AS ref, "
                    f"`GENOMIC_MUT_ALLELE` AS mut, "
                    f"COUNT(*) AS count "
                    f"FROM `{table}` {heatmap_where} "
                    f"GROUP BY `GENOMIC_REF_ALLELE`, `GENOMIC_MUT_ALLELE`"
                )
                rows = conn.execute(sql, params).fetchall()
                result["allele_heatmap"] = [
                    {"ref": r[0], "mut": r[1], "count": int(r[2])} for r in rows
                ]
            if "disease_wordcloud" in stats:
                disease_col = _find_column(columns, ["DISEASE", "Disease", "disease"])
                if not disease_col:
                    return _error_result(f"Column 'DISEASE' not in table '{table}'", 400)
                extra = f"`{disease_col}` IS NOT NULL AND `{disease_col}` <> ''"
                disease_where = _merge_where(where_sql, extra)
                sql = text(f"SELECT `{disease_col}` FROM `{table}` {disease_where}")
                rows = conn.execute(sql, params).fetchall()
                counter = {}
                for row in rows:
                    cell = row[0]
                    if cell is None:
                        continue
                    for part in re.split(r"[;/]", str(cell)):
                        name = part.strip()
                        if not name:
                            continue
                        counter[name] = counter.get(name, 0) + 1
                items = sorted(counter.items(), key=lambda x: x[1], reverse=True)
                result["disease_wordcloud"] = [
                    {"name": k, "value": int(v)} for k, v in items
                ]
            if "organism_wordcloud" in stats:
                org_col = _find_column(columns, ["Organism", "Species", "organism", "species"])
                if not org_col:
                    return _error_result(f"Column 'Organism/Species' not in table '{table}'", 400)
                extra = f"`{org_col}` IS NOT NULL AND `{org_col}` <> ''"
                org_where = _merge_where(where_sql, extra)
                sql = text(
                    f"SELECT `{org_col}` AS label, COUNT(*) AS count "
                    f"FROM `{table}` {org_where} "
                    f"GROUP BY `{org_col}` ORDER BY count DESC LIMIT 200"
                )
                rows = conn.execute(sql, params).fetchall()
                result["organism_wordcloud"] = [
                    {"name": r[0], "value": int(r[1])} for r in rows
                ]

            # Advanced stats definitions
            for stat in stats:
                if isinstance(stat, str):
                    continue
                if not isinstance(stat, dict):
                    continue
                name = stat.get("name") or "stat"
                stat_type = stat.get("type") or ""
                stat_filters = stat.get("filters") or []
                stat_where = where_sql
                stat_params = dict(params)
                if stat_filters:
                    clause, clause_params = _build_stat_filters(stat_filters, columns, ci)
                    stat_where = _merge_where(stat_where, clause)
                    stat_params.update(clause_params)
                if stat_type in ("value_counts", "counts_by_column"):
                    column = stat.get("column")
                    if not column or column not in columns:
                        return _error_result(f"Column '{column}' not in table '{table}'", 400)
                    extra = f"`{column}` IS NOT NULL AND `{column}` <> ''"
                    stat_where = _merge_where(stat_where, extra)
                    split_regex = stat.get("split_regex") or ""
                    top_n = int(stat.get("top_n") or 0)
                    result[name] = _value_counts(
                        conn, table, column, stat_where, stat_params, split_regex, top_n
                    )
                elif stat_type == "distinct_count":
                    column = stat.get("column")
                    if not column or column not in columns:
                        return _error_result(f"Column '{column}' not in table '{table}'", 400)
                    extra = f"`{column}` IS NOT NULL AND `{column}` <> ''"
                    stat_where = _merge_where(stat_where, extra)
                    sql = text(
                        f"SELECT COUNT(DISTINCT `{column}`) AS cnt FROM `{table}` {stat_where}"
                    )
                    cnt = conn.execute(sql, stat_params).scalar() or 0
                    result[name] = {"column": column, "count": int(cnt)}
                elif stat_type == "matrix_counts":
                    x_col = stat.get("x_column")
                    y_col = stat.get("y_column")
                    if not x_col or x_col not in columns:
                        return _error_result(f"Column '{x_col}' not in table '{table}'", 400)
                    if not y_col or y_col not in columns:
                        return _error_result(f"Column '{y_col}' not in table '{table}'", 400)
                    extra = (
                        f"`{x_col}` IS NOT NULL AND `{x_col}` <> '' "
                        f"AND `{y_col}` IS NOT NULL AND `{y_col}` <> ''"
                    )
                    stat_where = _merge_where(stat_where, extra)
                    result[name] = _matrix_counts(
                        conn, table, x_col, y_col, stat_where, stat_params
                    )
                elif stat_type == "codon_change_heatmap":
                    column = stat.get("column")
                    if not column or column not in columns:
                        return _error_result(f"Column '{column}' not in table '{table}'", 400)
                    extra = f"`{column}` IS NOT NULL AND `{column}` <> ''"
                    stat_where = _merge_where(stat_where, extra)
                    exclude_regex = stat.get("exclude_mut_regex") or ""
                    result[name] = _codon_change_heatmap(
                        conn, table, column, stat_where, stat_params, exclude_regex
                    )
                elif stat_type:
                    return _error_result(f"unsupported stats type '{stat_type}'", 400)

        return result
    except Exception as e:
        return _error_result(str(e), 500)

@bp.route("/table_info", methods=["GET"])
def table_info():
    """
    GET /table_info?table=Engineered_sup_tRNA
    列出表的列名与类型，方便核对
    """
    table = request.args.get("table")
    result = _query_table_info(table)
    if result.get("error"):
        status = result.pop("status", 400)
        return jsonify(result), status
    return jsonify(result)


@bp.route("/table_rows", methods=["POST"])
def table_rows():
    """
    JSON:
    {
      "table": "coding_variation_cancer",
      "page": 1,
      "page_size": 10,
      "search_text": "tp53",
      "search_column": "GENE_NAME",   # 空字符串表示全列
      "sort_by": "GENE_NAME",
      "sort_order": "asc",            # asc | desc | ascend | descend
      "case_insensitive": true
    }
    """
    data = request.get_json(silent=True) or {}
    result = _query_table_rows(data)
    if result.get("error"):
        status = result.pop("status", 400)
        return jsonify(result), status
    return jsonify(result)


@bp.route("/table_stats", methods=["POST"])
def table_stats():
    """
    JSON:
    {
      "table": "coding_variation_cancer",
      "stats": ["allele_heatmap", "disease_wordcloud"],
      "search_text": "",
      "search_column": "",
      "case_insensitive": true
    }
    """
    data = request.get_json(silent=True) or {}
    result = _query_table_stats(data)
    if result.get("error"):
        status = result.pop("status", 400)
        return jsonify(result), status
    return jsonify(result)


@bp.route("/download_table", methods=["GET"])
def download_table():
    table = (request.args.get("table") or "").strip()
    fmt = (request.args.get("format") or "csv").strip().lower()
    force = str(request.args.get("force") or "").lower() in ("1", "true", "yes")
    direct = str(request.args.get("direct") or "").lower() in ("1", "true", "yes")
    async_mode = str(request.args.get("async") or "").lower() in ("1", "true", "yes")
    if fmt not in ("csv", "tsv"):
        return jsonify({"error": "format must be csv or tsv"}), 400
    if not table:
        return jsonify({"error": "table is required"}), 400
    if table in {"alembic_version", "table_meta"}:
        return jsonify({"error": "table not allowed"}), 400

    _, col_names = _get_table_columns(table)
    if not col_names:
        return jsonify({"error": f"table '{table}' not found"}), 404

    signature = _get_table_signature(table)
    if not signature:
        return jsonify({"error": "could not determine table signature"}), 500

    export_dir = _get_export_cache_dir()
    os.makedirs(export_dir, exist_ok=True)
    cache_name = f"{table}_{fmt}_{signature}.{fmt}"
    cache_path = os.path.join(export_dir, cache_name)

    minio_client = None
    bucket = current_app.config.get("MINIO_BUCKET")
    minio_key = _minio_object_key(table, fmt, signature)
    public_url = _minio_public_url(minio_key)
    try:
        minio_client = _get_minio_client()
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 500

    if minio_client and bucket and public_url and not force:
        exists, err = _minio_object_status(minio_client, bucket, minio_key)
        if err:
            return jsonify({"error": f"minio stat failed: {err}"}), 500
        if exists:
            if direct:
                return redirect(public_url, code=302)
            return _minio_stream_response(minio_client, bucket, minio_key, table, fmt)

    if async_mode and minio_client and bucket and public_url:
        task_key = f"table:{table}:{fmt}:{signature}"
        _start_task(
            task_key,
            _run_table_export,
            current_app._get_current_object(),
            table,
            fmt,
            signature,
            task_key,
        )
        return jsonify({"status": "generating"}), 202

    if os.path.exists(cache_path) and not force and not minio_client:
        return send_file(
            cache_path,
            as_attachment=True,
            download_name=f"{table}.{fmt}",
            mimetype="text/csv; charset=utf-8"
            if fmt == "csv"
            else "text/tab-separated-values; charset=utf-8",
        )

    delimiter = "," if fmt == "csv" else "\t"
    tmp_path = f"{cache_path}.tmp-{os.getpid()}"
    sql = text(f"SELECT * FROM `{table}`")
    with db.engine.connect() as conn:
        result = conn.execution_options(stream_results=True).execute(sql)
        with open(tmp_path, "w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, delimiter=delimiter, lineterminator="\n")
            writer.writerow(result.keys())
            for row in result:
                writer.writerow([_csv_safe(v) for v in row])
    os.replace(tmp_path, cache_path)

    if minio_client and bucket and public_url:
        try:
            minio_client.fput_object(
                bucket,
                minio_key,
                cache_path,
                content_type="text/csv" if fmt == "csv" else "text/tab-separated-values",
            )
            @after_this_request
            def _cleanup(response):
                try:
                    os.remove(cache_path)
                except OSError:
                    pass
                return response
            if direct:
                return redirect(public_url, code=302)
            return _minio_stream_response(minio_client, bucket, minio_key, table, fmt)
        except Exception as exc:
            return jsonify({"error": f"minio upload failed: {exc}"}), 500

    return send_file(
        cache_path,
        as_attachment=True,
        download_name=f"{table}.{fmt}",
        mimetype="text/csv; charset=utf-8"
        if fmt == "csv"
        else "text/tab-separated-values; charset=utf-8",
    )


@bp.route("/download_table_status", methods=["GET"])
def download_table_status():
    table = (request.args.get("table") or "").strip()
    fmt = (request.args.get("format") or "csv").strip().lower()
    if fmt not in ("csv", "tsv"):
        return jsonify({"error": "format must be csv or tsv"}), 400
    if not table:
        return jsonify({"error": "table is required"}), 400
    if table in {"alembic_version", "table_meta"}:
        return jsonify({"error": "table not allowed"}), 400

    signature = _get_table_signature(table)
    if not signature:
        return jsonify({"error": "could not determine table signature"}), 500

    try:
        minio_client = _get_minio_client()
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 500
    bucket = current_app.config.get("MINIO_BUCKET")
    minio_key = _minio_object_key(table, fmt, signature)
    public_url = _minio_public_url(minio_key)
    if minio_client and bucket and public_url:
        exists, err = _minio_object_status(minio_client, bucket, minio_key)
        if err:
            return jsonify({
                "status": "error",
                "error": err,
                "signature": signature,
                "key": minio_key,
                "url": public_url,
            }), 500
        if exists:
            return jsonify({"status": "ready", "url": public_url})

    task_key = f"table:{table}:{fmt}:{signature}"
    state = _EXPORT_TASKS.get(task_key)
    if state and state.get("status") == "error":
        return jsonify({
            "status": "error",
            "error": state.get("error"),
            "signature": signature,
            "key": minio_key,
            "url": public_url,
            "progress": state.get("progress", 0),
            "message": state.get("message"),
        }), 500
    _start_task(
        task_key,
        _run_table_export,
        current_app._get_current_object(),
        table,
        fmt,
        signature,
        task_key,
    )
    state = _EXPORT_TASKS.get(task_key) or {}
    return jsonify({
        "status": "generating",
        "signature": signature,
        "key": minio_key,
        "url": public_url,
        "progress": state.get("progress", 0),
        "message": state.get("message"),
    }), 202


@bp.route("/download_bundle_status", methods=["GET"])
def download_bundle_status():
    fmt = (request.args.get("format") or "csv").strip().lower()
    if fmt not in ("csv", "tsv"):
        return jsonify({"error": "format must be csv or tsv"}), 400

    signature_map = _get_table_signature_map(EXPORT_TABLES)
    signature = _bundle_signature_from_map(signature_map, fmt)
    try:
        minio_client = _get_minio_client()
    except RuntimeError as exc:
        return jsonify({"error": str(exc)}), 500
    bucket = current_app.config.get("MINIO_BUCKET")
    bundle_key = _bundle_object_key(fmt, signature)
    public_url = _minio_public_url(bundle_key)
    if minio_client and bucket and public_url:
        exists, err = _minio_object_status(minio_client, bucket, bundle_key)
        if err:
            return jsonify({
                "status": "error",
                "error": err,
                "signature": signature,
                "key": bundle_key,
                "url": public_url,
            }), 500
        if exists:
            return jsonify({"status": "ready", "url": public_url})

    task_key = f"bundle:{fmt}:{signature}"
    state = _EXPORT_TASKS.get(task_key)
    if state and state.get("status") == "error":
        return jsonify({
            "status": "error",
            "error": state.get("error"),
            "signature": signature,
            "key": bundle_key,
            "url": public_url,
            "progress": state.get("progress", 0),
            "message": state.get("message"),
        }), 500
    _start_task(
        task_key,
        _run_bundle_export,
        current_app._get_current_object(),
        fmt,
        signature_map,
        task_key,
    )
    state = _EXPORT_TASKS.get(task_key) or {}
    return jsonify({
        "status": "generating",
        "signature": signature,
        "key": bundle_key,
        "url": public_url,
        "progress": state.get("progress", 0),
        "message": state.get("message"),
    }), 202


@bp.route("/export_warm", methods=["POST"])
def export_warm():
    data = request.get_json(silent=True) or {}
    tables = data.get("tables") or EXPORT_TABLES
    if isinstance(tables, str):
        tables = [t.strip() for t in tables.split(",") if t.strip()]
    formats = data.get("formats") or ["csv"]
    if isinstance(formats, str):
        formats = [f.strip() for f in formats.split(",") if f.strip()]
    start_export_warmup(current_app._get_current_object(), tables, formats)
    return jsonify({"status": "started", "tables": tables, "formats": formats}), 202


@bp.route("/table_fulltext_rebuild", methods=["POST"])
def table_fulltext_rebuild():
    """
    JSON:
    {
      "table": "coding_variation_cancer",
      "index_name": "ft_all",
      "columns": ["GENE_NAME", "ENSEMBL_ID", ...]
    }
    """
    data = request.get_json(silent=True) or {}
    table = data.get("table")
    if not table:
        return jsonify({"error": "missing table"}), 400

    index_name = data.get("index_name") or "ft_all"
    cols = data.get("columns") or []

    insp = db.inspect(db.engine)
    if table not in insp.get_table_names():
        return jsonify({"error": f"Table '{table}' does not exist"}), 400

    table_columns = [c["name"] for c in insp.get_columns(table)]
    if not cols:
        cols = [c for c in table_columns if c != "search_blob"]
    for col in cols:
        if col not in table_columns:
            return jsonify({"error": f"Column '{col}' not in table '{table}'"}), 400

    try:
        with db.engine.begin() as conn:
            # Drop existing fulltext index if present
            check = conn.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.statistics "
                    "WHERE TABLE_SCHEMA = :db AND TABLE_NAME = :table "
                    "AND INDEX_NAME = :idx AND INDEX_TYPE = 'FULLTEXT'"
                ),
                {"db": db.engine.url.database, "table": table, "idx": index_name},
            ).scalar()
            if check and int(check) > 0:
                conn.execute(text(f"DROP INDEX `{index_name}` ON `{table}`"))

            if len(cols) > 16:
                # Use a single search_blob column for wide tables
                if "search_blob" not in table_columns:
                    conn.execute(text(f"ALTER TABLE `{table}` ADD COLUMN `search_blob` TEXT"))
                    table_columns.append("search_blob")

                cols_sql = ", ".join(f"COALESCE(`{c}`, '')" for c in cols)
                conn.execute(
                    text(
                        f"UPDATE `{table}` SET `search_blob` = CONCAT_WS(' ', {cols_sql})"
                    )
                )

                conn.execute(
                    text(
                        f"CREATE FULLTEXT INDEX `{index_name}` ON `{table}` (`search_blob`)"
                    )
                )

                # Refresh triggers to keep search_blob updated on insert/update
                trig_ins = f"trg_{table}_bi_ft"
                trig_upd = f"trg_{table}_bu_ft"
                conn.execute(text(f"DROP TRIGGER IF EXISTS `{trig_ins}`"))
                conn.execute(text(f"DROP TRIGGER IF EXISTS `{trig_upd}`"))

                expr = f"CONCAT_WS(' ', {cols_sql})"
                conn.execute(
                    text(
                        f"CREATE TRIGGER `{trig_ins}` BEFORE INSERT ON `{table}` "
                        f"FOR EACH ROW SET NEW.`search_blob` = {expr}"
                    )
                )
                conn.execute(
                    text(
                        f"CREATE TRIGGER `{trig_upd}` BEFORE UPDATE ON `{table}` "
                        f"FOR EACH ROW SET NEW.`search_blob` = {expr}"
                    )
                )
                return jsonify(
                    {"ok": True, "index": index_name, "columns": ["search_blob"]}
                ), 200

            cols_sql = ", ".join(f"`{c}`" for c in cols)
            conn.execute(
                text(
                    f"CREATE FULLTEXT INDEX `{index_name}` ON `{table}` ({cols_sql})"
                )
            )

        return jsonify({"ok": True, "index": index_name, "columns": cols}), 200
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@bp.route("/search_table", methods=["POST"])
def search_table():
    """
    JSON:
    {
      "table": "Engineered_sup_tRNA",
      "column": "PTC_codon",
      "value": "UAA",
      "mode": "like",        # exact | like | in
      "limit": 50,
      "case_insensitive": true
    }
    """
    data = request.get_json(silent=True) or {}
    table = data.get("table")
    column = data.get("column")
    value = data.get("value")
    mode = (data.get("mode") or "exact").lower()
    limit = int(data.get("limit") or 50)
    ci = bool(data.get("case_insensitive", True))  # 默认不区分大小写

    if not all([table, column]) or value is None:
        return jsonify({"error": "missing table/column/value"}), 400

    # 1) 表/列校验（防注入 & 防拼错）
    insp = db.inspect(db.engine)
    if table not in insp.get_table_names():
        return jsonify({"error": f"Table '{table}' does not exist"}), 400

    columns = [c["name"] for c in insp.get_columns(table)]
    if column not in columns:
        return jsonify({"error": f"Column '{column}' not in table '{table}'"}), 400

    # 2) LIKE 值转义（避免 %/_ 被当通配符）
    def escape_like(s: str) -> str:
        return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    # 3) 大小写控制（MySQL 多为不区分大小写；保险起见附加 COLLATE）
    collate = " COLLATE utf8mb4_general_ci" if ci else ""

    try:
        if mode == "exact":
            sql = text(
                f"SELECT * FROM `{table}` "
                f"WHERE `{column}`{collate} = :val "
                f"LIMIT :limit"
            ).bindparams(bindparam("limit", type_=Integer))
            params = {"val": value, "limit": limit}

        elif mode == "like":
            # 统一 CAST 为 CHAR，避免目标列为数值/JSON/BLOB 时 LIKE 报错
            like_val = f"%{escape_like(str(value))}%"
            sql = text(
                f"SELECT * FROM `{table}` "
                f"WHERE CAST(`{column}` AS CHAR){collate} LIKE :val ESCAPE '\\\\' "
                f"LIMIT :limit"
            ).bindparams(bindparam("limit", type_=Integer))
            params = {"val": like_val, "limit": limit}

        elif mode == "in":
            if not isinstance(value, (list, tuple, set)):
                return jsonify({"error": "value must be a list for mode='in'"}), 400
            placeholders = ",".join([f":v{i}" for i in range(len(value))]) or "NULL"
            sql = text(
                f"SELECT * FROM `{table}` "
                f"WHERE `{column}` IN ({placeholders}) "
                f"LIMIT :limit"
            ).bindparams(bindparam("limit", type_=Integer))
            params = {f"v{i}": v for i, v in enumerate(value)}
            params["limit"] = limit

        else:
            return jsonify({"error": f"unsupported mode '{mode}'"}), 400

        # 4) 执行 + 返回（SQLAlchemy 2.x：用 row._mapping）
        with db.engine.connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        if not rows:
            return jsonify({
                "table": table,
                "column": column,
                "mode": mode,
                "count": 0,
                "results": []
            })

        try:
            results = [dict(r._mapping) for r in rows]
        except AttributeError:
            results = [dict(r) for r in rows]

        return jsonify({
            "table": table,
            "column": column,
            "mode": mode,
            "count": len(results),
            "results": results
        })

    except Exception as e:
        # 关键：把真实错误抛给前端，便于诊断
        return jsonify({"error": str(e)}), 500
