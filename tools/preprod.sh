#!/usr/bin/env bash
# 把当前工作区的代码传到生产机 121 的独立目录，跑预发布冒烟（tools/preprod_smoke.sh），打印报告后删除临时目录。
# 用法：bash tools/preprod.sh <ssh 目标，如 user@<生产机> 或 ~/.ssh/config 里的别名> [QUICK=1]
# 需要：对 121 有 ssh 权限。不会碰线上目录 ~/aivideo-research 和 8770 端口。
# 登录要走包装脚本时设 RSH，例如 RSH="~/bin/ads-ssh" bash tools/preprod.sh -
set -euo pipefail
TARGET=${1:?用法：tools/preprod.sh <ssh 目标> [QUICK=1]}
EXTRA=${2:-}
RSH=${RSH:-ssh $TARGET}
cd "$(git rev-parse --show-toplevel)"
REV=$(git rev-parse --short HEAD)$(git diff --quiet && git diff --cached --quiet || echo "-dirty")
DIR="preprod/src-$REV-$(date +%H%M%S)"
echo "上传 $REV → $TARGET:~/$DIR"
git ls-files -z --cached --others --exclude-standard | tar --null -T - -czf - | \
  $RSH "mkdir -p ~/$DIR && cd ~/$DIR && tar xzf - && echo $REV > .preprod_rev"
set +e
$RSH "cd ~/$DIR && env $EXTRA bash tools/preprod_smoke.sh"
rc=$?
$RSH "rm -rf ~/$DIR"
exit $rc
