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
        help="Check the Ollama endpoint/model without writing an index.",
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
        enable, model, index_path, _, max_rows, per_table, *_ = (
            routes._get_embedding_config()
        )
        if not enable:
            print("Embedding is disabled by configuration.", file=sys.stderr)
            return 2

        base, _, timeout, _, _ = routes._get_ollama_config()
        if args.check:
            vector = routes._ollama_embed(base, model, "ENSURE suppressor tRNA", timeout)
            print(
                json.dumps(
                    {
                        "ok": True,
                        "base_url": base,
                        "model": model,
                        "dimensions": len(vector),
                        "index_path": index_path,
                    },
                    ensure_ascii=False,
                )
            )
            return 0

        items = routes._build_embedding_index(base, model, timeout)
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
