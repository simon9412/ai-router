#!/usr/bin/env bash
# 查看 router 各服务状态与存活探测
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck disable=SC1091
set -a; . ./.env; set +a
host="${ROUTER_BIND_HOST:-127.0.0.1}"
[[ "$host" == "0.0.0.0" || "$host" == "::" || -z "$host" ]] && host="127.0.0.1"

echo "== containers =="
docker compose ps
echo
echo "== health =="
for pair in "sub2api:${SUB2API_PORT:-18080}/health" "workbuddy:${WB_PORT:-8788}/health" "dola:${DOLA_PORT:-18081}/health"; do
  name="${pair%%:*}"; path="${pair#*:}"
  code=$(curl -sS -m 5 -o /dev/null -w '%{http_code}' "http://$host:$path" || true)
  printf '%-10s %s  http://%s:%s\n' "$name" "$code" "$host" "$path"
done
