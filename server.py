"""网页界面：python server.py [--host 127.0.0.1] [--port 8765]

在 .env 配置 APP_PASSWORD 后启用登录（登录页 /login，用户名 APP_USER，默认 admin；脚本可用 HTTP Basic Auth）。
未配置有效密码时，仅允许无代理头、本机 Host 的纯本机回环调试访问；任何反向代理、非回环客户端、
容器/守护进程（REQUIRE_AUTH=1）或配置了 PUBLIC_BASE_URL 的场景一律默认拒绝（503）。"""
import argparse
import json
import os
import re
import secrets
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote

import uvicorn
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.gzip import GZipMiddleware

import api_v1
from refsearch import auth, config, downloader, filters, images, insight, pipeline, platforms, player, security, stats, tasks
from refsearch.searchers import SOURCES

app = FastAPI(title="参考视频检索", docs_url=None, redoc_url=None, openapi_url=None)  # 对外文档见 /api/v1/docs
_INIT_APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
APP_PASSWORD = _INIT_APP_PASSWORD

PUBLIC_PATHS = ("/api/health", "/developer", "/login", "/api/login", "/logout",
                "/favicon.ico", "/favicon.svg", "/apple-touch-icon.png")
_PROXY_HEADERS = ("x-forwarded-for", "x-real-ip", "x-forwarded-host", "x-forwarded-proto", "forwarded")
_LOOPBACK_PEERS = frozenset({"127.0.0.1", "::1", "localhost"})
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]", "::1"})
_DENIED_SIGNED_TOP = frozenset({"_secrets", "_uploads", "_tasks", "_yt_cache", "_pro_cache", "_eval", "_thumbs"})
# yt-dlp 选到单文件格式时可能落成 mkv / flv，网页「已下载」链接也要能取到
_ALLOWED_RUN_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov", ".m4v", ".mkv", ".flv"})


def _effective_password() -> str:
    """读取当前有效管理员口令（兼容单测对 server.APP_PASSWORD 的显式 patch，并过滤模板弱占位符）。"""
    raw = APP_PASSWORD if APP_PASSWORD != _INIT_APP_PASSWORD else os.environ.get("APP_PASSWORD", "")
    return auth.normalize_password(raw)


def _split_host(raw_host: str) -> str:
    h = (raw_host or "").strip().lower()
    if h.startswith("["):
        return h.split("]", 1)[0] + "]" if "]" in h else h
    return h.split(":", 1)[0]


def _is_direct_local_request(request: Request) -> bool:
    """判定是否为未经反向代理转发的纯本机回环请求（任何代理头、外部 Host、远端 IP、容器门禁均判为非纯本机）。"""
    if os.environ.get("REQUIRE_AUTH", "").strip() == "1" or os.environ.get("PUBLIC_BASE_URL", "").strip():
        return False
    if any(h in request.headers for h in _PROXY_HEADERS):
        return False
    peer = (request.client.host if request.client else "").strip().lower()
    host = _split_host(request.headers.get("host", ""))
    if peer == "testclient":
        return host in (*_LOOPBACK_HOSTS, "testserver", "test", "")
    return peer in _LOOPBACK_PEERS and host in _LOOPBACK_HOSTS


def _is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    peer = (request.client.host if request.client else "").strip()
    if peer in _LOOPBACK_PEERS:
        proto = request.headers.get("x-forwarded-proto", "").split(",", 1)[0].strip().lower()
        return proto == "https"
    return False


def _client_ip(request: Request) -> str:
    """仅当直接对端是本机可信反向代理时才采信 X-Real-IP / X-Forwarded-For，防止直连伪造请求头绕过防爆破限流。"""
    peer = (request.client.host if request.client else "").strip()
    if peer in _LOOPBACK_PEERS:
        if xri := request.headers.get("x-real-ip", "").strip():
            return xri
        if xff := request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip():
            return xff
    return peer


