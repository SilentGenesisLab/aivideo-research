#!/usr/bin/env bash
# 预发布冒烟：在生产机 121 上，用「待上线代码 + 生产 .env」起一个临时实例做真实验证，不碰线上目录和端口。
#
# 用法（在 121 上、待测代码的根目录里执行；通常由 tools/preprod.sh 自动上传并调用）：
#   bash tools/preprod_smoke.sh            # 全量：单元测试 + 接口对比 + 签名链接 + 播放 + 抖音解析 + 真实检索 + /ads
#   QUICK=1 bash tools/preprod_smoke.sh    # 跳过真实检索与 /ads（不花模型费用，约 1 分钟）
#
# 环境变量：PROD_DIR（线上目录，默认 ~/aivideo-research）、PROD_PORT（默认 8770）、PORT（临时端口，默认 8795）
# 产出：标准输出逐项 PASS/FAIL/WARN，报告另存 ~/preprod/reports/<时间>-<版本>.md；有 FAIL 时退出码 1。
# 约束：临时实例用独立 runs 目录（结束即删），只读链接线上 .env 与 data/；真实检索会调用一次 DeepSeek（几分钱）。
set -u
PROD_DIR=${PROD_DIR:-$HOME/aivideo-research}
PROD_PORT=${PROD_PORT:-8770}
PORT=${PORT:-8795}
QUICK=${QUICK:-0}
HERE=$(pwd)
PY=$PROD_DIR/.venv/bin/python
REV=$(cat .preprod_rev 2>/dev/null || git rev-parse --short HEAD 2>/dev/null || echo unknown)
TS=$(date +%Y%m%d-%H%M%S)
mkdir -p ~/preprod/reports
REPORT=~/preprod/reports/$TS-$REV.md
FAILS=0
WARNS=0

say() { echo "$*" | tee -a "$REPORT"; }
pass() { say "- PASS $*"; }
fail() { say "- FAIL $*"; FAILS=$((FAILS + 1)); }
warn() { say "- WARN $*"; WARNS=$((WARNS + 1)); }
jget() { python3 -c "import json,sys
try:
    d=json.load(sys.stdin)
    for k in sys.argv[1].split('.'):
        d=d[int(k)] if isinstance(d,list) else d.get(k)
    print('' if d is None else d)
except Exception:
    print('')" "$1"; }

[ -f "$HERE/server.py" ] || { echo "请在待测代码根目录执行"; exit 2; }
[ "$HERE" != "$(cd "$PROD_DIR" && pwd)" ] || { echo "不能在线上目录里跑预发布"; exit 2; }
if ss -ltn 2>/dev/null | grep -q ":$PORT "; then echo "端口 $PORT 已被占用，换 PORT=..."; exit 2; fi

say "# 预发布冒烟 $REV  ($TS)"
say ""
say "待测目录 $HERE；线上 $PROD_DIR（$(cd "$PROD_DIR" && git rev-parse --short HEAD)）；临时端口 $PORT"
say ""

# ---------- 0. 单元测试（测试依赖装在 ~/preprod/_testdeps，不动线上 venv） ----------
say "## 0. 单元测试"
if [ ! -d ~/preprod/_testdeps/httpx2 ] || ! PYTHONPATH=~/preprod/_testdeps "$PY" -c "import httpx2" 2>/dev/null; then
  rm -rf ~/preprod/_testdeps
  "$PY" -m pip install -q --target ~/preprod/_testdeps -r requirements-dev.txt >/dev/null 2>&1
  # 线上 venv 里已有的包（anyio、idna、h11…）删掉，避免新版本盖住线上同名包；
  # 线上没有的依赖（如 httpcore2 需要的 truststore）全部保留。按「能否从线上 venv 导入」判断，不写死白名单
  "$PY" - ~/preprod/_testdeps <<'PYX'
import importlib.util, pathlib, shutil, sys
root = pathlib.Path(sys.argv[1])
for dist in root.glob("*.dist-info"):
    tops = (dist / "top_level.txt").read_text().split() if (dist / "top_level.txt").is_file() else [dist.name.split("-")[0]]
    if all(importlib.util.find_spec(t) is not None for t in tops if t):
        for t in tops:
            for p in (root / t, root / f"{t}.py"):
                shutil.rmtree(p, ignore_errors=True) if p.is_dir() else p.unlink(missing_ok=True)
        shutil.rmtree(dist, ignore_errors=True)
PYX
fi
PYTHONPATH=~/preprod/_testdeps "$PY" -c "import httpx2, starlette.testclient" 2>/dev/null \
  || fail "测试依赖装不上（httpx2）：检查 pip 源 / 网络"
PYTHONPATH=~/preprod/_testdeps timeout 900 "$PY" -m unittest discover -s tests -p "test_*.py" > preprod_unittest.log 2>&1
RAN=$(grep -E "^Ran [0-9]+ tests" preprod_unittest.log | tail -1)
if grep -qE "^OK( \(|$)" preprod_unittest.log; then pass "unittest：$RAN"
else fail "unittest：$RAN $(grep -E '^(FAILED|ERROR:|FAIL:)' preprod_unittest.log | head -5 | tr '\n' ' ')（详见 preprod_unittest.log）"; fi
rm -rf runs
AD=$("$PY" tests/adlib_test.py 2>&1 | tail -1)
case "$AD" in *"失败 0"*) pass "adlib_test：$AD";; *) fail "adlib_test：$AD";; esac
rm -rf runs

