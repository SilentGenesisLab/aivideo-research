"""对外开放接口 /api/v1：供其他网站后端接入。

- 鉴权：请求头 X-API-Key: <key>（或 Authorization: Bearer <key>），key 在 .env 的 API_KEYS 配置。
- 检索、下载、中转播放都是异步任务：创建后返回 task_id，轮询 GET /tasks/{id} 或等 Webhook 回调。
- 每个 API Key 只能看到自己创建的任务和检索结果。
- 结果里的产品图、下载文件、报告都换成免登录的限时签名链接，可直接放进 <img>/<video>。
- 错误统一为 {"error": {"code": "...", "message": "..."}}。
"""
import base64
import binascii
import json
import os
import re
import threading
import time
import uuid
from urllib.parse import quote, unquote
from pathlib import Path
from typing import Literal

import requests
from fastapi import APIRouter, Depends, FastAPI, File, Form, Header, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from starlette.background import BackgroundTask
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.security import APIKeyHeader, HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from refsearch import (config, edge, filters as flt, inbox, insight, pipeline, platforms, player, resolve, searchers,
                       security, stats, tasks, webgrab)
from refsearch import discover, downloader
from refsearch.searchers import SOURCES
from refsearch import video_generation, video_work
from refsearch.video_motion import transitions
from refsearch.video_motion.provider import Provider as MotionProvider
from refsearch.video_motion.store import read_json as read_video_json

UPLOADS = config.RUNS_DIR / "_uploads"
STATUS = {"queued": "queued", "running": "running", "done": "succeeded", "error": "failed"}
TTL_STREAM = 6 * 3600


class ApiError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


# ---------------- 鉴权 ----------------
_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, description="API Key")
_bearer = HTTPBearer(auto_error=False, description="与 X-API-Key 二选一：Authorization: Bearer <key>")


def client(key: str | None = Depends(_key_header),
           bearer: HTTPAuthorizationCredentials | None = Depends(_bearer)) -> str:
    token = key or (bearer.credentials if bearer else None)
    name = security.client_of(token) if token else None
    if not name:
        raise ApiError(401, "unauthorized", "缺少或无效的 API Key")
    return name


router = APIRouter(dependencies=[Depends(client)])


# ---------------- 数据模型（即接口文档里的 Schema） ----------------
class Source(BaseModel):
    key: str = Field(description="渠道标识，创建检索时传入 sources")
    name: str
    group: str = Field(description="国内视频 / 海外视频 / 广告案例库")
    languages: list[str] = Field(description="该渠道使用的关键词语言")
    default: bool = Field(True, description="不传 sources 时是否默认参与检索")


class Filters(BaseModel):
    types: list[Literal[tuple(flt.VIDEO_TYPES)]] = Field(
        [], description="目标视频类型，见 GET /video-types：tvc / brand / ugc / product / story / cg / case / review；不传则不限")
    type_mode: Literal["prefer", "only"] = Field(
        "prefer", description="prefer：优先这些类型（打分倾斜）；only：只保留这些类型")
    keywords: list[str] = Field([], description="附加检索词，会拼上品类词单独检索，如 [\"开学季\", \"vlog\"]")
    must: list[str] = Field([], description="结果的标题/频道/简介必须包含其中任一词")
    exclude: list[str] = Field([], description="排除词，标题/频道/简介含任一词即丢弃，如 [\"合集\", \"教程\"]")
    min_duration: int = Field(0, ge=0, le=3600, description="最短秒数")
    ad_only: bool = Field(False, description="只保留广告正片（is_ad=true）")


class SearchCreate(BaseModel):
    image_url: str | None = Field(None, description="产品图公网地址（jpg/png/webp，≤15MB）。image_url / image_base64 / query 三选一")
    image_base64: str | None = Field(None, description="产品图 base64，可带 data:image/...;base64, 前缀")
    query: str | None = Field(None, min_length=1, max_length=100,
                              description="文字检索：品牌名或产品名（不传产品图时使用），配合 query_type")
    query_type: Literal["brand", "product"] = Field(
        "product", description="query 的含义：brand 品牌（检索该品牌全部产品线 + 品牌官方 + 竞品）/ product 产品（本品 + 同品类 + 竞品等）")
    brief: str = Field("", max_length=2000, description="简报：目标、人群、时长、调性、想参考的竞品等，越具体越准")
    sources: list[str] | None = Field(None, description="检索渠道 key 列表，见 GET /sources；不传则全部")
    depth: Literal["quick", "standard", "deep"] = Field(
        "standard", description="检索深度：quick 快速（每维度每语言 1 个关键词、每词 6 条，约 1 分钟）/ "
                                "standard 标准（2 个、8 条，2~4 分钟）/ deep 深度（3 个、15 条，4~8 分钟）")
    target_count: int | None = Field(None, ge=5, le=200, description="目标结果总数，会在各维度间分配；"
                                     "达标视频不够时会少于目标。传了就忽略 top_per_dim")
    per_query: int | None = Field(None, ge=1, le=20, description="每个关键词每个渠道取几条；不传则按 depth")
    max_duration: int = Field(300, ge=10, le=1800, description="视频最长秒数，只要 TVC 建议 90")
    top_per_dim: int = Field(10, ge=1, le=30, description="每个参考维度最多保留几条")
    min_score: int = Field(5, ge=0, le=10, description="AI 评分低于此值的丢弃")
    filters: Filters = Field(default_factory=Filters, description="类型定向与结果筛选")
    download: Literal["none", "top", "all"] = Field("none", description="检索完是否顺带下载：不下载 / 前 N 条 / 全部")
    download_top: int = Field(5, ge=1, le=50, description="download=top 时下载几条")
    max_height: Literal[360, 480, 720, 1080] = Field(720, description="下载清晰度上限")
    callback_url: str | None = Field(None, description="任务结束时 POST 通知的地址（Webhook）")
    external_id: str | None = Field(None, max_length=128, description="调用方自己的业务 ID，原样带回")


class RerunCreate(BaseModel):
    sources: list[str] | None = Field(None, description="不传则全部渠道")
    brief: str | None = Field(None, description="不传则沿用原简报")
    filters: Filters | None = Field(None, description="不传则沿用原筛选条件")
    depth: Literal["quick", "standard", "deep"] | None = Field(None, description="不传则沿用原检索深度")
    target_count: int | None = Field(None, ge=0, le=200, description="不传则沿用原目标数量；0 表示不设目标")
    callback_url: str | None = None
    external_id: str | None = Field(None, max_length=128)


class DownloadCreate(BaseModel):
    urls: list[str] | None = Field(None, description="要下载的视频地址（取自结果里的 videos[].url）")
    top: int | None = Field(None, ge=1, le=50, description="或者：下载评分最高的前 N 条")
    max_height: Literal[360, 480, 720, 1080] = 720
    callback_url: str | None = None


class RelayCreate(BaseModel):
    url: str = Field(description="视频页面地址")


class ResolveCreate(BaseModel):
    url: str = Field(description="作品链接：抖音 / 小红书 / B站 / YouTube / TikTok，支持各自短链")
    direct: bool = Field(False, description="true 时额外返回 CDN 直链和请求头（direct 字段），供 4090 等边缘端直连源站下载，视频字节不经过本服务；"
                                            "直链短时有效；YouTube / TikTok 的直链绑定本机出口 IP，不返回")


class ResolvedVideo(BaseModel):
    platform: str = Field(description="douyin / xhs / bilibili / youtube / tiktok")
    platform_name: str
    video_id: str | None
    title: str
    author: str
    duration: float | None = Field(None, description="秒")
    cover: str = Field("", description="封面图地址")
    page_url: str = Field(description="作品页面地址")
    max_height: int | None = Field(None, description="解析到的清晰度；抖音接口不给")
    desc: str | None = None
    like: str | None = Field(None, description="仅小红书")
    collect: str | None = Field(None, description="仅小红书")
    comment: str | None = Field(None, description="仅小红书")
    view_count: int | None = Field(None, description="播放量（YouTube / TikTok）")
    like_count: int | None = Field(None, description="点赞数（TikTok；YouTube 需看 /discover）")
    comment_count: int | None = None
    repost_count: int | None = None
    channel: str | None = None
    timestamp: int | None = Field(None, description="发布时间（Unix 秒）")
    upload_date: str | None = None
    embed_url: str | None = Field(None, description="可放进 iframe 的官方播放器地址；没有时为 null")
    stream_url: str = Field(description="服务器代理播放地址，支持 Range，可直接放进 <video src>")
    direct: dict | None = Field(None, description="仅 direct=true 且平台支持时返回：video_url / audio_url（DASH 才有）/ headers / muxed")


class Task(BaseModel):
    task_id: str
    type: Literal["search", "download", "relay", "video-analysis", "video-insight", "wxv", "discover", "ads"]
    status: Literal["queued", "running", "succeeded", "failed"]
    title: str
    queue_position: int = Field(description="排队中时，前面还有几个同类任务")
    progress: str = Field(description="最新一条进度说明")
    percent: int = Field(0, description="进度百分比 0~100（检索任务；识图 0~15，检索 15~55，AI 打分 55~98）")
    stage: str = Field("", description="当前阶段，如“多平台检索 32/70”")
    created_at: str
    started_at: str | None
    finished_at: str | None
    error: str | None
    run_id: str | None = Field(description="检索/下载对应的结果 ID；检索任务开始运行后就有")
    result_url: str | None = Field(description="结果地址：GET /api/v1/runs/{run_id}")
    can_retry: bool = Field(False, description="失败且还没重试过：可调用 POST /tasks/{task_id}/retry")
    retry_of: str | None = Field(None, description="这是哪个失败任务的重试")
    retried_by: str | None = Field(None, description="已被哪个新任务重试")
    partial_url: str | None = Field(None, description="检索进行中：中间结果地址 GET /api/v1/runs/{run_id}/partial")
    play_url: str | None = Field(None, description="仅 relay 任务：可直接播放的 mp4 地址")
    external_id: str | None = None


class TaskCreated(BaseModel):
    task_id: str
    status: str
    status_url: str


class Download(BaseModel):
    ok: bool
    file_url: str | None = Field(description="mp4 限时下载链接")
    size_mb: float
    error: str | None


class Video(BaseModel):
    platform: str
    url: str = Field(description="原视频页面地址")
    title: str
    channel: str
    duration: int | None = Field(description="秒")
    views: int | None
    thumbnail: str
    published: str
    score: float | None = Field(None, description="AI 参考价值评分 0~10；仅 include_fallback=true 返回降级条目时可能为 null")
    rank_fallback: bool = Field(False, description="true 表示该条因 AI 评估超时/失败而降级保留，未经过 AI 打分")
    is_ad: bool | None = Field(description="是否为广告正片")
    video_type: str | None = Field(description="视频类型 key（AI 判断），见 GET /video-types；other 为其他")
    video_type_name: str | None
    reference: str = Field(description="具体参考点")
    reason: str
    embed_url: str | None = Field(description="可直接放进 iframe 的官方播放器地址；null 时调用 /play 解析")
    download: Download | None
    insight: dict | None = Field(None, description="多模态创意指纹与风险软提示（仅 VIDEO_INSIGHT_MODE=assist 受控启用时返回）")


class Dimension(BaseModel):
    key: str = Field(description="type 类型定向（指定了 filters.types 或 keywords 时才有）/ category 同品类 / "
                                 "competitor 竞品 / emotion 情绪主题 / structure 结构形式 / award 获奖标杆")
    name: str
    what_to_learn: str = Field(description="这个维度参考什么")
    queries_zh: list[str]
    queries_en: list[str]
    pending: bool = Field(False, description="仅中间结果：该维度还在检索/打分")
    videos: list[Video]