@app.middleware("http")
async def login_required(request: Request, call_next):
    """全局鉴权门禁（默认拒绝）：
    - /api/v1 走独立 API Key 鉴权，/files 走 HMAC 限时签名校验；
    - 配置有效 APP_PASSWORD 时强制校验会话 Cookie 或 HTTP Basic Auth；
    - 未配置有效 APP_PASSWORD 时，仅放行纯本机无代理回环调试，任何反代转发或非本机访问一律 503 拒绝。"""
    path = request.url.path
    public = path in PUBLIC_PATHS or path.startswith(("/api/v1/", "/files/", "/developer/"))
    if not public:
        pwd = _effective_password()
        if pwd:
            if not (auth.read_session(request.cookies.get(auth.COOKIE), pwd=pwd)
                    or auth.check_basic(request.headers.get("authorization", ""), pwd=pwd)):
                if request.method == "GET" and "text/html" in request.headers.get("accept", ""):
                    target = path + (f"?{request.url.query}" if request.url.query else "")
                    return RedirectResponse(f"/login?next={quote(target)}", status_code=302)
                return JSONResponse({"detail": "未登录或登录已过期"}, status_code=401)
        elif not _is_direct_local_request(request):
            return JSONResponse(
                {"detail": "服务未配置有效的 APP_PASSWORD，已拒绝外部或反向代理访问"},
                status_code=503,
            )
    return await call_next(request)


@app.middleware("http")
async def api_log(request: Request, call_next):
    """记录 /api/v1 每次调用（谁、哪个接口、状态码、耗时），供数据看板“接口调用”使用。"""
    path = request.url.path
    if not path.startswith("/api/v1/") or path.startswith(("/api/v1/docs", "/api/v1/openapi", "/api/v1/redoc")):
        return await call_next(request)
    t0 = time.time()
    key = request.headers.get("x-api-key") or request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    who = (security.client_of(key) if key else None) or ("无效 Key" if key else "未带 Key")
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        tpl = "/api/v1" + route.path if route is not None and hasattr(route, "path") else path
        ip = _client_ip(request)
        stats.log_request(who, request.method, tpl, path, status, int((time.time() - t0) * 1000), ip)


stats.init()
WEB = Path(__file__).parent / "web"
UPLOADS = config.RUNS_DIR / "_uploads"


NO_CACHE = {"Cache-Control": "no-cache, must-revalidate"}


@app.get("/")
def index():
    return FileResponse(WEB / "index.html", headers=NO_CACHE)


@app.get("/method")
def method():
    return FileResponse(WEB / "method.html", headers=NO_CACHE)


DOCS = Path(__file__).parent / "docs"
EXAMPLES = {"python_client.py": "text/x-python", "node_client.mjs": "text/javascript"}


@app.get("/developer", include_in_schema=False)
def developer(request: Request):
    """对外接入文档（公开，不需要登录）：渲染 docs/API.md，并把示例地址换成本服务的实际地址。"""
    import html
    import markdown
    from markdown.extensions.toc import slugify_unicode

    base = html.escape(security.absolute(f"{request.url.scheme}://{request.url.netloc}/", "").rstrip("/"))
    src = (DOCS / "API.md").read_text(encoding="utf-8")
    src = src.replace("https://<服务地址>", base).replace("<服务地址>", base.split("://", 1)[1])
    md = markdown.Markdown(extensions=["tables", "fenced_code", "toc"],
                           extension_configs={"toc": {"slugify": slugify_unicode, "toc_depth": "2-3"}})
    body = md.convert(src)
    page = (WEB / "developer.html").read_text(encoding="utf-8")
    return Response(page.replace("{{TOC}}", md.toc).replace("{{CONTENT}}", body),
                    media_type="text/html; charset=utf-8", headers=NO_CACHE)


@app.get("/developer/examples/{name}", include_in_schema=False)
def developer_example(name: str):
    if name not in EXAMPLES:
        raise HTTPException(404, "示例不存在")
    return FileResponse(Path(__file__).parent / "examples" / name, media_type=f"{EXAMPLES[name]}; charset=utf-8")


IMG_CACHE = {"Cache-Control": "public, max-age=2592000, immutable"}


