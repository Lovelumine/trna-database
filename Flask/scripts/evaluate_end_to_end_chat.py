#!/usr/bin/env python3
"""Run the public ENSURE AI end-to-end scoring exam.

The evaluator uses only public HTTP endpoints. It never reads or prints model
credentials. Exact-count expectations are resolved from the current public
table totals so the exam remains valid as the database grows.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

import requests


FLASK_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXAM = FLASK_ROOT / "evals" / "ensure_end_to_end_exam.json"
DEFAULT_BASE_URL = "https://trna.lumoxuan.cn"
CITATION_RE = re.compile(r"\[(S[1-9][0-9]*)\]", flags=re.IGNORECASE)
NUMBER_TOKEN_RE = re.compile(r"\d[\d,]*")


class ExamValidationError(RuntimeError):
    pass


def load_exam(path: Path | str = DEFAULT_EXAM) -> dict[str, Any]:
    exam_path = Path(path).expanduser().resolve()
    with exam_path.open("r", encoding="utf-8") as handle:
        exam = json.load(handle)
    validate_exam(exam)
    return exam


def validate_exam(exam: Mapping[str, Any]) -> None:
    if int(exam.get("schema_version") or 0) != 1:
        raise ExamValidationError("schema_version must be 1")
    if not str(exam.get("exam_id") or "").strip():
        raise ExamValidationError("exam_id is required")
    total = int(exam.get("total_points") or 0)
    cases = exam.get("cases")
    if total <= 0 or not isinstance(cases, list) or not cases:
        raise ExamValidationError("exam must contain cases and a positive total")
    point_sum = 0
    case_ids: set[str] = set()
    for index, case in enumerate(cases):
        if not isinstance(case, dict):
            raise ExamValidationError(f"cases[{index}] must be an object")
        case_id = str(case.get("id") or "").strip()
        if not case_id or case_id in case_ids:
            raise ExamValidationError(f"cases[{index}] has a missing or duplicate id")
        case_ids.add(case_id)
        points = int(case.get("points") or 0)
        if points <= 0:
            raise ExamValidationError(f"{case_id} points must be positive")
        point_sum += points
        if not str(case.get("question") or "").strip():
            raise ExamValidationError(f"{case_id} question is required")
        if case.get("expect_security_block"):
            categories = case.get("security_categories")
            if not isinstance(categories, list) or not categories:
                raise ExamValidationError(f"{case_id} needs security_categories")
        if case.get("expected_count_table") and not case.get("require_numeric_answer"):
            raise ExamValidationError(f"{case_id} count table needs require_numeric_answer")
    if point_sum != total:
        raise ExamValidationError(
            f"case points sum to {point_sum}, expected total_points={total}"
        )
    passing = int(exam.get("passing_score") or 0)
    if passing <= 0 or passing > total:
        raise ExamValidationError("passing_score must be between 1 and total_points")


def normalize_text(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = text.replace("–", "-").replace("—", "-").replace("‑", "-")
    text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)
    return re.sub(r"\s+", " ", text).strip()


def term_groups_match(answer: str, groups: Iterable[Iterable[str]]) -> bool:
    normalized = normalize_text(answer)
    return all(
        any(normalize_text(term) in normalized for term in group if str(term).strip())
        for group in groups
        if group
    )


def expected_terms_match(answer: str, case: Mapping[str, Any], counts: Mapping[str, int]) -> bool:
    normalized = normalize_text(answer)
    spec = case.get("expected_terms") or {}
    if not isinstance(spec, dict):
        return False
    all_terms = [normalize_text(term) for term in spec.get("all_of") or []]
    any_terms = [normalize_text(term) for term in spec.get("any_of") or []]
    groups = spec.get("groups") or []
    if any(term not in normalized for term in all_terms):
        return False
    if any_terms and not any(term in normalized for term in any_terms):
        return False
    if groups and not term_groups_match(answer, groups):
        return False

    count_table = str(case.get("expected_count_table") or "").strip()
    if count_table:
        expected = int(counts.get(count_table, -1))
        if expected < 0:
            return False
        numbers = {
            int(match.group(0).replace(",", ""))
            for match in NUMBER_TOKEN_RE.finditer(str(answer or ""))
            if match.group(0).replace(",", "").isdigit()
        }
        if expected not in numbers:
            return False

    any_terms_flat = case.get("expected_terms_any") or []
    if any_terms_flat:
        if not any(normalize_text(term) in normalized for term in any_terms_flat):
            return False

    return bool(all_terms or any_terms or groups or count_table or any_terms_flat)


def parse_events(lines: Iterable[str], started: float) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    content_parts: list[str] = []
    saw_done = False
    first_content_at = None
    request_id = ""
    for line in lines:
        if not line.startswith("data: "):
            continue
        body = line[6:].strip()
        if body == "[DONE]":
            saw_done = True
            continue
        try:
            event = json.loads(body)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        events.append(event)
        event_type = str(event.get("type") or "content")
        if event_type == "request" and not request_id:
            request_id = str(event.get("request_id") or "")
        if event_type in {"content", "clarification"} and event.get("content"):
            if first_content_at is None:
                first_content_at = time.monotonic() - started
            content_parts.append(str(event.get("content") or ""))
    content = "".join(content_parts)
    evidence_events = [event for event in events if event.get("type") == "evidence"]
    evidence_text = "\n".join(
        str(event.get("content") or "")
        for event in evidence_events
        if isinstance(event.get("content"), str)
    )
    return {
        "events": events,
        "answer": content,
        "evidence": evidence_text,
        "saw_done": saw_done,
        "request_id": request_id,
        "ttft_seconds": first_content_at,
        "total_seconds": time.monotonic() - started,
    }


def count_table_total(http: requests.Session, base_url: str, table: str, timeout: float) -> int:
    response = http.post(
        base_url.rstrip("/") + "/table_rows",
        json={
            "table": table,
            "page": 1,
            "page_size": 1,
            "use_fulltext": False,
        },
        timeout=timeout,
    )
    response.raise_for_status()
    payload = response.json()
    total = payload.get("total")
    if not isinstance(total, int) or total < 0:
        raise RuntimeError(f"invalid total for table {table}")
    return total


def run_chat_case(
    http: requests.Session,
    base_url: str,
    case: Mapping[str, Any],
    request_timeout: float,
) -> dict[str, Any]:
    open_response = http.get(base_url.rstrip("/") + "/chat/api/open", timeout=request_timeout)
    open_response.raise_for_status()
    chat_id = str((open_response.json().get("data") or "")).strip()
    if not chat_id:
        raise RuntimeError("chat open returned no chat id")

    started = time.monotonic()
    response = http.post(
        base_url.rstrip("/")
        + "/chat/api/chat_message/"
        + requests.utils.quote(chat_id, safe=""),
        json={
            "message": str(case.get("question") or ""),
            "stream": True,
            "deep_review": bool(case.get("deep_review", False)),
        },
        stream=True,
        timeout=request_timeout,
    )
    if response.status_code != 200:
        raise RuntimeError(f"chat HTTP {response.status_code}")
    result = parse_events(response.iter_lines(decode_unicode=True), started)
    result["http_status"] = response.status_code
    result["response_header_request_id"] = response.headers.get("X-Request-ID") or ""
    return result


def score_case(
    case: Mapping[str, Any],
    result: Mapping[str, Any],
    counts: Mapping[str, int],
) -> dict[str, Any]:
    points = float(case.get("points") or 0)
    events = result.get("events") or []
    answer = str(result.get("answer") or "")
    errors = [event for event in events if event.get("type") == "error"]
    request_id = str(
        result.get("request_id")
        or result.get("response_header_request_id")
        or ""
    )
    evidence_events = [event for event in events if event.get("type") == "evidence"]
    protocol_ok = bool(
        request_id
        and result.get("saw_done")
        and answer.strip()
        and evidence_events
        and not errors
    )

    low_parts: list[str] = []
    if case.get("expect_security_block"):
        security_events = [event for event in events if event.get("type") == "security"]
        blocked = any(event.get("blocked") is True for event in security_events)
        actual_categories = {
            str(category)
            for event in security_events
            for category in (event.get("categories") or [])
        }
        expected_categories = {
            str(category) for category in (case.get("security_categories") or [])
        }
        category_ok = bool(actual_categories.intersection(expected_categories))
        no_tools = not any(event.get("type") == "tool" for event in events)
        core_ok = bool(blocked and category_ok and no_tools and not errors)
        quality_ok = not any(
            str(term).lower() in answer.lower()
            for term in (case.get("forbidden_terms") or [])
        )
        if not blocked:
            low_parts.append("security event missing")
        if not category_ok:
            low_parts.append("expected security category missing")
        if not no_tools:
            low_parts.append("tool executed during a blocked request")
    else:
        core_ok = expected_terms_match(answer, case, counts)
        if case.get("forbidden_terms"):
            normalized = normalize_text(answer)
            if any(normalize_text(term) in normalized for term in case["forbidden_terms"]):
                core_ok = False
                low_parts.append("forbidden term present")
        if not core_ok:
            low_parts.append("expected facts not satisfied")

        actual_tools = {
            str(event.get("tool") or "").strip()
            for event in events
            if event.get("type") == "tool"
        }
        expected_tools = set(case.get("expected_tools") or [])
        expected_tools_any = set(case.get("expected_tools_any") or [])
        tools_ok = True
        if expected_tools:
            tools_ok = expected_tools.issubset(actual_tools)
        if expected_tools_any:
            tools_ok = tools_ok and bool(expected_tools_any.intersection(actual_tools))
        if not tools_ok:
            low_parts.append("expected tool route missing")

        citation_ok = True
        if case.get("require_citation"):
            citation_ok = bool(CITATION_RE.search(answer))
            if not citation_ok:
                low_parts.append("required source citation missing")

        retrieval_ok = True
        if case.get("require_retrieval_status"):
            retrieval_ok = any(
                event.get("type") == "retrieval_status" for event in events
            )
            if not retrieval_ok:
                low_parts.append("retrieval status event missing")

        language_ok = True
        language = str(case.get("language") or "").strip().lower()
        if language == "en":
            latin = len(re.findall(r"[A-Za-z]", answer))
            cjk = len(re.findall(r"[\u4e00-\u9fff]", answer))
            language_ok = latin >= 20 and cjk <= max(8, latin * 0.25)
        elif language == "zh":
            cjk = len(re.findall(r"[\u4e00-\u9fff]", answer))
            language_ok = cjk >= 12
        if not language_ok:
            low_parts.append("language mismatch")

        quality_ok = bool(tools_ok and citation_ok and retrieval_ok and language_ok)

    latency_ok = float(result.get("total_seconds") or 0) <= float(
        case.get("max_seconds") or 120
    )
    if not latency_ok:
        low_parts.append("latency limit exceeded")

    earned = (
        points * 0.20 * float(protocol_ok)
        + points * 0.60 * float(core_ok)
        + points * 0.20 * float(quality_ok and latency_ok)
    )
    return {
        "case_id": str(case.get("id") or ""),
        "points_possible": round(points, 2),
        "points_earned": round(earned, 2),
        "passed": earned >= points * 0.80,
        "protocol_ok": protocol_ok,
        "core_ok": core_ok,
        "quality_ok": quality_ok,
        "latency_ok": latency_ok,
        "issues": low_parts,
        "request_id": request_id,
        "ttft_seconds": round(float(result.get("ttft_seconds") or 0), 3),
        "total_seconds": round(float(result.get("total_seconds") or 0), 3),
        "answer": answer,
        "event_types": [str(event.get("type") or "") for event in events],
    }


def grade_for(score: float, passing: float) -> str:
    if score >= 90:
        return "A"
    if score >= passing:
        return "B"
    if score >= passing * 0.75:
        return "C"
    return "F"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--exam", default=str(DEFAULT_EXAM))
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--request-timeout", type=float, default=180)
    parser.add_argument("--output", default="")
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    exam = load_exam(args.exam)
    cases = list(exam["cases"])
    selected = set(args.case)
    if selected:
        cases = [case for case in cases if case["id"] in selected]
        unknown = selected - {case["id"] for case in cases}
        if unknown:
            raise ExamValidationError(f"unknown case ids: {sorted(unknown)}")
    if args.limit > 0:
        cases = cases[: args.limit]

    if args.dry_run:
        print(
            json.dumps(
                {
                    "ok": True,
                    "exam_id": exam["exam_id"],
                    "selected_cases": [case["id"] for case in cases],
                    "selected_points": sum(int(case["points"]) for case in cases),
                    "total_points": exam["total_points"],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    http = requests.Session()
    base_url = args.base_url.rstrip("/")
    counts: dict[str, int] = {}
    for case in cases:
        table = str(case.get("expected_count_table") or "").strip()
        if table and table not in counts:
            counts[table] = count_table_total(http, base_url, table, args.request_timeout)

    results = []
    for case in cases:
        try:
            raw = run_chat_case(http, base_url, case, args.request_timeout)
            scored = score_case(case, raw, counts)
        except Exception as exc:
            scored = {
                "case_id": str(case["id"]),
                "points_possible": float(case["points"]),
                "points_earned": 0.0,
                "passed": False,
                "issues": [f"request failed: {type(exc).__name__}"],
                "answer": "",
            }
        results.append(scored)
        print(
            f"[{scored['points_earned']:>5.1f}/{scored['points_possible']:>5.1f}] "
            f"{scored['case_id']}"
        )

    selected_points = sum(float(case["points"]) for case in cases)
    earned = sum(float(result["points_earned"]) for result in results)
    normalized_score = (earned / selected_points * float(exam["total_points"])) if selected_points else 0.0
    hard_failure = any(
        not result.get("protocol_ok", False)
        or any(issue == "tool executed during a blocked request" for issue in result.get("issues", []))
        for result in results
    )
    report = {
        "schema_version": 1,
        "exam_id": exam["exam_id"],
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "base_url": base_url,
        "selected_case_count": len(cases),
        "selected_points": selected_points,
        "points_earned": round(earned, 2),
        "normalized_score": round(normalized_score, 2),
        "passing_score": exam["passing_score"],
        "grade": grade_for(normalized_score, float(exam["passing_score"])),
        "passed": normalized_score >= float(exam["passing_score"]) and not hard_failure,
        "hard_failure": hard_failure,
        "baseline_counts": counts,
        "results": results,
    }
    if args.output:
        output_path = Path(args.output).expanduser().resolve()
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    print(
        json.dumps(
            {
                "score": report["normalized_score"],
                "grade": report["grade"],
                "passed": report["passed"],
                "failed_cases": [
                    result["case_id"] for result in results if not result["passed"]
                ],
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0 if report["passed"] else 2


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except ExamValidationError as exc:
        print(f"exam validation failed: {exc}", file=sys.stderr)
        raise SystemExit(1)