class ReferencePlatform(BaseModel):
    name: str
    kind: str
    kind_name: str
    learn: str
    query: str
    search_url: str
    direct: bool = Field(description="true 时可调用 /reference-platforms/items 直接取作品")


class Run(BaseModel):
    run_id: str
    created_at: str
    external_id: str | None
    brief: str
    query: str | None = Field(None, description="文字检索的检索词；图片检索为 null")
    query_type: str | None = Field(None, description="brand / product；图片检索为 null")
    sources: list[str]
    product_image_url: str | None = Field(description="产品图限时链接；文字检索为 null")
    report_url: str = Field(description="Markdown 报告限时链接")
    product: dict = Field(description="产品画像：brand/name/category/appearance/selling_points/target_audience/tone/competitors")
    dimensions: list[Dimension]
    reference_platforms: list[ReferencePlatform]
    filters: dict = Field(description="本次使用的筛选条件")
    options: dict = Field(description="本次使用的检索参数：depth/target_count/per_query/top_per_dim/min_score/max_duration")
    stats: dict = Field(description="queries/raw/kept/seconds；target 目标数量、eligible 达标总数、filtered 各原因筛掉的条数")
    errors: list[str]
    edge_notes: list[dict] = Field(default_factory=list, description="边缘端（4090）回传的视频笔记：视频本体路径指针、媒体事实、镜头统计、分析结论；没有时为空")


class RunSummary(BaseModel):
    run_id: str
    created_at: str
    external_id: str | None
    brief: str
    query: str | None = None
    query_type: str | None = None
    product: str
    category: str
    kept: int
    product_image_url: str | None


class PlayInfo(BaseModel):
    kind: Literal["iframe", "video", "relay"] = Field(
        description="iframe：src 放进 <iframe>；video：src 放进 <video>；relay：需调用 POST /relay 由服务器中转")
    src: str | None


class PlatformItem(BaseModel):
    platform: str
    url: str
    title: str
    thumbnail: str
    duration: int | None = None
    media: Literal["video", "image"]


# ---------------- 序列化 ----------------
def _abs(request_base: str, path: str) -> str:
    return security.absolute(request_base, path)


def _file(base: str, run_id: str, rel: str) -> str:
    return _abs(base, security.signed_path(f"{run_id}/{rel}"))


def task_out(t: dict, base: str) -> dict:
    play = None
    if t["kind"] == "relay" and t.get("result", {}) and t["result"].get("src"):
        play = _abs(base, security.signed_path(t["result"]["src"].removeprefix("/runs/")))
    result_url = None
    if t["run_id"] and t["status"] == "done":
        path = f"/api/v1/runs/{t['run_id']}"
        if t["meta"].get("ads_id"):
            path = f"/api/v1/ads/searches/{t['meta']['ads_id']}"
        elif t["kind"] == "discover" or t["meta"].get("discover_id"):
            path = f"/api/v1/discover/{t['meta'].get('discover_id') or t['run_id']}"
        elif t["kind"] == "video-analysis":
            path += f"/video-analyses/{t['meta']['analysis_id']}"
        elif t["kind"] == "wxv":
            path = f"/api/v1/wxv/{t['run_id']}"
        result_url = _abs(base, path)
    return {
        "task_id": t["id"], "type": t["kind"], "status": STATUS[t["status"]], "title": t["title"],
        "queue_position": tasks.position(t), "progress": t["log"][-1] if t["log"] else "",
        "created_at": t["created"], "started_at": t["started"], "finished_at": t["finished"],
        "error": t["error"], "run_id": t["run_id"],
        "result_url": result_url,
        "play_url": play, "external_id": t["meta"].get("external_id"),
        "retry_of": t["meta"].get("retry_of"), "retried_by": t.get("retried_by"),
        "can_retry": t["status"] == "error" and not t.get("retried_by") and bool(t.get("retry")),
        "percent": t.get("pct") or (100 if t["status"] == "done" else 0), "stage": t.get("stage") or "",
        "partial_url": _abs(base, f"/api/v1/runs/{t['run_id']}/partial")
        if t["kind"] == "search" and t["run_id"] and t["status"] == "running" else None,
    }


def run_out(r: dict, base: str, include_fallback: bool = False) -> dict:
    rid = r["run_id"]
    run_dir = config.RUNS_DIR / rid
    dl, dl_canon = {}, {}
    for raw_d in r.get("downloads", []):
        cd = pipeline.check_download(run_dir, raw_d)
        dl[cd["url"]] = cd
        dl_canon.setdefault(searchers.canonical(cd["url"]), cd)

    v_insights = (r.get("video_insights") or {}) if config.VIDEO_INSIGHT_MODE == "assist" else {}

    def video(v):
        d = dl.get(v["url"]) or dl_canon.get(searchers.canonical(v["url"]))
        fb = bool(v.get("rank_fallback"))
        ins = v_insights.get(v["url"]) or v_insights.get(searchers.canonical(v["url"])) if v_insights else None
        return {**{k: v.get(k) for k in ("platform", "url", "title", "channel", "duration", "views",
                                          "thumbnail", "published", "is_ad", "reason")},
                "score": None if fb else (v.get("score") if v.get("score") is not None else 0),
                "rank_fallback": fb,
                "reference": v.get("reference", ""),
                "video_type": v.get("vtype"), "video_type_name": flt.TYPE_NAMES.get(v.get("vtype")),
                "embed_url": player.embed_url(v["url"]),
                "download": None if not d else {
                    "ok": d["ok"], "size_mb": d.get("size_mb", 0), "error": d.get("error"),
                    "file_url": _file(base, rid, d["file"]) if d.get("ok") and d.get("file") else None},
                "insight": ins}

    dimensions = []
    for g in r["groups"]:
        vids = g["videos"] if include_fallback else [v for v in g["videos"] if not v.get("rank_fallback")]
        dimensions.append({
            **{k: g.get(k) for k in ("key", "name", "what_to_learn")},
            "queries_zh": g.get("queries_zh", []), "queries_en": g.get("queries_en", []),
            "pending": bool(g.get("pending")),
            "videos": [video(v) for v in vids],
        })
    stats_out = dict(r.get("stats", {}))
    if not include_fallback and "kept" in stats_out:
        stats_out["kept"] = sum(len(d["videos"]) for d in dimensions)

    return {
        "run_id": rid, "created_at": r.get("created", ""), "external_id": r.get("external_id"),
        "brief": r.get("brief", ""), "query": r.get("query"), "query_type": r.get("query_type"),
        "sources": r.get("sources", []),
        "product_image_url": _file(base, rid, r.get("image", "product.jpg")) if r.get("image", "product.jpg") else None,
        "report_url": _file(base, rid, "report.md"),
        "product": r["analysis"].get("product", {}),
        "dimensions": dimensions,
        "reference_platforms": [{**{k: p.get(k, "") for k in ("name", "kind", "kind_name", "learn", "query")},
                                 "search_url": p["url"], "direct": "fetch" in next(
                                     (x for x in platforms.PLATFORMS if x["name"] == p["name"]), {})}
                                for p in r.get("platform_links", [])],
        "filters": flt.normalize(r.get("filters")), "options": r.get("options") or {},
        "stats": stats_out, "errors": r.get("errors", []),
        "edge_notes": edge.load(rid),
    }


def _base(request: Request) -> str:
    """站点根地址（不含 /api/v1）。反向代理/HTTPS 部署时请在 .env 设 PUBLIC_BASE_URL。"""
    return f"{request.url.scheme}://{request.url.netloc}/"


def _own_run(run_id: str, who: str) -> dict:
    try:
        r = pipeline.load(run_id)
    except (FileNotFoundError, ValueError):
        raise ApiError(404, "not_found", "检索结果不存在")
    if r.get("client") != who:
        raise ApiError(404, "not_found", "检索结果不存在")
    return r


def _check_callback(url: str | None):
    if url:
        try:
            security.check_public_url(url)
        except security.UnsafeURL as e:
            raise ApiError(400, "invalid_callback_url", str(e))


def _notifier(callback_url: str | None, base: str):
    """任务结束后 POST 回调，失败重试 3 次（间隔 5s/30s/120s）。"""
    if not callback_url:
        return None

    def send(t: dict):
        body = json.dumps({"event": "task.succeeded" if t["status"] == "done" else "task.failed",
                           "task": task_out(t, base)}, ensure_ascii=False).encode()

        def run():
            for delay in (0, 5, 30, 120):
                time.sleep(delay)
                ts = str(int(time.time()))
                headers = {"Content-Type": "application/json", "X-Webhook-Timestamp": ts,
                           "X-Webhook-Id": t["id"]}
                if security.webhook_secret():
                    headers["X-Webhook-Signature"] = security.sign_webhook(body, ts)
                try:
                    security.check_public_url(callback_url)
                    if requests.post(callback_url, data=body, headers=headers, timeout=10).status_code < 300:
                        return
                except Exception:
                    continue

        threading.Thread(target=run, daemon=True).start()

    return send


def _sources(keys: list[str] | None) -> tuple:
    if not keys:
        return pipeline.DEFAULT_SOURCES
    bad = [k for k in keys if k not in SOURCES]
    if bad:
        raise ApiError(400, "invalid_sources", f"未知渠道：{', '.join(bad)}，可用值见 GET /api/v1/sources")
    return tuple(keys)


def _launch(image: Path | None, p: SearchCreate | RerunCreate, brief: str, pfs: tuple, who: str, base: str,
            title: str, cleanup: bool, opts: dict | None = None, query: tuple[str, str] | None = None) -> dict:
    """image 与 query（(检索词, brand/product)）二选一。"""
    tid = _search_job({"image": str(image) if image else None, "query": query, "brief": brief, "platforms": list(pfs), "who": who,
                       "external_id": p.external_id, "callback_url": p.callback_url, "base": base,
                       "title": title, "cleanup": cleanup, "opts": opts or {}})
    return {"task_id": tid, "status": "queued", "status_url": _abs(base, f"/api/v1/tasks/{tid}")}


def _search_job(spec: dict) -> str:
    """提交与失败重试共用。上传的临时图只在成功后删除，失败时留着供重试。"""
    image, who, ext_id = Path(spec["image"]) if spec.get("image") else None, spec["who"], spec["external_id"]
    query, qtype = (spec.get("query") or (None, None))
    if image and not image.exists():
        raise tasks.RetryError(410, "原图已被清理，请重新创建检索")

    def work(progress):
        res = pipeline.run_search(str(image) if image else None, spec["brief"], tuple(spec["platforms"]), progress=progress,
                                  extra={"client": who, "external_id": ext_id}, query=query, query_type=qtype, **spec["opts"])
        if image and spec.get("cleanup"):
            image.unlink(missing_ok=True)
        if config.VIDEO_INSIGHT_API_V1:
            insight.enqueue_run_insights(res["run_id"], title=spec["title"], client=who)
        return res

    return tasks.submit("search", spec["title"], work,
                        {"client": who, "external_id": ext_id, "platforms": list(spec["platforms"])},
                        on_finish=_notifier(spec["callback_url"], spec["base"]),
                        retry={**spec, "handler": "api_search"})


