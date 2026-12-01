# 参考视频检索 API 接入文档（v1）

把“上传产品图 → 找参考广告片”作为模块接入你自己的网站。

- **在线调试**：[https://<服务地址>/api/v1/docs](https://<服务地址>/api/v1/docs)（Swagger，点 Authorize 填 API Key 即可直接调用）
- **OpenAPI 规范**：[https://<服务地址>/api/v1/openapi.json](https://<服务地址>/api/v1/openapi.json)（可导入 Postman/Apifox，或生成各语言 SDK）
- **示例代码**：[Python](https://<服务地址>/developer/examples/python_client.py) · [Node.js](https://<服务地址>/developer/examples/node_client.mjs)

---

## 0. 版本变更（2026-12-01，对接入方有影响的部分）

| 变化 | 之前 | 现在 | 接入方要做什么 |
|---|---|---|---|
| 不传 `sources` 时的默认渠道 | 除 Google 广告透明度外全部 | 另外不再默认启用：数英、Stash/Motionographer、腾讯视频、爱奇艺、iSpot、Ads of the World、Adweek、CulturePub（后 6 个在 2026-11 实测长期 0 条）；新增新片场为默认 | 需要这些渠道请在 `sources` 里显式传键名，键名全部保留 |
| `GET /reference-platforms/items` 出错 | 200 `[]` | 上游失败 `502 upstream_error`；浏览器繁忙 `503 busy`；`name=花瓣` `404` | 按状态码处理，503 可重试 |
| `POST /resolve`、`GET /resolve/stream` 浏览器繁忙 | 400 `resolve_failed` | `503 busy` | 503 可重试；400 仍表示链接本身解析失败 |
| `GET /play` 对 YouTube / TikTok | 报「不允许访问内网或保留地址」（服务器 DNS 被污染误判） | 正常返回 iframe / relay | 无 |
| 签名链接 `/files/...` | — | 密钥迁移，已发出的链接继续有效 | 无 |

## 1. 它能做什么

输入一张产品图（可加一段简报），**或者直接输入品牌名 / 产品名**（文字检索，见 5.2 的 `query`），返回：

| 内容 | 说明 |
|---|---|
| 产品画像 | 品牌、产品名、品类、外观、卖点、目标人群、调性、竞品 |
| 5 个参考维度 | 同品类 / 竞品 / 情绪主题 / 结构形式 / 获奖标杆，每个维度写明“参考什么”和检索关键词 |
| 参考视频 | 每个维度最多 10 条，来自 B 站、抖音、优酷、YouTube、数英、iSpot.tv 等 18 个渠道（默认检索 16 个，Google 广告透明度中心与 Meta 广告资料库需显式选择）；每条有 AI 评分（0~10）、是否广告正片、**具体参考点**、可内嵌的播放地址 |
| 参考平台 | 15 个人工补充检索的平台及搜索链接，其中 7 个可通过接口直接取作品 |
| 可选下载 | 指定视频下载为 mp4（H.264/AAC），返回限时下载链接 |
| 单条链接解析 | 给一条抖音 / 小红书 / B站 / YouTube / TikTok 链接，直接返回元数据 + 可播放地址（见 5.12） |
| 微信视频号 | 给一条 `https://weixin.qq.com/sph/...` 链接，让 4090 下载 mp4 / 封面 / 12 帧拼图（异步，3–4 分钟，全公司每天 40 条，见 5.15） |
| 全域搜索 | 一次搜 24 个站（抖音、小红书、B站、知乎、微博、X、Reddit、YouTube、TikTok、GitHub 等）的网页、帖子、视频页，或不限站点全网搜；结果标明来自哪个站（见 5.14） |
| 网页正文 | 给任意网页地址，返回正文纯文本（见 5.14） |

一次检索约 **1~3 分钟**，所以检索、下载、中转都是**异步任务**。只有单条链接解析（`POST /resolve`）是同步的，2~10 秒返回。

**两类搜索别混：** 找**参考广告片**用检索任务（`POST /searches`，异步，会做 AI 评分与参考点）；找**任意内容**（帖子、文章、视频页、讨论）用全域搜索（`POST /pages/search`，同步，原样返回搜索结果）。

想先看已有结果？`GET /library?q=品牌名` 会在历次检索积累的视频库里立即检索（不产生新检索），没有或不够时再创建检索任务。

---

## 2. 接入方式

```
你的浏览器页面 ──▶ 你的后端 ──(X-API-Key)──▶ 本服务 /api/v1
        ▲                │                           │
        └── 展示结果 ◀────┘ ◀──── Webhook 回调 ─────────┘
```

- **由你的后端调用**本接口，API Key 只放在你的服务器上，**不要写进前端代码**。
- 结果中的图片、视频文件都是**免登录的限时签名链接**，可以直接交给浏览器的 `<img>` / `<video>`。
- 结果中的 `embed_url` 是各视频平台的官方播放器地址，可以直接放进 `<iframe>`。

---

## 3. 五分钟上手

**① 找服务方要一个 API Key**（形如 `sk_live_xxx`）。

**② 创建检索任务**

```bash
curl -X POST https://<服务地址>/api/v1/searches \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{
    "image_url": "https://your-cdn.com/products/123.jpg",
    "brief": "30秒TVC，年轻白领，强调零糖，想参考元气森林",
    "external_id": "project-123"
  }'
```

立即返回（HTTP 202）：

```json
{
  "task_id": "9f1c2a7b3d4e",
  "status": "queued",
  "status_url": "https://<服务地址>/api/v1/tasks/9f1c2a7b3d4e"
}
```

**③ 等结果**：每 3~5 秒轮询 `status_url`，直到 `status` 为 `succeeded` 或 `failed`；然后用 `result_url` 取结果。

```bash
curl -H "X-API-Key: $API_KEY" https://<服务地址>/api/v1/tasks/9f1c2a7b3d4e
# → {"status": "succeeded", "run_id": "20261012-074744", "result_url": ".../api/v1/runs/20261012-074744", ...}
curl -H "X-API-Key: $API_KEY" https://<服务地址>/api/v1/runs/20261012-074744
```

也可以在创建时传 `callback_url`，任务结束时本服务主动通知你（见 [第 7 节](#7-webhook-回调)），不用轮询。

---

## 4. 通用约定

### 4.1 鉴权

每个请求带以下任一请求头：

```
X-API-Key: <key>
Authorization: Bearer <key>
```

- 每个 Key 对应一个接入方，**只能看到自己创建的任务和结果**，访问别人的会返回 404。
- `/api/v1/docs`、`/api/v1/openapi.json` 不需要 Key。

### 4.2 错误格式

所有错误都是同一结构，用 `code` 做程序判断，`message` 给人看：

```json
{ "error": { "code": "invalid_sources", "message": "未知渠道：xxx，可用值见 GET /api/v1/sources" } }
```

| HTTP | code | 含义 |
|---|---|---|
| 400 | `invalid_image` | 没传图片、两种方式都传了、格式不是 jpg/png/webp、base64 无效 |
| 400 | `image_too_large` | 图片超过 15MB |
| 400 | `image_fetch_failed` | `image_url` 下载失败 |
| 400 | `invalid_sources` | `sources` 里有未知渠道 |
| 400 | `invalid_callback_url` / `invalid_url` | 地址不是 http(s) 或指向内网 |
| 400 | `invalid_request` | 其他业务参数错误 |
| 400 | `resolve_failed` | 链接解析失败（平台不支持、作品不存在、地域限制、cookies 失效等，`message` 写明原因） |
| 401 | `unauthorized` | 缺少或无效的 API Key |
| 403 | `forbidden` | 播放签名无效或已过期，重新调用 `POST /resolve` 取新的 `stream_url` |
| 404 | `not_found` | 任务/结果不存在，或不属于你的 Key |
| 422 | `invalid_request` | 参数类型或取值范围错误（message 会写明字段） |
| 502 | `upstream_error` | 第三方平台抓取失败 |
| 502 | `stream_failed` | 播放时无法从源站取到视频（源站限流或作品已删除） |
| 500 | `internal_error` | 服务内部错误 |

### 4.3 任务状态

```
queued（排队）──▶ running（执行中）──▶ succeeded（成功）
                                    └──▶ failed（失败，看 error）
```

- 同时执行的检索数有上限（默认 2 个），超出的排队，`queue_position` 表示前面还有几个。
- 服务重启时，未完成的任务会变为 `failed`（error：“服务重启，任务中断”），需要重新提交。

### 4.4 文件链接

`product_image_url`、`report_url`、`download.file_url`、`play_url` 都是签名链接：

- 无需 API Key，可直接给浏览器使用；支持 Range（视频可拖动进度）。
- **默认 7 天后失效**。需要长期保存的文件请**拿到链接后立即下载到你自己的存储**；过期后重新调用 `GET /runs/{run_id}` 即可拿到新链接。服务方可用 `DOWNLOAD_RETENTION_DAYS` 让下载件更早被清理，视频文件可能在链接到期前就不在了。
- `POST /resolve` 返回的 `stream_url` 是同一套签名，但有效期 **6 小时**（源站直链本身也会过期），过期重新解析即可。

---

## 5. 接口列表

所有时间字段（`created_at`、`started_at`、`finished_at` 等）都是东八区（UTC+8），格式 `YYYY-MM-DD HH:MM:SS`。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/sources` | 检索渠道列表 |
| GET | `/api/v1/video-types` | 视频类型列表（TVC / 品牌片 / UGC 等，用于筛选） |
| POST | `/api/v1/searches` | 创建检索任务（JSON，图片用 URL 或 base64） |
| POST | `/api/v1/searches/upload` | 创建检索任务（multipart 上传图片） |
| GET | `/api/v1/tasks/{task_id}` | 查询任务 |
| GET | `/api/v1/tasks?limit=20` | 最近的任务 |
| POST | `/api/v1/tasks/{task_id}/retry` | 重试失败的任务 |
| GET | `/api/v1/runs/{run_id}` | 获取检索结果 |
| GET | `/api/v1/runs/{run_id}/partial` | 检索进行中的中间结果（可提前渲染） |
| GET | `/api/v1/runs?limit=20` | 历史检索 |
| POST | `/api/v1/runs/{run_id}/rerun` | 用同一张图重新检索（可换渠道/简报） |
| POST | `/api/v1/runs/{run_id}/downloads` | 下载结果中的视频 |
| GET | `/api/v1/play?url=` | 解析视频的播放方式 |
| POST | `/api/v1/relay` | 服务器中转播放（不能内嵌的站点） |
| GET | `/api/v1/reference-platforms/items?name=&q=` | 直接取某个参考平台的作品 |
| GET | `/api/v1/library?q=` | 在已有视频库里检索（立即返回，不产生新检索） |
| POST | `/api/v1/resolve` | 解析单条作品链接（抖音/小红书/B站/YouTube/TikTok），同步返回 |
| GET | `/api/v1/resolve/stream?url=&exp=&sig=` | 代理播放解析结果，支持 Range，免 Key 凭签名 |
| POST | `/api/v1/pages/search` | **全网搜索**：默认搜 8 个核心站 + 一次通用全网；也可用 `sites` 指定站点逐站搜，同步返回（5.14） |
| GET | `/api/v1/pages/sites` | 全域搜索支持的站点清单与读正文能力 |
| POST / GET | `/api/v1/pages/read` | 取网页正文（批量最多 20 条 / 单页） |
| GET | `/api/v1/pages/sources` | 站点能力简表（兼容旧接入） |
| POST | `/api/v1/discover` | 按账号/关键词发现 TikTok / YouTube 视频并按互动量排序（5.16） |
| POST | `/api/v1/ads/searches` | **海外广告情报**：TikTok Creative Center Top Ads + Meta 广告资料库 + 商业情报库，带首投时间/投放天数/热度/直链（5.17） |
| GET | `/api/v1/ads/searches/{ads_id}` | 广告检索结果 |
| POST | `/api/v1/ads/searches/{ads_id}/archives` | 归档广告原片 |
| GET | `/api/v1/ads/sources` · `/api/v1/ads/tiktok/filters` | 广告来源状态、TikTok 筛选项 |

### 5.1 GET /sources

```json
[
  {"key": "bilibili", "name": "B 站", "group": "国内视频", "languages": ["zh"], "default": true},
  {"key": "youtube", "name": "YouTube", "group": "海外视频", "languages": ["en", "zh"], "default": true},
  {"key": "gads", "name": "Google 广告透明度", "group": "广告案例库", "languages": ["en"], "default": false}
]
```

当前 18 个渠道：`bilibili` `douyin` `youku` `tencent` `iqiyi` `acfun` `web_cn` `youtube` `dailymotion` `web_intl` `digitaling` `xinpianchang` `ispot` `adsoftheworld` `adweek` `culturepub` `gads` `meta_ads`。以接口返回为准。

- `gads`（Google 广告透明度中心）和 `meta_ads`（Meta 广告资料库）默认不参与批量检索：两者都要额外出口、单次耗时明显更长。显式传 `sources` 时才调用。
- `gads` 返回的是 YouTube 链接（视频创意的预览里带视频 id），可以直接走 `/resolve` 和下载。同一关键词结果缓存 6 小时。
- `meta_ads` 有两种模式：配置 `META_AD_LIBRARY_TOKEN` 时走官方 Graph API（字段全、快）；不配置时渲染公开广告库页面取在投视频（约 15 秒，结果缓存 6 小时）。两种模式返回的都是可直接下载的 mp4 直链。

### 5.1.1 GET /video-types

视频类型，用于创建检索时的 `filters.types`，结果里每条视频也会带 `video_type`。

| key | 名称 | 说明 |
|---|---|---|
| `tvc` | TVC 广告 | 电视/贴片广告正片，15~60 秒为主 |
| `brand` | 品牌片 | 品牌宣传片、品牌形象片、发布会短片 |
| `ugc` | UGC / 达人种草 | 达人口播、真实使用、种草带货类短视频 |
| `product` | 产品展示 | 产品功能演示、卖点讲解、电商主图视频 |
| `story` | 剧情广告 | 微电影、剧情短片、情感故事类广告 |
| `cg` | CG / 动画 | 三维产品渲染、CG 特效、MG 动画 |
| `case` | 案例 / 获奖 | 广告节获奖作品、Case Film 案例视频 |
| `review` | 开箱测评 | 开箱、测评、对比（非广告，但常用来看卖点怎么讲） |

结果里还可能出现 `other`（教程、新闻、Vlog、合集等）。类型由 AI 根据标题、频道和简介判断，没有看画面。

### 5.2 POST /searches

请求体（JSON）：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `image_url` | string | — | 产品图公网地址。`image_url` / `image_base64` / `query` **三选一** |
| `image_base64` | string | — | 产品图 base64，可带 `data:image/jpeg;base64,` 前缀 |
| `query` | string ≤100 | — | **文字检索**：品牌名或产品名，不需要产品图，配合 `query_type` |
| `query_type` | `brand`/`product` | `product` | `brand`：检索该品牌的官方广告、各条主要产品线（最多 3 条）的同品类爆款、竞品；`product`：检索本品、同品类、竞品、情绪主题、结构形式 |
| `brief` | string | `""` | 简报：目标、人群、时长、调性、想参考的竞品。**越具体结果越准** |
| `sources` | string[] | 全部 | 检索渠道 key |
| `depth` | `quick`/`standard`/`deep` | `standard` | 检索深度，见下表 |
| `target_count` | int 5~200 | — | 目标结果总数，会在各维度间分配；传了就忽略 `top_per_dim`。达标视频不够时会少于目标 |
| `per_query` | int 1~20 | 按 `depth` | 每个关键词每个渠道取几条；一般不用传，由 `depth` 决定 |
| `max_duration` | int 10~1800 | 300 | 视频最长秒数；只要 TVC 建议 90 |
| `top_per_dim` | int 1~30 | 10 | 每个维度最多保留几条（没传 `target_count` 时生效） |
| `min_score` | int 0~10 | 5 | 低于此评分的丢弃 |
| `filters` | object | 不筛选 | 类型定向与结果筛选，见下表 |
| `download` | `none`/`top`/`all` | `none` | 检索完是否顺带下载 |
| `download_top` | int 1~50 | 5 | `download=top` 时下载几条 |
| `max_height` | 360/480/720/1080 | 720 | 下载清晰度上限 |
| `callback_url` | string | — | 任务结束时的 Webhook 地址 |
| `external_id` | string ≤128 | — | 你的业务 ID，会原样出现在任务、结果和回调里 |

检索深度（`depth`）：

| 值 | 每维度每种语言关键词 | 每词每渠道取 | 每维度最多送 AI 打分 | 全部渠道大约耗时 |
|---|---|---|---|---|
| `quick` 快速 | 1 个 | 6 条 | 40 条 | 1~2 分钟 |
| `standard` 标准 | 2 个 | 8 条 | 90 条 | 2~4 分钟 |
| `deep` 深度 | 3 个 | 15 条 | 160 条 | 4~8 分钟 |

`target_count` 较大时，送 AI 打分的候选会自动加到名额的 3 倍左右（每维度上限 250 条）。结果的 `stats.target` 是目标数，`stats.kept` 是实际数，`stats.eligible` 是评分达标的总数。实际数明显少于目标时，可以提高深度、多选渠道或降低 `min_score`。

`filters` 字段（都可选）：

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `types` | string[] | `[]` | 目标视频类型，取值见 [5.1.1](#511-get-video-types)。选了以后：① 额外生成一个 `key=type` 的“类型定向”维度，用“品类词 + 类型词”检索（如“气泡水 种草”“sparkling water TV commercial”）；② 其他维度的检索词也会偏向这些类型；③ AI 打分向这些类型倾斜 |
| `type_mode` | `prefer`/`only` | `prefer` | `prefer` 只是优先；`only` 会丢掉其他类型 |
| `keywords` | string[] | `[]` | 附加检索词，会和品类词组合单独检索，如 `["开学季", "vlog"]` |
| `must` | string[] | `[]` | 标题/频道/简介必须包含其中**任一**词，否则丢弃 |
| `exclude` | string[] | `[]` | 排除词，标题/频道/简介含任一词即丢弃，如 `["合集", "教程", "解说"]` |
| `min_duration` | int | 0 | 最短秒数（最长用上面的 `max_duration`） |
| `ad_only` | bool | false | 只保留广告正片（`is_ad=true`） |

```json
{
  "image_url": "https://example.com/product.jpg",
  "brief": "15秒信息流广告，年轻女性",
  "filters": {"types": ["ugc", "tvc"], "type_mode": "only", "exclude": ["合集", "教程"], "keywords": ["开箱"]}
}
```

被筛掉的条数按原因记在结果的 `stats.filtered`：`duration` 时长不符、`exclude` 含排除词、`must` 不含必含词、`type` 类型不符、`ad` 非广告正片、`score` 评分过低。

返回 202：`{"task_id", "status": "queued", "status_url"}`

**文字检索**（输入品牌名或产品名，不传图）：

```bash
curl -X POST https://<服务地址>/api/v1/searches -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"query": "三顿半", "query_type": "brand", "depth": "quick"}'
```

结果结构与图片检索相同，区别：`product_image_url` 为 `null`；`query`、`query_type` 有值；`product.product_lines` 是识别出的主要产品线；
维度 key 为 `brand` 品牌官方 / `category`、`line2`、`line3` 各产品线 / `competitor` 竞品（品牌检索），
或 `product` 本品 / `category` / `competitor` / `emotion` / `structure`（产品检索）。不认识的品牌按名称字面推断品类，结果会偏少。

### 5.3 POST /searches/upload

`multipart/form-data`，字段与 5.2 相同，区别：

- 图片用文件字段 `image` 上传；
- `sources` 用逗号分隔的字符串，如 `bilibili,youku,digitaling`；
- `filters` 传 JSON 字符串，如 `-F 'filters={"types":["ugc"],"type_mode":"only"}'`。

```bash
curl -X POST https://<服务地址>/api/v1/searches/upload -H "X-API-Key: $API_KEY" \
  -F image=@product.jpg -F brief="30秒TVC，年轻白领" -F sources=bilibili,youku,digitaling
```

### 5.4 GET /tasks/{task_id}

```json
{
  "task_id": "9f1c2a7b3d4e",
  "type": "search",
  "status": "running",
  "title": "30秒TVC，年轻白领，强调零糖",
  "queue_position": 0,
  "progress": "③ AI 评估相关性并标注参考点…",
  "percent": 72,
  "stage": "AI 评估 6/11 批",
  "created_at": "2026-10-12 07:47:44",
  "started_at": "2026-10-12 07:47:44",
  "finished_at": null,
  "error": null,
  "run_id": "20261012-074744",
  "result_url": null,
  "partial_url": "https://<服务地址>/api/v1/runs/20261012-074744/partial",
  "can_retry": false,
  "retry_of": null,
  "retried_by": null,
  "play_url": null,
  "external_id": "project-123"
}
```

- `type`：`search` 检索 / `download` 下载 / `relay` 中转播放
- `percent`：检索任务的进度 0~100。识别产品 0~15，多平台检索 15~55（按完成的检索次数），AI 打分 55~98（按完成的打分批次），完成为 100。`stage` 是当前阶段的文字说明，可直接显示在进度条旁。
- 检索任务开始运行后 `run_id` 就有值；运行中 `partial_url` 指向中间结果（见 [5.5.1](#551-get-runsrun_idpartial中间结果)），成功后 `result_url` 有值。`relay` 任务成功后 `play_url` 有值。

### 5.4.1 POST /tasks/{task_id}/retry（重试）

失败的检索或下载任务（`can_retry: true`）可以用相同的图片和参数再执行一次，返回新任务，和创建检索一样是 `202 {"task_id", "status", "status_url"}`。Webhook 地址和 `external_id` 沿用原任务。

- 新任务的 `retry_of` 是原任务 ID，原任务的 `retried_by` 是新任务 ID；每个失败任务只能重试一次（新任务再失败可以继续重试新任务）。
- 错误码：`not_retryable`（任务没失败或已重试过）、`image_gone`（410，失败超过 7 天原图已清理，请重新创建）。
- 服务重启导致中断的任务也可以重试。

### 5.5 GET /runs/{run_id}（结果）

```json
{
  "run_id": "20261012-074744",
  "created_at": "2026-10-12 07:49:49",
  "external_id": "project-123",
  "brief": "30秒TVC，年轻白领，强调零糖",
  "sources": ["bilibili", "youku", "digitaling"],
  "product_image_url": "https://<服务地址>/files/20261012-074744/product.jpg?exp=...&sig=...",
  "report_url": "https://<服务地址>/files/20261012-074744/report.md?exp=...&sig=...",
  "product": {
    "brand": "Schweppes（舒味思）",
    "name": "Schweppes Zero Sugar sparkling water",
    "category": "零糖气泡水",
    "appearance": "透明PET瓶，黄色旋盖，绿色主标签……",
    "selling_points": ["零糖零负担", "强劲气泡", "百年品牌背书"],
    "target_audience": "20-35岁城市年轻白领……",
    "tone": "清爽、明亮、快节奏、轻幽默",
    "competitors": ["Perrier 巴黎水", "元气森林 气泡水", "bubly"]
  },
  "dimensions": [
    {
      "key": "category",
      "name": "同品类",
      "what_to_learn": "学同类气泡水广告如何把“气泡”视觉化成主角：开瓶喷涌、液体微距……",
      "queries_zh": ["气泡水广告", "苏打水 TVC 广告片"],
      "queries_en": ["sparkling water commercial"],
      "videos": [
        {
          "platform": "YouTube",
          "url": "https://www.youtube.com/watch?v=drZIKbUMEuY",
          "title": "Schweppes Zero Calories Sparkling Water",
          "channel": "Schweppes India",
          "duration": 16,
          "views": 14322903,
          "thumbnail": "https://i.ytimg.com/vi/drZIKbUMEuY/hq720.jpg",
          "published": "",
          "score": 10,
          "is_ad": true,
          "video_type": "tvc",
          "video_type_name": "TVC 广告",
          "reference": "官方零卡气泡水16秒正片，学其清爽视觉与气泡动能表达",
          "reason": "本品牌同类正片，最佳对标",
          "embed_url": "https://www.youtube.com/embed/drZIKbUMEuY?autoplay=1&rel=0",
          "download": {
            "ok": true,
            "file_url": "https://<服务地址>/files/20261012-074744/videos/YouTube_drZIKbUMEuY_....mp4?exp=...&sig=...",
            "size_mb": 3.2,
            "error": null
          }
        }
      ]
    }
  ],
  "reference_platforms": [
    {
      "name": "数英网 DIGITALING",
      "kind": "creative",
      "kind_name": "优秀创意（找“好”的标准）",
      "learn": "国内品牌 TVC 案例与创意说明，看洞察和创意阐述",
      "query": "气泡水广告",
      "search_url": "https://www.bing.com/search?q=site%3Adigitaling.com+...",
      "direct": true
    }
  ],
  "filters": {"types": ["tvc"], "type_mode": "prefer", "keywords": [], "must": [], "exclude": ["合集"],
              "min_duration": 0, "max_duration": 0, "ad_only": false},
  "stats": {"queries": 170, "raw": 814, "kept": 50, "seconds": 125.0,
            "filtered": {"duration": 51, "exclude": 9, "type": 0, "score": 29}},
  "errors": []
}
```

字段说明：

- `dimensions[].key`：`type` 类型定向（传了 `filters.types` 或 `filters.keywords` 才有，排在最前）、`category` 同品类、`competitor` 竞品、`emotion` 情绪主题、`structure` 结构形式、`award` 获奖标杆。
- 查询参数 `include_fallback`（布尔，默认 `false`）：当部分 AI 评估批次超时或失败时，系统会在内部按名义配额上限保留降级条目（`rank_fallback: true, score: null`）。默认不返回降级条目并同步从 `stats.kept` 扣减，确保强类型客户端零破坏兼容；传 `?include_fallback=true` 可一并获取降级条目（降级总数见 `stats.rank_fallback`）。
- `videos[].score`：AI 参考价值评分 `0~10`；仅 `include_fallback=true` 返回降级条目时为 `null`。
- `videos[].rank_fallback`：`true` 表示该条因 AI 评估异常降级保留、未经过 AI 打分；默认接口输出中恒为 `false`。
- `videos[].video_type`：AI 判断的视频类型，见 [5.1.1](#511-get-video-types)；旧结果可能为 `null`。
- `videos[].reference` 是 AI 根据标题和简介推断的参考点，**没有看画面**，展示时建议注明“请看片核实”。
- `videos[].embed_url` 为 `null` 表示该站不能直接内嵌，见 [第 6 节](#6-在你的页面里播放视频)。
- `videos[].download` 为 `null` 表示没下载过。
- `stats.stage_seconds`：分阶段耗时（`analyze` / `search` / `rank`，秒）；`stats.by_source`：逐渠道执行次数、报错数、零结果数、跳过数、缓存命中数、原始召回与入选统计。
- `errors`：个别渠道检索失败的说明，不影响其他结果。

### 5.5.1 GET /runs/{run_id}/partial（中间结果）

检索要 1~4 分钟。不想等到全部完成才显示，可以在任务运行中轮询这个接口（建议 2 秒一次），先把已有的内容渲染出来：

| 阶段 | 大约在 | 能拿到的内容 |
|---|---|---|
| 识别产品 | 0~15% | `run` 为 `null` |
| 多平台检索 | 15~55% | 产品画像、各维度“参考什么”和关键词；`searched` 为各来源已拿到的条数 |
| AI 打分 | 55~98% | 每打完一个维度，该维度的视频就出现；还没打完的维度 `pending: true`、`videos` 为空 |

```json
{
  "complete": false,
  "percent": 72,
  "stage": "AI 评估 6/11 批",
  "searched": {"YouTube": 160, "B 站": 80, "抖音": 15},
  "run": {
    "run_id": "20261012-074744",
    "product": {"brand": "Schweppes（怡泉）", "category": "零糖气泡水", "...": "..."},
    "dimensions": [
      {"key": "category", "name": "同品类", "pending": true, "videos": [], "...": "..."},
      {"key": "competitor", "name": "竞品", "pending": false, "videos": [{"title": "Perrier - Go For The ...", "score": 9, "...": "..."}]}
    ],
    "stats": {"queries": 40, "raw": 255, "kept": 10, "seconds": 42.0},
    "...": "结构同 5.5"
  }
}
```

- `run` 的结构与 5.5 相同，多了 `dimensions[].pending`。中间结果里没有下载信息，参考平台也只有链接。
- 全部完成后还会跨维度去重，所以最终条目可能和中间结果略有不同。任务成功后请以 `GET /runs/{run_id}` 为准；这时再调本接口会返回 `complete: true` 和最终结果。

### 5.6 POST /runs/{run_id}/rerun

用同一张产品图重新检索，常用于换渠道或改简报。

```json
{"sources": ["bilibili", "douyin"], "brief": "改成15秒短视频", "filters": {"types": ["ugc"]},
 "depth": "deep", "target_count": 80, "callback_url": "...", "external_id": "..."}
```

所有字段可选：`sources` 不传则用全部渠道；`brief`、`filters`、`depth`、`target_count` 不传则沿用原检索的设置（`target_count: 0` 表示取消目标数量）。返回新的 `task_id`，会生成新的 `run_id`。

### 5.7 POST /runs/{run_id}/downloads

```json
{"urls": ["https://www.youtube.com/watch?v=drZIKbUMEuY"], "max_height": 720, "callback_url": "..."}
```

或 `{"top": 5}` 下载评分最高的 5 条。返回 `task_id`；完成后重新 `GET /runs/{run_id}`，对应视频的 `download.file_url` 即为 mp4。

`urls` 必须取自该次检索结果的 `dimensions[].videos[].url`——不在结果里的地址会返回 `400 invalid_request`（"没有匹配到结果中的视频"）。只想下载单条链接时，用 `POST /resolve` 拿 `stream_url` 自行拉流。

- 单条超过 3 分钟未完成会放弃，`download.error` 写明原因。
- 抖音需要服务方配置 cookies；新片场、CulturePub 等少数站点不支持下载。

### 5.8 GET /play?url=

```json
{"kind": "iframe", "src": "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&autoplay=1"}
```

| kind | 用法 |
|---|---|
| `iframe` | `src` 放进 `<iframe>` |
| `video` | `src` 是 mp4 直链，放进 `<video>` |
| `relay` | 不能直接播放，调 `POST /relay` 由服务器中转 |

### 5.9 POST /relay

```json
{"url": "https://www.iqiyi.com/v_19rzkibqdo.html"}
```

返回 `task_id`，通常 10~60 秒完成，任务的 `play_url` 是 480p mp4，放进 `<video>` 播放。同一视频第二次中转直接命中缓存。也适用于用户网络打不开 YouTube 的情况。

### 5.10 GET /reference-platforms/items?name=&q=

`name` 取 `reference_platforms[].name`（仅 `direct=true` 的平台），`q` 一般用对应的 `query`。

```json
[
  {"platform": "数英", "url": "https://www.digitaling.com/projects/189594.html", "title": "元气森林：冒泡吧，出嗝青年！",
   "thumbnail": "https://...", "duration": null, "media": "video"}
]
```

`direct=false` 的平台（巨量创意、小红书等）需要登录，只能打开 `search_url`。
上游平台限流（如 Google 广告透明度 429 冷却）、非 2xx 响应或无头浏览器抓取失败时，本接口返回 `502 upstream_error` 并附带具体原因，不再静默返回空数组；
无头浏览器槽位繁忙返回 `503 busy`，稍后重试即可。花瓣开放接口已关闭，`name=花瓣` 返回 `404 not_found`。

---

### 5.11 GET /library?q=（已有视频库）

在历次检索（所有调用方）找到的参考视频里按关键词检索，**立即返回**，不产生新检索、不消耗额度。
匹配标题、参考点、频道，以及当初检索的品牌 / 产品 / 品类；空格分隔多个词时须全部命中。同一视频只返回一条（分数最高的）。

| 参数 | 默认 | 说明 |
|---|---|---|
| `q` | 必填 | 关键词，如品牌名或产品名 |
| `min_score` | 5 | 最低 AI 评分 |
| `limit` | 60 | 最多返回几条（1~200） |
| `types` | 不限 | 视频类型 key，逗号分隔 |

```json
{"total": 40, "items": [{"platform": "Bilibili", "url": "...", "title": "...", "channel": "...", "duration": 15,
  "views": 120000, "thumbnail": "...", "score": 9, "is_ad": true, "video_type": "tvc", "video_type_name": "TVC 广告",
  "reference": "...", "embed_url": "...", "dimension": "品牌官方", "brand": "三顿半", "category": "咖啡",
  "found_at": "2026-10-23 03:45:14"}]}
```

常见用法：先调 `/library` 展示已有结果，不够时再 `POST /searches` 发起新检索，把新结果按 `url` 去重后追加。
视频库是公开视频的索引，各调用方共享；不会返回别的调用方的检索 ID 和简报。因 AI 评估异常降级保留的未评分条目（`rank_fallback: true`）默认不收录进视频库。

---

### 5.12 POST /resolve（单条链接解析）

用户在聊天框、收藏夹、竞品页面里粘贴一条作品链接时用这个接口：**同步返回**元数据和可播放地址，不会创建任务。

```bash
curl -X POST https://videodata.sligenai.cn/api/v1/resolve \
  -H "X-API-Key: <key>" -H "Content-Type: application/json" \
  -d '{"url": "https://www.bilibili.com/video/BV1re4y1f7NP"}'
```

```json
{
  "platform": "bilibili",
  "platform_name": "B站",
  "video_id": "BV1re4y1f7NP",
  "title": "微笑趣泡气泡水广告2022",
  "author": "某某账号",
  "duration": 180.0,
  "cover": "https://i0.hdslb.com/...",
  "page_url": "https://www.bilibili.com/video/BV1re4y1f7NP",
  "max_height": 720,
  "desc": null,
  "like": null,
  "collect": null,
  "comment": null,
  "embed_url": "https://player.bilibili.com/player.html?bvid=BV1re4y1f7NP&autoplay=1",
  "stream_url": "https://videodata.sligenai.cn/api/v1/resolve/stream?url=...&exp=...&sig=..."
}
```

**请求**

| 字段 | 必填 | 说明 |
|---|---|---|
| `url` | 是 | 作品链接或分享短链 |

**支持的平台与短链**

| 平台 | 域名 | 短链 | 说明 |
|---|---|---|---|
| 抖音 | `douyin.com` | `v.douyin.com` | 需要服务器的登录态 cookies，解析约 8~10 秒（要开无头浏览器），全局串行 |
| 小红书 | `xiaohongshu.com` | `xhslink.com` | **链接必须带 `xsec_token`**（App 里“复制链接”带出来的），否则只能拿到图文页 |
| B站 | `bilibili.com` | `b23.tv` | 支持 BV / av 号 |
| YouTube | `youtube.com` / `youtu.be` | — | 需要出口代理 |
| TikTok | `tiktok.com` | `vm.tiktok.com` | 需要出口代理 |

视频号没有公开网页，不支持解析。

**返回字段**

| 字段 | 说明 |
|---|---|
| `platform` / `platform_name` | `douyin` / `xhs` / `bilibili` / `youtube` / `tiktok` |
| `video_id` | 作品 ID |
| `title` / `author` / `desc` | 标题、作者、简介 |
| `duration` | 秒；抖音为浮点，其他取整 |
| `cover` | 封面图；外链展示建议加 `referrerpolicy="no-referrer"` |
| `page_url` | 规范化后的作品页地址，也是 `stream_url` 的签名内容 |
| `max_height` | 解析到的清晰度；**抖音接口不给，为 null** |
| `like` / `collect` / `comment` | 仅小红书有值 |
| `embed_url` | 官方 iframe 播放器；TikTok / 小红书通常为 null |
| `stream_url` | 本服务代理播放地址，**直接放进 `<video src>`**，支持 Range，6 小时有效 |

**行为说明**

- 同一个链接 30 分钟内重复请求命中缓存，不会重复解析。
- B站 / YouTube 的高清是 DASH 音视频分离的，浏览器不能直接播。首次播放由服务端合并成本地 mp4（后台预取），已缓存时首帧 < 1 秒。
- 解析失败返回 `400 resolve_failed`，`message` 直接可展示给用户（如“该视频在当前服务器所在地区不可用”）。

---


> 自 2026-11-22 起，`/resolve` 还会返回 `view_count`、`like_count`、`comment_count`、
> `repost_count`、`channel`、`timestamp`、`upload_date`。平台不提供的字段为 `null`。
> 想批量拿这些数字并按它们排序，用 §5.16 的 `/discover`。

### 5.13 GET /resolve/stream（代理播放）

`stream_url` 指向的就是这个地址，**不需要 API Key**，凭 URL 里的 `exp` / `sig` 签名访问，方便直接给浏览器 `<video>`：

```html
<video src="https://videodata.sligenai.cn/api/v1/resolve/stream?url=...&exp=...&sig=..." controls></video>
```

| 参数 | 说明 |
|---|---|
| `url` | 作品链接（`page_url`），签名覆盖此值 |
| `exp` | 过期时间戳 |
| `sig` | HMAC 签名，由 `POST /resolve` 生成 |

- 支持 `Range: bytes=0-`，可拖动进度；返回 `206 Partial Content` 和 `video/mp4`。
- 签名错误或过期返回 `403 forbidden`，重新调用 `POST /resolve` 即可。
- 直连能拿到字节流的平台（抖音、小红书、B站、YouTube）边下边转；TikTok 这类对裸请求返回 403 的，先用服务端缓存一份 720p 再发。

### 5.13.1 `POST /resolve` 的 `direct` 参数（给 4090 这类边缘端直连下载用）

请求体加 `"direct": true`，响应多一个 `direct` 字段：`video_url`、`audio_url`（DASH 才有）、`headers`、`muxed`。
边缘端拿到后**直接去 CDN 下载**，视频字节不经过本服务。直链短时有效；YouTube / TikTok 的直链绑定解析时的出口 IP，换机器用不了，这两个平台不返回（`direct` 为 `null`）。不传 `direct` 时响应与以前完全一致。

### 5.13.2 边缘回传：`POST|GET /runs/{run_id}/edge-notes`

视频本体放在边缘端（如 4090），本服务只存**结论与指针**（每次检索最多 256KB）：

```bash
curl -X POST "$BASE/api/v1/runs/$RUN/edge-notes" -H "X-API-Key: $KEY" -H "Content-Type: application/json" -d '{
  "host": "gpu4090",
  "items": [{"url": "<检索结果里的视频链接>", "status": "ok", "path": "/data/store/x/video.mp4",
             "sha256": "…", "size_mb": 3.3,
             "media": {"duration_s": 15.07, "width": 1280, "height": 720, "fps": 25, "vcodec": "h264", "has_audio": true},
             "shots": {"count": 5, "avg_len_s": 3.01, "cuts_s": [2.1, 5.4, 9.0, 12.2]},
             "summary": "15s · 720p · 5 个镜头"}]}'
```

- 同一个 `url` 再传会覆盖；`status` 取 `ok` / `failed` / `skipped`（`skipped` 常用于海外站，4090 连不上）。
- `GET /runs/{run_id}` 的结果里带 `edge_notes` 数组；也可以 `GET /runs/{run_id}/edge-notes` 单独读。
- 配套的取片脚本：`tools/edge_fetch.py`（4090 上跑：下载、ffprobe、镜头切点、关键帧拼图，再回传结论）。

### 5.14 全域搜索与网页内容（`/pages`）

这一组接口**不限于广告视频**：任意网站的帖子、文章、视频页、讨论都能搜、能读。和检索任务（5.2）不同，它们是**同步**的，不产生 `task_id`，直接返回结果。

| 接口 | 用途 |
|---|---|
| `POST /pages/search` | **全网搜索**：默认「核心站定向 + 通用全网」两类一起返回；或用 `sites` 指定站点只做定向 |
| `GET /pages/sites` | 支持的站点清单（key、域名、能不能读正文） |
| `POST /pages/read` / `GET /pages/read` | 取网页正文 |
| `GET /pages/sources` | 同 `/pages/sites` 的简版（站点 / 能否读 / 通道），保留兼容 |

#### `POST /pages/search`（全网搜索）

**这里有两种检索，结果混在一起返回，用每条结果的 `source` 字段区分：**

| `source` | 是什么 | 能搜到 | 成本 |
|---|---|---|---|
| `site` | **定向**：对每个登记站各做一次 `site:域名` 查询 | 某个**平台上**的具体内容（B站视频、小红书笔记、知乎专栏…） | 每站 1 次调用 |
| `web` | **通用**：一次不限站点的全网查询 | 素材、灵感、行业通稿——散落在**任意**站点的内容 | 1 次调用 |

**为什么两种都要**：定向能保证覆盖你要的平台，但搜不到散落在别处的内容；通用反过来。
实测单次通用检索在 20 条里几乎命中不到这 24 个站（博查 0/24、Tavily 2/24）——
所以不能只做通用，也不能只做定向。

**默认行为**（不传 `sites`）：8 个核心站定向 + 1 次通用，两类一起返回。

```bash
curl -X POST https://videodata.sligenai.cn/api/v1/pages/search \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"query":"AI 视频 广告 创意"}'
```

返回里 `results` 每条带 `source`，`by_site` 逐站统计（通用那一条的 `site` 值是 `_web`）：

```json
{
  "count": 41,
  "results": [
    {"title": "…", "url": "https://www.bilibili.com/video/…", "source": "site", "site": "bilibili"},
    {"title": "…", "url": "https://www.adquan.com/…", "source": "web", "site": null}
  ],
  "by_site": [
    {"site": "bilibili", "name": "B站", "count": 5, "ok": true, "provider": "bocha"},
    {"site": "_web", "name": "全网通用", "count": 10, "ok": true, "provider": "bocha"}
  ]
}
```

**只想要其中一种**：传 `sites` 就只做定向；`sites: ["web"]` 就只做通用。

**定向检索**：每个站各做一次 `site:` 查询，并发执行，结果带 `site` 字段。

```bash
curl -X POST https://videodata.sligenai.cn/api/v1/pages/search \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"query":"AI 视频 广告","sites":["xiaohongshu","douyin","zhihu","reddit"],"per_site":5}'
```

```json
{
  "query": "AI 视频 广告",
  "count": 20,
  "results": [
    {"title": "…", "url": "https://www.xiaohongshu.com/explore/…", "content": "摘要…",
     "raw_content": null, "site": "xiaohongshu", "site_name": "小红书"}
  ],
  "by_site": [
    {"site": "xiaohongshu", "name": "小红书", "count": 5, "ok": true, "ms": 7700, "error": null},
    {"site": "reddit", "name": "Reddit", "count": 0, "ok": false, "ms": 16200, "error": "…"}
  ]
}
```

**不限站点**：不传 `sites`，等同全网搜索引擎，返回 `n` 条。

```bash
curl -X POST https://videodata.sligenai.cn/api/v1/pages/search \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"query":"AI 视频 广告 创意","n":5,"raw":true}'
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `query` | — | 检索词，中英文都可以 |
| `sites` | 不传 | 不传 = 核心站定向 + 通用全网。传了就**只做定向**：站点 key（见下表）、中文名（如 `知乎`）、或**直接写域名**（如 `adquan.com`）；`["all"]` 表示下表全部 24 个站；`["web"]` 表示只做通用全网。最多 30 项 |
| `per_site` | 5 | 指定 `sites` 时每个站取几条，1~10 |
| `n` | 10 | 通用全网检索返回几条，1~20 |
| `raw` | 见右 | 每条是否带 `raw_content` 全文。不传 `sites` 时默认 `true`；传了 `sites` 默认 `false`——几十个站一起搜时带全文会多占时间和流量 |

响应字段：

| 字段 | 说明 |
|---|---|
| `results[].site` / `site_name` | 这条来自哪个站（只在指定 `sites` 时有） |
| `results[].content` | 搜索摘要 |
| `results[].raw_content` | 页面全文；`raw=false`、或抓到的是登录/风控提示页时为 `null` |
| `by_site[]` | 逐站统计：`count` 条数、`ok` 是否成功、`ms` 耗时、`error` 失败原因。**某个站返回 0 条或失败时看这里**，不会让整个请求报错 |

注意：

- 所有站点都失败才返回 `502 search_failed`；`sites` 里有未知站点返回 `400 invalid_sites`。
- 耗时：实测（2026-11-17，换新关键词避开缓存，经公网域名调用）24 个站并发搜、每站 3 条，约 **10~25 秒**，带全文（`raw=true`）耗时相近；72 条里约四成能拿到正文（视频页、登录墙页拿不到正文）。同步接口，请把请求超时设到 ≥ 60 秒。
- 搜到链接后，如果需要某条的完整正文，用 `POST /pages/read`；如果是**视频**，要播放或下载，把 `url` 交给 `POST /resolve`（抖音 / 小红书 / B站 / YouTube / TikTok）。

#### `GET /pages/sites`（支持的站点）

返回下表同样的数据，前端可据此渲染站点选择器、提示哪些站读不了正文：

```json
[{"key":"zhihu","name":"知乎","group":"中文社区","domains":["zhihu.com"],
  "search":"ok","read":"partial","via":"chrome","note":"专栏文章能读…"}]
```

#### 站点覆盖（2026-11-17 在线上服务实测）

搜索：下表 24 个站用 `site:` 定向检索**全部能搜到**（每站 10/10 条为站内结果）。读正文：底层由 WebGrab（`https://chorify3.sligenai.cn/grab/doc`，其文档列 23 个平台）提供，本服务登记 24 个站（多一个 TikTok）。2026-11-17 晚复测时，公众号、头条、知乎专栏各取 6 条新链接，**全部读到正文**；微博 5/6；小红书 0/6——只返回登录壳页面（WebGrab 上小红书的登录态已失效，需要重新扫码登录），WebGrab 自己仍把它标成成功，本服务会把这类页面判为失败。其余站点每站取 1~2 条样本，结果会随站点反爬变化。

| 站点 | `sites` 里填 | 搜索 | 读正文 | 说明 |
|---|---|---|---|---|
| 掘金 | `juejin` | ✅ | ✅ | 文章页走内容 API，约 0.4s；**链接必须真实存在**，检索返回的失效 ID 会读不到 |
| 知乎 | `zhihu` | ⚠️ 0 条 | ❌ | 检索被博查跳过（0 条）；专栏文章只回登录壳页。需重新导入 Cookie |
| 少数派 | `sspai` | ✅ | ✅ | 静态页直取，约 1s |
| 36氪 | `36kr` | ✅ | ✅ | 静态页常回壳页，实际走浏览器，约 8s |
| InfoQ | `infoq` | ✅ | ✅ | xie.infoq.cn 的文章走浏览器，约 9s |
| 腾讯云社区 | `tencent_cloud` | ✅ | ✅ | 静态页经代理直取，约 0.8s |
| CSDN | `csdn` | ✅ | ✅ | 约 40s；偶尔被限流 |
| 公众号 | `wechat` | ✅ | ✅ | 6/6 读到正文，约 1~2s |
| 头条 | `toutiao` | ✅ | ✅ | 6/6 读到正文；正文前后带导航文字 |
| 微博 | `weibo` | ✅ | ✅ | 单条微博约 8s；话题页读不到 |
| 即刻 | `jike` | ✅ | ✅ | m.okjike.com 单条动态经代理直取（实测 2809 字）；web 版是登录页 |
| B站 | `bilibili` | ✅ | ✅ | 只有标题、简介和推荐列表，没有字幕；约 20~50s。要视频文件用 POST /resolve |
| 抖音 | `douyin` | ✅ | ⚠️ 部分 | 检索常返回用户主页，正文很少。要视频文件用 POST /resolve |
| 小红书 | `xiaohongshu` | ✅ | ❌ | 笔记页只返回登录壳（“当前笔记暂时无法浏览”），读不到正文，本服务判为失败；搜索只给标题和摘要。单条视频用 POST /resolve（链接要带 xsec_token） |
| YouTube | `youtube` | ✅ | ✅ | 优先 yt-dlp 取字幕，取不到退浏览器 |
| TikTok | `tiktok` | ⚠️ 0 条 | ⚠️ 未复测 | Tavily 下线后未复测，默认走浏览器。要视频文件用 POST /resolve |
| X | `x` | ⚠️ 0 条 | ✅ | 单条推文走 syndication 接口；检索被博查跳过 |
| Reddit | `reddit` | ✅ | ✅ | 帖子正文走浏览器（实测 2838 字）；部分板块被拦 |
| Hacker News | `hn` | ✅ | ⚠️ 部分 | item 页走 Algolia 接口（含评论树），约 1s；首页读不到 |
| Medium | `medium` | ⚠️ 常 0 条 | ✅ | 浏览器约 14s（实测 3324 字）；检索常为 0 条 |
| Substack | `substack` | ✅ | ✅ | 文章页直取，失败退回该站 RSS |
| LinkedIn | `linkedin` | ✅ | ⚠️ 部分 | 公开营销页可读（实测 8024 字）；个人主页需登录 |
| GitHub | `github` | ✅ | ✅ | 静态页经代理直取，仓库页约 20s |
| arXiv | `arxiv` | ✅ | ✅ | abs 页给摘要，html/pdf 页给全文 |

读正文的 `via` 通道：`http` 静态页直取（约 1 秒）、`http+proxy` 境外静态页经代理（约 1~3 秒）、`chrome` 无头浏览器（10~30 秒）、`api` 站点原生接口（掘金 / X / Hacker News / Substack / YouTube 字幕）。
`via` 可能写成 `http-junk>chrome`，表示第一种方式抓到的是壳页面，已自动降级。

> **2026-11-21 起不再调用 Tavily**（成本过高）。原来走 Tavily 的站已逐站换成直连、代理直连、浏览器或站点接口，实测：少数派 / 腾讯云社区 / arXiv 走 `http`，Substack 走 `api` 或 `http+proxy`，Hacker News 走 Algolia 接口，YouTube 走 yt-dlp 字幕，Medium / Reddit / 头条走 `chrome`。**LinkedIn 现在读不到**（登录墙）。

#### `POST /pages/read`（批量取正文，最多 20 条）

```bash
curl -X POST https://videodata.sligenai.cn/api/v1/pages/read \
  -H "X-API-Key: $KEY" -H "Content-Type: application/json" \
  -d '{"urls":["https://mp.weixin.qq.com/s/xxx","https://medium.com/about"]}'
```

```json
{"results":[
  {"url":"…","ok":true,"via":"http","chars":1751,"ms":898,"text":"正文纯文本…"},
  {"url":"…","ok":false,"error":"所有抓取通道均失败：…"}
]}
```

| 字段 | 说明 |
|---|---|
| `urls` | 目标地址，1~20 条 |
| `refresh` | 可选，`true` 跳过 30 分钟缓存 |

- 单条失败不影响其他条。并发 4 路取，20 条约 1~3 分钟（取决于有多少条要走浏览器）。
- **验证页、登录墙不会当成功返回**：人机验证页、`Access Denied`、小红书“当前笔记暂时无法浏览”、抖音“服务器出现问题”等一律判为 `ok=false`，`error` 里写明原因。
- 返回的 `text` 是页面可见文字，部分站点（36氪、头条、GitHub 等）正文前后会带导航、页脚文字，需要精确正文的话请自行截取。

#### `GET /pages/read`（取单页）

```bash
curl "https://videodata.sligenai.cn/api/v1/pages/read?url=https%3A%2F%2Fmedium.com%2Fabout" \
  -H "X-API-Key: $KEY"
```

返回同上单条结构。

### 5.15 微信视频号（`/wxv`）

视频号没有公开网页，也没有可用的提取器，本服务不自己解析：请求转发给公司 4090 上的收件箱服务下载，
下载完把 **mp4 视频 / 封面 / 12 帧拼图** 取回本服务的结果目录，再给免登录的限时签名链接。

- **异步任务**：一条约 3–4 分钟，不占你的连接。
- **全公司每天最多 40 条**，不要拿来批量刷；以前存过的用 5.15.2 检索，别重复下载。
- 上游是第三方免费站点，可能失效。失败时 `error` 里是上游原文，按它判断，不要自己编原因。
- 一次最多 3 条链接。

#### 5.15.1 下载

```bash
curl -X POST https://<服务地址>/api/v1/wxv \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"text": "https://weixin.qq.com/sph/AmMSMNlv7N", "note": "竞品新品发布"}'
# → {"task_id": "...", "status": "queued", "status_url": "..."}
```

`text` 也可以直接放整段分享文案（服务会自己挑出链接）。`note` 会存下来，供检索用。

轮询 `GET /tasks/{task_id}`，`status=succeeded` 后取 `result_url`：

```json
{
  "run_id": "wxv-20261121-213500-ab12cd",
  "status": "done",
  "source": {"op": "wxv_add", "text": "...", "note": "竞品新品发布"},
  "items": [{
    "id": "wx_xxxx", "title": "...", "author": "...",
    "files": {
      "video": "https://<服务地址>/runs/wxv-.../wx_xxxx/xxx.mp4?sig=...",
      "cover": "https://<服务地址>/runs/...",
      "sheet": "https://<服务地址>/runs/..."
    }
  }]
}
```

#### 5.15.2 检索已入库

```bash
curl -X POST https://<服务地址>/api/v1/wxv/find \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"q": "新品 发布", "n": 20}'
```

#### 5.15.3 取回已入库的一条

```bash
curl -X POST https://<服务地址>/api/v1/wxv/fetch \
  -H "X-API-Key: $API_KEY" -H "Content-Type: application/json" \
  -d '{"id": "wx_xxxx"}'
```

同样返回任务；完成后 `result_url` 与 5.15.1 相同。

#### 5.15.4 服务状态

```bash
curl https://<服务地址>/api/v1/wxv/status -H "X-API-Key: $API_KEY"
# {"ts": "...", "online": true, ...}；online=false 说明 4090 收件箱离线
```

> `POST /resolve` 不支持视频号，会返回 `resolve_failed` 并提示改用这里。

## 6. 在你的页面里播放视频

```js
async function play(video, container) {
  if (video.download?.ok) {                 // 已下载：播放本地文件，最稳定
    container.innerHTML = `<video src="${video.download.file_url}" controls autoplay></video>`;
  } else if (video.embed_url) {             // 官方播放器
    container.innerHTML = `<iframe src="${video.embed_url}" allow="autoplay; fullscreen" allowfullscreen></iframe>`;
  } else {                                  // 经你的后端转调 /play，必要时再调 /relay
    const r = await fetch(`/your-backend/play?url=${encodeURIComponent(video.url)}`).then(r => r.json());
    // r.kind === "iframe" / "video" / "relay"
  }
}
```

- 抖音播放器是竖屏，容器建议 9:16。
- 缩略图来自各平台，`<img>` 建议加 `referrerpolicy="no-referrer"`，否则部分平台会拒绝外链。
- 渲染标题、参考点等文本时请做 HTML 转义，内容来自第三方平台。

**用户直接粘贴一条链接时的播放**（不走检索）：

```js
// 后端：POST /api/v1/resolve  →  把 stream_url 交给前端
const d = await fetch("/api/v1/resolve", {
  method: "POST",
  headers: { "Content-Type": "application/json", "X-API-Key": KEY },
  body: JSON.stringify({ url: pastedUrl }),
}).then(r => r.json());

// 前端：直接播
container.innerHTML = `<video src="${d.stream_url}" controls playsinline></video>`;
// 或优先用官方播放器
if (d.embed_url) container.innerHTML = `<iframe src="${d.embed_url}" allowfullscreen></iframe>`;
```

`stream_url` 6 小时有效；页面长时间挂着的话，播放失败（403）时重新调一次 `/resolve` 换新地址。

---

## 7. Webhook 回调

创建任务时传 `callback_url`，任务结束（成功或失败）时本服务会 `POST` 到该地址：

```http
POST /your/callback HTTP/1.1
Content-Type: application/json
X-Webhook-Id: 9f1c2a7b3d4e
X-Webhook-Timestamp: 1791791401
X-Webhook-Signature: sha256=5d41402abc4b2a76b9719d911017c592...

{"event": "task.succeeded", "task": { ...与 GET /tasks/{id} 相同... }}
```

- `event`：`task.succeeded` 或 `task.failed`。
- 回调地址建议使用 HTTPS。
- 你的接口返回 **2xx** 即视为送达；否则在 5 秒、30 秒、2 分钟后重试，共 4 次。
- 可能重复送达，请用 `X-Webhook-Id`（即 task_id）去重。
- 回调只是通知，拿到后用 `task.result_url` 取完整结果。
- `callback_url` 必须是公网可访问的 http(s) 地址。

### 验证签名

服务方配置了 `WEBHOOK_SECRET` 时会带 `X-Webhook-Signature`：

```
签名 = "sha256=" + HMAC_SHA256(WEBHOOK_SECRET, 时间戳 + "." + 原始请求体)
```

请用**原始请求体字节**计算（不要先解析再序列化），并拒绝时间戳与当前相差超过 5 分钟的请求。

**Node.js（Express）**

```js
import crypto from "node:crypto";
app.post("/callback", express.raw({type: "application/json"}), (req, res) => {
  const ts = req.get("X-Webhook-Timestamp");
  const want = "sha256=" + crypto.createHmac("sha256", process.env.WEBHOOK_SECRET)
                                 .update(ts + ".").update(req.body).digest("hex");
  const got = req.get("X-Webhook-Signature") || "";
  if (got.length !== want.length || !crypto.timingSafeEqual(Buffer.from(got), Buffer.from(want))
      || Math.abs(Date.now() / 1000 - Number(ts)) > 300) return res.sendStatus(401);
  const {event, task} = JSON.parse(req.body);
  // ……按 task.external_id 更新你的业务数据
  res.sendStatus(200);
});
```

**Python（Flask）**

```python
import hashlib, hmac, os, time
from flask import Flask, request, abort

@app.post("/callback")
def callback():
    ts, body = request.headers["X-Webhook-Timestamp"], request.get_data()
    want = "sha256=" + hmac.new(os.environ["WEBHOOK_SECRET"].encode(), ts.encode() + b"." + body,
                                hashlib.sha256).hexdigest()
    if not hmac.compare_digest(want, request.headers.get("X-Webhook-Signature", "")) \
            or abs(time.time() - int(ts)) > 300:
        abort(401)
    data = request.get_json()
    # ……按 data["task"]["external_id"] 更新你的业务数据
    return "", 200
```

---

## 8. 性能与限制

| 项 | 说明 |
|---|---|
| 检索耗时 | 默认 16 个渠道约 1~3 分钟；只选 3~5 个渠道约 30~60 秒。只选 B站 时约 30~60 秒；含 YouTube 的检索明显更慢（要走出口代理）。`gads` 受 Google 限流，只适合单个关键词按需查询（结果缓存 6 小时），不要放进批量检索 |
| 并发 | 同时执行的检索默认 2 个（服务方可调），其余排队；第 3 个起 `queue_position` > 0 |
| 轮询频率 | 建议 3~5 秒一次 |
| 图片 | jpg / png / webp，≤ 15MB；包装正面、背景干净时识别最准 |
| 结果稳定性 | 来自第三方平台的实时搜索，同样的输入每次结果会有差异；个别渠道偶尔失败会记录在 `errors` |
| 版权 | 下载的视频仅供内部参考学习，不要二次发布或商用 |

### 8.1 单条链接解析的实测性能（2026-11-04，服务端不含公网时延）

| 平台 | 首次解析 | 缓存命中 | 首帧（Range 1MB） | 说明 |
|---|---|---|---|---|
| B站 | 4.7 s | 0.15 s | 0.13~0.27 s | 需服务端合并 DASH |
| YouTube | 3.0 s | 0.15 s | 0.13~0.28 s | 走出口代理 |
| TikTok | 2.1 s | 0.16 s | 0.68~0.82 s | 走出口代理，首播可能要等缓存 |
| 抖音 | 8.3 s | 0.16 s | 0.34~0.43 s | 需要无头浏览器，全局串行 |
| 小红书 | 1.8 s | 0.16 s | 0.34~0.40 s | 链接须带 `xsec_token` |

- 解析结果缓存 30 分钟；合并后的 mp4 缓存 6 小时。
- 服务端单机容量（4 核 / 7.2GB，单进程）：轻量接口约 **140 req/s**，缓存命中的 `/resolve` 约 **120 req/s**，压到 256 并发无错误；超过后时延线性上升，不会报错。
- 检索任务跑满（2 个）时，`/resolve` p95 **25 ms**、播放 p95 **57 ms**，互不阻塞。
- `POST /resolve` 是同步接口，抖音最慢约 10 秒；前端请设置 ≥ 60 秒超时。

---

### 5.16 视频发现（`/discover`）

按账号 / 关键词列出视频，并按播放量或点赞数排序。适用于「先找爆款、再下载」：
`/pages/search` 拿不到 TikTok 视频，`/resolve` 只能一条一条给链接。

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/v1/discover` | 创建发现任务，立即返回 `task_id` |
| GET | `/api/v1/discover/{discover_id}` | 排序后的结果 |
| POST | `/api/v1/discover/{discover_id}/downloads` | 下载其中若干条 |

**平台支持范围**（这是 yt-dlp 的能力边界，不是本服务加的限制）：

| 来源 | TikTok | YouTube |
|---|---|---|
| 账号 | 支持：`@handle` 或主页 URL | 支持：`@handle`、`/channel/UC…`、频道 URL |
| 关键词 | 支持（无头浏览器，受 IP 限流） | 支持 |

**TikTok 关键词怎么实现的**：yt-dlp 没有 TikTok 搜索提取器，话题标签提取器（`TikTokTagIE`）
已被上游标记为 `_WORKING = False`。所以改用无头 Chromium 打开 `tiktok.com/search?q=<词>`，
让页面自己的 JS 生成 `X-Bogus` 签名去请求 `/api/search/general/full/`，本服务只拦截响应，
再滚动翻页。一次通常能拿 12–120 条，带完整的播放 / 点赞 / 评论 / 分享数。

**限制**：搜索接口按**出口 IP** 限流。同一个 IP 连续查几次后会返回空响应（HTTP 200、body 为空），
此时结果是 0 条并在 `errors` 里写明原因。对策是换一个 `region`，或隔几分钟再试。
结果会缓存 30 分钟，同一关键词重复调用不会重新触发限流。

**不同地区结果差别很大**（与账号列表相反）：实测 `tecno` 在东南亚出口拿到 TECNO 泰国官方号
2290 万播放的广告片，在日本出口拿到的是大量 techno 电音内容（词形歧义）。要找某个地区的营销素材，
就指定那个地区的 `region`。

**请求体**

| 字段 | 默认 | 说明 |
|---|---|---|
| `accounts` | `[]` | 账号列表，最多 30 个 |
| `keywords` | `[]` | 关键词列表，最多 10 个，只对 YouTube 生效 |
| `platforms` | `["tiktok","youtube"]` | 要检索的平台 |
| `per_source` | 30 | 每个账号 / 关键词最多取几条，上限 50 |
| `limit` | 50 | 排序后最终返回条数，上限 200 |
| `sort` | `views` | `views` / `likes` / `comments` / `recent` |
| `min_views` | 无 | 只要播放量不低于此值的 |
| `download_top` | 无 | 填了就顺手下前 N 条（任务会多花下载时间） |
| `max_height` | 720 | 下载清晰度上限 |
| `callback_url` | 无 | 任务结束回调，格式与其它任务一致 |

```bash
curl -X POST https://videodata.sligenai.cn/api/v1/discover \
  -H "X-API-Key: <key>" -H "Content-Type: application/json" \
  -d '{"accounts":["@itelnigeria","@tecnoghana"],"keywords":["TECNO phone advert"],
       "per_source":30,"limit":40,"sort":"views"}'
```

**出口地区（`region`）**

同一批账号/关键词可以分别从不同地区的住宅出口去取。`GET /api/v1/discover/regions` 返回当前配了哪些出口。

| id | 地区 | 状态 |
|---|---|---|
| `sea` | 泰国 曼谷 | 可用 |
| `eu` | 英国 伦敦 | 可用（**没有美国出口**） |
| `jp` | 日本 东京 | 可用 |
| `kr` | 韩国 首尔 | 可用 |
| `br` | 巴西 圣保罗 | 可用 |
| `mx` | 墨西哥 墨西哥城 | 可用 |
| `au` | 澳大利亚 悉尼 | 可用 |
| `ng` | 尼日利亚 埃基蒂 | 可用（TikTok 默认出口） |

分组别名：`sea`、`eu_us`、`jp_kr`、`latam`（br+mx）、`africa`、`oceania`、`all`。
也可以逗号分隔直接写多个 id，或写中文（`日韩`、`东南亚`、`南美`、`欧美`、`澳洲`、`非洲`）。
不传 `region` 就用平台默认出口。`tiktok` 的默认出口仍是尼日利亚。

> **实测结论（2026-11-22）**：7 个地区对同一批 TikTok 账号返回的结果**完全相同**
> （20/20 条、Jaccard = 1.00，零失败），播放数也一致；YouTube 关键词搜索每次结果都在变，
> 但同地区连跑的波动（J = 0.58~0.88）和跨地区（J = 0.50~0.67）没有差别，
> 说明那是 yt-dlp 搜索本身的抖动，不是地区差异。
> 换句话说：**多地区检索目前不会带来更多内容**，它的价值在于出口冗余
> （某条住宅代理挂了可以换一条），以及个别内容在特定地区被限制时的备选出口。
> 想要更多候选，有效的手段是换关键词或多跑几次，不是换地区。

**结果**

```json
{
  "discover_id": "20261122-005647-e6e891",
  "created": "2026-11-22 00:56:47",
  "count": 10,
  "items": [
    {"platform": "TikTok", "id": "7709518424203857173",
     "url": "https://www.tiktok.com/@itelnigeria/video/7709518424203857173",
     "title": "itel wants to take you home this season!",
     "author": "itelnigeria", "duration": 25.7,
     "view_count": 764200, "like_count": 1038, "comment_count": 20, "repost_count": 0,
     "source": "account", "found_by": "tiktok:@itelnigeria",
     "downloaded": true,
     "file_url": "https://videodata.sligenai.cn/files/_discover/...mp4?exp=...&sig=..."}
  ],
  "errors": [],
  "downloads": []
}
```

互动数说明：TikTok 主页列表直接给播放 / 点赞 / 评论；**YouTube 频道列表和搜索结果只有播放量**，
`like_count` 为 0。要单条点赞数，对该视频调 `POST /resolve`。

**下载**

```bash
curl -X POST https://videodata.sligenai.cn/api/v1/discover/{discover_id}/downloads \
  -H "X-API-Key: <key>" -H "Content-Type: application/json" -d '{"top":10}'
```

异步任务；完成后 `GET /discover/{id}` 里对应条目 `downloaded=true`，`file_url` 是 7 天有效的签名链接。
文件落在 `runs/_discover/<discover_id>/videos/`，**不会自动清理**，请自行控制下载量。

**出口与地域**：TikTok 的发现和下载都走 `PLATFORM_PROXY` 里 `tiktok` 配的出口（当前是一台尼日利亚住宅代理）。
要看别的地区的内容，要换出口，不是换参数。


### 5.17 海外广告情报（`/ads`）

检索海外**在投**广告，统一返回首投时间、活跃投放天数、互动/热度和视频直链，并可把原片归档到本机，方便下游做逐秒镜头与钩子拆解。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/v1/ads/sources` | 来源清单与是否可用（商业情报库要配 key） |
| GET | `/api/v1/ads/tiktok/filters` | TikTok Creative Center 的国家 / 行业 / 目标 / 语言 / 周期可选值 |
| POST | `/api/v1/ads/searches` | 创建广告检索任务（异步），立即返回 `task_id` |
| GET | `/api/v1/ads/searches/{ads_id}` | 检索结果（已归档的条目带 `archive.file_url`） |
| POST | `/api/v1/ads/searches/{ads_id}/archives` | 把其中若干条原片归档到本机 |

**来源**

| key | 来源 | 怎么取 | 能筛 | 关键限制（2026-11-30 实测） |
|---|---|---|---|---|
| `tiktok_cc` | TikTok Creative Center · Top Ads | 无头浏览器打开一次榜单页截下签名头（`user-sign` 等），之后直接调它的内部接口 | 国家（28 个）、行业（258 个，可传 id 或英文名）、投放目标、广告语言；排序 `for_you / like / ctr / impression / play_2s_rate / play_6s_rate / cvr` | 周期**只有 7 / 30 / 180 天**（14 天由我们按素材创建时间算）；未登录**不能按关键词搜**（`keyword` 只在榜单文案和落地页里过滤）；未登录可见量有限：美国 7 天 36 条、30 天 183 条、180 天 400 条 |
| `meta` | Meta 广告资料库（公开页） | 无头浏览器打开 facebook.com/ads/library，解析页面内嵌和滚动加载的广告 JSON | 关键词或主页 id（`advertiser_id`）、国家、只看在投；排序 `meta_order=impressions`（曝光从高到低，页面默认）/ `recent` | 非欧盟的商业广告**没有花费/曝光数字**（只有政治类有），热度用曝光排序名次、投放天数、版本数和主页粉丝来算 |
| `foreplay` | Foreplay 广告情报库 | 官方 API（`FOREPLAY_API_KEY`） | 关键词、主页 id、投放天数区间、在投、窗口起始日 | 以 Meta 为主；没有曝光/花费/互动；带转写 |
| `sc_meta` | ScrapeCreators · Meta 广告库 | 第三方 API（`SCRAPECREATORS_API_KEY`） | 关键词或主页 id、国家，固定按曝光排序 | 每页 1 credit |
| `sc_tiktok` | ScrapeCreators · TikTok 官方广告库 | 同上 | 关键词、欧盟国家、时间窗 | **只有欧盟 / 英国 / 瑞士 / 土耳其等，不含美国**；带首次/最近展示日期、预估受众 |

**请求示例**：美国 + 英国，最近 14 天新起来的宠物类广告，顺手归档前 5 条原片

```bash
curl -X POST https://videodata.sligenai.cn/api/v1/ads/searches \
  -H "X-API-Key: <key>" -H "Content-Type: application/json" \
  -d '{"sources":["tiktok_cc","meta"],"keyword":"pet","countries":["US","GB"],
       "window_days":14,"limit":50,"archive_top":5}'
# → {"task_id": "...", "status": "queued", "status_url": ".../api/v1/tasks/..."}
# 任务成功后 result_url 指向 GET /api/v1/ads/searches/{ads_id}
```

只看 TikTok 某行业的 7 天榜单（不带关键词时只能用 `tiktok_cc`）：

```json
{"sources":["tiktok_cc"],"countries":["US","JP","BR"],"industry":"Games","period":7,"tiktok_order":"like","limit":60}
```

**请求参数**

| 字段 | 说明 |
|---|---|
| `sources` | 默认 `["tiktok_cc","meta"]` |
| `keyword` / `advertiser_id` | Meta 必须二选一；TikTok 只做本地过滤 |
| `countries` | 国家代码数组，最多 10 个；同一条广告出现在多个国家会合并，`countries` 里列全 |
| `industry` / `objective` / `ad_language` / `period` / `tiktok_order` | 只对 `tiktok_cc` 生效 |
| `window_days` | 飙升窗口（如 7、14）。会给每条加 `rising`，并默认按 `velocity` 排 |
| `rising_only` | 只要窗口内新素材 / 新上榜 / 名次上升的 |
| `min_active_days` / `max_active_days` | 按投放天数筛：长跑爆款用下限，新素材用上限 |
| `sort` | `heat`（默认）/ `velocity` / `active_days` / `recent` / `likes` / `versions` / `rank` |
| `detail_top` | TikTok 前 N 条再取详情（默认 10）：补落地页、投放国家、评论/分享、1080p 直链 |
| `archive_top` | 检索完顺手归档前 N 条原片 |

**返回字段**（每条 `items[]`）

| 字段 | 说明 |
|---|---|
| `source` / `platform` / `ad_id` / `url` | 来源、平台、广告 id、详情页（CC 详情页 / Meta 资料库页） |
| `title` / `body` / `advertiser` / `landing_page` / `cta` | 文案、广告主、落地页、行动按钮 |
| `countries` / `industry` / `objective` / `placements` | 投放国家、行业、投放目标、版位 |
| `first_seen` + `first_seen_basis` | 首投日期。`delivery_start`=平台给的开始投放日（Meta）；`id_timestamp`=由 TikTok 素材 id 高 32 位推算的创建时间 |
| `active_days` + `active_days_basis` | 活跃投放天数。`delivery`=开始到结束（Meta，在投的结束日为当天）；`since_first_seen`=创建至今（TikTok，是上限值） |
| `metrics` | TikTok：`likes / comments / shares / ctr / cost_level`（0 低 1 中 2 高）/ `rank` / `period_days`；Meta：`versions`（同组素材版本数，加量信号）/ `same_video_ads`（同一广告主用同一视频投的广告条数，已合并成一条）/ `page_likes` / `page_rank`（页面曝光排序名次）/ `spend` / `impressions` / `reach`（非欧盟商业广告为 null） |
| `heat` | 同一来源结果内的**相对热度** 0~100，不是平台官方数字。TikTok=点赞、CTR、消耗档位的百分位均值；Meta=曝光排序名次、投放天数、版本数、主页粉丝的百分位均值 |
| `velocity` | TikTok：点赞/天；其他来源：heat/投放天数 |
| `rising` | 传了 `window_days` 才有：`new_creative`（首投在窗口内）、`new_on_chart` / `rank_change` / `likes_growth` / `vs_date`（要有 window 天前的榜单快照，见下） |
| `video_url` / `video_quality` / `video_expires` | 平台原视频直链（mp4）和过期时间（Unix 秒）。**会过期**：TikTok 约 6 小时，Meta 约数天 |
| `cover` / `duration` / `width` / `height` | 封面与规格 |
| `archive` | 已归档时 `{ok, file_url, size_mb}`，`file_url` 是 7 天签名链接，过期后重新 GET 结果即可换新链接 |

**归档**：`POST /ads/searches/{ads_id}/archives`，body `{"top":10}` 或 `{"ad_ids":["..."]}`。
原片存在 `runs/_adlib/media/<source>/<ad_id>.mp4`，同一条广告跨任务只下一次；TikTok 直链过期时会自动重新取详情拿新链接。

**飙升与每日快照**：Top Ads 没有官方的「飙升榜」，也没有 14 天周期。我们用两层信号：
① 素材创建时间在窗口内（`new_creative`），配合 `velocity`（点赞/天）排序；
② 每次拉 TikTok 榜单都会存一份快照（`runs/_adlib/snap/`），和 `window_days` 天前的快照比，得出新上榜、名次变化、点赞增长。
第 ② 层要历史数据：部署后用 `tools/adlib_snapshot.py` 每天定时拍快照（默认 13 个国家 × 7/30 天），积累满 14 天后 14 天对比才完整。

**性能**（121 实测）：首次取 TikTok 签名约 11 秒（之后 30 分钟内复用）；一个国家的 TikTok 榜单 + 5 条详情约 15 秒；Meta 一个国家 30 条约 20 秒；归档一条 1~30 MB，约 1~3 秒。任务串行执行（`ADS_WORKERS`，默认 1）。

---

## 9. 服务方配置（部署者看）

在服务的 `.env` 中配置：

| 变量 | 必填 | 说明 |
|---|---|---|
| `API_KEYS` | 是 | 接入方与 Key，格式 `站点A:key1,站点B:key2`。生成 Key：`python3 -c "import secrets;print('sk_live_'+secrets.token_urlsafe(24))"` |
| `WEBHOOK_SECRET` | 建议 | Webhook 签名密钥，提供给接入方用于验签 |
| `PUBLIC_BASE_URL` | 建议 | 对外地址，如 `https://videodata.sligenai.cn`。经反向代理或 HTTPS 部署时必须配置，否则返回的链接地址不对 |
| `APP_TZ` | 否 | 时区，默认 `CST-8`（东八区）。所有时间都按它记录和显示，不受服务器/容器时区影响 |
| `SIGNING_SECRET` | 否 | 文件签名密钥；不配置时自动生成并保存在 `runs/.signing_secret` |
| `FILE_URL_TTL` | 否 | 文件链接有效期（秒），默认 604800（7 天） |
| `SEARCH_WORKERS` | 否 | 同时执行的检索数，默认 2 |
| `YOUTUBE_API_KEY` | 否 | YouTube Data API v3 key。配置后 YouTube 搜索走官方接口（无风控、字段全），失败或配额用完自动回退 yt-dlp |
| `YOUTUBE_DAILY_QUOTA` | 否 | 每天配额单位，默认 10000；`search.list` 每次 100，`videos.list` 每次 1。按天记录在 `runs/_yt_quota.json` |
| `YOUTUBE_CACHE_TTL` | 否 | 同一关键词搜索结果缓存秒数，默认 21600（6 小时） |
| `META_AD_LIBRARY_TOKEN` | 否 | Meta 广告资料库 access token（需完成身份验证的开发者账号）。不配置时改渲染公开广告库页面，仍能取到在投视频 |
| `META_AD_LIBRARY_VERSION` | 否 | Graph API 版本，默认 `v23.0` |
| `META_AD_LIBRARY_COUNTRIES` | 否 | 投放国家代码，逗号分隔，默认 `US,GB,DE,FR,JP` |
| `VIDEO_STORAGE` | 否 | `local`（默认）：本机下载并存盘。`edge`：本机不存视频本体——`/downloads` 与检索的 `download` 选项不去源站拉字节（返回里 `download.error` 说明由边缘端下载），中转/解析缓存放内存盘；视频由 4090 等边缘端用 `tools/edge_fetch.py` 直连下载，结论经 `edge-notes` 回传。`edge` 模式下服务端的"视频局部分析"需要本机有视频文件，不可用 |
| `EPHEMERAL_DIR` | 否 | `edge` 模式的内存盘缓存目录，默认 `/dev/shm/videodata`（重启即清，不占磁盘；容量受 `PLAY_CACHE_LIMIT_MB` / `RESOLVE_CACHE_LIMIT_MB` 约束，内存小的机器请设到 60 左右） |
| `PROXY_URL` | 否 | 出口代理（`socks5h://` 让 DNS 也在代理侧解析）。只有 youtube/tiktok/bilibili/gads/meta 走代理 |
| `PROXY_URLS` | 否 | 多个出口，逗号分隔，按顺序探测自动切换 |
| `DOWNLOAD_PROXY_URL` / `DOWNLOAD_PROXY_URLS` | 否 | 下载专用出口；不配置时与搜索共用 |
| `PLATFORM_PROXY` | 否 | 按平台指定出口，如 `gads=socks5h://127.0.0.1:1083,meta=socks5h://127.0.0.1:1083`。`/ads` 另认 `tiktok_cc`、`meta_lib` 两个键，不配时分别沿用 `tiktok`、`meta` 的出口 |
| `GADS_PROXY_URLS` | 否 | Google 广告透明度中心的出口池（逗号分隔），被限流时轮换 |
| `FOREPLAY_API_KEY` | 否 | Foreplay 广告情报库 API key（`/ads` 的 `foreplay` 来源） |
| `SCRAPECREATORS_API_KEY` | 否 | ScrapeCreators API key（`/ads` 的 `sc_meta` / `sc_tiktok` 来源） |
| `ADS_WORKERS` | 否 | 同时执行的广告情报任务数，默认 1（每个任务要起无头浏览器） |
| `ADLIB_SNAP_COUNTRIES` | 否 | `tools/adlib_snapshot.py` 每天拍快照的国家，默认 `US,GB,DE,FR,JP,KR,BR,MX,ID,TH,VN,SA,AE` |
| `INBOX_KEY` | 否 | 收件箱服务（4090）密钥，用于微信视频号下载/检索。不配置时 `/wxv` 返回 503。**不要写进仓库**，放 `.env` |

修改后重启服务（`docker compose up -d` 或 `./start.sh`）。

**HTTPS**：服务通过 nginx 反向代理提供 HTTPS（Let's Encrypt 证书，自动续期），配置与一键脚本见服务目录 `deploy/`（`sudo bash deploy/setup-https.sh <域名>`）。
接入方请一律使用 `https://` 地址调用，API Key 不要经明文 HTTP 传输。

验证接入是否正常：在服务目录运行 `python tests/api_test.py 产品图.jpg`（覆盖鉴权、检索、回调验签、下载、播放全流程）。
