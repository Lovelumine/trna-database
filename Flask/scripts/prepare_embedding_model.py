#!/usr/bin/env python3
"""Download or verify the CPU embedding model used by ENSURE."""

from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path


DEFAULT_MODEL = "jinaai/jina-embeddings-v2-base-zh"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--download",
        action="store_true",
        help="Allow downloading the model when it is not cached.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    from fastembed import TextEmbedding

    model_name = os.getenv("EMBEDDING_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
    default_home = Path(
        os.getenv("XDG_DATA_HOME", str(Path.home() / ".local" / "share"))
    ) / "ensure-embedding"
    embedding_home = Path(
        os.getenv("EMBEDDING_DATA_DIR", str(default_home))
    ).expanduser()
    cache_dir = Path(
        os.getenv("EMBEDDING_CACHE_DIR", str(embedding_home / "cache"))
    ).expanduser()
    cache_dir.mkdir(parents=True, exist_ok=True)

    started = time.monotonic()
    model = TextEmbedding(
        model_name=model_name,
        cache_dir=str(cache_dir),
        threads=max(1, int(os.getenv("EMBEDDING_THREADS", "8"))),
        providers=["CPUExecutionProvider"],
        cuda=False,
        local_files_only=not args.download,
    )
    vector = next(iter(model.embed(["ENSURE suppressor tRNA"], batch_size=1)))
    print(
        json.dumps(
            {
                "ok": True,
                "model": model_name,
                "cache_dir": str(cache_dir),
                "dimensions": len(vector),
                "load_seconds": round(time.monotonic() - started, 3),
                "execution_provider": "CPUExecutionProvider",
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
