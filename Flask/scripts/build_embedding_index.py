#!/usr/bin/env python3
"""Build the curated ENSURE semantic index with explicit metadata."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


FLASK_ROOT = Path(__file__).resolve().parents[1]
if str(FLASK_ROOT) not in sys.path:
    sys.path.insert(0, str(FLASK_ROOT))

from app import create_app  # noqa: E402
from app import routes  # noqa: E402


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the curated ENSURE semantic embedding index."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check the CPU embedding service/model without writing an index.",
    )
    parser.add_argument(
        "--output",
        default="",
        help="Override EMBEDDING_INDEX_PATH for this build.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    app = create_app()
    if args.output:
        app.config["EMBEDDING_INDEX_PATH"] = str(Path(args.output).expanduser().resolve())

    with app.app_context():
        cfg = routes._get_embedding_config()
        enable = cfg["enable"]
        model = cfg["model"]
        index_path = cfg["index_path"]
        max_rows = cfg["max_rows"]
        per_table = cfg["per_table"]
        if not enable:
            print("Embedding is disabled by configuration.", file=sys.stderr)
            return 2

        if args.check:
            vector = routes._service_embed(
                cfg["service_url"],
                model,
                "ENSURE suppressor tRNA",
                cfg["timeout"],
                input_type="query",
            )
            print(
                json.dumps(
                    {
                        "ok": True,
                        "service_url": cfg["service_url"],
                        "model": model,
                        "dimensions": len(vector),
                        "index_path": index_path,
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        items = routes._build_embedding_index(
            cfg["service_url"],
            model,
            cfg["timeout"],
        )
        metadata = routes._EMBED_INDEX_META
        print(
            json.dumps(
                {
                    "ok": True,
                    "count": len(items),
                    "index_path": os.path.abspath(index_path),
                    "metadata": metadata,
                    "max_rows": max_rows,
                    "per_table": per_table,
                },
                ensure_ascii=False,
            )
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