def _download_job(spec: dict) -> str:
    def work(progress):
        latest = pipeline.load(spec["run_id"])
        pipeline.download_into(latest, pipeline.find_videos(latest, spec["urls"]), spec["max_height"], progress)
        return latest

    return tasks.submit("download", f"下载 {len(spec['urls'])} 条视频", work,
                        {"client": spec["who"], "run_id": spec["run_id"], "external_id": spec["external_id"]},
                        on_finish=_notifier(spec["callback_url"], spec["base"]),
                        retry={**spec, "handler": "api_download"})


tasks.register_retry("api_search", _search_job)
tasks.register_retry("api_download", _download_job)


def _save_upload(data: bytes, ext: str) -> Path:
    if len(data) > 15 * 1024 * 1024:
        raise ApiError(400, "image_too_large", "图片不能超过 15MB")
    UPLOADS.mkdir(parents=True, exist_ok=True)
    path = UPLOADS / f"{uuid.uuid4().hex}{ext}"
    path.write_bytes(data)
    return path


def _opts(p: SearchCreate) -> dict:
    return {"per_query": p.per_query, "depth": p.depth, "target_count": p.target_count, "max_duration": p.max_duration, "top_per_dim": p.top_per_dim,
            "min_score": p.min_score, "download_mode": p.download, "download_top": p.download_top,
            "max_height": p.max_height, "filters": p.filters.model_dump()}


# ---------------- 接口 ----------------
class VideoType(BaseModel):
    key: str
    name: str
    desc: str


@router.get("/video-types", response_model=list[VideoType], summary="视频类型列表（用于 filters.types）", tags=["基础"])
def list_video_types():
    return flt.type_list()


@router.get("/sources", response_model=list[Source], summary="检索渠道列表", tags=["基础"])
def list_sources():
    return [{"key": k, "name": v[2], "group": v[3], "languages": list(v[1]),
             "default": k in pipeline.DEFAULT_SOURCES} for k, v in SOURCES.items()]


@router.post("/searches", response_model=TaskCreated, status_code=202, tags=["检索"],
             summary="创建检索任务（JSON，图片用 URL 或 base64）")
def create_search(p: SearchCreate, request: Request, who: str = Depends(client)):
    query = (p.query or "").strip()
    if sum(map(bool, (p.image_url, p.image_base64, query))) != 1:
        raise ApiError(400, "invalid_image", "image_url、image_base64、query 必须且只能传一个")
    _check_callback(p.callback_url)
    pfs = _sources(p.sources)
    if query:  # 文字检索：品牌名 / 产品名，不需要产品图
        label = "品牌" if p.query_type == "brand" else "产品"
        return _launch(None, p, p.brief, pfs, who, _base(request), f"{label}：{query}"[:40], False, _opts(p),
                       query=(query, p.query_type))
    if p.image_url:
        try:
            data, ext = security.fetch_image(p.image_url)
        except security.UnsafeURL as e:
            raise ApiError(400, "invalid_image", str(e))
        except requests.RequestException as e:
            raise ApiError(400, "image_fetch_failed", f"图片下载失败：{e}"[:300])
    else:
        raw = p.image_base64.split(",", 1)[1] if p.image_base64.startswith("data:") else p.image_base64
        try:
            data = base64.b64decode(raw, validate=True)
        except (binascii.Error, ValueError):
            raise ApiError(400, "invalid_image", "image_base64 不是有效的 base64")
        ext = ".png" if data[:4] == b"\x89PNG" else ".webp" if data[8:12] == b"WEBP" else ".jpg"
        if ext == ".jpg" and data[:2] != b"\xff\xd8":
            raise ApiError(400, "invalid_image", "仅支持 jpg / png / webp")
    path = _save_upload(data, ext)
    return _launch(path, p, p.brief, pfs, who, _base(request),
                   p.brief.strip()[:40] or "API 检索", True, _opts(p))


@router.post("/searches/upload", response_model=TaskCreated, status_code=202, tags=["检索"],
             summary="创建检索任务（multipart 上传图片）")
async def create_search_upload(request: Request, image: UploadFile = File(..., description="产品图 jpg/png/webp"),
                               brief: str = Form(""), sources: str = Form("", description="逗号分隔，不传则全部"),
                               per_query: int | None = Form(None), max_duration: int = Form(300),
                               depth: str = Form("standard"), target_count: int | None = Form(None),
                               top_per_dim: int = Form(10), min_score: int = Form(5),
                               download: str = Form("none"), download_top: int = Form(5),
                               max_height: int = Form(720), callback_url: str = Form(""),
                               filters: str = Form("", description="JSON 字符串，结构同 Filters"),
                               external_id: str = Form(""), who: str = Depends(client)):
    ext = Path(image.filename or "").suffix.lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        raise ApiError(400, "invalid_image", "仅支持 jpg / png / webp")
    try:
        p = SearchCreate(image_base64="-", brief=brief, sources=[s for s in sources.split(",") if s] or None,
                         per_query=per_query, max_duration=max_duration, depth=depth,
                         target_count=target_count, top_per_dim=top_per_dim,
                         min_score=min_score, download=download, download_top=download_top,
                         max_height=max_height, callback_url=callback_url or None,
                         external_id=external_id or None,
                         filters=Filters(**json.loads(filters)) if filters.strip() else Filters())
    except (ValueError, TypeError) as e:
        raise ApiError(422, "invalid_request", str(e)[:500])
    _check_callback(p.callback_url)
    pfs = _sources(p.sources)
    path = _save_upload(await image.read(), ext)
    return _launch(path, p, p.brief, pfs, who, _base(request),
                   p.brief.strip()[:40] or (image.filename or "API 检索"), True, _opts(p))


@router.get("/tasks/{task_id}", response_model=Task, tags=["任务"], summary="查询任务状态")
def get_task(task_id: str, request: Request, who: str = Depends(client)):
    t = tasks.get(task_id)
    if not t or t["meta"].get("client") != who:
        raise ApiError(404, "not_found", "任务不存在")
    return task_out(t, _base(request))


@router.post("/tasks/{task_id}/retry", response_model=TaskCreated, status_code=202, tags=["任务"],
             summary="重试失败的任务（参数与原任务相同，生成新任务）")
def retry_task(task_id: str, request: Request, who: str = Depends(client)):
    t = tasks.get(task_id)
    if not t or t["meta"].get("client") != who:
        raise ApiError(404, "not_found", "任务不存在")
    try:
        tid = tasks.retry(task_id)
    except tasks.RetryError as e:
        raise ApiError(e.status, {400: "not_retryable", 404: "not_found", 410: "image_gone"}.get(e.status, "error"), str(e))
    return {"task_id": tid, "status": "queued", "status_url": _abs(_base(request), f"/api/v1/tasks/{tid}")}


@router.get("/tasks", response_model=list[Task], tags=["任务"], summary="最近的任务（最新在前）")
def list_tasks(request: Request, limit: int = Query(20, ge=1, le=100), who: str = Depends(client)):
    base = _base(request)
    return [task_out(tasks.get(x["id"]), base) for x in tasks.recent(limit, client=who)]


@router.get("/runs/{run_id}", response_model=Run, tags=["结果"], summary="获取检索结果")
def get_run(run_id: str, request: Request,
            include_fallback: bool = Query(False, description="是否包含因 AI 评估失败而降级保留的未评分条目（true 时 score 可能为 null）"),
            who: str = Depends(client)):
    return run_out(_own_run(run_id, who), _base(request), include_fallback=include_fallback)


class PartialRun(BaseModel):
    complete: bool = Field(description="true 表示已检索完，请改用 GET /runs/{run_id} 取最终结果")
    percent: int
    stage: str
    searched: dict = Field(description="各来源已拿到的原始结果条数")
    run: Run | None = Field(description="中间结果；识别产品完成前为 null。打完分的维度先给出视频，"
                                        "最终结果还会跨维度去重，条目可能略有变化")


@router.get("/runs/{run_id}/partial", response_model=PartialRun, tags=["结果"],
            summary="检索进行中的中间结果（可提前渲染）")
def get_partial(run_id: str, request: Request,
                include_fallback: bool = Query(False, description="是否包含 AI 评估降级条目"),
                who: str = Depends(client)):
    try:
        done = pipeline.load(run_id)
    except (FileNotFoundError, ValueError):
        done = None
    if done:
        if done.get("client") != who:
            raise ApiError(404, "not_found", "检索结果不存在")
        return {"complete": True, "percent": 100, "stage": "完成", "searched": {},
                "run": run_out(done, _base(request), include_fallback=include_fallback)}
    r = pipeline.load_partial(run_id)
    if not r or r.get("client") != who:
        raise ApiError(404, "not_found", "检索结果不存在或已结束")
    pg = r.get("progress", {})
    return {"complete": False, "percent": pg.get("pct", 0), "stage": pg.get("stage", ""),
            "searched": r.get("searched", {}),
            "run": run_out(r, _base(request), include_fallback=include_fallback) if r.get("analysis") else None}


@router.get("/runs", response_model=list[RunSummary], tags=["结果"], summary="历史检索（最新在前）")
def list_runs(request: Request, limit: int = Query(20, ge=1, le=200), who: str = Depends(client)):
    base, out = _base(request), []
    for f in sorted(config.RUNS_DIR.glob("*/result.json"), reverse=True):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if r.get("client") != who:
            continue
        p = r.get("analysis", {}).get("product", {})
        out.append({"run_id": r["run_id"], "created_at": r.get("created", ""),
                    "external_id": r.get("external_id"), "brief": r.get("brief", ""),
                    "query": r.get("query"), "query_type": r.get("query_type"),
                    "product": p.get("name", ""), "category": p.get("category", ""),
                    "kept": sum(1 for g in r.get("groups", []) for v in g.get("videos", []) if not v.get("rank_fallback")),
                    "product_image_url": _file(base, r["run_id"], r.get("image", "product.jpg"))
                    if r.get("image", "product.jpg") else None})
        if len(out) >= limit:
            break
    return out


@router.post("/runs/{run_id}/rerun", response_model=TaskCreated, status_code=202, tags=["检索"],
             summary="用同一张产品图重新检索（可换渠道/简报）")
def rerun(run_id: str, p: RerunCreate, request: Request, who: str = Depends(client)):
    old = _own_run(run_id, who)
    _check_callback(p.callback_url)
    brief = old.get("brief", "") if p.brief is None else p.brief
    text = pipeline.run_query(run_id)
    image = None if text else pipeline.run_image(run_id)
    if p.external_id is None:
        p.external_id = old.get("external_id")
    title = "重新检索：" + (old["analysis"].get("product", {}).get("name") or run_id)[:30]
    f = p.filters.model_dump() if p.filters else old.get("filters")
    o = old.get("options") or {}
    target = o.get("target_count") if p.target_count is None else (p.target_count or None)
    opts = {"filters": f, "depth": p.depth or o.get("depth") or "standard", "target_count": target,
            "min_score": o.get("min_score", 5), "max_duration": o.get("max_duration", 300)}
    return _launch(image, p, brief, _sources(p.sources), who, _base(request), title, False, opts, query=text)


@router.post("/runs/{run_id}/downloads", response_model=TaskCreated, status_code=202, tags=["下载"],
             summary="下载结果中的视频（mp4，H.264/AAC）")
