# AGENTS.md — 在本仓库工作的 AI agent 与开发者必读

VideoData（videodata.sligenai.cn）：参考视频与海外广告情报的检索服务。**开工前先读完本文件**；与代码不一致时以代码为准，并顺手更新本文件。

## 1. 谁在用、哪些东西不能弄坏

- **Chorify（ads.sligenai.cn）**通过 `/api/v1` + `X-API-Key` 调用：`POST /searches`（**不传 `sources`**，用默认渠道）、`GET /tasks/{id}`、`GET /runs/{id}`、`GET /play`、`POST /relay`、`GET /library`。返回字段只能加不能删、不能改类型；返回码变化要写进 `docs/API.md`「0. 版本变更」。
- **已发出去的签名链接**（`/files/...?exp=&sig=`，7 天有效；`/resolve/stream`，1 小时）在接入方的页面和数据库里。**任何改动都不能让它们失效**：签名密钥在 `runs/_secrets/signing_secret_v2`，不要删、不要换；确需轮换要先通知接入方。
- `runs/` 是生产数据（检索结果、下载件、任务记录、`_adlib` 广告归档与快照），改目录结构必须带迁移脚本，并且能回滚。

## 2. 生产环境事实（单元测试测不出来的部分）

| 事实 | 影响 |
|---|---|
| 生产机（videodata.sligenai.cn 所在机器，下称 121），**国内机房**，7GB 内存 / 4 核，Python 3.12 venv 在 `~/aivideo-research/.venv` | systemd `videodata.service` 直接跑 `server.py`（127.0.0.1:8770，nginx 反代），**不经过 `start.sh`** |
| 国内 DNS 对被墙域名返回**污染地址**（实测 youtube / tiktok / vimeo 解析出 `2001::1`） | 不要用本机 DNS 结果判断海外域名是否内网；海外请求必须走代理，代理端解析域名（见 `security.check_public_url` 的知名域名白名单与 `via_proxy`） |
| 海外站点（YouTube、TikTok、Google、Meta、Vimeo、Stash、AOTW…）**直连不通** | 一律走出口代理：`PROXY_URL` / `PROXY_URLS`，按平台 `PLATFORM_PROXY`（`gads`、`meta`、`tiktok`、`tiktok_cc`、`meta_lib`、`pro_intl`、`gemini`），按地区 `REGION_PROXY`；代码里用 `config.proxy_for(...)`，**不要直连** |
| 无头 Chromium 每个约 300–500MB | 全进程共用 `config.browser_slot()`（默认 2 个，`BROWSER_MAX_CONCURRENCY`）；**不要嵌套获取**；同步接口等不到槽位返回 503，不要返回 400 |
| 121 上 `git fetch` GitHub 经常卡住 | 部署用 git bundle（见第 6 节） |
| 下列文件是 **CRLF** 换行：`api_v1.py`、`refsearch/config.py`、`refsearch/downloader.py`、`refsearch/security.py`、`requirements.txt` | 修改时保留 CRLF，避免整文件 diff |
| 所有时间按东八区（`APP_TZ`，默认 `CST-8`） | |

## 3. 团队约定

- **大模型**：Gemini 只用 `gemini-3.8-flash`（备用 3.5-flash），不用 2.5。优先走 **AI 中台的 google 渠道**（`/v1/text-generations/jobs`，视频用 `reference_video_urls` 传链接），直连 AI Studio 只作兜底；key 放 `.env`，不进代码、不进日志。
- **会花钱的功能默认关**（如 `VIDEO_INSIGHT_MODE` 默认 `off`），需要显式开关；要有单次与每日预算上限，失败的调用也要如实记账。
- **测试不能只靠 mock**：涉及网络、代理、浏览器、签名、计费的改动，合并前必须过预发布冒烟（第 5 节）。
- 不在代码、日志、PR、文档里写任何密钥、密码、服务器口令。

## 4. 模块归属

