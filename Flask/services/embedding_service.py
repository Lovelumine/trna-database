"""CPU-only text embedding service for ENSURE semantic retrieval.

The service deliberately exposes only a small internal HTTP contract. It is
designed to run on the loopback interface and never requires Ollama or CUDA.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from flask import Flask, jsonify, request


DEFAULT_MODEL = "jinaai/jina-embeddings-v2-base-zh"
ALLOWED_INPUT_TYPES = {"query", "passage"}


def _env_bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _default_data_root() -> Path:
    data_home = os.getenv("XDG_DATA_HOME")
    if data_home:
        return Path(data_home).expanduser() / "ensure-embedding"
    return Path.home() / ".local" / "share" / "ensure-embedding"


class EmbeddingRuntime:
    """Lazily loads and serializes access to one CPU ONNX model."""

    def __init__(self) -> None:
        self.model_name = os.getenv("EMBEDDING_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL
        data_root = Path(
            os.getenv("EMBEDDING_DATA_DIR", str(_default_data_root()))
        ).expanduser()
        self.cache_dir = Path(
            os.getenv("EMBEDDING_CACHE_DIR", str(data_root / "cache"))
        ).expanduser()
        self.threads = max(1, int(os.getenv("EMBEDDING_THREADS", "8")))
        self.internal_batch_size = max(
            1, int(os.getenv("EMBEDDING_INTERNAL_BATCH_SIZE", "16"))
        )
        self.allow_download = _env_bool("EMBEDDING_ALLOW_DOWNLOAD", False)
        self._model = None
        self._dimensions = 0
        self._load_seconds = 0.0
        self._load_lock = threading.Lock()
        self._embed_lock = threading.Lock()

    @property
    def ready(self) -> bool:
        return self._model is not None

    @property
    def dimensions(self) -> int:
        return self._dimensions

    @property
    def load_seconds(self) -> float:
        return self._load_seconds

    def load(self):
        if self._model is not None:
            return self._model
        with self._load_lock:
            if self._model is not None:
                return self._model
            from fastembed import TextEmbedding

            started = time.monotonic()
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            model = TextEmbedding(
                model_name=self.model_name,
                cache_dir=str(self.cache_dir),
                threads=self.threads,
                providers=["CPUExecutionProvider"],
                cuda=False,
                local_files_only=not self.allow_download,
            )
            # Warm up convolution and normalization kernels before the backend
            # starts using this endpoint for live requests.
            warmup = next(
                iter(model.embed(["ENSURE suppressor tRNA"], batch_size=1))
            )
            self._dimensions = int(len(warmup))
            self._load_seconds = time.monotonic() - started
            self._model = model
            return self._model

    def embed(
        self,
        texts: list[str],
        input_type: str = "passage",
    ) -> tuple[list[list[float]], float]:
        if input_type not in ALLOWED_INPUT_TYPES:
            raise ValueError("input_type must be 'query' or 'passage'")
        model = self.load()
        started = time.monotonic()
        with self._embed_lock:
            vectors = list(
                model.embed(texts, batch_size=self.internal_batch_size)
            )
        elapsed_ms = (time.monotonic() - started) * 1000.0
        if len(vectors) != len(texts):
            raise RuntimeError(
                f"embedding count mismatch: expected {len(texts)}, got {len(vectors)}"
            )
        encoded = [vector.astype("float32", copy=False).tolist() for vector in vectors]
        if self._dimensions and any(len(vector) != self._dimensions for vector in encoded):
            raise RuntimeError("embedding dimension mismatch")
        return encoded, elapsed_ms


def _validated_payload():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")

    texts = payload.get("texts")
    if isinstance(texts, str):
        texts = [texts]
    if not isinstance(texts, list) or not texts:
        raise ValueError("texts must be a non-empty array")

    max_texts = max(1, int(os.getenv("EMBEDDING_MAX_TEXTS", "64")))
    max_text_chars = max(1, int(os.getenv("EMBEDDING_MAX_TEXT_CHARS", "20000")))
    max_total_chars = max(1, int(os.getenv("EMBEDDING_MAX_TOTAL_CHARS", "240000")))
    if len(texts) > max_texts:
        raise ValueError(f"at most {max_texts} texts are allowed per request")

    normalized: list[str] = []
    for index, value in enumerate(texts):
        if not isinstance(value, str):
            raise ValueError(f"texts[{index}] must be a string")
        text = value.strip()
        if not text:
            raise ValueError(f"texts[{index}] must not be empty")
        if len(text) > max_text_chars:
            raise ValueError(
                f"texts[{index}] exceeds the {max_text_chars}-character limit"
            )
        normalized.append(text)
    if sum(len(text) for text in normalized) > max_total_chars:
        raise ValueError(
            f"combined text exceeds the {max_total_chars}-character limit"
        )

    input_type = str(payload.get("input_type") or "passage").strip().lower()
    if input_type not in ALLOWED_INPUT_TYPES:
        raise ValueError("input_type must be 'query' or 'passage'")
    return normalized, input_type


def create_app(
    *,
    runtime: EmbeddingRuntime | None = None,
    preload: bool | None = None,
) -> Flask:
    app = Flask(__name__)
    app.config["JSON_AS_ASCII"] = False
    embedding_runtime = runtime or EmbeddingRuntime()
    app.extensions["embedding_runtime"] = embedding_runtime

    should_preload = (
        _env_bool("EMBEDDING_PRELOAD", True) if preload is None else preload
    )
    if should_preload:
        embedding_runtime.load()

    @app.get("/health")
    def health():
        payload = {
            "status": "ok" if embedding_runtime.ready else "loading",
            "ready": embedding_runtime.ready,
            "model": embedding_runtime.model_name,
            "dimensions": embedding_runtime.dimensions,
            "execution_provider": "CPUExecutionProvider",
            "load_seconds": round(embedding_runtime.load_seconds, 3),
        }
        return jsonify(payload), 200 if embedding_runtime.ready else 503

    @app.get("/model")
    def model_info():
        return jsonify(
            {
                "model": embedding_runtime.model_name,
                "dimensions": embedding_runtime.dimensions,
                "cache_dir": str(embedding_runtime.cache_dir),
                "threads": embedding_runtime.threads,
                "execution_provider": "CPUExecutionProvider",
            }
        )

    @app.post("/embed")
    def embed():
        try:
            texts, input_type = _validated_payload()
            vectors, elapsed_ms = embedding_runtime.embed(texts, input_type)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except Exception as exc:
            app.logger.exception("Embedding request failed")
            return jsonify({"error": f"embedding failed: {exc}"}), 503
        return jsonify(
            {
                "model": embedding_runtime.model_name,
                "dimensions": embedding_runtime.dimensions,
                "input_type": input_type,
                "count": len(vectors),
                "elapsed_ms": round(elapsed_ms, 3),
                "embeddings": vectors,
            }
        )

    @app.get("/")
    def index():
        return jsonify(
            {
                "service": "ensure-embedding",
                "ready": embedding_runtime.ready,
                "endpoints": ["/health", "/model", "/embed"],
            }
        )

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=11435, threaded=True)
