#!/usr/bin/env bash
# 后台启动网页服务（含反向代理部署场景，强制要求已在 .env 或环境变量配置有效 APP_PASSWORD）
#   ./start.sh [端口]        默认 8770
#   ./stop.sh               停止
set -u
cd "$(dirname "$0")"
PORT="${1:-8770}"
HOST="${HOST:-$(grep -E '^HOST=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d "\"'[:space:]")}"
HOST="${HOST:-0.0.0.0}"

RAW_PW="${APP_PASSWORD:-$(grep -E '^APP_PASSWORD=' .env 2>/dev/null | tail -1 | cut -d= -f2-)}"
CLEAN_PW="$(printf '%s' "$RAW_PW" | sed -e "s/^[[:space:]\"']*//" -e "s/[[:space:]\"']*$//")"
if [ -z "$CLEAN_PW" ] || [ "$CLEAN_PW" = "请设置强密码" ] || [ "$CLEAN_PW" = "changeme" ] || [ "$CLEAN_PW" = "your_password" ] || [ "$CLEAN_PW" = "replace_me" ]; then
  echo "拒绝启动：请先在 .env 中设置有效的 APP_PASSWORD（不得留空或使用模板默认占位符）" >&2
  exit 1
fi

[ -f server.pid ] && kill "$(cat server.pid)" 2>/dev/null || true
REQUIRE_AUTH=1 nohup .venv/bin/python server.py --host "$HOST" --port "$PORT" >> server.log 2>&1 &
echo $! > server.pid
sleep 2
if kill -0 "$(cat server.pid)" 2>/dev/null; then
  URL="$(grep -E '^PUBLIC_BASE_URL=' .env 2>/dev/null | tail -1 | cut -d= -f2- | tr -d "\"'[:space:]")"
  echo "已启动：${URL:-http://127.0.0.1:$PORT}（监听 $HOST:$PORT，密码门禁已启用）"
else
  echo "启动失败，查看 server.log："; tail -5 server.log
  exit 1
fi