@app.get("/img", include_in_schema=False)
def img(u: str = "", run: str = "", w: int = 480):
    """缩略图：外站封面（u=公网地址）或某次网页端检索的产品图（run=ID），缩小后缓存。"""
    if run:
        try:
            name = pipeline.load_web(run).get("image", "product.jpg")
        except (FileNotFoundError, ValueError):
            raise HTTPException(404)
        path = images.local_thumb(f"{run}/{name}", w) if name else None  # 文字检索没有产品图
    elif u.startswith(("http://", "https://")):
        try:
            security.check_public_url(u)
        except security.UnsafeURL as e:
            raise HTTPException(400, str(e))
        path = images.remote_thumb(u, w)
    else:
        raise HTTPException(400)
    if not path:  # 外站图片拿不到：返回占位图（短缓存，稍后会重试）
        return Response(_PLACEHOLDER, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=600"})
    return FileResponse(path, media_type="image/webp", headers=IMG_CACHE)


_PLACEHOLDER = (b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 9"><rect width="16" height="9" fill="#1f2937"/>'
                b'<path d="M6.5 2.8v3.4L9.5 4.5z" fill="#6b7280"/></svg>')


class LoginReq(BaseModel):
    username: str
    password: str
    remember: bool = True


@app.get("/login", include_in_schema=False)
def login_page(request: Request):
    pwd = _effective_password()
    if not pwd:
        if _is_direct_local_request(request):
            return RedirectResponse("/", status_code=302)
        return JSONResponse({"detail": "服务未配置有效的 APP_PASSWORD，无法启用外部登录"}, status_code=503)
    if auth.read_session(request.cookies.get(auth.COOKIE), pwd=pwd):
        return RedirectResponse("/", status_code=302)
    return FileResponse(WEB / "login.html", headers=NO_CACHE)


@app.post("/api/login", include_in_schema=False)
def login(req: LoginReq, request: Request):
    pwd = _effective_password()
    if not pwd:
        raise HTTPException(503, "服务未配置有效的 APP_PASSWORD")
    ip = _client_ip(request)
    if wait := auth.blocked(ip):
        raise HTTPException(429, f"尝试次数过多，请 {wait // 60 + 1} 分钟后再试")
    if not auth.check(req.username.strip(), req.password, pwd=pwd):
        auth.record_fail(ip)
        raise HTTPException(401, "用户名或密码错误")
    auth.clear_fails(ip)
    token, ttl = auth.make_session(req.remember, pwd=pwd)
    resp = JSONResponse({"ok": True, "user": auth.user()})
    resp.set_cookie(auth.COOKIE, token, max_age=ttl if req.remember else None, httponly=True,
                    secure=_is_https(request), samesite="lax", path="/")
    return resp


@app.get("/logout", include_in_schema=False)
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(auth.COOKIE, path="/")
    return resp


@app.get("/api/me", include_in_schema=False)
def me(request: Request):
    pwd = _effective_password()
    return {"user": auth.read_session(request.cookies.get(auth.COOKIE), pwd=pwd) or auth.user()}


@app.get("/favicon.ico", include_in_schema=False)
@app.get("/favicon.svg", include_in_schema=False)
@app.get("/apple-touch-icon.png", include_in_schema=False)
def favicon(request: Request):
    return FileResponse(WEB / request.url.path.lstrip("/"), headers={"Cache-Control": "public, max-age=86400"})


@app.get("/dashboard", include_in_schema=False)
def dashboard():
    return FileResponse(WEB / "dashboard.html", headers=NO_CACHE)


@app.get("/api/admin/overview")
def admin_overview(days: int = 30):
    return stats.overview(min(max(days, 7), 180))


@app.get("/api/admin/videos")
def admin_videos(q: str = "", platform: str = "", dim: str = "", min_score: float = 0, client: str = "",
                 downloaded: bool = False, dedupe: bool = True, sort: str = "score",
                 limit: int = 60, offset: int = 0, vtype: str = "", ad_only: bool = False, exclude: str = ""):
    return stats.search_videos(q, platform, dim, min_score, client, downloaded, dedupe, sort,
                               min(max(limit, 1), 200), max(offset, 0), vtype, ad_only, exclude)


@app.get("/api/admin/tasks")
def admin_tasks(client: str = "", kind: str = "", status: str = "", limit: int = 200):
    return stats.task_log(min(max(limit, 1), 1000), client, kind, status)


@app.get("/api/admin/api-usage")
def admin_api_usage(days: int = 7, client: str = "", errors_only: bool = False, limit: int = 100):
    return {**stats.api_usage(min(max(days, 1), 90)),
            "recent": stats.recent_requests(min(max(limit, 1), 500), client, errors_only)}


@app.get("/api/admin/source-health")
def admin_source_health(days: int = 7):
    return stats.video_search_health(min(max(days, 1), 90))


@app.get("/api/admin/video-insights")
def admin_video_insights(days: int = 7):
    return stats.video_insight_telemetry(min(max(days, 1), 90))


@app.get("/api/health")
def health():
    return {"ok": True}


@app.get("/api/sources")
def sources():
    return [{
        "key": k, "name": v[2], "group": v[3], "languages": list(v[1]),
        "default": k in pipeline.DEFAULT_SOURCES,
        "slow": pipeline.is_slow_source(k),
    } for k, v in SOURCES.items()]


@app.get("/api/depths")
def depths():
    return [{"key": k, **v} for k, v in pipeline.DEPTHS.items()]


@app.get("/api/video_types")
def video_types():
    return filters.type_list()


def _filters(raw: str) -> dict | None:
    if not raw or not raw.strip():
        return None
    try:
        return filters.normalize(json.loads(raw))
    except (ValueError, AttributeError):
        raise HTTPException(400, "filters 不是有效的 JSON")


@app.get("/api/runs")
def runs():
    return pipeline.list_runs(web_only=True)


def _strip_insights(res: dict) -> dict:
    """在 off 熔断或未通过服务端受控试用授权的 shadow 请求中剥离多模态详情，防止报文旁路泄露。"""
    res.pop("video_insights", None)
    res.pop("insight_summary", None)
    return res


def _can_view_insights(request: Request) -> tuple[bool, bool]:
    """判定当前请求是否获准读取/触发多模态辅助信息：返回 (是否已获服务端授权, shadow下是否已配置试用口令)。"""
    mode = config.VIDEO_INSIGHT_MODE
    if mode == "off":
        return False, False
    tok_ready = bool(auth.trial_token())
    if mode == "assist":
        return True, tok_ready
    authorized = auth.has_trial_access(
        request.cookies.get(auth.TRIAL_COOKIE),
        request.headers.get("x-insight-trial-token"),
    )
    return authorized, tok_ready


class TrialAuthReq(BaseModel):
    token: str


@app.post("/api/insight-trial", include_in_schema=False)
def unlock_insight_trial(req: TrialAuthReq, request: Request):
    if config.VIDEO_INSIGHT_MODE == "off":
        raise HTTPException(503, "多模态视频理解当前处于 off 紧急关闭状态")
    eff = auth.trial_token()
    if not eff:
        raise HTTPException(403, "服务端未配置有效的 VIDEO_INSIGHT_TRIAL_TOKEN，内部试用未开放")
    ip = _client_ip(request)
    if wait := auth.blocked(ip):
        raise HTTPException(429, f"尝试次数过多，请 {wait // 60 + 1} 分钟后再试")
    if not secrets.compare_digest(req.token.strip().encode(), eff.encode()):
        auth.record_fail(ip)
        raise HTTPException(403, "试用口令无效")
    auth.clear_fails(ip)
    cookie_val, ttl = auth.make_trial_cookie(eff)
    resp = JSONResponse({"ok": True})
    resp.set_cookie(auth.TRIAL_COOKIE, cookie_val, max_age=ttl, httponly=True,
                    secure=_is_https(request), samesite="lax", path="/")
    return resp


@app.delete("/api/insight-trial", include_in_schema=False)
def revoke_insight_trial():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(auth.TRIAL_COOKIE, path="/")
    return resp


@app.get("/api/runs/{run_id}")
def run_detail(run_id: str, request: Request):
    try:
        res = pipeline.load_web(run_id)
        authorized, trial_avail = _can_view_insights(request)
        if not authorized:
            _strip_insights(res)
        res["user_feedback"] = stats.get_run_feedback(run_id, res)
        res["insight_mode"] = config.VIDEO_INSIGHT_MODE
        res["insight_ui_enabled"] = authorized
        res["insight_trial_available"] = config.VIDEO_INSIGHT_MODE == "shadow" and trial_avail
        return res
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "找不到该次检索")