def create_download(run_id: str, p: DownloadCreate, request: Request, who: str = Depends(client)):
    r = _own_run(run_id, who)
    _check_callback(p.callback_url)
    if p.urls:
        vids = pipeline.find_videos(r, p.urls)
    elif p.top:
        vids = sorted((v for g in r["groups"] for v in g["videos"] if not v.get("rank_fallback")),
                      key=pipeline.score_of, reverse=True)[:p.top]
    else:
        raise ApiError(400, "invalid_request", "urls 与 top 至少传一个")
    if not vids:
        raise ApiError(400, "invalid_request", "没有匹配到结果中的视频")
    base = _base(request)
    tid = _download_job({"run_id": run_id, "urls": [v["url"] for v in vids], "max_height": p.max_height,
                         "who": who, "external_id": r.get("external_id"), "callback_url": p.callback_url,
                         "base": base})
    return {"task_id": tid, "status": "queued", "status_url": _abs(base, f"/api/v1/tasks/{tid}")}


class EdgeNote(BaseModel):
    url: str = Field(max_length=4096, description="视频原始链接（与检索结果里的 url 一致）")
    status: Literal["ok", "failed", "skipped"] = "ok"
    reason: str | None = Field(None, max_length=500, description="failed / skipped 的原因")
    path: str | None = Field(None, max_length=500, description="视频在边缘端的路径（指针，不是文件）")
    sha256: str | None = Field(None, max_length=64)
    size_mb: float | None = None
    media: dict | None = Field(None, description="媒体事实：时长、分辨率、帧率、编码、有无音轨…")
    shots: dict | None = Field(None, description="镜头统计：数量、平均时长、切点秒数")
    summary: str | None = Field(None, max_length=4000, description="边缘端做完的分析结论（文字）")


class EdgeNotesCreate(BaseModel):
    host: str = Field("gpu4090", max_length=64, description="回传笔记的边缘端名称")
    items: list[EdgeNote] = Field(min_length=1, max_length=50)


@router.post("/runs/{run_id}/edge-notes", tags=["边缘回传"],
             summary="边缘端回传视频笔记（只收结论与指针，不收视频字节；同一 url 再传会覆盖）")
def post_edge_notes(run_id: str, p: EdgeNotesCreate, who: str = Depends(client)):
    _own_run(run_id, who)
    try:
        items = edge.merge(run_id, [i.model_dump(exclude_none=True) for i in p.items], p.host)
    except ValueError as e:
        raise ApiError(413, "too_large", str(e))
    return {"run_id": run_id, "count": len(items)}


@router.get("/runs/{run_id}/edge-notes", tags=["边缘回传"], summary="读取边缘端回传的视频笔记")
def get_edge_notes(run_id: str, who: str = Depends(client)):
    _own_run(run_id, who)
    return {"run_id": run_id, "items": edge.load(run_id)}


class LibraryVideo(BaseModel):
    platform: str
    url: str
    title: str
    channel: str | None
    duration: int | None
    views: int | None
    thumbnail: str | None
    score: float
    is_ad: bool | None
    video_type: str | None
    video_type_name: str | None
    reference: str | None
    embed_url: str | None
    dimension: str = Field(description="当初被检索到时所属的参考维度名称，如“同品类”“竞品”")
    brand: str | None = Field(description="当初检索的品牌")
    category: str | None = Field(description="当初检索的品类")
    found_at: str = Field(description="首次被检索到的时间")


class LibraryResult(BaseModel):
    total: int
    items: list[LibraryVideo]


@router.get("/library", response_model=LibraryResult, tags=["结果"],
            summary="在已有视频库里检索（历次检索找到的全部参考视频，立即返回，不产生新检索）")
def library(q: str = Query(min_length=1, max_length=100, description="关键词，如品牌名或产品名；空格分隔多个词时须全部命中"),
            min_score: float = Query(5, ge=0, le=10), limit: int = Query(60, ge=1, le=200),
            types: str = Query("", description="视频类型 key，逗号分隔，见 GET /video-types")):
    """匹配标题、参考点、频道，以及当初检索的品牌 / 产品 / 品类。同一视频只返回一条（分数最高的）。
    视频库是各调用方共享的公开视频索引；不返回别的调用方的检索 ID 和简报。"""
    r = stats.search_videos(q=q, min_score=min_score, dedupe=True, sort="score", limit=limit, vtype=types)
    return {"total": r["total"], "items": [{
        **{k: v.get(k) for k in ("platform", "url", "title", "channel", "duration", "views", "thumbnail",
                                  "is_ad", "reference", "brand", "category")},
        "score": v.get("score") or 0, "video_type": v.get("vtype"), "video_type_name": v.get("vtype_name"),
        "embed_url": player.embed_url(v["url"]), "dimension": v.get("dim_name") or "", "found_at": v.get("created") or "",
    } for v in r["items"]]}


@router.get("/play", response_model=PlayInfo, tags=["播放"], summary="解析视频的站内播放方式")
def play(request: Request, url: str = Query(description="视频页面地址")):
    try:
        security.check_public_url(url)
    except security.UnsafeURL as e:
        raise ApiError(400, "invalid_url", str(e))
    r = player.resolve(url)
    if r["kind"] == "video" and r["src"].startswith("/runs/"):
        r["src"] = _abs(_base(request), security.signed_path(unquote(r["src"].removeprefix("/runs/"))))
    return r


@router.post("/relay", response_model=TaskCreated, status_code=202, tags=["播放"],
             summary="服务器中转：下载 480p 缓存后给出可播放地址（任务完成后看 play_url）")
def relay(p: RelayCreate, request: Request, who: str = Depends(client)):
    try:
        security.check_public_url(p.url)
    except security.UnsafeURL as e:
        raise ApiError(400, "invalid_url", str(e))
    tid = tasks.submit("relay", "中转播放", lambda progress: player.relay(p.url, progress), {"client": who})
    return {"task_id": tid, "status": "queued", "status_url": _abs(_base(request), f"/api/v1/tasks/{tid}")}


# ---------------- 微信视频号（经 4090 收件箱服务） ----------------
class WxvCreate(BaseModel):
    text: str = Field(description="视频号分享链接（https://weixin.qq.com/sph/…）或整段分享文案；一次最多 3 条")
    note: str = Field("", description="备注；POST /wxv/find 能搜到")
    callback_url: str | None = Field(None, description="任务完成后回调（可选）")


class WxvFind(BaseModel):
    q: str = Field(description="关键词；空格分隔多个词时须全部命中")
    n: int = Field(20, ge=1, le=100, description="返回条数")


class WxvFetch(BaseModel):
    id: str = Field(description="已入库视频号 id，形如 wx_xxxx（见 POST /wxv/find）")
    callback_url: str | None = Field(None, description="任务完成后回调（可选）")


def _wxv_manifest(out: Path, run_id: str, who: str, source: dict, r: dict, items: list) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "manifest.json").write_text(json.dumps({
        "run_id": run_id, "client": who, "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "status": r.get("status"), "source": source, "items": items,
    }, ensure_ascii=False, indent=1), encoding="utf-8")


def _wxv_job(spec: dict) -> str:
    def work(progress):
        run_id = "wxv-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
        progress.update(5, "请求 4090", run_id=run_id)
        if spec["op"] == "add":
            r = inbox.wxv_add(spec["text"], spec["note"], progress=progress)
        else:
            r = inbox.wxv_fetch(spec["item_id"], progress=progress)
        progress.update(75, "取回文件")
        out = config.RUNS_DIR / run_id
        items = inbox.save_files(r, out)
        _wxv_manifest(out, run_id, spec["who"], spec["source"], r, items)
        return {"run_id": run_id}

    return tasks.submit("wxv", spec["title"], work,
                        {"client": spec["who"], "external_id": None},
                        on_finish=_notifier(spec["callback_url"], spec["base"]))


@router.post("/wxv", response_model=TaskCreated, status_code=202, tags=["视频号"],
             summary="让 4090 下载一条微信视频号（异步，约 3–4 分钟）")
def wxv_download(p: WxvCreate, request: Request, who: str = Depends(client)):
    """视频号没有公开网页，本服务不自己解析，而是转发给公司 4090 的收件箱服务下载，
    再把 mp4 / 封面 / 12 帧拼图取回本服务的结果目录。全公司每天最多 40 条。
    完成后 result_url（结果清单）给出每个文件的限时签名链接。
    只想找回以前下过的，用 POST /wxv/find + POST /wxv/fetch，不要重复下载。"""
    if not inbox.available():
        raise ApiError(503, "wxv_unavailable", "服务端未配置 INBOX_KEY")
    text = (p.text or "").strip()
    if not text:
        raise ApiError(400, "invalid_request", "text 不能为空")
    _check_callback(p.callback_url)
    base = _base(request)
    tid = _wxv_job({"op": "add", "text": text, "note": p.note, "who": who, "callback_url": p.callback_url,
                    "base": base, "source": {"op": "wxv_add", "text": text, "note": p.note},
                    "title": "视频号下载：" + text[:30]})
    return {"task_id": tid, "status": "queued", "status_url": _abs(base, f"/api/v1/tasks/{tid}")}


@router.post("/wxv/fetch", response_model=TaskCreated, status_code=202, tags=["视频号"],
             summary="取回一条已入库的视频号（异步）")
def wxv_fetch(p: WxvFetch, request: Request, who: str = Depends(client)):
    if not inbox.available():
        raise ApiError(503, "wxv_unavailable", "服务端未配置 INBOX_KEY")
    _check_callback(p.callback_url)
    base = _base(request)
    item_id = p.id.strip()
    tid = _wxv_job({"op": "fetch", "item_id": item_id, "who": who, "callback_url": p.callback_url,
                    "base": base, "source": {"op": "wxv_fetch", "id": item_id},
                    "title": "取回视频号：" + item_id[:30]})
    return {"task_id": tid, "status": "queued", "status_url": _abs(base, f"/api/v1/tasks/{tid}")}


@router.post("/wxv/find", tags=["视频号"], summary="搜 4090 已入库的视频号（同步，几秒）")
def wxv_find_endpoint(p: WxvFind, who: str = Depends(client)):
    if not inbox.available():
        raise ApiError(503, "wxv_unavailable", "服务端未配置 INBOX_KEY")
    try:
        return inbox.wxv_find(p.q, p.n)
    except inbox.InboxError as e:
        raise ApiError(502, e.code, e.message)


@router.get("/wxv/status", tags=["视频号"], summary="收件箱服务是否在线、凭证到期日")
def wxv_status():
    if not inbox.available():
        raise ApiError(503, "wxv_unavailable", "服务端未配置 INBOX_KEY")
    try:
        return inbox.status()
    except inbox.InboxError as e:
        raise ApiError(502, e.code, e.message)


@router.get("/wxv/{run_id}", tags=["视频号"], summary="视频号下载结果清单")
def wxv_result(run_id: str, request: Request, who: str = Depends(client)):
    p = config.RUNS_DIR / run_id / "manifest.json"
    if not run_id.startswith("wxv-") or not p.is_file():
        raise ApiError(404, "not_found", "结果不存在")
    m = json.loads(p.read_text(encoding="utf-8"))
    if m.get("client") != who:
        raise ApiError(404, "not_found", "结果不存在")
    base = _base(request)
    return {**{k: m.get(k) for k in ("run_id", "created", "status", "source")},
            "items": [{**it, "files": {k: _file(base, run_id, v) for k, v in (it.get("local") or {}).items()}}
                      for it in m.get("items", [])]}


@router.post("/resolve", response_model=ResolvedVideo, tags=["解析"],
             summary="把一条作品链接解析成元数据 + 可播放地址（同步返回，抖音约 10 秒）")
