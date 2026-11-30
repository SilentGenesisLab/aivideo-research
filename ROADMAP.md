# 视频参考检索与推荐能力线 Roadmap

> 最后更新：2026-11-30 ｜ 当前版本状态：**Phase 3A 专业广告与创意素材渠道正式接入及独立验收收敛已完成（独立分支 `feat/pro-supply-channels`）**；新片场已作为唯一新增默认开启专业源并入独立单线程限频队列（单轮最多 6 词）及预览/下载/缓存/遥测闭环，`digitaling`、`stash_motion`、`adsoftheworld` 与历史零召回渠道统一设为 `default=False` 按需启用且严守硬时长约束（阻断 `duration=None` 穿透）；缩略图审美门禁保持独立原型等待多模态创意指纹实验结论统一合流。

---

## 一、已完成事项（Phase 1 → Phase 2B.1 收口）

### 1. Phase 1：搜索基建与评测底座
- **多源并发与慢渠道隔离**：在 [pipeline.py](refsearch/pipeline.py) 中区分快渠道并发池与慢速受限渠道（`gads`、无 Token `meta_ads`）顺序池，避免单渠道阻塞全局。
- **AI 重排容错与零伪造分数**：在 [rank.py](refsearch/rank.py) 单批异常时标记 `rank_fallback=True, score=None`，下游排序、报告与视频库严格区分真实分与降级条目。
- **遥测与冻结评测体系**：建立 SQLite `video_searches` / `video_search_sources` 遥测表及独立评测工具 [eval_search.py](tools/eval_search.py)（含盲评导出、理由核验与版本配对对比，现已冻结）。

### 2. Phase 2A：现有工程链路加固
- **下载与并发一致性修复**：在 [pipeline.py](refsearch/pipeline.py) 与 [downloader.py](refsearch/downloader.py) 中统一 URL 规范化匹配、过期文件状态回写与 `result.json` 分片锁原子更新。
- **文字检索入口补齐**：在 [server.py](server.py) 与 [index.html](web/index.html) 打通图片、品牌名、产品名三类检索入口及失败落库日志。

### 3. Phase 2A.1：搜索推荐质量修正与独立复验
- **B 站风控恢复**：修复 [searchers.py](refsearch/searchers.py) 遇到 `code=0 + v_voucher` 时未重建匿名会话的问题（保持 600s 熔断冷却不变），三案例连续复测 B 站零结果率恢复至 0。
- **维度语义与实体归口**：在 [analyze.py](refsearch/analyze.py) 与 [pipeline.py](refsearch/pipeline.py) 对齐三模式维度定义（已知品牌补齐 `product`、移除无据 `award`），双向校正 `brand/product` 与 `category/line2/line3` 实体错位，保留创意维度灵活性。
- **Brief 硬时长约束与重排反幻觉**：在 [filters.py](refsearch/filters.py) 零容差执行 Brief 时长要求；在 [rank.py](refsearch/rank.py) 消除无据编造画面/音效，解耦 `is_ad` 商业属性与参考价值评分，实施质量优先的平台轮询与保守跨站去重。
- **独立质量复验结论**（详见本地归档 `eval_baselines/phase2a1_independent_v1/REVALIDATION_REPORT.md`）：推荐理由虚构率 `44% → 0%`，C 档（错配/低质）率 `27.5% → 22.5%`，各维度 Top-1 A 档率 `8/15 → 11/14`，时长违规清零。

### 4. Phase 2B：内部灰度准备与最小业务反馈闭环（已完成并冻结）
- **解决内部灰度准入前置项**：
  - 在 [index.html](web/index.html)、[dashboard.html](web/dashboard.html) 与 [report.py](refsearch/report.py) 显式标注**「候选池，需人工看片」**灰度提示；
  - 在 [filters.py](refsearch/filters.py) 抽离 `DEFAULT_EXCLUDE`，统一网页端、命令行、编程调用与在线评测的默认排除词口径；
  - 在 [analyze.py](refsearch/analyze.py) 强制将创意维度（`emotion/structure/benchmark`）检索词锚定核心品类词，并在 [pipeline.py](refsearch/pipeline.py) 增加跨维达标余量回拨与同约束补召回（严守 `min_score=6` 与硬时长约束，不降标凑数；经 `runs/20261128-100418` 在线复核 5/5 维度均衡达标）。