class InsightRunReq(BaseModel):
    max_items: int | None = None
    budget_usd: float | None = None


@app.post("/api/runs/{run_id}/insights")
def trigger_run_insights(run_id: str, request: Request, req: InsightRunReq | None = None):
    if config.VIDEO_INSIGHT_MODE == "off":
        raise HTTPException(503, "多模态视频理解已通过 VIDEO_INSIGHT_MODE=off 紧急关闭")
    authorized, _ = _can_view_insights(request)
    if not authorized:
        raise HTTPException(403, "未获得多模态内部试用授权，请先验证服务端试用口令")
    try:
        res = pipeline.load_web(run_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "找不到该次检索")
    if not config.GEMINI_API_KEY:
        raise HTTPException(503, "未配置 GEMINI_API_KEY，无法启动多模态视频理解")
    max_it = (min(max(req.max_items, 1), config.VIDEO_INSIGHT_MAX_PER_RUN)
              if (req and req.max_items is not None) else config.VIDEO_INSIGHT_MAX_PER_RUN)
    bud = (max(0.0, min(req.budget_usd, config.VIDEO_INSIGHT_RUN_BUDGET_USD))
           if (req and req.budget_usd is not None) else config.VIDEO_INSIGHT_RUN_BUDGET_USD)
    title = (res.get("analysis", {}).get("product", {}).get("name") or res.get("query") or run_id)[:28]
    jid = insight.enqueue_run_insights(run_id, title=title, max_items=max_it, budget_usd=bud)
    if not jid:
        raise HTTPException(409, "该次检索的视频理解任务已在队列或执行中")
    return {"job_id": jid}