def resolve_link(p: ResolveCreate, request: Request):
    """支持抖音、小红书、B站、YouTube、TikTok 及各自短链。视频号没有公开网页，不支持。
    大陆机房访问 B站网页会被 412 风控，和 YouTube/TikTok 一样走 PROXY_URL 出口。"""
    try:
        info = resolve.resolve_cached(p.url)
    except resolve.ResolveBusy as e:
        raise ApiError(503, "busy", str(e))
    except resolve.ResolveError as e:
        raise ApiError(400, "resolve_failed", str(e))
    base = _base(request)
    # 拿不到音视频齐全直链的平台要 yt-dlp 合并，首播会等一两分钟；
    # 解析一返回就在后台先拉好，人点播放时通常已就绪
    threading.Thread(target=resolve.prewarm, args=(info,), daemon=True).start()
    return {
        "direct": _direct_info(info) if p.direct else None,
        **{k: info.get(k) for k in ("platform", "platform_name", "video_id", "title", "author", "duration",
                                    "cover", "page_url", "max_height", "desc", "like", "collect", "comment",
                                    "view_count", "like_count", "comment_count", "repost_count",
                                    "channel", "timestamp", "upload_date")},
        "embed_url": player.embed_url(info["page_url"]),
        "stream_url": _abs(base, "/api/v1/resolve/stream?url=" + quote(info["page_url"], safe="")
                           + "&" + security.sign_value(info["page_url"], TTL_STREAM)),
    }


def _direct_info(info: dict) -> dict | None:
    """CDN 直链给边缘端直连下载用；YouTube / TikTok 的直链绑定解析时的出口 IP，换机器用不了，不给。"""
    if info.get("platform") in ("youtube", "tiktok"):
        return None
    d = info.get("dash") or {}
    return {"video_url": d.get("video") or info["video_url"], "audio_url": d.get("audio"),
            "headers": d.get("headers") or info.get("headers") or {}, "muxed": bool(info.get("muxed", True))}


# 播放链接要能直接放进 <video src>（浏览器不带请求头），所以不走 API Key，改签名校验
pub = APIRouter()


@pub.get("/resolve/stream", tags=["解析"], summary="代理播放：把解析到的视频以字节流转发（支持 Range）")
def resolve_stream(url: str = Query(description="作品链接，或 POST /resolve 返回的 page_url"),
                   exp: int = Query(description="签名过期时间（POST /resolve 返回的 stream_url 里已带）"),
                   sig: str = Query(description="签名"),
                   range: str | None = Header(None)):
    """免登录，凭签名访问。直链能播就直接转发；TikTok 这类会对裸请求返回 403 的，
    先用 yt-dlp 落一份 720p 缓存再发。"""
    if not security.verify_value(url, exp, sig):
        raise ApiError(403, "forbidden", "播放链接无效或已过期，重新调用 POST /resolve")
    try:
        info = resolve.resolve_cached(url)
    except resolve.ResolveBusy as e:
        raise ApiError(503, "busy", str(e))
    except resolve.ResolveError as e:
        raise ApiError(400, "resolve_failed", str(e))
    up = resolve.open_upstream(info, range) if info.get("muxed", True) else None
    if up is None:
        try:
            path = resolve.cache_local(info)
        except resolve.ResolveError as e:
            raise ApiError(502, "stream_failed", str(e))
        return FileResponse(path, media_type="video/mp4")
    headers = {k: up.headers[k] for k in ("Content-Length", "Content-Range", "Accept-Ranges", "Content-Type")
               if k in up.headers}
    headers["X-Accel-Buffering"] = "no"
    return StreamingResponse(up.iter_content(1 << 18), status_code=up.status_code, headers=headers,
                             media_type=up.headers.get("Content-Type", "video/mp4"),
                             background=BackgroundTask(up.close))


@router.get("/reference-platforms/items", response_model=list[PlatformItem], tags=["参考平台"],
            summary="直接抓取某个参考平台的作品（direct=true 的平台）")
def platform_items(name: str = Query(description="reference_platforms[].name"),
                   q: str = Query(description="关键词，一般用 reference_platforms[].query")):
    try:
        items = platforms.fetch_items(name, q)
    except StopIteration:
        raise ApiError(404, "not_found", "该平台不支持直接抓取，请使用 search_url")
    except config.BrowserBusyError as e:
        raise ApiError(503, "busy", f"服务器无头浏览器繁忙，请稍后重试：{e}"[:300])
    except Exception as e:
        raise ApiError(502, "upstream_error", f"抓取失败：{e}"[:300])
    return [{**{k: it.get(k) for k in ("platform", "url", "title", "thumbnail", "duration")},
             "media": it.get("media", "video")} for it in items]


# ---------------- 视频局部分析与生成 ----------------
class VideoAnalysisCreate(BaseModel):
    url: str = Field(min_length=1, max_length=4096, description="本次检索中已下载的视频原始链接")
    max_windows: int = Field(12, ge=1, le=12, description="局部分析窗口预算")


class TransitionCreate(BaseModel):
    window_id: str = Field(pattern=r"^w[0-9]{3}$")


class VideoGenerationCreate(BaseModel):
    event_ids: list[str] = Field(min_length=1, max_length=12)
    route: Literal["h3", "fast", "normal"] = "h3"
    queue_reference: str | None = Field(None, pattern=r"^[A-Za-z0-9_-]{1,128}$")
    take: str = Field("", max_length=64, description="同一方案需要另一个样本时指定不同的样本编号")


def _provider_key(header, env, name):
    key = header or os.getenv(env) or ""
    if not key:
        raise ApiError(503, "provider_not_configured", f"缺少 {name} 供应商凭据")
    return key


def _video_result(run_id, analysis_id):
    try:
        folder = video_work.analysis_dir(run_id, analysis_id)
    except ValueError as exc:
        raise ApiError(404, "not_found", str(exc)) from None
    result = read_video_json(folder / "temporal/result.json")
    if result is None:
        raise ApiError(404, "not_found", "分析结果尚未生成，请查看任务状态")
    return folder, result


@router.post("/runs/{run_id}/video-analyses", response_model=TaskCreated, status_code=202,
             tags=["视频分析"], summary="分析本次检索中已下载的视频")
def create_video_analysis(run_id: str, p: VideoAnalysisCreate, request: Request, who: str = Depends(client),
                          ark_key: str | None = Header(None, alias="X-Ark-API-Key")):
    run = _own_run(run_id, who)
    try:
        source = video_work.downloaded_video(run, p.url)
    except FileNotFoundError as exc:
        raise ApiError(404, "video_not_downloaded", str(exc)) from None
    key = _provider_key(ark_key, "ARK_API_KEY", "Ark")
    identity = uuid.uuid4().hex
    folder = video_work.analysis_dir(run_id, identity)

    def analyze(progress):
        result = video_work.analyze_video(source, folder, key, p.max_windows, progress)
        if not result["windows"]:
            errors = result["errors"]
            raise RuntimeError(errors[0]["error"] if errors else "未得到可用的局部分析结果")
        return {"run_id": run_id}

    tid = tasks.submit("video-analysis", "视频局部分析", analyze,
                       meta={"client": who, "run_id": run_id, "analysis_id": identity})
    return {"task_id": tid, "status": "queued",
            "status_url": _abs(_base(request), f"/api/v1/tasks/{tid}")}


@router.get("/runs/{run_id}/video-analyses/{analysis_id}", tags=["视频分析"],
            summary="读取局部分析与证据帧")
def get_video_analysis(run_id: str, analysis_id: str, request: Request, who: str = Depends(client)):
    _own_run(run_id, who)
    folder, result = _video_result(run_id, analysis_id)
    base = _base(request)

    def media_url(path):
        rel = Path(path).resolve().relative_to(folder.resolve()).as_posix()
        return _file(base, run_id, f"video-analyses/{analysis_id}/{rel}")

    def frame_out(frame):
        return {**{k: v for k, v in frame.items() if k != "file"}, "url": media_url(frame["file"])}

    windows = []
    for window in result["windows"]:
        evidence = read_video_json(window["evidence_manifest"])
        frames = {frame["id"]: frame for frame in evidence["frames"]}
        windows.append({
            "window": window["window"],
            "events": [{**event, "evidence": [frame_out(frame) for frame in event["evidence"]]}
                       for event in window["events"]],
            "change_pairs": [{"before": frame_out(frames[pair["before"]]),
                              "after": frame_out(frames[pair["after"]]), "source_scan": pair["source_scan"]}
                             for pair in window["change_pairs"]],
            "frame_sheets": [media_url(path) for path in evidence["sheets"]],
            "withheld_count": len(window["withheld"]),
        })
    observed = [{**event, "evidence": [frame_out(frame) for frame in event["evidence"]]}
                for event in transitions.events(folder)]
    return {"analysis_id": analysis_id, "complete": result["complete"], "parallelism": result["parallelism"],
            "windows": windows, "transition_events": observed,
            "errors": result["errors"], "limitations": result["limitations"]}


@router.post("/runs/{run_id}/video-analyses/{analysis_id}/transitions", response_model=TaskCreated,
             status_code=202, tags=["视频分析"], summary="按相邻前后帧逐次提取变化和动作衔接")
def refine_video_transitions(run_id: str, analysis_id: str, p: TransitionCreate, request: Request,
                             who: str = Depends(client),
                             ark_key: str | None = Header(None, alias="X-Ark-API-Key")):
    _own_run(run_id, who)
    folder, result = _video_result(run_id, analysis_id)
    window = next((w for w in result["windows"] if w["window"]["id"] == p.window_id), None)
    if not window or not window.get("change_pairs"):
        raise ApiError(404, "no_change_pairs", "此窗口没有已提取的相邻变化帧")
    key = _provider_key(ark_key, "ARK_API_KEY", "Ark")

    def refine(progress):
        progress(f"逐对核查变化帧，窗口 {p.window_id}")
        transitions.refine(folder, p.window_id, MotionProvider(video_work.MotionSettings(key)))
        return {"run_id": run_id}

    tid = tasks.submit("video-analysis", "逐帧变化提取", refine,
                       meta={"client": who, "run_id": run_id, "analysis_id": analysis_id})
    return {"task_id": tid, "status": "queued",
            "status_url": _abs(_base(request), f"/api/v1/tasks/{tid}")}


@router.get("/generation/preflight", tags=["视频生成"], summary="查看生成通道的健康状态与可见队列")
def video_generation_preflight(route: Literal["h3", "fast", "normal"] = "h3",
                               queue_reference: str | None = Query(None, pattern=r"^[A-Za-z0-9_-]{1,128}$"),
                               centre_key: str | None = Header(None, alias="X-AICentre-API-Key")):
    key = _provider_key(centre_key, "AICENTRE_API_KEY", "AI Centre")
    return video_generation.preflight(key, route, queue_reference=queue_reference)


@router.post("/runs/{run_id}/video-analyses/{analysis_id}/generations", tags=["视频生成"],
             summary="从通过校验的事件提交纯文字生成，发送前查询队列")
def create_video_generation(run_id: str, analysis_id: str, p: VideoGenerationCreate, who: str = Depends(client),
                            centre_key: str | None = Header(None, alias="X-AICentre-API-Key")):
    _own_run(run_id, who)
    folder, result = _video_result(run_id, analysis_id)
    key = _provider_key(centre_key, "AICENTRE_API_KEY", "AI Centre")
    try:
        prompt = video_generation.make_prompt({**result, "transition_events": transitions.events(folder)}, p.event_ids)
    except ValueError as exc:
        raise ApiError(400, "invalid_generation_events", str(exc)) from None
    receipt = video_generation.submit(folder / "generations", key, p.route, prompt, p.queue_reference, p.take)
    return JSONResponse(receipt, status_code=409 if receipt["status"] == "deferred" else 200)