- **最小业务反馈闭环与运行观测**：
  - 在 [stats.py](refsearch/stats.py)、[server.py](server.py)、[player.js](web/player.js) 与 [index.html](web/index.html) 采集**预览、选片、手动下载、一键正负向质量反馈（👍 可参考 / 👎 错配原因）**；
  - **严格区分埋点时长含义**：`dwell_ms` 仅统计弹窗前台可见停留时长（切后台暂停）；`played_ms` 仅统计 HTML5 `<video>`（本地/直链/中转缓存）真实播放推进时长，第三方跨域 `<iframe>` 与外链打开严格记为 `NULL`；
  - **统一去重漏斗口径**：按去重 `run_id`（会话漏斗）与去重 `(run_id, canonical_url)`（视频漏斗）双层统计，剔除误勾选后取消及自动下载干扰，并在 [dashboard.html](web/dashboard.html) 集中展示搜索成功率、三阶段耗时、转化漏斗、负向反馈与逐渠道健康度。
- **保留基线产物与测试证据（归档备查）**：
  - **运行产物**：Phase 2A 基线（`runs/20261125-175551`、`runs/20261125-175739`、`runs/20261125-175840`）、Phase 2A.1 复测与独立复验基线（`runs/20261126-221538`、`runs/20261126-221733`、`runs/20261126-221858`、`eval_baselines/phase2a1_independent_v1/`）、Phase 2B 准入修复验证产物（`runs/20261128-100418`）；
  - **自动化回归**：[test_phase1_foundation.py](tests/test_phase1_foundation.py)、[test_phase2a_hardening.py](tests/test_phase2a_hardening.py)、[test_phase2a1_quality.py](tests/test_phase2a1_quality.py)、[test_phase2b_grayscale_feedback.py](tests/test_phase2b_grayscale_feedback.py)、[test_canonical.py](tests/test_canonical.py)、[test_eval_search.py](tests/test_eval_search.py) 共 84 项 `unittest` 与 [selftest.py](tests/selftest.py) 51 项离线自检全部通过。

### 5. Phase 2B.1：内部灰度放行安全加固（已完成）
- **`/runs` 与 `/files` 暴露收口、泄露密钥轮换与跨租户隔离**：
  - 移除 [server.py](server.py) 对 `/runs` 的裸 `StaticFiles` 挂载，改为严格白名单路由（仅放行公共播放缓存 `_cache/*.mp4` 及网页自有运行的 `report.md`、`product.<图>`、`videos/*.mp4`），并在 `/files/{path}` 拦截 `_secrets`、`_tasks`、`_uploads`、`.sqlite3`、`.json` 等内部文件；
  - 在 [security.py](refsearch/security.py) 将签名密钥迁入受限目录 `runs/_secrets/signing_secret_v2`（`0700/0600`），自动清理曾暴露于 `/runs/.signing_secret` 的遗留密钥文件，立即废止旧文件签名与旧会话；
  - 在 [pipeline.py](refsearch/pipeline.py)、[server.py](server.py)、[player.py](refsearch/player.py) 与 [stats.py](refsearch/stats.py) 隔离外部 API 租户运行产物与任务，下载缓存命中时零拷贝硬链接至 `_cache` 以防泄露租户 `run_id`，同时完整保留 `/api/v1` 限时签名交付兼容性。
- **预览、中转、缩略图与 `yt-dlp` 子进程全链路防 SSRF**：
  - 在 [security.py](refsearch/security.py) 强化 `is_public_ip` / `check_public_url`（拦截回环、私网、`169.254/16`、CGNAT 元数据 `100.64/10`、IPv4-mapped/6to4/Teredo、内嵌凭据与非 HTTP 协议），新增逐跳校验重定向且核验连接对端真实 IP 的 `safe_get`；
  - 在 [server.py](server.py)、[player.py](refsearch/player.py) 与 [images.py](refsearch/images.py) 覆盖 `/api/play`、`/api/relay`、`/img?u=...`、`_page_embed`（含提取的 `.mp4` 直链）及 `_direct` 全链路校验；
  - 新增 [_ytdlp_safe.py](refsearch/_ytdlp_safe.py) 接管 [player.py](refsearch/player.py) 与 [downloader.py](refsearch/downloader.py) 的 `yt-dlp` 子进程，在底层套接口层阻断一切非公网连接（仅精确放行服务端自身显式配置的代理端口）并限制 `ffmpeg` 仅允许网络流协议。