# ---------- 起临时实例 ----------
ln -sfn "$PROD_DIR/.env" .env
ln -sfn "$PROD_DIR/data" data
mkdir -p runs/_secrets && chmod 700 runs/_secrets
# 用线上当前的签名密钥：验证「已发出的链接部署后仍有效」
if [ -f "$PROD_DIR/runs/_secrets/signing_secret_v2" ]; then
  cp "$PROD_DIR/runs/_secrets/signing_secret_v2" runs/_secrets/signing_secret_v2
elif [ -f "$PROD_DIR/runs/.signing_secret" ]; then
  cp "$PROD_DIR/runs/.signing_secret" runs/.signing_secret
fi
SAMPLE=$(cd "$PROD_DIR/runs" && ls _adlib/media/*/*.mp4 2>/dev/null | head -1)
[ -n "$SAMPLE" ] && mkdir -p "runs/$(dirname "$SAMPLE")" && cp "$PROD_DIR/runs/$SAMPLE" "runs/$SAMPLE"

setsid nohup "$PY" "$HERE/server.py" --host 127.0.0.1 --port "$PORT" > preprod_server.log 2>&1 < /dev/null &
SRV=$!
cleanup() {
  kill "$SRV" 2>/dev/null; sleep 1; kill -9 "$SRV" 2>/dev/null
  rm -rf "$HERE/runs" "$HERE/.env" "$HERE/data"
}
trap cleanup EXIT
for _ in $(seq 1 30); do curl -sf "http://127.0.0.1:$PORT/api/health" >/dev/null && break; sleep 1; done

K=$(grep ^API_KEYS= .env | cut -d= -f2- | cut -d, -f1 | cut -d: -f2-)
H="X-API-Key: $K"
NEW=http://127.0.0.1:$PORT
OLD=http://127.0.0.1:$PROD_PORT

# ---------- 1. 接口状态码与线上一致 ----------
say ""
say "## 1. 接口状态码（新 vs 线上）"
for u in /api/health /developer /login /docs / /api/v1/sources /api/v1/ads/sources /api/v1/discover/regions \
         /api/v1/pages/sites "/api/v1/runs?limit=1" "/api/v1/tasks?limit=1" /api/v1/video-types; do
  for auth in noauth key; do
    if [ $auth = key ]; then a=(-H "$H"); else a=(); fi
    o=$(curl -s -o /dev/null -w "%{http_code}" "${a[@]}" "$OLD$u")
    n=$(curl -s -o /dev/null -w "%{http_code}" "${a[@]}" "$NEW$u")
    if [ "$o" = "$n" ]; then pass "$u ($auth) $n"; else fail "$u ($auth) 线上 $o → 新 $n"; fi
  done
done

# ---------- 2. 签名链接 ----------
say ""
say "## 2. 签名链接（线上密钥签发的链接在新版本仍有效）"
if [ -n "$SAMPLE" ]; then
  read -r GOOD BAD < <(cd "$HERE" && "$PY" - "$SAMPLE" <<'PY'
import sys
sys.path.insert(0, ".")
from refsearch import security
rel = sys.argv[1]
p = security.signed_path(rel, 3600)
print(p, p[:-4] + "0000")
PY
)
  g=$(curl -s -o /dev/null -w "%{http_code}" "$NEW$GOOD"); b=$(curl -s -o /dev/null -w "%{http_code}" "$NEW$BAD")
  [ "$g" = 200 ] && pass "有效签名 200" || fail "有效签名返回 $g"
  [ "$b" = 403 ] && pass "篡改签名 403" || fail "篡改签名返回 $b"
else
  warn "线上没有归档文件可做样本，跳过"
fi

# ---------- 3. 播放（国内 DNS 污染场景） ----------
say ""
say "## 3. 播放与防内网"
k=$(curl -s -G -H "$H" --data-urlencode "url=https://www.youtube.com/watch?v=dQw4w9WgXcQ" "$NEW/api/v1/play" | jget kind)
[ "$k" = iframe ] && pass "YouTube → iframe" || fail "YouTube → '$k'"
k=$(curl -s -G -H "$H" --data-urlencode "url=https://www.tiktok.com/@scout2015/video/6718335390845095173" "$NEW/api/v1/play" | jget kind)
case "$k" in relay|video|iframe) pass "TikTok → $k";; *) fail "TikTok → '$k'";; esac
c=$(curl -s -o /dev/null -w "%{http_code}" -G -H "$H" --data-urlencode "url=http://127.0.0.1:$PROD_PORT/" "$NEW/api/v1/play")
[ "$c" = 400 ] && pass "内网地址被拦 400" || fail "内网地址返回 $c"

# ---------- 4. 抖音解析（依赖 cookies，失败记 WARN） ----------
say ""
say "## 4. 抖音解析"
t=$(curl -s -m 90 -H "$H" -H 'Content-Type: application/json' -d '{"url":"https://v.douyin.com/tN3t55PwV8E/"}' "$NEW/api/v1/resolve" | jget title)
[ -n "$t" ] && pass "抖音：${t:0:30}" || warn "抖音解析失败（先确认线上同链接是否也失败：可能是 cookies 过期）"

if [ "$QUICK" != 1 ]; then
  # ---------- 5. 真实检索 + /ads ----------
  say ""
  say "## 5. 真实检索与广告情报"
  S=$(curl -s -H "$H" -H 'Content-Type: application/json' -d '{"query":"蓝牙耳机","depth":"quick"}' "$NEW/api/v1/searches" | jget task_id)
  A=$(curl -s -H "$H" -H 'Content-Type: application/json' \
      -d '{"sources":["tiktok_cc","meta"],"keyword":"earbuds","countries":["US"],"limit":10,"detail_top":1,"archive_top":1}' \
      "$NEW/api/v1/ads/searches" | jget task_id)
  for _ in $(seq 1 60); do
    s=$(curl -s -H "$H" "$NEW/api/v1/tasks/$S" | jget status); a=$(curl -s -H "$H" "$NEW/api/v1/tasks/$A" | jget status)
    case "$s$a" in *queued*|*running*) sleep 10;; *) break;; esac
  done
  if [ "$s" = succeeded ]; then
    R=$(curl -s -H "$H" "$NEW/api/v1/tasks/$S" | jget run_id)
    n=$(curl -s -H "$H" "$NEW/api/v1/runs/$R" | python3 -c "import json,sys; d=json.load(sys.stdin); print(sum(len(g['videos']) for g in d['dimensions']))")
    [ "${n:-0}" -ge 10 ] && pass "检索「蓝牙耳机」$n 条" || fail "检索结果只有 ${n:-0} 条"
  else
    fail "检索任务 $s"
  fi
  if [ "$a" = succeeded ]; then
    R=$(curl -s -H "$H" "$NEW/api/v1/tasks/$A" | jget run_id)
    read -r cnt arc < <(curl -s -H "$H" "$NEW/api/v1/ads/searches/$R" | python3 -c "import json,sys; d=json.load(sys.stdin); print(d['count'], sum(1 for i in d['items'] if i['archive'] and i['archive']['ok']))")
    [ "${cnt:-0}" -gt 0 ] && pass "/ads $cnt 条，归档 $arc 条" || fail "/ads 0 条"
  else
    fail "/ads 任务 $a"
  fi
fi

# ---------- 6. 服务日志 ----------
say ""
say "## 6. 服务日志"
tb=$(grep -c "Traceback" preprod_server.log || true)
[ "$tb" = 0 ] && pass "无 Traceback" || fail "服务日志有 $tb 处 Traceback（见 $HERE/preprod_server.log）"

say ""
say "结果：FAIL $FAILS，WARN $WARNS。报告：$REPORT"
[ "$FAILS" = 0 ]
