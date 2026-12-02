from __future__ import annotations

import os
import sys
from pathlib import Path


FLASK_ROOT = Path(__file__).resolve().parents[1]
if str(FLASK_ROOT) not in sys.path:
    sys.path.insert(0, str(FLASK_ROOT))

# Importing the service module creates its production WSGI app. Tests replace
# the runtime, so avoid loading the real ONNX model during collection.
os.environ["EMBEDDING_PRELOAD"] = "0"

from services.embedding_service import create_app  # noqa: E402


class FakeRuntime:
    model_name = "test-model"
    dimensions = 3
    load_seconds = 0.25
    ready = True

    def __init__(self):
        self.calls = []

    def load(self):
        return self

    def embed(self, texts, input_type="passage"):
        self.calls.append((list(texts), input_type))
        return [[1.0, 0.0, 0.0] for _ in texts], 1.5


def test_health_reports_cpu_runtime_contract():
    client = create_app(runtime=FakeRuntime(), preload=False).test_client()

    response = client.get("/health")

    assert response.status_code == 200
    assert response.get_json() == {
        "status": "ok",
        "ready": True,
        "model": "test-model",
        "dimensions": 3,
        "execution_provider": "CPUExecutionProvider",
        "load_seconds": 0.25,
    }


def test_embed_accepts_single_string_and_returns_vectors():
    runtime = FakeRuntime()
    client = create_app(runtime=runtime, preload=False).test_client()

    response = client.post(
        "/embed",
        json={"texts": "ENSURE suppressor tRNA", "input_type": "query"},
    )

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["count"] == 1
    assert payload["dimensions"] == 3
    assert payload["embeddings"] == [[1.0, 0.0, 0.0]]
    assert runtime.calls == [(["ENSURE suppressor tRNA"], "query")]


def test_embed_rejects_empty_and_invalid_input_types():
    client = create_app(runtime=FakeRuntime(), preload=False).test_client()

    empty = client.post("/embed", json={"texts": ["  "]})
    invalid_type = client.post(
        "/embed",
        json={"texts": ["ENSURE"], "input_type": "document"},
    )

    assert empty.status_code == 400
    assert invalid_type.status_code == 400
    assert "must not be empty" in empty.get_json()["error"]
    assert "input_type" in invalid_type.get_json()["error"]