- **反向代理与多启动方式密码鉴权门禁（Fail-Closed）**：
  - 在 [auth.py](refsearch/auth.py) 拒绝空白及 `.env_sample` 默认占位弱口令（如 `请设置强密码`、`changeme`）；
  - 在 [server.py](server.py) 将登录中间件改为默认拒绝：未配置有效 `APP_PASSWORD` 时仅允许纯本机无代理头回环调试，任何携带代理头、外部域名 `Host`、`PUBLIC_BASE_URL`、非回环对端或 `REQUIRE_AUTH=1`（覆盖 `uvicorn server:app`、[Dockerfile](Dockerfile) 与 [start.sh](start.sh)）的访问一律返回 `503`；
  - 仅采信本机回环反代透传的客户端 IP 以防伪造请求头绕过登录限流，并在 HTTPS 反代下启用 `Secure + HttpOnly` 会话 Cookie。
- **安全与业务回归验证**：新增 [test_phase2b1_security.py](tests/test_phase2b1_security.py) 全链路攻防测试，全库 **88 项 `unittest`**、[selftest.py](tests/selftest.py) **51 项离线自检**、[api_test.py](tests/api_test.py) **9 项离线安全工具校验**及前端脚本语法检查全部通过。

### 6. Phase 3A：专业广告与创意素材渠道正式接入与独立验收收敛（当前分支）
- **高价值专业素材源并网与分层启用策略（[searchers.py](refsearch/searchers.py)、[pipeline.py](refsearch/pipeline.py)、[filters.py](refsearch/filters.py)）**：
  - **`xinpianchang`（新片场，默认启用・独立单线程限频池）**：替换原 0 召回 `_bing_site`，解析公开 `/search` SSR 列表（99% 时长覆盖），纳入 `SLOW_SOURCES` 独立单线程限频队列并限制单轮最多 `6` 个去重词（优先覆盖全部维度首词，消除 `0.85s` 礼貌锁占满 12 线程主快池风险）；经公开 `mod-api` 解析免登 `720p/360p` MP4 直链（入缓存前强校验 `xpccdn.com`/`xinpianchang.com` 后缀与公网 IP，跳过 `1080p/4K` 空地址），统一经服务端安全中转与下载索引闭环；
  - **`digitaling` / `stash_motion` / `adsoftheworld`（按需启用 `default=False`）与历史零召回渠道兼容降级**：保留数英核心词拆分 + 单线程 3 词上限 + 600s `403/429` 冷却、Stash/Motionographer WP REST + Vimeo `oEmbed` 富化、AOTW 公开战役直连提取，与 `tencent/iqiyi/ispot/adweek/culturepub` 一并置于 `NON_DEFAULT_SOURCES`（19 个键名 100% 向后兼容，前端旧草稿纯剔除式迁移不强塞按需源）；移除 [platforms.py](refsearch/platforms.py) 失效花瓣直抓函数；
  - **全渠道安全拉取与收窄范围的硬时长防穿透**：`_stateless_get` 与 `search_digitaling` 统一委托 `security.safe_get`（逐跳公网 DNS 与连接对端 IP 二次校验，绝不为兼容本机 Fake-IP 降低安全强度）；[downloader.py](refsearch/downloader.py) 改用精确主机名后缀匹配出口与 `Referer`，[server.py](server.py) `_DENIED_SIGNED_TOP` 补齐 `_pro_cache`；[filters.py](refsearch/filters.py) 将重排前 `duration=None` 拦截精准收窄至本轮专业渠道（`xinpianchang/digitaling/stash_motion/adsoftheworld`），同时维持 `Meta 广告库` / `Google广告透明度` 等既有渠道兼容（兼容放行的未知时长条目在硬时长约束下确定性封顶 `<=7` 分并强制标注「时长未知，需看片确认」，绝不视为已满足硬时长要求；全局未知时长治理留待主链路 P0 专项）。
- **版权与访问授权边界**：
  - 仅访问各平台免登录公开接口与公开页面，绝不绕过登录墙、付费墙、反爬验证码或抓取受限高码率流；
  - 素材定位严格限定为**内部创意参考、拉片拆解与镜头/节奏复刻学习**，严禁将第三方商业成片画面、音频、商标或人物肖像直接裁剪拼接用于商业投放；
  - 元数据缓存遵循 6h~24h TTL，预览/下载缓存受 `PLAY_CACHE_LIMIT_MB` 与 `DOWNLOAD_RETENTION_DAYS` 自动清理约束。
- **多模态协同边界**：
  - 缩略图多模态审美门禁保留在独立原型目录 `experiments/pro_supply_prototype_v1/`，暂不合入正式检索链路，等待 Agent D 的 Gemini 创意指纹实验结论后统一决策，同时保持统一 Video 字典与规范化 URL 契约 100% 兼容。

---

## 二、当前阶段状态与灰度部署前必办事项

