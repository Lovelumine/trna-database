# ENSURE user services

These start the Flask/Gunicorn backend and the local CPU-only embedding
service without `screen` or Ollama.

## CPU embedding service

The embedding service uses FastEmbed + ONNX Runtime, binds only to
`127.0.0.1:11435`, and defaults to
`jinaai/jina-embeddings-v2-base-zh`.

```bash
./deploy/systemd/install-embedding-service.sh
curl -fsS http://127.0.0.1:11435/health
```

The installer creates an isolated environment under
`${XDG_DATA_HOME:-$HOME/.local/share}/ensure-embedding`, downloads the model
through `hf-mirror.com` when it is not cached, installs the user service, and
restarts it. Runtime model download is disabled.

Check the service and refresh the semantic index after documentation or table
data changes:

```bash
Flask/.venv/bin/python Flask/scripts/build_embedding_index.py --check
Flask/.venv/bin/python Flask/scripts/build_embedding_index.py
```

The index is published atomically. A failed rebuild leaves the previous index
available to the running backend.

## Backend service

Install and start the user service:

```bash
./deploy/systemd/install-user-service.sh
```

Check status:

```bash
systemctl --user status ensure-backend.service
```

Follow logs:

```bash
journalctl --user -u ensure-backend.service -f
```

Stop/start/restart:

```bash
systemctl --user stop ensure-backend.service
systemctl --user start ensure-backend.service
systemctl --user restart ensure-backend.service
```

Enable startup before the desktop user logs in:

```bash
sudo loginctl enable-linger "$USER"
```

Disable:

```bash
systemctl --user disable --now ensure-backend.service
```
