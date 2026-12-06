#!/usr/bin/env bash
# 考古剖面剥取证据服务便捷启动脚本（仅使用 Python 标准库）。
set -euo pipefail
cd "$(dirname "$0")"

DB="${ARCHAEO_DB:-archaeo_service.db}"
HOST="${ARCHAEO_HOST:-127.0.0.1}"
PORT="${ARCHAEO_PORT:-8765}"

exec python3 server.py --db "$DB" --host "$HOST" --port "$PORT" "$@"