1. **灰度/生产部署前安全处置（运维必办）**：
   - 在生产 `.env` 中显式配置高熵 `SIGNING_SECRET` 与强 `APP_PASSWORD`（严禁保留模板占位符或开启 `ALLOW_PRIVATE_URLS=1`）；若此前对外暴露过 `/runs`，须同步轮换历史 `API_KEYS` 与 `WEBHOOK_SECRET`，并确认后端仅绑定 `127.0.0.1` 由受信反向代理转发。
2. **开放内部灰度与反馈回收**：完成上述部署核查后开放内部团队试用，依托 `/dashboard` 持续观测搜索成功率、转化漏斗、渠道健康度与负向错配原因。
3. **等待 Gemini 专项实验结果**：待平行推进的 Gemini 专项实验完成后，结合实验结论统一评估模型选型、多模态关键帧核验方案及下一轮排序策略。
4. **冻结期约束**：暂不继续调整推荐策略，不引入视觉模型，不擅自操作远程服务器，不修改冻结的 Eval 评测体系与 CTO 下游拆解复刻模块。

---

## 三、遗留问题与已知边界

| 编号 | 级别 | 问题描述 | 根因与当前边界 |
|---|---|---|---|
| **K1** | **P0** | **纯元数据盲区（标题欺骗与画面硬植水印）** | 如上传者标题写“潘婷”实为“双黄连广告”（BC1），或画面内含工作室电话水印/卫视台标跑马灯（BC2/BC3/BC7）；不抽帧看画面在原理上无法根治，当前依赖界面“人工看片”提示与 `👎` 反馈兜底。 |
| **K2** | **P1** | **推荐理由具体视听信息量不足，泛素材仍偶发高分** | 反幻觉约束消除了虚构，但在未接入画面核验前，镜头运动、布光、BGM 均需标注“需看片确认”，无法直接输出可复刻的分镜级参考点；部分无品牌空镜素材偶发混入。 |
| **K3** | **P2** | **抖音免登波动、数英高频风控与非默认遗留渠道** | 抖音网页检索仍受免登波动影响；数英单 IP 高频突发易触发 10~15 分钟 `403`（已通过慢渠道单线程、3 词上限、1.2s 间隔与 600s 冷却收敛）；5 个仍走 `_bing_site` 的历史零召回渠道（`tencent/iqiyi/ispot/adweek/culturepub`）已移出默认集，保留显式键名兼容。 |
| **K4** | **P2** | **跨平台改标题搬运与同 Campaign 多版本占位** | 当前保守去重仅合并“同标题主干 + 时长差 ≤2s”，跨站改标题的同一成片（如隅田川短片双席）或同系列多支贴片仍会同时入选。 |
| **K5** | **P2** | **零容差硬时长边界的边缘误伤与单竞品集中** | 严格执行 Brief 时长上限（如 `≤60s`）会过滤 `61s` 的品牌官方 TVC（如徕芬 Swift 4）；竞品维度在头部强势品牌（如戴森）高分集中时，结果层品牌多样性仍有提升空间。 |
| **K6** | **P2** | **外站原片下载受限与跨模块自动交付暂缓** | YouTube 原片下载易遇风控校验、Dailymotion 缺 `curl_cffi`、优酷部分视频限制播放；与下游拆解/复刻模块的标准 JSON 自动交付契约按计划暂缓，待与 CTO 对齐后推进。 |

---

## 四、正式对外上线条件（Release Gates）

从当前「内部灰度候选池」升级为「面向外部客户的正式版」，须满足以下硬性准入指标并通过独立盲评复验：

1. **头部候选多模态视觉核验落地（解决 K1 / K2）**：
   - 复用现有视觉模型对各维度 Top-3 候选抽取关键帧核验，自动剔除标题货不对板、引流水印与无品牌空镜素材，并基于真实画面生成具体可拉片的参考要点；
   - **验收红线**：各维度 Top-3 已核实错配数 **= 0**。
2. **整体错配率收敛与排序去重升级（解决 K4 / K5）**：
   - 引入缩略图感知哈希（pHash）跨站同片去重、同 Campaign 单维度限额、低播放非官方转载组合降权及竞品结果层多品牌保底；
   - **验收红线**：独立核验 C 档（错配/低质）占比 **≤ 10%**（当前 22.5%）。
3. **国内主力渠道稳定性达标与无效渠道下线（解决 K3）**：
   - B 站持续保持稳定召回，补齐抖音稳定合规采集方案，下线经生产遥测证实长期零召回的无效渠道。
4. **评测与工程回归全绿**：
   - 全量离线回归套件（`unittest` + `selftest.py`）100% 通过，独立盲评集与业务反馈漏斗无回退。