class RerunReq(BaseModel):
    run_id: str
    platforms: list[str] = []
    brief: str | None = None
    filters: dict | None = None  # 不传则沿用原筛选条件
    depth: str | None = None  # 不传则沿用原检索深度
    target_count: int | None = None  # 不传则沿用原目标数量；0 表示不设目标


# ---------------- 检索 / 下载任务（提交与失败重试共用） ----------------
def _search_job(spec: dict) -> str:
    """spec：image（服务器上的图片路径）或 query（[检索词, brand/product]，文字检索）、brief、platforms、
    opts（run_search 参数）、title、meta、cleanup。"""
    image = Path(spec["image"]) if spec.get("image") else None
    query, qtype = spec.get("query") or (None, None)
    if image and not image.exists():
        raise tasks.RetryError(410, "原图已被清理，请重新上传图片后检索")

    def work(progress):
        res = pipeline.run_search(str(image) if image else None, spec["brief"], tuple(spec["platforms"]),
                                  progress=progress, query=query, query_type=qtype, **spec["opts"])
        if image and spec.get("cleanup"):  # 上传的临时图只在成功后删；失败时留着，供“重试”使用
            image.unlink(missing_ok=True)
        insight.enqueue_run_insights(res["run_id"], title=spec["title"])
        return res

    return tasks.submit("search", spec["title"], work, dict(spec["meta"]), retry={**spec, "handler": "web_search"})


def _download_job(spec: dict) -> str:
    def work(progress):
        latest = pipeline.load_web(spec["run_id"])  # 排队期间可能已有别的下载写入，取最新的
        pipeline.download_into(latest, pipeline.find_videos(latest, spec["urls"]), spec["max_height"], progress)
        return latest

    return tasks.submit("download", spec["title"], work, {"run_id": spec["run_id"]},
                        retry={**spec, "handler": "web_download"})


tasks.register_retry("web_search", _search_job)
tasks.register_retry("web_download", _download_job)


def _clean_uploads(days: int = 7):
    """失败任务留下的上传图（供重试）超过 7 天就删掉。"""
    cutoff = time.time() - days * 86400
    for f in UPLOADS.glob("*"):
        try:
            if f.stat().st_mtime < cutoff:
                f.unlink()
        except OSError:
            pass


def _is_web_task(t: dict | None) -> bool:
    return bool(t) and not str((t.get("meta") or {}).get("client") or "").strip()


@app.post("/api/tasks/{jid}/retry")
def retry_task(jid: str):
    t = tasks.get(jid)
    if not _is_web_task(t):
        raise HTTPException(404, "任务不存在")
    try:
        return {"job_id": tasks.retry(jid)}
    except tasks.RetryError as e:
        raise HTTPException(e.status, str(e))


