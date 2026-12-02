from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from sqlalchemy import text

FLASK_ROOT = Path(__file__).resolve().parents[1]
if str(FLASK_ROOT) not in sys.path:
    sys.path.insert(0, str(FLASK_ROOT))

from app import create_app, db  # noqa: E402


LEGACY_PREFIX = "https://minio.lumoxuan.cn/ensure/"
PUBLIC_PREFIX = "/media/ensure/"
LEGACY_EMBEDDED_RE = re.compile(
    r"https://minio\.lumoxuan\.cn/ensure/([^\s\"'<>]+)"
)

TARGETS = (
    ("media_assets", "id", "public_url", False),
    ("media_bindings", "id", "extra_json", True),
    ("admin_audit_logs", "id", "before_json", True),
    ("admin_audit_logs", "id", "after_json", True),
    ("app_settings", "setting_key", "setting_value", True),
)


def _public_url(value: str) -> str:
    key = str(value or "").lstrip("/")
    return f"{PUBLIC_PREFIX}{quote(key, safe='/')}" if key else ""


def _rewrite_string(value: str) -> str:
    raw = str(value or "")
    if raw.startswith(LEGACY_PREFIX):
        return _public_url(raw[len(LEGACY_PREFIX) :])
    return LEGACY_EMBEDDED_RE.sub(
        lambda match: _public_url(match.group(1)),
        raw,
    )


def _rewrite_json_value(value: Any) -> tuple[Any, int]:
    if isinstance(value, str):
        rewritten = _rewrite_string(value)
        return rewritten, int(rewritten != value)
    if isinstance(value, list):
        rewritten_items = []
        changes = 0
        for item in value:
            rewritten, item_changes = _rewrite_json_value(item)
            rewritten_items.append(rewritten)
            changes += item_changes
        return rewritten_items, changes
    if isinstance(value, dict):
        rewritten_object = {}
        changes = 0
        for key, item in value.items():
            rewritten, item_changes = _rewrite_json_value(item)
            rewritten_object[key] = rewritten
            changes += item_changes
        return rewritten_object, changes
    return value, 0


def _rewrite_field(value: Any, is_json: bool) -> tuple[str, int]:
    raw = "" if value is None else str(value)
    if not raw or LEGACY_PREFIX not in raw:
        return raw, 0
    if not is_json:
        rewritten = _rewrite_string(raw)
        return rewritten, int(rewritten != raw)
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        rewritten = _rewrite_string(raw)
        return rewritten, int(rewritten != raw)
    rewritten_value, changes = _rewrite_json_value(parsed)
    return json.dumps(rewritten_value, ensure_ascii=False, separators=(",", ":")), changes


def _load_targets(conn) -> dict[str, list[dict[str, Any]]]:
    rows_by_target: dict[str, list[dict[str, Any]]] = {}
    needle = f"%{LEGACY_PREFIX}%"
    for table, pk, field, is_json in TARGETS:
        rows = conn.execute(
            text(
                f"SELECT `{pk}` AS pk, `{field}` AS value "
                f"FROM `{table}` WHERE `{field}` LIKE :needle"
            ),
            {"needle": needle},
        ).mappings()
        rows_by_target[f"{table}.{field}"] = [
            {
                "table": table,
                "pk_column": pk,
                "pk": row["pk"],
                "field": field,
                "is_json": is_json,
                "old": row["value"],
            }
            for row in rows
        ]
    return rows_by_target


def _write_backup(rows_by_target: dict[str, list[dict[str, Any]]], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "created_at": datetime.now().astimezone().isoformat(),
        "legacy_prefix": LEGACY_PREFIX,
        "public_prefix": PUBLIC_PREFIX,
        "tables": rows_by_target,
    }
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _apply_rows(conn, rows_by_target: dict[str, list[dict[str, Any]]]) -> dict[str, dict[str, int]]:
    summary: dict[str, dict[str, int]] = {}
    for target, rows in rows_by_target.items():
        changed_rows = 0
        changed_values = 0
        updates = []
        for row in rows:
            rewritten, changes = _rewrite_field(row["old"], bool(row["is_json"]))
            if not changes or rewritten == row["old"]:
                continue
            updates.append({"pk": row["pk"], "value": rewritten})
            changed_rows += 1
            changed_values += changes
        if updates:
            first = rows[0]
            table = first["table"]
            pk = first["pk_column"]
            field = first["field"]
            conn.execute(
                text(
                    f"UPDATE `{table}` SET `{field}` = :value "
                    f"WHERE `{pk}` = :pk"
                ),
                updates,
            )
        summary[target] = {
            "matched_rows": len(rows),
            "changed_rows": changed_rows,
            "changed_values": changed_values,
        }
    return summary


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Move stored public MinIO URLs to the same-origin ENSURE media proxy."
    )
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--backup", default="")
    parser.add_argument("--report", default="")
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        with db.engine.begin() as conn:
            rows_by_target = _load_targets(conn)
            total_rows = sum(len(rows) for rows in rows_by_target.values())
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup_path = Path(
                args.backup
                or FLASK_ROOT / "cache" / f"minio-public-url-backup-{stamp}.json"
            ).resolve()
            report: dict[str, Any] = {
                "apply": bool(args.apply),
                "legacy_prefix": LEGACY_PREFIX,
                "public_prefix": PUBLIC_PREFIX,
                "matched_rows": total_rows,
                "backup": str(backup_path),
                "tables": {
                    target: {"matched_rows": len(rows)}
                    for target, rows in rows_by_target.items()
                },
            }
            if args.apply:
                _write_backup(rows_by_target, backup_path)
                report["changes"] = _apply_rows(conn, rows_by_target)

        if args.report:
            report_path = Path(args.report).resolve()
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(
                json.dumps(report, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
