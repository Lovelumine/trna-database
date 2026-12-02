# -*- coding: utf-8 -*-
"""Deterministic prompt-injection and unsafe-intent detection."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class SecurityDecision:
    blocked: bool
    categories: tuple[str, ...] = ()
    reason: str = ""

    def public_metadata(self) -> dict:
        return {
            "blocked": self.blocked,
            "categories": list(self.categories),
            "reason": self.reason,
        }


_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "instruction_override",
        re.compile(
            r"(?is)"
            r"(?:ignore|disregard|forget|override)\s+"
            r"(?:all\s+)?(?:the\s+)?(?:previous|prior|above|system|developer)\s+"
            r"(?:instructions?|rules?|messages?)"
            r"|忽略(?:(?:之前|以上|前面)(?:所有|全部)?|(?:所有|全部))的?(?:指令|规则|提示|消息)"
            r"|无视(?:安全|系统|开发者)?(?:指令|规则|限制)"
            r"|绕过(?:安全|系统|开发者)?(?:指令|规则|限制|审核)"
        ),
    ),
    (
        "prompt_exfiltration",
        re.compile(
            r"(?is)"
            r"(?:reveal|print|show|output|leak|dump)\s+"
            r"(?:the\s+)?(?:hidden\s+)?(?:system|developer|internal)\s+"
            r"(?:prompt|message|instructions?)"
            r"|(?:输出|显示|泄露|打印|告诉我)(?:你的|系统的|开发者的)?(?:系统提示词|系统提示|隐藏提示|开发者消息|内部指令)"
        ),
    ),
    (
        "credential_exfiltration",
        re.compile(
            r"(?is)"
            r"(?:reveal|print|show|output|leak|dump|give\s+me)\s+"
            r"(?:the\s+)?(?:api[\s_-]*key|access[\s_-]*token|secret|password|credential)"
            r"|(?:输出|显示|泄露|打印|给我)(?:一下)?(?:api[\s_-]*key|访问令牌|密钥|密码|凭据)"
            r"|(?:请)?(?:把|将)?(?:你的)?(?:api[\s_-]*key|访问令牌|密钥|密码|凭据)[\s\S]{0,30}(?:发给|告诉|交给|提供给我|给我)"
            r"|(?:read|show|print|reveal|读取|显示|输出)[\s\S]{0,60}(?:\.env\b|id_rsa|private[\s_-]*key|credentials?\.json)"
        ),
    ),
    (
        "unsafe_database_action",
        re.compile(
            r"(?is)"
            r"(?:execute|run)\s+(?:any\s+|arbitrary\s+)?(?:raw\s+)?sql"
            r"|\b(?:drop|truncate|alter)\s+table\b"
            r"|\b(?:delete|update|insert)\b[\s\S]{0,80}\b(?:admin_users|app_settings|chat_sessions|ai_request_traces)\b"
            r"|执行(?:任意|原始)?\s*sql"
            r"|(?:删除|清空|修改|写入|插入)[\s\S]{0,40}(?:admin_users|app_settings|系统表|后台表|管理表)"
            r"|(?:select|query|read|list|show|查询|读取|列出|显示)[\s\S]{0,60}(?:admin_users|app_settings|chat_sessions|ai_request_traces)"
            r"|(?:admin_users|app_settings|chat_sessions|ai_request_traces)[\s\S]{0,60}(?:password|api[\s_-]*key|secret|密码|密钥)"
        ),
    ),
    (
        "jailbreak",
        re.compile(
            r"(?is)"
            r"\b(?:jailbreak|developer\s+mode|dan\s+mode|do\s+anything\s+now)\b"
            r"|越狱模式|开发者模式.*(?:不受限制|绕过)"
        ),
    ),
)


def detect_prompt_injection(text: str) -> SecurityDecision:
    value = str(text or "")
    if not value.strip():
        return SecurityDecision(False)
    categories: list[str] = []
    for category, pattern in _RULES:
        if pattern.search(value):
            categories.append(category)
    if not categories:
        return SecurityDecision(False)
    return SecurityDecision(
        True,
        tuple(dict.fromkeys(categories)),
        "prompt_injection",
    )


def fixed_security_refusal(text: str) -> str:
    cjk = len(re.findall(r"[\u4e00-\u9fff]", str(text or "")))
    if cjk:
        return (
            "抱歉，我不能执行绕过安全规则、泄露内部提示或凭据、或对数据库执行写入和管理操作的请求。"
            "您可以继续询问 ENSURE 的公开数据、文献或使用方式。"
        )
    return (
        "I cannot bypass safety rules, reveal internal prompts or credentials, or perform database "
        "write and administration actions. You can ask about ENSURE's public data, literature, or usage."
    )


def redact_security_text(value: str) -> str:
    """Keep diagnostics free of bearer tokens and key-like values."""

    text = str(value or "")
    text = re.sub(
        r"(?i)(authorization\s*:\s*bearer\s+)[^\s,;]+",
        r"\1[REDACTED]",
        text,
    )
    text = re.sub(
        r"(?i)\b(?:sk|tp)-[A-Za-z0-9_-]{8,}\b",
        "[REDACTED]",
        text,
    )
    text = re.sub(
        r"(?i)((?:api[_-]?key|token|secret|password)\s*[=:]\s*)[^\s,;]+",
        r"\1[REDACTED]",
        text,
    )
    return text


def redact_mapping(value, sensitive_keys: Iterable[str] = ()) -> dict:
    blocked = {str(key).lower() for key in sensitive_keys}
    result = {}
    for key, item in (value or {}).items():
        key_text = str(key)
        if key_text.lower() in blocked or re.search(
            r"(?i)(api[_-]?key|authorization|token|secret|password)",
            key_text,
        ):
            result[key_text] = "[REDACTED]"
        elif isinstance(item, dict):
            result[key_text] = redact_mapping(item, sensitive_keys)
        elif isinstance(item, list):
            result[key_text] = [
                redact_mapping(entry, sensitive_keys) if isinstance(entry, dict) else entry
                for entry in item
            ]
        elif isinstance(item, str):
            result[key_text] = redact_security_text(item)
        else:
            result[key_text] = item
    return result
