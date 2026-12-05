#!/usr/bin/env bash
# 容器入口：先跑迁移，再起 uvicorn。迁移是幂等的。
set -euo pipefail

cd /app
mkdir -p /data /workspaces

echo "[entrypoint] alembic upgrade head"
alembic upgrade head

echo "[entrypoint] starting uvicorn on :8080"
exec uvicorn app.main:app --host 0.0.0.0 --port 8080 "$@"
