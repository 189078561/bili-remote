#!/usr/bin/env bash
set -euo pipefail
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

STATE="$ROOT/.deploy-state"
PENDING="$ROOT/.deploy-pending"
LOCK="$ROOT/.deploy.lock"

exec 9>"$LOCK"
flock -n 9 || exit 0

build_hash() {
  {
    find Dockerfile docker-compose.yml docker-compose.override.yml \
      requirements.txt pyproject.toml bili_remote \
      -type f \
      ! -name '*.pyc' \
      ! -path '*/__pycache__/*' \
      ! -name '*.bak*' \
      -print0 2>/dev/null
  } | sort -z | xargs -0 -r sha256sum | sha256sum | cut -d' ' -f1
}

current="$(build_hash)"
stored="$(cat "$STATE" 2>/dev/null || true)"
if [ "$current" = "$stored" ]; then
  rm -f "$PENDING"
  exit 0
fi

pending="$(cat "$PENDING" 2>/dev/null || true)"
if [ "$pending" != "$current" ]; then
  # 第一次发现改动，先记下来；下一轮仍然一致才部署，避免编辑中途构建
  printf '%s\n' "$current" > "$PENDING"
  exit 0
fi

echo "[$(date '+%F %T')] 检测到源码变化，准备重建" >> "$ROOT/deploy/redeploy.log"
if "$ROOT/scripts/redeploy.sh"; then
  printf '%s\n' "$current" > "$STATE"
  rm -f "$PENDING"
fi