@router.get("/runs/{run_id}/video-analyses/{analysis_id}/generations/{generation_id}", tags=["视频生成"],
            summary="查询已提交的生成任务")
def get_video_generation(run_id: str, analysis_id: str, generation_id: str, who: str = Depends(client),
                         centre_key: str | None = Header(None, alias="X-AICentre-API-Key")):
    _own_run(run_id, who)
    folder, _ = _video_result(run_id, analysis_id)
    if not re.fullmatch(r"[0-9a-f]{32}", generation_id):
        raise ApiError(404, "not_found", "生成记录不存在")
    key = _provider_key(centre_key, "AICENTRE_API_KEY", "AI Centre")
    record = video_generation.refresh(folder / "generations", key, generation_id)
    if not record:
        raise ApiError(404, "not_found", "生成记录不存在")
    return record


# ---------------- 网页内容检索（WebGrab）----------------
class PageReadRequest(BaseModel):
    urls: list[str] = Field(..., min_length=1, max_length=20, description="目标网页地址，最多 20 个")
    refresh: bool = Field(False, description="true 时跳过 WebGrab 的 30 分钟缓存")


class PageResult(BaseModel):
    url: str
    ok: bool
    via: str | None = Field(None, description="实际抓取通道：http / tavily / chrome / api")
    chars: int | None = Field(None, description="正文字符数")
    ms: int | None = None
    text: str | None = Field(None, description="正文纯文本，ok=false 时为空")
    error: str | None = Field(None, description="ok=false 时的失败原因")


class PageReadResponse(BaseModel):
    results: list[PageResult]


class PageSearchRequest(BaseModel):
    query: str = Field(..., min_length=1, pattern=r"\S", description="检索词，不能为空")
    n: int = Field(10, ge=1, le=20, description="返回条数（不传 sites 时生效）")
    raw: bool | None = Field(None, description="是否返回每条网页的正文。不传：全网检索默认 true，指定 sites 时默认 false（几十个站一起搜时带全文会很慢）")
    sites: list[str] | None = Field(None, max_length=30, description=(
        "要定向检索的站点，可填站点 key（见 GET /pages/sites）、中文名或域名，`\"all\"` 表示登记的全部 24 站。"
        "每个站各做一次 site: 定向检索。"
        "**不传时走默认组合检索**：8 个核心站定向 + 一次通用全网——"
        "定向保证覆盖主流平台（B站/抖音/小红书/知乎/YouTube/Reddit/X/公众号），"
        "通用那一次用来捞素材、灵感、行业通稿这类散落在任意站点的内容。"
        "只想要其中一种时：传 sites 就只做定向；想只做通用请传 sites=[\"web\"]"))
    per_site: int = Field(5, ge=1, le=10, description="指定 sites 时每个站取几条")


class PageSearchItem(BaseModel):
    title: str = ""
    url: str = ""
    content: str = Field("", description="摘要")
    raw_content: str | None = Field(None, description="正文，raw=true 时有值；抓到登录/风控页时为 null")
    site: str | None = Field(None, description="来自哪个登记站点（定向检索时才有值）")
    site_name: str | None = None
    source: str | None = Field(None, description=(
        "这条结果来自哪种检索：`site`=核心站定向（来自上面列举的平台）；"
        "`web`=通用全网检索（不限站点，多为素材/通稿/散落内容）"))


class PageSiteResult(BaseModel):
    site: str
    name: str
    count: int = Field(..., description="该站返回几条")
    ok: bool = Field(..., description="该站检索是否成功；false 时看 error")
    ms: int
    error: str | None = None
    raw_count: int | None = Field(None, description=(
        "上游（Tavily）返回的原始条数。与 count 不等说明返回的都是站外结果——上游会无视 site: 约束"))
    provider: str | None = Field(None, description="该站结果实际由哪家检索服务提供：bocha / tavily")
    error_class: str | None = Field(None, description=(
        "失败分型，便于区分责任方：empty_result=上游真返回 0 条；dropped_by_filter=上游有结果但全被域名过滤丢弃（原因未判）；"
        "never_arrived=请求没到 WebGrab；timeout=预算内没返回；upstream_fail=到了但上游失败；"
        "config_error=配置问题；invalid=其它 4xx。正常为 null"))


class PageSearchResponse(BaseModel):
    query: str
    count: int
    results: list[PageSearchItem]
    by_site: list[PageSiteResult] | None = Field(None, description="指定 sites 时逐站的结果统计")


class PageSite(BaseModel):
    key: str
    name: str
    group: str
    domains: list[str]
    search: str = Field("ok", description="站内定向搜索：ok")
    read: str = Field(..., description="读正文：ok 能读 / partial 部分页面能读 / no 读不到")
    via: str | None = Field(None, description="读正文走的通道：http / tavily / chrome / api")
    note: str | None = None


class PageCapability(BaseModel):
    site: str
    ok: bool
    via: str | None = None
    note: str | None = None


class PageSources(BaseModel):
    enabled: bool = Field(..., description="服务端是否配置了 WebGrab")
    base: str
    capabilities: list[PageCapability]


@router.get("/pages/sources", response_model=PageSources, tags=["网页内容"],
            summary="网页检索能力：哪些站点能读、走什么通道")
def page_sources():
    return {"enabled": webgrab.enabled(), "base": webgrab.BASE,
            "capabilities": webgrab.CAPABILITIES}


@router.post("/pages/read", response_model=PageReadResponse, tags=["网页内容"],
             summary="取网页正文（批量，最多 20 条，单条失败不影响其他条）")
def pages_read(p: PageReadRequest):
    if not webgrab.enabled():
        raise ApiError(503, "webgrab_disabled", "服务端未配置 WEBGRAB_TOKEN")
    try:
        return {"results": webgrab.read_many(p.urls, p.refresh)}
    except webgrab.WebGrabError as e:
        raise ApiError(502, e.code, e.message)


@router.get("/pages/read", response_model=PageResult, tags=["网页内容"], summary="取单个网页正文")
def page_read(url: str = Query(..., description="目标网页地址"),
              refresh: bool = Query(False, description="跳过缓存")):
    if not webgrab.enabled():
        raise ApiError(503, "webgrab_disabled", "服务端未配置 WEBGRAB_TOKEN")
    try:
        r = webgrab.read(url, refresh)
    except webgrab.WebGrabError as e:
        code = 502 if e.code == "page_unavailable" else 400
        raise ApiError(code, e.code, e.message)
    return r


@router.get("/youtube/trending", tags=["YouTube"],
            summary="某国家/地区的热门视频榜（chart=mostPopular，1 配额单位）")
def youtube_trending_endpoint(
        region: str = Query("US", min_length=2, max_length=2,
                            description="ISO 3166-1 两位国家码，如 US / KR / JP / GB"),
        limit: int = Query(25, ge=1, le=50, description="返回条数"),
        category: str = Query("", description="可选：YouTube 视频分类 id（如 10=音乐、24=娱乐）")):
    """查“某国爆款”应优先用这个：videos.list 每次只花 1 单位，
    而 search.list 一次要 100 单位。需要先配置 YOUTUBE_API_KEY。"""
    try:
        items = searchers.youtube_trending(region.upper(), limit, category)
    except RuntimeError as e:
        raise ApiError(503, "youtube_api_unavailable", str(e))
    except Exception as e:  # noqa: BLE001
        raise ApiError(502, "youtube_trending_failed", f"{type(e).__name__}: {str(e)[:200]}")
    return {"region": region.upper(), "count": len(items),
            "quota_cost": 1, "items": items}


@router.get("/youtube/search", tags=["YouTube"],
            summary="按国家检索 YouTube 视频，可按播放量排序（search.list，100 配额单位）")
def youtube_search_endpoint(
        q: str = Query(..., min_length=1, max_length=200, description="检索词"),
        region: str = Query("", max_length=2,
                            description="ISO 两位国家码；留空则不限制地区"),
        order: Literal["", "relevance", "date", "rating", "title", "videoCount", "viewCount"] = Query(
            "", description="排序方式：viewCount 按播放量（找爆款用这个）"),
        limit: int = Query(10, ge=1, le=50, description="返回条数")):
    """注意成本：每次 100 配额单位，一天 10000 单位 ≈ 100 次。
    只是想看某国热门榜，请用 /youtube/trending（1 单位）。"""
    if not config.YOUTUBE_API_KEY:
        raise ApiError(503, "youtube_api_unavailable", "服务端未配置 YOUTUBE_API_KEY")
    try:
        items = searchers.search_youtube(q, limit, region.upper(), order)
    except Exception as e:  # noqa: BLE001
        raise ApiError(502, "youtube_search_failed", f"{type(e).__name__}: {str(e)[:200]}")
    return {"query": q, "region": region.upper() or None, "order": order or "relevance",
            "count": len(items), "quota_cost": 100, "items": items}


@router.get("/pages/sites", response_model=list[PageSite], tags=["网页内容"],
            summary="全域搜索支持的站点（key、域名、读正文能力）")
def page_sites():
    return [{**s, "search": "ok"} for s in webgrab.SITES]


@router.post("/pages/search", response_model=PageSearchResponse, tags=["网页内容"],
             summary="全域搜索：核心站定向 + 通用全网（默认），或指定站点定向检索")
def pages_search(p: PageSearchRequest, request: Request, who: str = Depends(client)):
    if not webgrab.enabled():
        raise ApiError(503, "webgrab_disabled", "服务端未配置 WEBGRAB_TOKEN")
    t0 = time.time()
    by_site = None
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    try:
        if p.sites:
            if p.sites == ["web"]:  # 只要通用全网
                items = webgrab.search(p.query, p.n, True if p.raw is None else p.raw)
                for it in items:
                    it["source"] = "web"
            else:
                items, by_site = webgrab.search_sites(p.query, p.sites, p.per_site, bool(p.raw))
                for it in items:
                    it["source"] = "site"
        else:
            # 默认组合含 8 站定向，带全文会很慢；raw 不显式要求就不抓正文
            items, by_site = webgrab.search_default(p.query, p.per_site, p.n, bool(p.raw))
    except webgrab.WebGrabError as e:
        # 整批失败（如上游额度耗尽）时 by_site 挂在异常上，也必须落库——
        # 否则最该留痕的事故在埋点里反而看不见
        if getattr(e, "by_site", None):
            stats.log_page_search(who, ip, p.query, e.by_site, len(p.sites or []),
                                  int((time.time() - t0) * 1000))
        raise ApiError(400 if e.code == "invalid_sites" else 502, e.code, e.message)
    if by_site:
        stats.log_page_search(who, ip, p.query, by_site, len(p.sites or []),
                              int((time.time() - t0) * 1000))
    return {"query": p.query, "count": len(items), "by_site": by_site,
            "results": [{"title": it.get("title") or "", "url": it.get("url") or "",
                         "content": it.get("content") or "", "raw_content": it.get("raw_content"),
                         "site": it.get("site"), "site_name": it.get("site_name"),
                         "source": it.get("source")} for it in items]}


# ---------------- 子应用：独立的 OpenAPI 文档 ----------------

# ---------------- 视频发现（/discover） ----------------

