#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
FLASK_DIR="$ROOT_DIR/Flask"
REQUIREMENTS="$FLASK_DIR/services/requirements-embedding.txt"
TEMPLATE="$SCRIPT_DIR/ensure-embedding.user.service.template"
EMBEDDING_HOME="${XDG_DATA_HOME:-$HOME/.local/share}/ensure-embedding"
EMBEDDING_VENV="$EMBEDDING_HOME/venv"
MODEL_CACHE="$EMBEDDING_HOME/cache/models--jinaai--jina-embeddings-v2-base-zh"
USER_SYSTEMD_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
SERVICE_FILE="$USER_SYSTEMD_DIR/ensure-embedding.service"
PYTHON="$EMBEDDING_VENV/bin/python"

if [[ ! -x "$PYTHON" ]]; then
  echo "[ENSURE] Creating isolated CPU embedding environment: $EMBEDDING_VENV"
  mkdir -p "$EMBEDDING_HOME"
  python3 -m venv "$EMBEDDING_VENV"
  PIP_INDEX_URL="${EMBEDDING_PIP_INDEX_URL:-https://pypi.tuna.tsinghua.edu.cn/simple}" \
    "$PYTHON" -m pip install -r "$REQUIREMENTS"
fi

if [[ ! -d "$MODEL_CACHE" ]]; then
  echo "[ENSURE] Downloading CPU embedding model into $EMBEDDING_HOME/cache"
  HF_ENDPOINT="${HF_ENDPOINT:-https://hf-mirror.com}" \
    EMBEDDING_DATA_DIR="$EMBEDDING_HOME" \
    "$PYTHON" "$FLASK_DIR/scripts/prepare_embedding_model.py" --download
fi

mkdir -p "$USER_SYSTEMD_DIR"
sed \
  -e "s#__FLASK_DIR__#$FLASK_DIR#g" \
  -e "s#__EMBEDDING_VENV__#$EMBEDDING_VENV#g" \
  -e "s#__EMBEDDING_HOME__#$EMBEDDING_HOME#g" \
  "$TEMPLATE" > "$SERVICE_FILE"

systemctl --user daemon-reload
systemctl --user enable ensure-embedding.service
systemctl --user restart ensure-embedding.service

echo "[ENSURE] installed user service: $SERVICE_FILE"
echo "[ENSURE] status: systemctl --user status ensure-embedding.service"
echo "[ENSURE] logs:   journalctl --user -u ensure-embedding.service -f"
echo "[ENSURE] health: curl -fsS http://127.0.0.1:11435/health"
