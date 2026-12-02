# -*- coding: utf-8 -*-
"""Strict, dependency-free contracts for AI-callable ENSURE tools.

Planning models are probabilistic.  Their JSON output must never be treated as
an authorization boundary, so every tool call is normalized and validated
before any database, filesystem, PubMed, or alignment code runs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any


class ToolContractError(ValueError):
    """Raised when a model-produced tool call violates its public contract."""


SENSITIVE_TABLE_NAMES = {
    "admin_users",
    "admin_audit_logs",
    "ai_quota_windows",
    "ai_request_traces",
    "app_settings",
    "chat_messages",
    "chat_sessions",
    "runtime_prompt_settings",
}


def is_sensitive_table(value: Any) -> bool:
    return str(value or "").strip().lower() in SENSITIVE_TABLE_NAMES


@dataclass(frozen=True)
class ParamRule:
    kind: str
    required: bool = False
    minimum: float | None = None
    maximum: float | None = None
    min_length: int | None = None
    max_length: int | None = None
    choices: tuple[str, ...] = ()
    item_max: int | None = None


def _str(
    *,
    required: bool = False,
    min_length: int | None = None,
    max_length: int = 2000,
) -> ParamRule:
    return ParamRule(
        "string",
        required=required,
        min_length=min_length,
        max_length=max_length,
    )


def _int(
    *,
    required: bool = False,
    minimum: int | None = None,
    maximum: int | None = None,
) -> ParamRule:
    return ParamRule("integer", required=required, minimum=minimum, maximum=maximum)


def _number(*, required: bool = False, minimum: float | None = None, maximum: float | None = None) -> ParamRule:
    return ParamRule("number", required=required, minimum=minimum, maximum=maximum)


def _bool(*, required: bool = False) -> ParamRule:
    return ParamRule("boolean", required=required)


def _list(*, required: bool = False, item_max: int = 50, max_length: int = 50) -> ParamRule:
    return ParamRule("array", required=required, max_length=max_length, item_max=item_max)


def _object(*, required: bool = False) -> ParamRule:
    return ParamRule("object", required=required)


TOOL_PARAM_SCHEMAS: dict[str, dict[str, ParamRule]] = {
    "current_time": {
        "timezone": _str(max_length=64),
    },
    "tables_list": {},
    "table_count": {
        "table": _str(required=True, min_length=1, max_length=128),
    },
    "table_info": {
        "table": _str(required=True, min_length=1, max_length=128),
    },
    "table_rows": {
        "table": _str(required=True, min_length=1, max_length=128),
        "page": _int(minimum=1, maximum=1_000_000),
        "page_size": _int(minimum=1, maximum=50),
        "search_text": _str(max_length=1000),
        "search_column": _str(max_length=128),
        "search_values": _list(item_max=2000, max_length=50),
        "sort_by": _str(max_length=128),
        "sort_order": ParamRule("string", choices=("asc", "desc", "ascend", "descend")),
        "case_insensitive": _bool(),
        "use_fulltext": _bool(),
        "fulltext_index": _str(max_length=64),
        "filters": _list(item_max=100, max_length=20),
    },
    "table_stats": {
        "table": _str(required=True, min_length=1, max_length=128),
        "stats": _list(item_max=100, max_length=12),
        "search_text": _str(max_length=1000),
        "search_column": _str(max_length=128),
        "search_values": _list(item_max=2000, max_length=50),
        "case_insensitive": _bool(),
        "use_fulltext": _bool(),
        "fulltext_index": _str(max_length=64),
        "filters": _list(item_max=100, max_length=20),
    },
    "search_alignment": {
        "query_seq": _str(required=True, min_length=3, max_length=20_000),
        "tables": _list(item_max=128, max_length=30),
        "csv_paths": _list(item_max=1000, max_length=20),
        "number": _int(minimum=1, maximum=100),
        "match": _number(minimum=-100, maximum=100),
        "mismatch": _number(minimum=-100, maximum=100),
        "gap_open": _number(minimum=-100, maximum=100),
        "gap_extend": _number(minimum=-100, maximum=100),
        "alignment_mode": ParamRule("string", choices=("auto", "global", "local")),
        "pmids": _list(item_max=32, max_length=50),
        "ensure_ids": _list(item_max=128, max_length=50),
    },
    "ensure_lookup": {
        "ensure_id": _str(required=True, min_length=1, max_length=128),
        "tables": _list(item_max=128, max_length=30),
        "limit_per_table": _int(minimum=1, maximum=20),
    },
    "pubmed_search": {
        "query": _str(max_length=2000),
        "term": _str(max_length=2000),
        "pmids": _list(item_max=32, max_length=50),
        "retmax": _int(minimum=1, maximum=50),
        "sort": _str(max_length=32),
        "mindate": _str(max_length=32),
        "maxdate": _str(max_length=32),
    },
    "pubmed_fetch": {
        "pmids": _list(required=True, item_max=32, max_length=20),
    },
    "docs_list": {},
    "docs_search": {
        "keyword": _str(required=True, min_length=1, max_length=500),
        "limit": _int(minimum=1, maximum=20),
    },
    "doc_get": {
        "filename": _str(required=True, min_length=1, max_length=255),
        "max_len": _int(minimum=100, maximum=20_000),
    },
    "site_map": {},
    "api_reference": {},
    "repo_search": {
        "query": _str(required=True, min_length=2, max_length=2000),
        "limit": _int(minimum=1, maximum=20),
    },
    "repo_file": {
        "path": _str(required=True, min_length=1, max_length=1000),
        "start_line": _int(minimum=1, maximum=1_000_000),
        "max_lines": _int(minimum=1, maximum=220),
    },
}


_PMID_RE = re.compile(r"^\d{6,9}$")
_ENSURE_ID_RE = re.compile(r"(?i)^ensure[-_ ]?\d+$")


def _normalize_string(value: Any) -> str:
    return str(value if value is not None else "").strip()


def _validate_value(name: str, rule: ParamRule, value: Any) -> Any:
    if rule.kind == "string":
        normalized = _normalize_string(value)
        if rule.min_length is not None and len(normalized) < rule.min_length:
            raise ToolContractError(f"{name} is too short")
        if rule.max_length is not None and len(normalized) > rule.max_length:
            raise ToolContractError(f"{name} is too long")
        if rule.choices and normalized.lower() not in rule.choices:
            raise ToolContractError(f"{name} must be one of {', '.join(rule.choices)}")
        return normalized

    if rule.kind == "integer":
        if isinstance(value, bool):
            raise ToolContractError(f"{name} must be an integer")
        try:
            normalized = int(value)
        except (TypeError, ValueError) as exc:
            raise ToolContractError(f"{name} must be an integer") from exc
        if isinstance(value, float) and not value.is_integer():
            raise ToolContractError(f"{name} must be an integer")
        if rule.minimum is not None and normalized < rule.minimum:
            raise ToolContractError(f"{name} is below the allowed minimum")
        if rule.maximum is not None and normalized > rule.maximum:
            raise ToolContractError(f"{name} exceeds the allowed maximum")
        return normalized

    if rule.kind == "number":
        if isinstance(value, bool):
            raise ToolContractError(f"{name} must be numeric")
        try:
            normalized = float(value)
        except (TypeError, ValueError) as exc:
            raise ToolContractError(f"{name} must be numeric") from exc
        if rule.minimum is not None and normalized < rule.minimum:
            raise ToolContractError(f"{name} is below the allowed minimum")
        if rule.maximum is not None and normalized > rule.maximum:
            raise ToolContractError(f"{name} exceeds the allowed maximum")
        return normalized

    if rule.kind == "boolean":
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and value in {0, 1}:
            return bool(value)
        if isinstance(value, str) and value.strip().lower() in {"true", "false", "1", "0"}:
            return value.strip().lower() in {"true", "1"}
        raise ToolContractError(f"{name} must be a boolean")

    if rule.kind == "array":
        if isinstance(value, str) and name in {"pmids", "ensure_ids", "search_values"}:
            value = [item.strip() for item in re.split(r"[,;]", value) if item.strip()]
        if not isinstance(value, (list, tuple)):
            raise ToolContractError(f"{name} must be an array")
        normalized = list(value)
        if rule.max_length is not None and len(normalized) > rule.max_length:
            raise ToolContractError(f"{name} contains too many items")
        return normalized

    if rule.kind == "object":
        if not isinstance(value, dict):
            raise ToolContractError(f"{name} must be an object")
        return dict(value)

    raise ToolContractError(f"{name} uses an unsupported contract")


def validate_tool_params(name: str, params: Any) -> dict[str, Any]:
    """Validate and normalize one tool call.

    Unknown argument names are rejected.  This keeps prompt injection from
    turning into SQLAlchemy or filesystem options that were never designed for
    model access.
    """

    tool = str(name or "").strip()
    schema = TOOL_PARAM_SCHEMAS.get(tool)
    if schema is None:
        raise ToolContractError("unknown tool")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ToolContractError("params must be an object")

    unknown = sorted(set(params) - set(schema))
    if unknown:
        raise ToolContractError(f"unknown parameter: {unknown[0]}")

    normalized: dict[str, Any] = {}
    for key, rule in schema.items():
        if key not in params or params.get(key) is None or params.get(key) == "":
            if rule.required:
                raise ToolContractError(f"{key} is required")
            continue
        normalized[key] = _validate_value(key, rule, params.get(key))

    if tool in {"table_count", "table_info", "table_rows", "table_stats"}:
        table = normalized.get("table", "")
        if is_sensitive_table(table):
            raise ToolContractError("table is not available to the assistant")

    if tool == "ensure_lookup":
        ensure_id = normalized.get("ensure_id", "")
        if not _ENSURE_ID_RE.fullmatch(ensure_id):
            raise ToolContractError("ensure_id format is invalid")
        if normalized.get("tables"):
            normalized["tables"] = [
                str(item).strip() for item in normalized["tables"] if not is_sensitive_table(item)
            ]
            if not normalized["tables"]:
                raise ToolContractError("tables contains no public table")

    if tool == "search_alignment":
        if not normalized.get("tables") and not normalized.get("csv_paths"):
            raise ToolContractError("tables or csv_paths is required")
        if normalized.get("tables"):
            normalized["tables"] = [
                str(item).strip() for item in normalized["tables"] if not is_sensitive_table(item)
            ]
            if not normalized["tables"]:
                raise ToolContractError("tables contains no public table")
        if normalized.get("pmids"):
            normalized["pmids"] = [str(item).strip() for item in normalized["pmids"]]
            if any(not _PMID_RE.fullmatch(item) for item in normalized["pmids"]):
                raise ToolContractError("pmids contains an invalid identifier")
        if normalized.get("ensure_ids"):
            normalized["ensure_ids"] = [str(item).strip() for item in normalized["ensure_ids"]]
            if any(not _ENSURE_ID_RE.fullmatch(item) for item in normalized["ensure_ids"]):
                raise ToolContractError("ensure_ids contains an invalid identifier")

    if tool == "pubmed_search":
        if not normalized.get("query") and not normalized.get("term") and not normalized.get("pmids"):
            raise ToolContractError("query, term, or pmids is required")
        if normalized.get("pmids"):
            normalized["pmids"] = [str(item).strip() for item in normalized["pmids"]]
            if any(not _PMID_RE.fullmatch(item) for item in normalized["pmids"]):
                raise ToolContractError("pmids contains an invalid identifier")

    if tool == "pubmed_fetch":
        normalized["pmids"] = [str(item).strip() for item in normalized["pmids"]]
        if not normalized["pmids"] or len(normalized["pmids"]) > 20:
            raise ToolContractError("pmids must contain between 1 and 20 identifiers")
        if any(not _PMID_RE.fullmatch(item) for item in normalized["pmids"]):
            raise ToolContractError("pmids contains an invalid identifier")

    if tool == "docs_search":
        normalized["keyword"] = _normalize_string(normalized["keyword"])
    if tool == "doc_get":
        filename = _normalize_string(normalized["filename"])
        if "/" in filename or "\\" in filename or filename in {".", ".."}:
            raise ToolContractError("filename must be a basename")
        normalized["filename"] = filename
    if tool == "repo_file":
        path = _normalize_string(normalized["path"])
        if re.search(r"[\x00-\x1f]", path):
            raise ToolContractError("path contains control characters")
        normalized["path"] = path

    return normalized


def contract_summary() -> dict[str, list[str]]:
    """Return a secret-free summary suitable for diagnostics or docs."""

    return {
        name: sorted(schema)
        for name, schema in sorted(TOOL_PARAM_SCHEMAS.items())
    }