| 模块 | 负责方 | 说明 |
|---|---|---|
| `refsearch/adlib.py`、`refsearch/adlib_vendors.py`、`/api/v1/ads/*`、`tools/adlib_snapshot.py` | 广告情报 agent | 海外广告情报、TikTok CC、Meta 广告库、商业情报库 |
| `refsearch/pipeline.py`、`searchers.py`、`rank.py`、`analyze.py`、`filters.py`、`insight.py`、`tools/eval_search.py` | 检索推荐 agent | 检索链路、渠道、排序、评测、视频理解 |
| `refsearch/security.py`、`server.py`、`api_v1.py`、`tasks.py`、`config.py`、`downloader.py`、`player.py`、`resolve.py` | 公共，双方都要审 | 鉴权、签名、对外接口、任务、下载、播放 |

要改对方负责的模块：先在 PR 描述里写明，并请对方审。

## 5. 提交流程

1. 从**已合并的 `main`** 开分支，一个 PR 只做一件事，尽量不超过约 800 行；不要叠在未合并的 PR 上。
2. PR 描述按模板填「破坏性改动清单」，每项写「无」或具体内容。
3. **CI**（GitHub Actions）自动跑：`python -m unittest discover -s tests -p "test_*.py"`、`tests/adlib_test.py`、`tests/selftest.py`。本地跑需先 `pip install -r requirements-dev.txt`（测试依赖 `httpx2`）；测试目录里不要放 `.env` 和 `runs/`。
4. **预发布冒烟**（必须）。预发布环境是 **112 上的 videodata-pre**（与 Chorify 的 ads-pre 同机，互不影响）：
   ```bash
   bash tools/preprod.sh pre <112 的 ssh 目标>            # 切到当前已提交的 HEAD 并全量冒烟
   bash tools/preprod.sh pre <112 的 ssh 目标> QUICK=1    # 跳过真实检索
   ```
   - videodata-pre：`~/apps/videodata-pre`，systemd 用户服务 `videodata-pre`（127.0.0.1:18770），`bin/switch-version.sh <提交> <stage>` 切版本，每个版本独立 `runs/<stage>`，存储模式与生产一致（local）。
   - **出口与生产一致**：用户服务 `videodata-pre-egress` 把生产机上的同一套代理（首尔 ×2、香港、尼日利亚住宅、7 个地区住宅）转发到 112 本机 `21080/21081/21083/28899~28906`，配置在 `env/egress.env`；`bin/verify-isolation.py` 在切版本前校验所有代理都指向这些端口且隧道在线。不要改用 112 上 Chorify 共用的 mihomo。
   - 预发布用自己的 API Key 和签名密钥，不持有生产密钥；模型等密钥放 `env/extra.secrets.env`（600）。
   - 冒烟内容：单元测试；接口状态码与公网生产逐个一致；签名 200 / 篡改 403；YouTube / TikTok 播放、内网地址被拦；抖音解析；一次真实检索（≥10 条）；一次 `/ads` 检索与归档；服务日志无 Traceback。

   报告存在 112 的 `~/preprod/reports/`，**把最后的「结果：FAIL 0 …」贴进 PR**。
   备用：`bash tools/preprod.sh <生产机 ssh 目标>` 在生产机上用临时端口起实例（会额外验证「生产密钥签的旧链接仍有效」），只在部署前由负责人使用。
5. 合并：评审通过、CI 绿、预发布 FAIL 0 后，由负责人合并。

## 6. 部署（只由负责人执行，需业务方确认）

```bash
# 本机：打包 main 的新提交
git bundle create main.bundle <线上当前提交>..origin/main
scp main.bundle <121>:~/tmp/
# 121：
cd ~/aivideo-research
#   ① 确认没有 queued/running 任务（runs/_tasks/*.json 的 status）
#   ② 备份：runs/_secrets/、runs/_downloads.json，记下当前提交用于回滚
git fetch ~/tmp/main.bundle +refs/remotes/origin/main:refs/remotes/origin/main   # bundle 内的引用名以 list-heads 为准
sudo systemctl stop videodata && git merge --ff-only origin/main
#   ③ 需要的迁移脚本（如 tools/migrate_downloads_idx.py，先 --dry-run）
sudo systemctl start videodata
#   ④ 经公网域名复测：/api/health、旧签名链接、播放、一次检索
```

回滚：`git reset --hard <上一提交>`，恢复备份，然后重启服务。
