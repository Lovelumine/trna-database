#!/usr/bin/env python3
"""Copy the ENSURE MinIO bucket from an mc alias to the local deployment."""

from __future__ import annotations

import argparse
import json
import os
import random
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from urllib.parse import urlparse

from dotenv import load_dotenv
from minio import Minio
from minio.error import S3Error

IGNORED_BASENAMES = {".DS_Store", "Thumbs.db"}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source-alias", default="ensure-public")
    parser.add_argument("--env-file", default="Flask/.env")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--retries", type=int, default=5)
    parser.add_argument("--progress-every", type=int, default=250)
    return parser.parse_args()


def human_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    raise AssertionError("unreachable")


def inventory(client: Minio, bucket: str) -> dict[str, int]:
    return {
        item.object_name: item.size
        for item in client.list_objects(bucket, recursive=True)
        if Path(item.object_name).name not in IGNORED_BASENAMES
    }


def load_clients(env_file: str, source_alias: str) -> tuple[Minio, Minio, str]:
    load_dotenv(env_file)
    mc_config = json.loads(Path.home().joinpath(".mc/config.json").read_text())
    source_config = mc_config["aliases"][source_alias]
    source_url = urlparse(source_config["url"])

    source = Minio(
        source_url.netloc,
        access_key=source_config["accessKey"],
        secret_key=source_config["secretKey"],
        secure=source_url.scheme == "https",
    )
    target = Minio(
        os.environ["MINIO_ENDPOINT"],
        access_key=os.environ["MINIO_ACCESS_KEY"],
        secret_key=os.environ["MINIO_SECRET_KEY"],
        secure=os.getenv("MINIO_SECURE", "false").lower() == "true",
    )
    return source, target, os.environ["MINIO_BUCKET"]


def main() -> int:
    args = parse_args()
    source, target, bucket = load_clients(args.env_file, args.source_alias)

    if not target.bucket_exists(bucket):
        raise SystemExit(f"target bucket does not exist: {bucket}")

    source_objects = inventory(source, bucket)
    target_objects = inventory(target, bucket)
    to_copy = {
        key: size
        for key, size in source_objects.items()
        if target_objects.get(key) != size
    }
    remaining_bytes = sum(to_copy.values())

    print(
        f"source={len(source_objects)} objects/{human_bytes(sum(source_objects.values()))}; "
        f"target={len(target_objects)} objects/{human_bytes(sum(target_objects.values()))}; "
        f"todo={len(to_copy)} objects/{human_bytes(remaining_bytes)}",
        flush=True,
    )
    if not to_copy:
        print("bucket already synchronized", flush=True)
        return 0

    thread_state = threading.local()
    state_lock = threading.Lock()
    completed = 0
    completed_bytes = 0
    failures: list[tuple[str, str]] = []

    def clients() -> tuple[Minio, Minio]:
        if not hasattr(thread_state, "clients"):
            thread_state.clients = (source, target)
        return thread_state.clients

    def copy_one(key: str, size: int) -> None:
        source_client, target_client = clients()
        last_error: Exception | None = None
        for attempt in range(args.retries):
            response = None
            try:
                response = source_client.get_object(bucket, key)
                content_type = response.headers.get(
                    "Content-Type", "application/octet-stream"
                )
                target_client.put_object(
                    bucket,
                    key,
                    response,
                    length=size,
                    content_type=content_type,
                )
                actual_size = target_client.stat_object(bucket, key).size
                if actual_size != size:
                    raise IOError(
                        f"size mismatch after copy: expected {size}, got {actual_size}"
                    )
                return
            except S3Error as exc:
                if exc.code == "NoSuchKey":
                    raise
                last_error = exc
            except Exception as exc:
                last_error = exc
            finally:
                if response is not None:
                    response.close()
                    response.release_conn()
            time.sleep(min(2**attempt, 30) + random.random())
        assert last_error is not None
        raise last_error

    def record_result(future: Future[None], key: str, size: int) -> None:
        nonlocal completed, completed_bytes
        error = future.exception()
        if error is None:
            with state_lock:
                completed += 1
                completed_bytes += size
                if (
                    completed == 1
                    or completed % args.progress_every == 0
                    or completed == len(to_copy)
                ):
                    print(
                        f"copied={completed}/{len(to_copy)} "
                        f"bytes={human_bytes(completed_bytes)}/{human_bytes(remaining_bytes)}",
                        flush=True,
                    )
        else:
            with state_lock:
                failures.append((key, f"{type(error).__name__}: {error}"))

    future_info: dict[Future[None], tuple[str, int]] = {}
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        for key, size in to_copy.items():
            future = pool.submit(copy_one, key, size)
            future_info[future] = (key, size)
            if len(future_info) >= max(1, args.workers) * 2:
                done, _ = wait(future_info, return_when=FIRST_COMPLETED)
                for future in done:
                    key, size = future_info.pop(future)
                    record_result(future, key, size)
        for future, (key, size) in list(future_info.items()):
            record_result(future, key, size)

    final_target = inventory(target, bucket)
    missing = [key for key in source_objects if key not in final_target]
    mismatched = [
        key
        for key, size in source_objects.items()
        if key in final_target and final_target[key] != size
    ]
    errors = missing + mismatched

    print(
        f"final_target={len(final_target)} objects/"
        f"{human_bytes(sum(final_target.values()))}; "
        f"missing={len(missing)}; mismatched={len(mismatched)}; "
        f"copy_failures={len(failures)}",
        flush=True,
    )
    for key, error in failures[:20]:
        print(f"FAILED {key}: {error}", flush=True)
    return 1 if errors or failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