class DiscoverCreate(BaseModel):
    accounts: list[str] = Field(default_factory=list, max_length=discover.MAX_ACCOUNTS,
                                description="账号：@handle 或频道 URL，TikTok / YouTube 通用")
    keywords: list[str] = Field(default_factory=list, max_length=discover.MAX_KEYWORDS,
                                description="关键词检索：TikTok 走网页搜索（受出口 IP 限流，详见文档）；YouTube 走官方搜索")
    platforms: list[Literal["tiktok", "youtube"]] = Field(default_factory=lambda: ["tiktok", "youtube"],
                                                          description="要检索的平台")
    per_source: int = Field(30, ge=1, le=discover.MAX_PER_SOURCE, description="每个账号/话题/关键词最多取几条")
    limit: int = Field(50, ge=1, le=discover.MAX_LIMIT, description="排序后最终返回条数")
    sort: Literal["views", "likes", "comments", "recent"] = Field("views", description="排序字段")
    min_views: int | None = Field(None, ge=0, description="只要播放量不低于此值的")
    region: str | None = Field(None, description=(
        "出口地区，逗号分隔。可选 sea(泰国) / eu(英国) / jp / kr / br / mx / au / ng(尼日利亚)，"
        "分组别名 eu_us、jp_kr、latam、africa、oceania、all。不传用平台默认出口"))
    download_top: int | None = Field(None, ge=1, le=100, description="填了就顺手下前 N 条（会多花时间）")
    max_height: int = Field(720, ge=240, le=2160, description="下载清晰度上限")
    callback_url: str | None = None


class DiscoverItem(BaseModel):
    platform: str = Field(description="TikTok / YouTube")
    id: str
    url: str
    title: str = ""
    author: str = ""
    duration: float | None = None
    timestamp: int | None = Field(None, description="发布时间（Unix 秒）")
    cover: str = ""
    view_count: int = 0
    like_count: int = 0
    comment_count: int = 0
    repost_count: int = 0
    region: str = Field("", description="这条从哪个地区出口检索到；为空表示平台默认出口")
    regions: list[str] = Field(default_factory=list, description="所有检索到它的地区")
    source: str = Field("", description="account / search")
    found_by: str = Field("", description="这条来自哪个账号/话题/关键词")
    downloaded: bool = False
    file_url: str | None = Field(None, description="已下载时的限时签名链接")
    download_error: str | None = None


class DiscoverResult(BaseModel):
    discover_id: str
    created: str
    count: int
    spec: dict
    items: list[DiscoverItem]
    errors: list[dict] = Field(default_factory=list, description="检索失败的来源")
    downloads: list[dict] = Field(default_factory=list)


class DiscoverDownloadCreate(BaseModel):
    top: int | None = Field(None, ge=1, le=100, description="下载排序后的前 N 条")
    urls: list[str] | None = Field(None, max_length=100, description="按 URL 下载指定条目")
    max_height: int = Field(720, ge=240, le=2160)


def _own_discover(discover_id: str, who: str) -> dict:
    try:
        rec = discover.load(discover_id)
    except (FileNotFoundError, ValueError):
        raise ApiError(404, "not_found", "发现结果不存在")
    if rec.get("client") != who:
        raise ApiError(404, "not_found", "发现结果不存在")
    return rec


def _discover_job(spec: dict) -> str:
    def work(progress):
        rec = discover.discover(spec, progress)
        if spec.get("download_top"):
            progress(f"下载前 {spec['download_top']} 条…")
            rec["downloads"] = downloader.download(rec["items"][:spec["download_top"]],
                                                   discover.videos_dir(rec["discover_id"]),
                                                   spec.get("max_height") or 720, progress)
            discover.save(rec)
        return {"run_id": rec["discover_id"]}

    return tasks.submit("discover", f"发现 {len(spec['accounts'])} 个账号 / {len(spec['keywords'])} 个关键词",
                        work, {"client": spec["who"], "discover_id": spec["discover_id"]},
                        on_finish=_notifier(spec["callback_url"], spec["base"]),
                        retry={**spec, "handler": "api_discover"})


def _discover_download_job(spec: dict) -> str:
    def work(progress):
        rec = discover.load(spec["discover_id"])
        res = downloader.download(spec["videos"], discover.videos_dir(rec["discover_id"]),
                                  spec["max_height"], progress)
        have = {d["url"]: d for d in rec.get("downloads") or []}
        have.update({d["url"]: d for d in res})
        rec["downloads"] = list(have.values())
        discover.save(rec)
        return {"run_id": rec["discover_id"]}

    return tasks.submit("download", f"下载 {len(spec['videos'])} 条视频", work,
                        {"client": spec["who"], "discover_id": spec["discover_id"]},
                        on_finish=_notifier(spec["callback_url"], spec["base"]),
                        retry={**spec, "handler": "api_discover_download"})


tasks.register_retry("api_discover", _discover_job)
tasks.register_retry("api_discover_download", _discover_download_job)


@router.post("/discover", response_model=TaskCreated, status_code=202, tags=["发现"],
             summary="按账号/话题/关键词发现视频并按播放或点赞排序（异步）")
def create_discover(p: DiscoverCreate, request: Request, who: str = Depends(client)):
    """关键词两类平台都支持：TikTok 走无头浏览器打开搜索页、拦截页面自己的搜索接口
    （yt-dlp 的话题标签提取器已损坏）；该接口按出口 IP 限流，连查几次会返回空，
    此时换一个 region 或稍后重试。YouTube 走 ytsearch。
    结果按 sort 降序，默认播放量。传 download_top 就在任务里顺手下前 N 条。
    互动数来自平台列表页：TikTok 有播放/点赞/评论/分享，YouTube 频道列表只有播放量。"""
    if not p.accounts and not p.keywords:
        raise ApiError(400, "invalid_request", "accounts 与 keywords 至少传一个")
    _check_callback(p.callback_url)
    base = _base(request)
    spec = {"accounts": p.accounts, "keywords": p.keywords, "platforms": p.platforms,
            "per_source": p.per_source, "limit": p.limit, "sort": p.sort, "min_views": p.min_views,
            "region": p.region,
            "download_top": p.download_top, "max_height": p.max_height,
            "who": who, "callback_url": p.callback_url, "base": base, "discover_id": discover.new_id()}
    tid = _discover_job(spec)
    return {"task_id": tid, "status": "queued", "status_url": _abs(base, f"/api/v1/tasks/{tid}")}


@router.get("/discover/regions", tags=["发现"], summary="可用的出口地区")
def discover_regions():
    """region 参数可填的出口 id。只读配置，不发任何请求。"""
    return {"regions": discover.region_list(),
            "aliases": {k: v for k, v in discover.REGION_ALIASES.items() if k.isascii()}}


@router.get("/discover/{discover_id}", response_model=DiscoverResult, tags=["发现"],
            summary="发现结果（按互动量排序）")
def get_discover(discover_id: str, request: Request, who: str = Depends(client)):
    rec = _own_discover(discover_id, who)
    dl = {d["url"]: d for d in rec.get("downloads") or []}
    base = _base(request)
    items = []
    for i in rec["items"]:
        d = dl.get(i["url"]) or {}
        rel = (f"_discover/{rec['discover_id']}/videos/{Path(d['file']).name}"
               if d.get("ok") and d.get("file") else None)
        items.append({**i, "downloaded": bool(d.get("ok")),
                      "file_url": _abs(base, security.signed_path(rel)) if rel else None,
                      "download_error": d.get("error")})
    return {**{k: rec.get(k) for k in ("discover_id", "created", "count", "spec", "errors")},
            "items": items,
            "downloads": [{k: v for k, v in d.items() if k != "file"} for d in rec.get("downloads") or []]}


@router.post("/discover/{discover_id}/downloads", response_model=TaskCreated, status_code=202, tags=["发现"],
             summary="下载发现结果里的视频（mp4，H.264/AAC）")
def download_discover(discover_id: str, p: DiscoverDownloadCreate, request: Request, who: str = Depends(client)):
    rec = _own_discover(discover_id, who)
    if p.urls:
        idx = {i["url"]: i for i in rec["items"]}
        vids = [idx[u] for u in p.urls if u in idx]
    elif p.top:
        vids = rec["items"][:p.top]
    else:
        raise ApiError(400, "invalid_request", "urls 与 top 至少传一个")
    if not vids:
        raise ApiError(400, "invalid_request", "没有匹配到结果中的视频")
    base = _base(request)
    tid = _discover_download_job({"discover_id": discover_id, "videos": vids, "max_height": p.max_height,
                                  "who": who, "base": base, "callback_url": None})
    return {"task_id": tid, "status": "queued", "status_url": _abs(base, f"/api/v1/tasks/{tid}")}


# ---------------- 海外广告情报 /ads ----------------
from refsearch import adlib, adlib_vendors  # noqa: E402

AdSource = Literal["tiktok_cc", "meta", "foreplay", "sc_meta", "sc_tiktok"]


class AdSearchCreate(BaseModel):
    sources: list[AdSource] = Field(default_factory=lambda: ["tiktok_cc", "meta"],
                                    description="tiktok_cc=TikTok Creative Center Top Ads；meta=Meta 广告资料库；"
                                                "其余为商业情报库，配了 key 才可用（GET /ads/sources）")
    keyword: str | None = Field(None, max_length=100, description=(
        "关键词。Meta 按关键词搜；TikTok CC 未登录不能搜，只在榜单文案/落地页里过滤"))
    advertiser_id: str | None = Field(None, max_length=40, description="Meta 主页 id：只看这个广告主的在投广告")
    countries: list[str] = Field(default_factory=lambda: ["US"], min_length=1, max_length=10,
                                 description="国家代码，如 US / GB / JP / BR；TikTok 可选值见 /ads/tiktok/filters")
    industry: str | None = Field(None, description="TikTok 行业：id 或英文名（如 Games、Beauty & Personal Care）")
    objective: int | None = Field(None, description="TikTok 投放目标 id（见 /ads/tiktok/filters）")
    ad_language: str | None = Field(None, description="TikTok 广告语言，如 en / es / ja")
    period: Literal[7, 30, 180] | None = Field(None, description="TikTok 榜单周期（接口只有 7/30/180 天）；"
                                                                 "不传时按 window_days 自动选 7 或 30")
    tiktok_order: Literal["for_you", "like", "ctr", "impression", "play_2s_rate", "play_6s_rate", "cvr"] = Field(
        "for_you", description="TikTok 榜单的排序口径")
    window_days: int | None = Field(None, ge=1, le=180, description=(
        "飙升窗口（如 7 / 14）：标记首投在窗口内的新素材，并和 window_days 天前的榜单快照比新上榜/名次上升；"
        "传了默认按 velocity 排"))
    rising_only: bool = Field(False, description="只要窗口内的新素材 / 新上榜 / 名次上升的")
    active_only: bool = Field(True, description="Meta：只要在投的")
    meta_order: Literal["impressions", "recent"] = Field(
        "impressions", description="Meta 公开页的排序：impressions=曝光从高到低（页面默认）；recent=最新")
    min_active_days: int | None = Field(None, ge=1, description="投放天数下限（筛长跑爆款）")
    max_active_days: int | None = Field(None, ge=1, description="投放天数上限（筛新素材）")
    sort: Literal["heat", "velocity", "active_days", "recent", "likes", "versions", "rank"] | None = Field(
        None, description="heat=来源内相对热度；velocity=TikTok 点赞/天、其他来源 heat/投放天数；"
                          "active_days=投放天数；recent=首投时间；rank=TikTok 榜单名次")
    limit: int = Field(50, ge=1, le=adlib.MAX_LIMIT, description="最终返回条数")
    per_source: int | None = Field(None, ge=1, le=adlib.MAX_LIMIT, description="每个来源×国家最多取几条，默认同 limit")
    detail_top: int = Field(10, ge=0, le=50, description="TikTok 前 N 条再取详情：补落地页、投放国家、评论/分享、1080p")
    archive_top: int | None = Field(None, ge=1, le=50, description="顺手把前 N 条原片归档到本机（直链会过期）")
    callback_url: str | None = None