@app.post("/api/rerun")
def rerun(req: RerunReq):
    try:
        old = pipeline.load_web(req.run_id)
        text = (old["query"], old.get("query_type") or "product") if old.get("query") else None
        img_name = old.get("image", "product.jpg")
        image = None if text else (config.RUNS_DIR / req.run_id / img_name if img_name else None)
        if not text and (not image or not image.is_file()):
            raise FileNotFoundError("找不到原产品图")
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "找不到该次检索")
    pfs = tuple(p for p in req.platforms if p in SOURCES) or pipeline.DEFAULT_SOURCES
    brief = old.get("brief", "") if req.brief is None else req.brief

    f = filters.normalize(old.get("filters") if req.filters is None else req.filters)
    o = old.get("options") or {}
    depth = req.depth or o.get("depth") or "standard"
    target = o.get("target_count") if req.target_count is None else (req.target_count or None)

    title = (old.get("analysis", {}).get("product", {}).get("name") or brief or req.run_id)[:40]
    return {"job_id": _search_job({
        "image": str(image) if image else None, "query": list(text) if text else None,
        "brief": brief, "platforms": list(pfs), "cleanup": False, "title": f"重新检索：{title}",
        "opts": {"filters": f, "depth": depth, "target_count": target,
                 "min_score": o.get("min_score", 6), "max_duration": o.get("max_duration", 300)},
        "meta": {"from_run": req.run_id, "image": f"/runs/{req.run_id}/{image.name}" if image else "", "platforms": list(pfs)}})}


@app.post("/api/search")
async def search(image: UploadFile | None = File(None), query: str = Form(""),
                 query_type: str = Form("product"), brief: str = Form(""),
                 platforms: str = Form(",".join(pipeline.DEFAULT_SOURCES)), per_query: int | None = Form(None),
                 depth: str = Form("standard"), target_count: int | None = Form(None),
                 max_duration: int = Form(300), download_mode: str = Form("none"),
                 download_top: int = Form(5), min_score: int = Form(6), filters: str = Form("")):
    has_image = image is not None and bool((image.filename or "").strip())
    q = (query or "").strip()
    if has_image == bool(q):
        raise HTTPException(400, "产品图与文字检索词必须且只能传一个")
    if download_mode not in ("none", "top", "all"):
        raise HTTPException(400, "download_mode 无效")
    tmp = None
    query_spec = None
    if has_image:
        suffix = Path(image.filename or "x.jpg").suffix.lower()
        if suffix not in (".jpg", ".jpeg", ".png", ".webp"):
            raise HTTPException(400, "仅支持 jpg / png / webp")
        data = await image.read()
        if len(data) > 15 * 1024 * 1024:
            raise HTTPException(400, "图片不能超过 15MB")
        UPLOADS.mkdir(parents=True, exist_ok=True)
        tmp = UPLOADS / f"{uuid.uuid4().hex}{suffix}"
        tmp.write_bytes(data)
        title = brief.strip().splitlines()[0][:40] if brief.strip() else (image.filename or "产品图")
    else:
        if len(q) > 100:
            raise HTTPException(400, "检索词不能超过 100 字")
        if query_type not in ("product", "brand"):
            raise HTTPException(400, "query_type 仅支持 product 或 brand")
        query_spec = [q, query_type]
        title = f"{'品牌' if query_type == 'brand' else '产品'}：{q}"[:40]
    pfs = tuple(p for p in platforms.split(",") if p in SOURCES) or pipeline.DEFAULT_SOURCES
    f = _filters(filters)
    min_score = min(max(min_score, 0), 10)

    return {"job_id": _search_job({
        "image": str(tmp) if tmp else None, "query": query_spec,
        "brief": brief, "platforms": list(pfs), "cleanup": bool(tmp), "title": title,
        "opts": {"per_query": per_query, "max_duration": max_duration, "min_score": min_score,
                 "download_mode": download_mode, "download_top": download_top, "depth": depth,
                 "target_count": target_count, "filters": f},
        "meta": {"platforms": list(pfs)}})}


class DownloadReq(BaseModel):
    run_id: str
    urls: list[str]
    max_height: int = 720


class FeedbackReq(BaseModel):
    run_id: str
    event: str
    url: str = ""
    urls: list[str] = []
    play_mode: str = ""
    dwell_ms: int | None = None
    played_ms: int | None = None
    rating: int | None = None
    reason_tag: str = ""
    note: str = ""


