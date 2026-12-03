#!/usr/bin/env bash
# 预发布验证入口。
#
# 1) 预发布机 112（推荐，日常走这个）：把当前已提交的 HEAD 切到 videodata-pre，再跑冒烟
#      bash tools/preprod.sh pre <112 的 ssh 目标> [QUICK=1]
#    - videodata-pre：~/apps/videodata-pre，systemd 用户服务，127.0.0.1:18770，每个版本独立 runs/<stage>
#    - 出口与生产一致：videodata-pre-egress.service 把生产的代理端口转发到本机 21080/21081/21083/28899~28906
#    - 只测已提交的代码（未提交的改动不会带上）；会替换预发布上正在跑的版本
#
# 2) 生产机临时实例（备用）：把工作区传到生产机独立目录，用生产 .env 在临时端口起实例，结束即删
#      bash tools/preprod.sh <生产机 ssh 目标> [QUICK=1]
#
# 登录要走包装脚本时设 RSH，例如 RSH="~/bin/ads-ssh" bash tools/preprod.sh -
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

if [ "${1:-}" = pre ]; then
  TARGET=${2:?用法：tools/preprod.sh pre <ssh 目标> [QUICK=1]}
  EXTRA=${3:-}
  RSH=${RSH:-ssh $TARGET}
  git diff --quiet && git diff --cached --quiet || echo "注意：有未提交的改动，预发布只测已提交的 HEAD"
  SHA=$(git rev-parse --short HEAD)
  STAGE="pre_$SHA"
  APP='~/apps/videodata-pre'
  B=$(mktemp -d)/pre.bundle
  git bundle create -q "$B" HEAD
  echo "切换预发布到 $SHA（stage $STAGE）"
  $RSH "cat > $APP/tmp/pre-$SHA.bundle" < "$B"
  rm -f "$B"
  $RSH "cd $APP && git --git-dir=repo.git fetch -q tmp/pre-$SHA.bundle +HEAD:refs/heads/pre/$SHA && rm -f tmp/pre-$SHA.bundle && bash bin/switch-version.sh $SHA $STAGE"
  set +e
  $RSH "cd $APP/current && env $EXTRA NEW_BASE=http://127.0.0.1:18770 NEW_ENV=\$HOME/apps/videodata-pre/env/active.env \
        NEW_RUNS=\$HOME/apps/videodata-pre/runs/$STAGE PY=\$HOME/apps/videodata-pre/.venv/bin/python \
        bash tools/preprod_smoke.sh"
  exit $?
fi

TARGET=${1:?用法：tools/preprod.sh pre <112 ssh 目标> | tools/preprod.sh <生产机 ssh 目标> [QUICK=1]}
EXTRA=${2:-}
RSH=${RSH:-ssh $TARGET}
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