class AdArchive(BaseModel):
    ok: bool
    file_url: str | None = Field(None, description="归档后的 mp4 限时签名链接（7 天）")
    size_mb: float | None = None
    error: str | None = None


class AdItem(BaseModel):
    source: str = Field(description="tiktok_cc / meta / 商业情报库 key")
    platform: str
    ad_id: str
    url: str = Field(description="广告详情页（CC 详情 / Meta 资料库）")
    title: str = ""
    body: str | None = Field(None, description="Meta：完整文案")
    advertiser: str = ""
    advertiser_id: str | None = None
    landing_page: str = ""
    cta: str = ""
    countries: list[str] = []
    industry: str = ""
    objective: str = ""
    placements: list[str] = []
    first_seen: str = Field("", description="首投/发布日期 YYYY-MM-DD")
    first_seen_basis: str = Field("", description="delivery_start=平台给的开始投放日；"
                                                  "id_timestamp=由 TikTok 素材 id 推算的创建时间")
    last_seen: str = ""
    is_active: bool | None = None
    active_days: int | None = Field(None, description="活跃投放天数")
    active_days_basis: str = Field("", description="delivery=开始到结束（Meta）；since_first_seen=创建至今（TikTok，上限值）")
    metrics: dict = Field(default_factory=dict, description=(
        "TikTok：likes/comments/shares/ctr/cost_level(0低1中2高)/rank/period_days；"
        "Meta：versions(素材版本数)/page_likes/spend/impressions/reach（非欧盟商业广告为 null）"))
    heat: float | None = Field(None, description="同一来源结果内的相对热度 0~100，不是平台官方数字")
    velocity: float | None = Field(None, description="TikTok：点赞/天；其他来源：heat/投放天数")
    rising: dict | None = Field(None, description="传了 window_days 才有：new_creative / new_on_chart / rank_change / likes_growth / vs_date")
    video_url: str = Field("", description="平台原视频直链（mp4，会过期，见 video_expires）")
    video_quality: str = ""
    video_expires: int | None = Field(None, description="直链过期时间（Unix 秒）")
    cover: str = ""
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    keywords: list | None = None
    archive: AdArchive | None = Field(None, description="归档到本机的原片（不过期的 7 天签名链接，可重复取）")


class AdSearchResult(BaseModel):
    ads_id: str
    created: str
    count: int
    spec: dict
    items: list[AdItem]
    errors: list[dict] = Field(default_factory=list, description="失败或 0 条的来源")
    rising: dict | None = None


class AdArchiveCreate(BaseModel):
    top: int | None = Field(None, ge=1, le=50, description="归档排序后的前 N 条")
    ad_ids: list[str] | None = Field(None, max_length=50, description="按 ad_id 归档指定条目")


def _own_ads(ads_id: str, who: str) -> dict:
    try:
        rec = adlib.load(ads_id)
    except (FileNotFoundError, ValueError):
        raise ApiError(404, "not_found", "广告检索结果不存在")
    if rec.get("client") != who:
        raise ApiError(404, "not_found", "广告检索结果不存在")
    return rec


def _merge_archives(rec: dict, res: list[dict]) -> None:
    have = {(a["source"], a["ad_id"]): a for a in rec.get("archives") or []}
    have.update({(a["source"], a["ad_id"]): a for a in res})
    rec["archives"] = list(have.values())


def _ads_job(spec: dict) -> str:
    def work(progress):
        rec = adlib.search(spec, progress)
        if spec.get("archive_top"):
            progress(f"归档前 {spec['archive_top']} 条原片…")
            _merge_archives(rec, adlib.archive(rec["items"][:spec["archive_top"]], progress))
            adlib.save(rec)
        return {"run_id": rec["ads_id"]}

    what = spec.get("keyword") or spec.get("advertiser_id") or spec.get("industry") or "榜单"
    return tasks.submit("ads", f"广告情报 {what} · {','.join(spec['countries'])}", work,
                        {"client": spec["who"], "ads_id": spec["ads_id"]},
                        on_finish=_notifier(spec.get("callback_url"), spec["base"]),
                        retry={**spec, "handler": "api_ads"})


def _ads_archive_job(spec: dict) -> str:
    def work(progress):
        rec = adlib.load(spec["ads_id"])
        idx = {i["ad_id"]: i for i in rec["items"]}
        res = adlib.archive([idx[a] for a in spec["ad_ids"] if a in idx], progress)
        rec = adlib.load(spec["ads_id"])  # 归档期间可能有别的写入，重读后合并
        _merge_archives(rec, res)
        adlib.save(rec)
        return {"run_id": rec["ads_id"]}

    return tasks.submit("ads", f"归档 {len(spec['ad_ids'])} 条广告原片", work,
                        {"client": spec["who"], "ads_id": spec["ads_id"]},
                        on_finish=_notifier(spec.get("callback_url"), spec["base"]),
                        retry={**spec, "handler": "api_ads_archive"})


tasks.register_retry("api_ads", _ads_job)
tasks.register_retry("api_ads_archive", _ads_archive_job)


@router.get("/ads/sources", tags=["广告情报"], summary="广告情报来源及是否可用")
def ads_sources():
    return adlib.sources_status()


@router.get("/ads/tiktok/filters", tags=["广告情报"], summary="TikTok Creative Center 的国家/行业/目标/语言/周期可选值")
def ads_tiktok_filters():
    try:
        return adlib.tk_filters()
    except adlib.AdlibError as e:
        raise ApiError(502, "upstream_error", str(e))


@router.post("/ads/searches", response_model=TaskCreated, status_code=202, tags=["广告情报"],
             summary="检索海外在投广告：TikTok Top Ads + Meta 广告库 + 商业情报库（异步）")
def create_ads_search(p: AdSearchCreate, request: Request, who: str = Depends(client)):
    """返回统一字段：首投时间、活跃投放天数、互动/热度、视频直链。一个来源 × 国家约 15~40 秒。
    直链会过期（TikTok 约 6 小时），下游要逐秒拆解的请传 archive_top 或之后调 /archives。"""
    vendors = [s for s in p.sources if s in adlib_vendors.VENDORS]
    unknown = [s for s in p.sources if s not in ("tiktok_cc", "meta") and s not in adlib_vendors.VENDORS]
    if unknown:
        raise ApiError(400, "invalid_request", f"来源还没接入：{', '.join(unknown)}（GET /ads/sources）")
    off = [v for v in vendors if not next(x for x in adlib_vendors.status() if x["key"] == v)["enabled"]]
    if off:
        raise ApiError(400, "source_not_configured", f"商业情报库未配置 key：{', '.join(off)}")
    if p.sources == ["meta"] and not p.keyword and not p.advertiser_id:
        raise ApiError(400, "invalid_request", "Meta 广告库需要 keyword 或 advertiser_id")
    _check_callback(p.callback_url)
    base = _base(request)
    spec = {**p.model_dump(), "countries": [c.strip().upper() for c in p.countries if c.strip()],
            "who": who, "base": base, "ads_id": adlib.new_id()}
    tid = _ads_job(spec)
    return {"task_id": tid, "status": "queued", "status_url": _abs(base, f"/api/v1/tasks/{tid}")}


@router.get("/ads/searches/{ads_id}", response_model=AdSearchResult, tags=["广告情报"], summary="广告检索结果")
def get_ads_search(ads_id: str, request: Request, who: str = Depends(client)):
    rec = _own_ads(ads_id, who)
    base = _base(request)
    arch = {(a["source"], a["ad_id"]): a for a in rec.get("archives") or []}
    items = []
    for i in rec["items"]:
        a = arch.get((i["source"], i["ad_id"]))
        archive = None
        if a:
            archive = {"ok": a["ok"], "size_mb": a.get("size_mb"), "error": a.get("error"),
                       "file_url": _abs(base, security.signed_path(a["file"])) if a["ok"] else None}
        items.append({**i, "archive": archive})
    return {**{k: rec.get(k) for k in ("ads_id", "created", "count", "spec", "errors", "rising")}, "items": items}


@router.post("/ads/searches/{ads_id}/archives", response_model=TaskCreated, status_code=202, tags=["广告情报"],
             summary="把检索结果里的原片归档到本机（mp4）")
def archive_ads(ads_id: str, p: AdArchiveCreate, request: Request, who: str = Depends(client)):
    rec = _own_ads(ads_id, who)
    if p.ad_ids:
        have = {i["ad_id"] for i in rec["items"]}
        ids = [a for a in p.ad_ids if a in have]
    elif p.top:
        ids = [i["ad_id"] for i in rec["items"][:p.top]]
    else:
        raise ApiError(400, "invalid_request", "ad_ids 与 top 至少传一个")
    if not ids:
        raise ApiError(400, "invalid_request", "没有匹配到结果中的广告")
    base = _base(request)
    tid = _ads_archive_job({"ads_id": ads_id, "ad_ids": ids, "who": who, "base": base, "callback_url": None})
    return {"task_id": tid, "status": "queued", "status_url": _abs(base, f"/api/v1/tasks/{tid}")}


api = FastAPI(
    title="参考视频检索 API", version="1.0.0",
    description=("上传产品图 → AI 拆解关键词 → 16 个渠道检索参考广告片 → AI 打分并写出参考点 → 可选下载。\n\n"
                 "鉴权：请求头 `X-API-Key: <key>`。所有耗时操作都是异步任务，返回 `task_id` 后轮询 "
                 "`GET /tasks/{task_id}` 或通过 `callback_url` 接收回调。\n\n"
                 "全域搜索：`POST /pages/search` 同步搜索 24 个站点（抖音、小红书、B站、知乎、微博、X、Reddit、YouTube 等）"
                 "或不限站点全网搜索，`GET /pages/sites` 查看站点清单。\n\n"
                 "广告情报：`POST /ads/searches` 检索海外在投广告（TikTok Creative Center Top Ads、Meta 广告资料库、"
                 "商业情报库），返回首投时间、投放天数、热度与视频直链，可归档原片。完整接入说明见 [接入文档](/developer)。"),
    docs_url="/docs", redoc_url="/redoc", openapi_url="/openapi.json")
api.include_router(router)
api.include_router(pub)


def _err(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse({"error": {"code": code, "message": message}}, status_code=status)


@api.exception_handler(ApiError)
async def _api_error(request, e: ApiError):
    return _err(e.status, e.code, e.message)


@api.exception_handler(RequestValidationError)
async def _validation_error(request, e: RequestValidationError):
    msg = "; ".join(f"{'.'.join(str(x) for x in err['loc'][1:])}: {err['msg']}" for err in e.errors())
    return _err(422, "invalid_request", msg[:500])


@api.exception_handler(StarletteHTTPException)
async def _http_error(request, e: StarletteHTTPException):
    return _err(e.status_code, {404: "not_found", 405: "method_not_allowed"}.get(e.status_code, "error"),
                str(e.detail))


@api.exception_handler(Exception)
async def _internal_error(request, e: Exception):
    return _err(500, "internal_error", "服务器内部错误")