@app.post("/api/feedback")
def feedback(req: FeedbackReq):
    if req.event not in ("preview", "select", "unselect", "rate"):
        raise HTTPException(400, "不支持的反馈事件类型")
    target_urls = list(req.urls) + ([req.url] if req.url else [])
    if not target_urls:
        raise HTTPException(400, "缺少目标视频地址")
    recorded = stats.log_feedback(
        req.run_id, target_urls, req.event,
        play_mode=req.play_mode, dwell_ms=req.dwell_ms, played_ms=req.played_ms,
        rating=req.rating, reason_tag=req.reason_tag, note=req.note,
    )
    return {"ok": True, "recorded": recorded}


@app.post("/api/download")
def download(req: DownloadReq):
    try:
        result = pipeline.load_web(req.run_id)
    except (FileNotFoundError, ValueError):
        raise HTTPException(404, "找不到该次检索")
    vids = pipeline.find_videos(result, req.urls)
    if not vids:
        raise HTTPException(400, "没有选中有效视频")
    matched_urls = [v["url"] for v in vids]
    stats.log_feedback(req.run_id, matched_urls, "download_request")

    return {"job_id": _download_job({"run_id": req.run_id, "urls": matched_urls,
                                     "max_height": req.max_height, "title": f"下载 {len(vids)} 条视频"})}


@app.get("/api/play")
def play(url: str):
    try:
        security.check_public_url(url)
    except security.UnsafeURL as e:
        raise HTTPException(400, str(e))
    return player.resolve(url)


class RelayReq(BaseModel):
    url: str


@app.post("/api/relay")
def relay(req: RelayReq):
    try:
        security.check_public_url(req.url)
    except security.UnsafeURL as e:
        raise HTTPException(400, str(e))
    return {"job_id": tasks.submit("relay", "中转播放", lambda progress: player.relay(req.url, progress))}


@app.get("/api/direct_platforms")
def direct_platforms():
    return [p["name"] for p in platforms.PLATFORMS if "fetch" in p]


@app.get("/api/platform_items")
def platform_items(name: str, q: str):
    try:
        return {"items": platforms.fetch_items(name, q)}
    except StopIteration:
        raise HTTPException(404, "该平台不支持直接抓取")
    except Exception as e:
        return {"items": [], "error": f"抓取失败：{e}"[:200]}


@app.get("/api/tasks")
def task_list(request: Request):
    # shadow 模式的后台「视频核验」任务只给已解锁试用（或 assist 模式）的人看，普通用户界面保持不变
    show_insight = _can_view_insights(request)[0]
    return [t for t in tasks.recent() if not str((t.get("meta") or {}).get("client") or "").strip()
            and (show_insight or t.get("kind") != "video-insight")]


@app.get("/api/jobs/{jid}")
@app.get("/api/tasks/{jid}")
def job(jid: str, request: Request):
    t = tasks.get(jid)
    if not _is_web_task(t):
        raise HTTPException(404, "任务不存在")
    out = {**{k: v for k, v in t.items() if k != "retry"}, "ahead": tasks.position(t),
           "can_retry": t["status"] == "error" and not t.get("retried_by") and bool(t.get("retry"))}
    if t["status"] == "running" and t["kind"] == "search" and t["run_id"]:
        out["partial"] = pipeline.load_partial(t["run_id"], web_only=True)
    if t["status"] == "done" and t["kind"] != "relay" and t["run_id"]:
        try:
            res = pipeline.load_web(t["run_id"])
            if not _can_view_insights(request)[0]:
                _strip_insights(res)
            out["result"] = res
        except (FileNotFoundError, ValueError):
            out["result"] = None
    return out


def _safe_rel_parts(raw_path: str) -> list[str] | None:
    if not raw_path or "\\" in raw_path:
        return None
    parts = [seg for seg in raw_path.strip("/").split("/") if seg]
    if not parts or any(seg in (".", "..") or seg.startswith(".") for seg in parts):
        return None
    return parts


