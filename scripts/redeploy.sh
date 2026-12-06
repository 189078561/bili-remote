#!/usr/bin/env bash
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

LOG_DIR="$ROOT/deploy"
mkdir -p "$LOG_DIR"
LOG="$LOG_DIR/redeploy.log"
exec >>"$LOG" 2>&1

stamp() { date '+%F %T'; }

echo "[$(stamp)] 开始重建 bili-remote"
if ! docker compose build bili-remote; then
  echo "[$(stamp)] 构建失败，保留当前运行容器"
  exit 1
fi
docker compose up -d bili-remote

for _ in $(seq 1 30); do
  container_id="$(docker compose ps -q bili-remote 2>/dev/null || true)"
  status="missing"
  if [ -n "$container_id" ]; then
    status="$(docker inspect -f '{{.State.Health.Status}}' "$container_id" 2>/dev/null || echo unknown)"
  fi
  if [ "$status" = "healthy" ]; then
    echo "[$(stamp)] 重建完成，容器 healthy"
    exit 0
  fi
  sleep 2
done

echo "[$(stamp)] 重建后健康检查超时，当前状态：$status"
exit 1