@app.api_route("/runs/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
def web_run_file(path: str):
    """网页端受控产物访问（替代裸 StaticFiles）：
    仅允许读取公共播放缓存 _cache/*.mp4 及网页端自有检索目录下的 report.md、product.<图>、videos/*.mp4；
    严格阻断 .signing_secret、_stats.sqlite3、_tasks、_uploads、result.json、video_work 及其他 API 租户目录。"""
    parts = _safe_rel_parts(path)
    if not parts:
        raise HTTPException(404)
    roots = [config.RUNS_DIR.resolve()] + ([config.EPHEMERAL_DIR.resolve()] if config.EDGE_MODE else [])
    if len(parts) == 2 and parts[0] == "_cache" and parts[1].lower().endswith(".mp4"):
        target = (config.RUNS_DIR / "_cache" / parts[1]).resolve()
        if any(target.is_relative_to(r) for r in roots) and target.is_file():
            return FileResponse(target, media_type="video/mp4")
        raise HTTPException(404)

    run_id = parts[0]
    if run_id.startswith("_") or not pipeline.is_web_run(run_id):
        raise HTTPException(404)
    allowed = (
        (len(parts) == 2 and parts[1] == "report.md")
        or (len(parts) == 2 and bool(re.fullmatch(r"product\.(?:jpg|jpeg|png|webp)", parts[1], re.I)))
        or (len(parts) == 3 and parts[1] == "videos" and Path(parts[2]).suffix.lower() in _ALLOWED_RUN_VIDEO_EXTS)
    )
    if not allowed:
        raise HTTPException(404)
    run_root = (config.RUNS_DIR / run_id).resolve()
    target = (config.RUNS_DIR / Path(*parts)).resolve()
    if not target.is_relative_to(run_root) or not target.is_file():
        raise HTTPException(404)
    return FileResponse(target)


@app.get("/files/{path:path}", include_in_schema=False)
def signed_file(path: str, exp: int = 0, sig: str = ""):
    """对外接口给出的限时签名链接（产品图、下载的视频、报告、中转缓存）。"""
    parts = _safe_rel_parts(path)
    if (not parts or parts[0] in _DENIED_SIGNED_TOP
            or parts[0].endswith((".sqlite3", ".sqlite3-wal", ".sqlite3-shm", ".json"))):
        raise HTTPException(403, "链接无效或已过期")
    f = (config.RUNS_DIR / Path(*parts)).resolve()
    roots = [config.RUNS_DIR.resolve()] + ([config.EPHEMERAL_DIR.resolve()] if config.EDGE_MODE else [])  # edge：缓存在内存盘
    if (not security.verify_file(path, exp, sig) or not any(f.is_relative_to(r) for r in roots)
            or f.name.startswith(".") or not f.is_file()):
        raise HTTPException(403, "链接无效或已过期")
    return FileResponse(f)


class CachedStatic(StaticFiles):
    """页面引用静态文件时都带 ?v=版本号，可以放心让浏览器缓存 7 天。"""
    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=604800"
        return resp


app.mount("/api/v1", api_v1.api)
app.mount("/static", CachedStatic(directory=WEB), name="static")


class SelectiveGZip:
    """压缩页面、脚本和 JSON；视频、图片、下载文件不压缩（已是压缩格式，且要支持断点续传）。"""
    SKIP = ("/runs/", "/files/", "/img", "/favicon", "/apple-touch-icon")

    def __init__(self, app):
        self.app, self.gzip = app, GZipMiddleware(app, minimum_size=1024)

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if scope["type"] == "http" and (not path.startswith(self.SKIP) or path.endswith((".json", ".md"))) \
                and not path.endswith((".mp4", ".png", ".jpg", ".webp", ".ico")):
            return await self.gzip(scope, receive, send)
        return await self.app(scope, receive, send)


app.add_middleware(SelectiveGZip)
downloader.backfill()
_clean_uploads()
try:
    downloader.prune_old_downloads()  # 小盘服务器：按 DOWNLOAD_RETENTION_DAYS 清理过期下载件
except Exception:
    pass

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    if (a.host not in ("127.0.0.1", "localhost", "::1")
            or os.environ.get("PUBLIC_BASE_URL", "").strip()
            or os.environ.get("REQUIRE_AUTH", "").strip() == "1") and not _effective_password():
        sys.exit("对外监听、容器运行或反向代理部署前请先在 .env 配置有效的 APP_PASSWORD")
    uvicorn.run(app, host=a.host, port=a.port)
