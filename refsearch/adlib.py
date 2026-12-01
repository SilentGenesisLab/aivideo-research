"""海外广告情报：在投广告的检索、排序与原片归档。

来源（都不需要我们自己养号登录）：
- **TikTok Creative Center · Top Ads**（tiktok_cc）：创意中心公开榜单。接口
  ads.tiktok.com/creative_radar_api/v1/top_ads/v2/list 要带页面 JS 生成的
  user-sign / timestamp / anonymous-user-id 请求头。做法是无头浏览器打开一次榜单页，
  截下这组头，之后用 requests 直接调（换任意参数都有效），失效再重新取。
  · 周期只有 7 / 30 / 180 天（传 14 会被接口拒绝），14 天窗口由我们自己按素材创建时间算；
  · 未登录时按关键词搜索一律 0 条（页面配置 top_ads_search=0），只能按国家/行业/目标/语言筛；
  · 未登录可见量有限：实测美国 7 天 36 条、30 天 183 条、180 天 400 条。
  · 素材 id 的高 32 位是创建时间（Unix 秒），用作「首投时间」的近似。
- **Meta 广告资料库**（meta）：公开页面 facebook.com/ads/library。页面里内嵌了完整的
  广告 JSON（ad_archive_id / start_date / end_date / collation_count / video_hd_url …），
  滚动时 /api/graphql 继续返回同结构，直接解析，不再靠 DOM 位置去猜。
  · 美国等非欧盟地区的商业广告没有花费/曝光（spend、impressions 为 null），只有政治类广告有；
  · 「活跃投放天数」= end_date − start_date（在投广告的 end_date 是抓取当天）。
- **商业情报库**（vendors）：配了 key 才启用，见 adlib_vendors.py。

直链（tiktokcdn / fbcdn）都会过期：TikTok 约 6 小时，Meta 约数天。需要下游逐秒拆解的，
用 archive 把原片落到本机，返回我们自己的限时签名链接。

结果落在 runs/_adlib/<id>/；归档的视频在 runs/_adlib/media/<source>/<ad_id>.mp4，跨任务复用；
每次拉 TikTok 榜单都会存一份快照到 runs/_adlib/snap/，用来算「相比 N 天前新上榜/排名上升」。
"""
import json
import math
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote

import requests

from . import config

DIR = config.RUNS_DIR / "_adlib"
MEDIA = DIR / "media"
SNAP = DIR / "snap"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36")  # 无头浏览器默认 UA 会被 CC 直接 403
MAX_LIMIT = 200
DAY = 86400


class AdlibError(RuntimeError):
    pass


def new_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def _proxy(key: str) -> str:
    """tiktok_cc / meta_lib 可在 PLATFORM_PROXY 单独指定出口，否则沿用 tiktok / meta 的出口。"""
    fallback = {"tiktok_cc": "tiktok", "meta_lib": "meta"}[key]
    return config.PLATFORM_PROXY.get(key) or config.proxy_for(fallback)


SLOT_WAIT = 300  # 广告情报是后台任务，排队等浏览器槽位可以等久一点


@contextmanager
def _slot(wait: float = SLOT_WAIT):
    """和抖音解析 / TikTok 发现 / Meta 检索共用全进程无头浏览器槽位，控制内存。
    等不到抛 config.BrowserBusyError（调用方据此区分「繁忙跳过」和真失败）。调用方不要在外面再套槽位。"""
    with config.browser_slot(timeout=wait):
        yield


def _req_proxies(p: str) -> dict | None:
    return {"http": p, "https": p} if p else None


def _browser_proxy(p: str) -> dict | None:
    if not p:
        return None
    if p.startswith("socks5h://"):  # Chromium 不认 socks5h
        p = "socks5://" + p[len("socks5h://"):]
    return {"server": p}


def _day(ts) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else ""


# ====================== TikTok Creative Center ======================
TK_API = "https://ads.tiktok.com/creative_radar_api/v1/"
TK_PAGE = "https://ads.tiktok.com/business/creativecenter/inspiration/topads/pc/en?period=7&region=US"
TK_HDR_TTL = 1800
TK_PERIODS = (7, 30, 180)
TK_ORDERS = {
    "for_you": "综合推荐（CC 默认）", "like": "点赞", "ctr": "点击率", "impression": "曝光",
    "play_2s_rate": "2 秒完播率", "play_6s_rate": "6 秒完播率", "cvr": "转化率",
}
TK_COST = {0: "低", 1: "中", 2: "高"}
_TK = {"hdr": None, "t": 0.0, "filters": None, "ft": 0.0}
_TK_LOCK = threading.Lock()


def _tk_capture_headers() -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise AdlibError("服务器未安装 playwright，无法取 TikTok Creative Center 签名")
    got: dict = {}
    with _slot(), sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, proxy=_browser_proxy(_proxy("tiktok_cc")))
        try:
            page = b.new_context(locale="en-US", user_agent=UA,
                                 viewport={"width": 1400, "height": 1000}).new_page()

            def on_req(r):
                if "creative_radar_api/v1/top_ads" in r.url and "user-sign" in r.headers:
                    got.update(r.headers)
            page.on("request", on_req)
            page.goto(TK_PAGE, timeout=90000, wait_until="domcontentloaded")
            for _ in range(30):
                if got:
                    break
                page.wait_for_timeout(500)
        finally:
            b.close()
    if not got:
        raise AdlibError("TikTok Creative Center 页面没有发出榜单请求（出口被拦或页面改版）")
    keep = ("user-sign", "timestamp", "anonymous-user-id", "web-id", "lang", "referer", "user-agent", "accept")
    return {k: v for k, v in got.items() if k.lower() in keep}


def _tk_headers(force: bool = False) -> dict:
    with _TK_LOCK:
        if force or not _TK["hdr"] or time.time() - _TK["t"] > TK_HDR_TTL:
            _TK["hdr"] = _tk_capture_headers()
            _TK["t"] = time.time()
        return dict(_TK["hdr"])


def _tk_get(path: str, params: dict) -> dict:
    for attempt in (0, 1):
        r = requests.get(TK_API + path, params=params, headers=_tk_headers(force=attempt == 1),
                         proxies=_req_proxies(_proxy("tiktok_cc")), timeout=30)
        try:
            j = r.json()
        except ValueError:
            j = {"code": r.status_code, "msg": r.text[:200]}
        if j.get("code") == 0:
            return j.get("data") or {}
        msg = str(j.get("msg") or "")
        if "validation" in msg or "Params" in msg:  # 参数错，不是签名问题，不用重取
            raise AdlibError(f"TikTok Creative Center 参数错误：{msg[:200]}")
    raise AdlibError(f"TikTok Creative Center 返回错误：{j.get('code')} {str(j.get('msg'))[:200]}")


def tk_filters() -> dict:
    """国家 / 行业 / 目标 / 语言 / 周期的可选值（缓存 12 小时）。"""
    if _TK["filters"] and time.time() - _TK["ft"] < 12 * 3600:
        return _TK["filters"]
    d = _tk_get("top_ads/v2/filters", {})
    ind = d.get("industry") or []
    names = {i["id"]: i.get("value", "") for i in ind}
    out = {
        "countries": [{"code": c["id"], "name": c.get("value", "")} for c in d.get("country") or []],
        "industries": [{"id": str(i["id"]), "name": i.get("value", ""),
                        "parent_id": str(i["parent_id"]) if i.get("parent_id") else None,
                        "parent_name": names.get(i.get("parent_id"), "") if i.get("parent_id") else ""}
                       for i in ind],
        "objectives": [{"id": o["id"], "name": o.get("value", ""), "key": o.get("label", "")}
                       for o in d.get("objective") or []],
        "languages": [x["id"] for x in d.get("ad_language") or []],
        "periods": [p["id"] for p in d.get("period") or []] or list(TK_PERIODS),
        "orders": TK_ORDERS,
    }
    _TK.update(filters=out, ft=time.time())
    return out


def _industry_id(v) -> str:
    """行业可传 id，也可传英文名（不分大小写，如 Games / Beauty & Personal Care）。"""
    if not v:
        return ""
    s = str(v).strip()
    if s.isdigit():
        return s
    s = s.removeprefix("label_")
    if s.isdigit():
        return s
    for i in tk_filters()["industries"]:
        if i["name"].lower() == s.lower():
            return i["id"]
    raise AdlibError(f"不认识的行业：{v}（GET /ads/tiktok/filters 查看可选值）")


def _tk_created(ad_id: str) -> int:
    try:
        ts = int(ad_id) >> 32
    except (TypeError, ValueError):
        return 0
    return ts if 1.4e9 < ts < time.time() + DAY else 0


def _tk_best_url(vi: dict) -> tuple[str, str]:
    urls = vi.get("video_url") or {}
    for q in ("1080p", "720p", "540p", "480p", "360p"):
        if urls.get(q):
            return urls[q], q
    return "", ""


def _tk_norm(m: dict, country: str, period: int, rank: int, industries: dict) -> dict:
    vi = m.get("video_info") or {}
    url, q = _tk_best_url(vi)
    created = _tk_created(m.get("id", ""))
    exp = re.search(r"x-expires=(\d+)", vi.get("cover", ""))
    ik = (m.get("industry_key") or "").removeprefix("label_")
    return {
        "source": "tiktok_cc", "platform": "TikTok", "ad_id": str(m.get("id", "")),
        "url": (f"https://ads.tiktok.com/business/creativecenter/topads/{m.get('id')}/pc/en"
                f"?countryCode={country}&period={period}"),
        "title": (m.get("ad_title") or "").strip()[:300],
        "advertiser": m.get("brand_name") or "",
        "landing_page": m.get("landing_page") or "",
        "cta": "",
        "countries": m.get("country_code") or [country],
        "industry": industries.get(ik, ik),
        "objective": (m.get("objective_key") or "").removeprefix("campaign_objective_"),
        "placements": ["TikTok"],
        "first_seen": _day(created),
        "first_seen_basis": "id_timestamp" if created else "",
        "last_seen": _day(time.time()),
        "is_active": None,
        "active_days": max(1, math.ceil((time.time() - created) / DAY)) if created else None,
        "active_days_basis": "since_first_seen" if created else "",
        "metrics": {
            "likes": m.get("like"), "comments": m.get("comment"), "shares": m.get("share"),
            "ctr": m.get("ctr"), "cost_level": m.get("cost"),
            "cost_level_name": TK_COST.get(m.get("cost")),
            "rank": rank, "period_days": period,
        },
        "video_url": url, "video_quality": q,
        "video_expires": int(exp.group(1)) if exp else None,
        "cover": vi.get("cover", ""), "duration": vi.get("duration"),
        "width": vi.get("width"), "height": vi.get("height"),
        "raw_id": vi.get("vid", ""),
    }


def tk_top_ads(country: str = "US", period: int = 7, order_by: str = "for_you", industry=None,
               objective=None, ad_language: str = "", limit: int = 50, detail_top: int = 0) -> list[dict]:
    if period not in TK_PERIODS:
        raise AdlibError(f"TikTok Top Ads 周期只支持 {TK_PERIODS} 天；14 天窗口请用 window_days=14")
    if order_by not in TK_ORDERS:
        raise AdlibError(f"order_by 只支持 {list(TK_ORDERS)}")
    flt = tk_filters()
    names = {i["id"]: i["name"] for i in flt["industries"]}
    params = {"period": period, "limit": 20, "order_by": order_by, "country_code": country.upper()}
    if ind := _industry_id(industry):
        params["industry"] = ind
    if objective:
        params["objective"] = objective
    if ad_language:
        params["ad_language"] = ad_language
    out, page = [], 1
    while len(out) < limit and page <= 15:
        d = _tk_get("top_ads/v2/list", {**params, "page": page})
        mats = d.get("materials") or []
        for m in mats:
            out.append(_tk_norm(m, params["country_code"], period, len(out) + 1, names))
        if not mats or not (d.get("pagination") or {}).get("has_more"):
            break
        page += 1
    out = out[:limit]
    _tk_snapshot(params, out)
    for it in out:
        it["snap_key"] = _snap_key(params)
    if detail_top:
        with ThreadPoolExecutor(4) as pool:
            for it, det in zip(out[:detail_top], pool.map(_tk_detail_safe, out[:detail_top])):
                if det:
                    _tk_merge_detail(it, det, names)
    return out


def tk_detail(ad_id: str) -> dict:
    return _tk_get("top_ads/v2/detail", {"material_id": ad_id})


def _tk_detail_safe(it: dict) -> dict | None:
    try:
        return tk_detail(it["ad_id"])
    except Exception:
        return None


def _tk_merge_detail(it: dict, det: dict, names: dict) -> None:
    full = _tk_norm(det, (it["countries"] or ["US"])[0], it["metrics"]["period_days"],
                    it["metrics"]["rank"], names)
    for k in ("landing_page", "countries", "advertiser", "video_url", "video_quality", "video_expires",
              "cover", "width", "height"):
        if full.get(k):
            it[k] = full[k]
    for k in ("comments", "shares", "likes"):
        if full["metrics"].get(k) is not None:
            it["metrics"][k] = full["metrics"][k]
    it["keywords"] = det.get("keyword_list") or []
    it["highlight"] = det.get("highlight_text") or ""
    it["detail"] = True


def _snap_key(params: dict) -> str:
    return "_".join(str(params.get(k) or "all") for k in ("country_code", "period", "order_by", "industry",
                                                            "objective", "ad_language"))


def _tk_snapshot(params: dict, items: list[dict]) -> None:
    """每天每个榜单只留最后一份：{ad_id: [名次, 点赞]}。"""
    try:
        d = SNAP / "tiktok_cc" / _snap_key(params)
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{time.strftime('%Y-%m-%d')}.json").write_text(json.dumps(
            {i["ad_id"]: [i["metrics"]["rank"], i["metrics"]["likes"]] for i in items}), encoding="utf-8")
    except OSError:
        pass


def _tk_snapshot_before(key: str, days: int) -> tuple[str, dict] | None:
    """离今天至少 days 天、且最近的一份快照。"""
    d = SNAP / "tiktok_cc" / key
    if not d.is_dir():
        return None
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - days * DAY))
    olds = sorted(p for p in d.glob("*.json") if p.stem <= cutoff)
    if not olds:
        return None
    try:
        return olds[-1].stem, json.loads(olds[-1].read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# ====================== Meta 广告资料库（公开页） ======================
META_LIB = "https://www.facebook.com/ads/library/"


META_ORDERS = {"impressions": "total_impressions", "recent": "relevancy_monthly_grouped"}


def _meta_url(query: str, country: str, active_only: bool, page_id: str = "", media: str = "video",
              order: str = "impressions") -> str:
    q = {
        "active_status": "active" if active_only else "all", "ad_type": "all",
        "country": (country or "ALL").upper(), "media_type": media or "all",
    }
    if page_id:
        q.update(search_type="page", view_all_page_id=page_id)
    else:
        q.update(search_type="keyword_unordered", q=query)
    if order in META_ORDERS:  # 公开页自带的排序：曝光从高到低 / 最近
        q.update({"sort_data[direction]": "desc", "sort_data[mode]": META_ORDERS[order]})
    return META_LIB + "?" + "&".join(f"{k}={quote(str(v))}" for k, v in q.items())


def _meta_records(blob: str) -> list[dict]:
    """同一组素材（collation）的各个版本会各出一条，只留组头（带 collation_count 的那条）。"""
    dec = json.JSONDecoder()
    out, seen = [], set()
    for m in re.finditer(r'\{"ad_archive_id"\s*:\s*"', blob):
        try:
            o, _ = dec.raw_decode(blob, m.start())
        except ValueError:
            continue
        key = o.get("collation_id") or o.get("ad_archive_id")
        if key in seen or o.get("ad_archive_id") in seen:
            continue
        seen.update({key, o.get("ad_archive_id")})
        out.append(o)
    return out


def _meta_video(s: dict) -> tuple[str, str, str]:
    vids = list(s.get("videos") or [])
    for c in s.get("cards") or []:
        if c.get("video_hd_url") or c.get("video_sd_url"):
            vids.append(c)
    for v in vids:
        if v.get("video_hd_url"):
            return v["video_hd_url"], "hd", v.get("video_preview_image_url") or ""
        if v.get("video_sd_url"):
            return v["video_sd_url"], "sd", v.get("video_preview_image_url") or ""
    return "", "", ""


def _meta_norm(o: dict, country: str) -> dict:
    s = o.get("snapshot") or {}
    url, q, cover = _meta_video(s)
    start, end = o.get("start_date") or 0, o.get("end_date") or 0
    body = ((s.get("body") or {}).get("text") or "").strip()
    title = (s.get("title") or "").strip()
    if not title or "{{" in title:  # 动态创意（DCO）的标题是模板占位符
        title = body.split("\n")[0][:120]
    if not title or "{{" in title:
        title = f"{s.get('page_name') or ''} 视频广告".strip()
    exp = re.search(r"[?&]oe=([0-9A-Fa-f]{8})", url)
    imp = o.get("impressions_with_index") or {}
    return {
        "source": "meta", "platform": "Meta", "ad_id": str(o.get("ad_archive_id")),
        "url": f"{META_LIB}?id={o.get('ad_archive_id')}",
        "title": title, "body": body[:1000],
        "advertiser": s.get("page_name") or o.get("page_name") or "",
        "advertiser_id": str(o.get("page_id") or ""),
        "landing_page": s.get("link_url") or "",
        "cta": s.get("cta_text") or "",
        "countries": o.get("targeted_or_reached_countries") or ([country] if country != "ALL" else []),
        "industry": ", ".join(s.get("page_categories") or []),
        "objective": "",
        "placements": [p.title() for p in o.get("publisher_platform") or []],
        "first_seen": _day(start), "first_seen_basis": "delivery_start" if start else "",
        "last_seen": _day(end), "is_active": o.get("is_active"),
        "active_days": max(1, math.ceil((end - start) / DAY)) if start and end else None,
        "active_days_basis": "delivery" if start and end else "",
        "metrics": {
            "versions": o.get("collation_count"), "page_likes": s.get("page_like_count"),
            "spend": o.get("spend"), "impressions": imp.get("impressions_text"),
            "reach": o.get("reach_estimate"), "currency": o.get("currency") or None,
        },
        "video_url": url, "video_quality": q,
        "video_expires": int(exp.group(1), 16) if exp else None,
        "cover": cover, "duration": None, "width": None, "height": None,
        "display_format": s.get("display_format") or "",
    }


def meta_ads(query: str = "", country: str = "US", active_only: bool = True, page_id: str = "",
             limit: int = 30, video_only: bool = True, order: str = "impressions",
             slot_wait: float = SLOT_WAIT) -> list[dict]:
    if not query and not page_id:
        raise AdlibError("Meta 广告库需要 keyword 或 advertiser_id（主页 id）")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise AdlibError("服务器未安装 playwright，无法读 Meta 广告资料库")
    country = (country or "ALL").upper()
    bodies: list[str] = []
    html = ""
    with _slot(slot_wait), sync_playwright() as pw:
        b = pw.chromium.launch(headless=True, proxy=_browser_proxy(_proxy("meta_lib")))
        try:
            page = b.new_context(locale="en-US", user_agent=UA,
                                 viewport={"width": 1400, "height": 1000}).new_page()

            def on_resp(r):
                if "/api/graphql" in r.url:
                    try:
                        bodies.append(r.text())
                    except Exception:
                        pass
            page.on("response", on_resp)
            page.goto(_meta_url(query, country, active_only, page_id, "video" if video_only else "all", order),
                      timeout=90000, wait_until="domcontentloaded")
            page.wait_for_timeout(6000)
            html = page.content()
            have, still = len(_meta_records(html)), 0
            for _ in range(12):  # 每屏约 30 条；够了或连续两次不再增长就停
                if have >= limit or still >= 2:
                    break
                page.mouse.wheel(0, 6000)
                page.wait_for_timeout(2500)
                n = len(_meta_records(html + "\n".join(bodies)))
                still = still + 1 if n == have else 0
                have = n
        finally:
            b.close()
    recs = _meta_records(html + "\n".join(bodies))
    if not recs and "login" in html[:5000].lower():
        raise AdlibError("Meta 广告资料库要求登录（出口 IP 被风控），换出口后重试")
    items = [_meta_norm(o, country) for o in recs]
    for i, it in enumerate(items, 1):
        it["metrics"]["page_rank"] = i  # 在 Meta 页面排序（默认曝光从高到低）里的名次
    if video_only:
        items = [i for i in items if i["video_url"]]
    return _dedupe_video(items)[:limit]


def _video_key(it: dict) -> str:
    """同一个视频素材：广告主 + 直链路径（去掉签名参数）。"""
    return f"{it.get('advertiser_id') or it.get('advertiser')}|{(it.get('video_url') or '').split('?')[0]}"


def _dedupe_video(items: list[dict]) -> list[dict]:
    """同一广告主用同一个视频投多条广告时只留排在最前的一条，条数记进 metrics.same_video_ads（加量信号）。"""
    out, first = [], {}
    for it in items:
        k = _video_key(it) if it.get("video_url") else None
        if k and k in first:
            head = first[k]
            head["metrics"]["same_video_ads"] = head["metrics"].get("same_video_ads", 1) + 1
            head["active_days"] = max(head.get("active_days") or 0, it.get("active_days") or 0) or None
            continue
        if k:
            first[k] = it
            it["metrics"]["same_video_ads"] = 1
        out.append(it)
    return out


# ====================== 合并、热度、飙升 ======================
def _pct(vals: list) -> list[float]:
    """名次百分位 0~1，None 记 0。"""
    xs = [v if isinstance(v, (int, float)) else -1 for v in vals]
    order = sorted(xs)
    n = len(xs)
    if n <= 1:
        return [1.0 if x >= 0 else 0.0 for x in xs]
    return [0.0 if x < 0 else (sum(1 for o in order if o < x) + 0.5 * (order.count(x) - 1)) / (n - 1)
            for x in xs]


def score(items: list[dict]) -> None:
    """heat：同一来源结果内的相对热度 0~100（不是平台官方数字）；velocity：每天的热度增量。
    TikTok = 点赞、CTR、消耗档位的百分位均值；
    Meta = 页面曝光排序名次（越靠前曝光越高）、投放天数、版本数、主页粉丝的百分位均值。"""
    by_src: dict[str, list[dict]] = {}
    for it in items:
        by_src.setdefault(it["source"], []).append(it)
    for src, group in by_src.items():
        g = lambda k: [x["metrics"].get(k) for x in group]
        if src == "tiktok_cc":
            cols = [_pct(g("likes")), _pct(g("ctr")), _pct(g("cost_level"))]
        elif src == "meta":
            cols = [_pct([-(r or 10 ** 6) for r in g("page_rank")]), _pct([x.get("active_days") for x in group]),
                    _pct(g("versions")), _pct(g("page_likes"))]
        else:
            cols = [_pct([x.get("active_days") for x in group]), _pct(g("likes")),
                    _pct(g("impressions") if any(isinstance(v, (int, float)) for v in g("impressions"))
                         else g("views"))]
        for i, x in enumerate(group):
            x["heat"] = round(100 * sum(c[i] for c in cols) / len(cols), 1)
            age = x.get("active_days") or 0
            m = x["metrics"]
            if src == "tiktok_cc" and isinstance(m.get("likes"), (int, float)) and age:
                x["velocity"] = round(m["likes"] / age, 1)          # 点赞/天
            elif age:
                x["velocity"] = round(x["heat"] / age, 2)  # 热度/投放天数：新素材且曝光靠前的排最前
            else:
                x["velocity"] = None


SORTS = {
    "heat": lambda i: i.get("heat") or 0,
    "active_days": lambda i: i.get("active_days") or 0,
    "recent": lambda i: i.get("first_seen") or "",
    "velocity": lambda i: i.get("velocity") or 0,
    "likes": lambda i: i["metrics"].get("likes") or 0,
    "versions": lambda i: i["metrics"].get("versions") or 0,
    "rank": lambda i: -(i["metrics"].get("rank") or 10 ** 6),
}


def _mark_rising(items: list[dict], window: int) -> dict:
    """飙升：首投在窗口内（新素材），再看和 window 天前的快照比是否新上榜或名次上升。"""
    cutoff = time.strftime("%Y-%m-%d", time.localtime(time.time() - window * DAY))
    bases: dict[str, tuple | None] = {}
    for it in items:
        r = {"new_creative": bool(it.get("first_seen") and it["first_seen"] >= cutoff)}
        key = it.get("snap_key")
        if key and key not in bases:
            bases[key] = _tk_snapshot_before(key, window)
        base = bases.get(key) if key else None
        if base:
            old = base[1].get(it["ad_id"])
            r["vs_date"] = base[0]
            r["new_on_chart"] = old is None
            if old:
                r["rank_change"] = old[0] - it["metrics"]["rank"]
                if isinstance(old[1], (int, float)) and isinstance(it["metrics"].get("likes"), (int, float)):
                    r["likes_growth"] = it["metrics"]["likes"] - old[1]
        it["rising"] = r
    return {"window_days": window,
            "baseline_snapshots": {k: v[0] for k, v in bases.items() if v},
            "note": ("new_creative=首投在窗口内；new_on_chart / rank_change / likes_growth 要有 window 天前的"
                     "榜单快照才有（每天定时快照见 tools/adlib_snapshot.py）")}


# ====================== 一次检索 ======================
def search(spec: dict, progress=lambda m: None) -> dict:
    from . import adlib_vendors
    aid = spec.get("ads_id") or new_id()
    sources = spec.get("sources") or ["tiktok_cc", "meta"]
    countries = [c.strip().upper() for c in (spec.get("countries") or ["US"]) if c.strip()][:10]
    limit = min(spec.get("limit") or 50, MAX_LIMIT)
    per = min(spec.get("per_source") or limit, MAX_LIMIT)
    window = spec.get("window_days")
    keyword = (spec.get("keyword") or "").strip()
    items: list[dict] = []
    errors: list[dict] = []

    for c in countries:
        if "tiktok_cc" in sources:
            progress(f"TikTok Creative Center：{c}…")
            period = spec.get("period") or (7 if (window or 7) <= 7 else 30)
            try:
                got = tk_top_ads(c, period, spec.get("tiktok_order") or "for_you", spec.get("industry"),
                                 spec.get("objective"), spec.get("ad_language") or "", per,
                                 detail_top=spec.get("detail_top") or 0)
                if keyword:  # CC 未登录不能按关键词搜，只能在榜单里按文案过滤
                    kw = keyword.lower()
                    got = [g for g in got if kw in (g["title"] + " " + g["landing_page"]).lower()]
                items += got
                if not got:
                    errors.append({"source": f"tiktok_cc:{c}", "error": "0 条" + (
                        "（未登录不能按关键词搜，只在榜单文案里过滤；去掉 keyword 或换行业试试）" if keyword else "")})
            except Exception as e:
                errors.append({"source": f"tiktok_cc:{c}", "error": str(e)[:300]})
        if "meta" in sources:
            if not keyword and not spec.get("advertiser_id"):
                errors.append({"source": f"meta:{c}", "error": "Meta 需要 keyword 或 advertiser_id"})
            else:
                progress(f"Meta 广告资料库：{c}…")
                try:
                    got = meta_ads(keyword, c, spec.get("active_only", True), spec.get("advertiser_id") or "", per,
                                   order=spec.get("meta_order") or "impressions")
                    items += got
                    if not got:
                        errors.append({"source": f"meta:{c}", "error": "0 条"})
                except Exception as e:
                    errors.append({"source": f"meta:{c}", "error": str(e)[:300]})
    for v in sources:
        if v in adlib_vendors.VENDORS:
            progress(f"商业情报库 {v}…")
            try:
                items += adlib_vendors.search(v, spec, per)
            except Exception as e:
                errors.append({"source": v, "error": str(e)[:300]})

    # 同一条广告在多个国家出现时合并
    merged: dict[tuple, dict] = {}
    for it in items:
        k = (it["source"], it["ad_id"])
        if k in merged:
            for c in it.get("countries") or []:
                if c not in merged[k]["countries"]:
                    merged[k]["countries"].append(c)
            continue
        merged[k] = it
    items = list(merged.values())
    score(items)
    rising = None
    if window:
        rising = _mark_rising(items, window)
        if spec.get("rising_only"):
            items = [i for i in items if i["rising"].get("new_creative") or i["rising"].get("new_on_chart")
                     or (i["rising"].get("rank_change") or 0) > 0]
    if spec.get("min_active_days"):
        items = [i for i in items if (i.get("active_days") or 0) >= spec["min_active_days"]]
    if spec.get("max_active_days"):
        items = [i for i in items if (i.get("active_days") or 10 ** 6) <= spec["max_active_days"]]
    sort = spec.get("sort") or ("velocity" if window else "heat")
    items.sort(key=SORTS.get(sort, SORTS["heat"]), reverse=True)
    items = items[:limit]

    rec = {"ads_id": aid, "created": time.strftime("%Y-%m-%d %H:%M:%S"), "client": spec.get("who", ""),
           "spec": {k: v for k, v in spec.items() if k not in ("who", "base", "ads_id")},
           "count": len(items), "items": items, "errors": errors, "rising": rising, "archives": []}
    save(rec)
    progress(f"广告检索完成：{len(items)} 条")
    return rec


def save(rec: dict) -> None:
    d = DIR / rec["ads_id"]
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / "items.json.tmp"
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(d / "items.json")


def load(ads_id: str) -> dict:
    d = (DIR / ads_id).resolve()
    if not d.is_relative_to(DIR.resolve()) or not (d / "items.json").is_file():
        raise FileNotFoundError(ads_id)
    return json.loads((d / "items.json").read_text(encoding="utf-8"))


# ====================== 原片归档 ======================
def media_rel(it: dict) -> str:
    return f"_adlib/media/{it['source']}/{re.sub(r'[^0-9A-Za-z_-]', '', it['ad_id'])}.mp4"


def archive(items: list[dict], progress=lambda m: None) -> list[dict]:
    """把直链落到本机。已归档的直接复用；直链过期的 TikTok 素材重新取一次详情拿新链接。"""
    out = []
    for n, it in enumerate(items, 1):
        rel = media_rel(it)
        dest = config.RUNS_DIR / rel
        res = {"source": it["source"], "ad_id": it["ad_id"], "ok": False, "file": rel, "error": None}
        if dest.is_file() and dest.stat().st_size > 10_000:
            out.append({**res, "ok": True, "size_mb": round(dest.stat().st_size / 1e6, 2), "cached": True})
            continue
        progress(f"归档 {n}/{len(items)}：{it['title'][:30]}")
        url = it.get("video_url") or ""
        if it["source"] == "tiktok_cc" and (not url or (it.get("video_expires") or 0) < time.time() + 300):
            try:
                url = _tk_best_url((tk_detail(it["ad_id"]) or {}).get("video_info") or {})[0] or url
            except Exception:
                pass
        if not url:
            out.append({**res, "error": "没有视频直链"})
            continue
        # 国内机器连不上海外 CDN：fbcdn 走 Meta 出口，其余（tiktokcdn、厂商存储）走 TikTok 出口
        key = "meta_lib" if ("fbcdn" in url or "facebook" in url) else "tiktok_cc"
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(".part")
            with requests.get(url, stream=True, timeout=60, headers={"User-Agent": UA},
                              proxies=_req_proxies(_proxy(key))) as r:
                if r.status_code != 200:
                    raise AdlibError(f"HTTP {r.status_code}（直链可能已过期，重新检索后再归档）")
                size = 0
                with open(tmp, "wb") as f:
                    for chunk in r.iter_content(1 << 16):
                        f.write(chunk)
                        size += len(chunk)
                        if size > 300 * 1024 * 1024:
                            raise AdlibError("超过 300MB，放弃")
            if size < 10_000:
                raise AdlibError("文件太小，不是视频")
            tmp.replace(dest)
            out.append({**res, "ok": True, "size_mb": round(size / 1e6, 2)})
        except Exception as e:
            dest.with_suffix(".part").unlink(missing_ok=True)
            out.append({**res, "error": str(e)[:300]})
    return out


def sources_status() -> list[dict]:
    from . import adlib_vendors
    rows = [
        {"key": "tiktok_cc", "name": "TikTok Creative Center · Top Ads", "kind": "official_public",
         "enabled": True, "needs": "",
         "filters": ["countries", "industry", "objective", "ad_language", "period(7/30/180)", "tiktok_order"],
         "notes": "未登录不能按关键词搜；周期只有 7/30/180 天，14 天窗口按素材创建时间计算"},
        {"key": "meta", "name": "Meta 广告资料库（公开页）", "kind": "official_public",
         "enabled": True, "needs": "",
         "filters": ["keyword", "advertiser_id", "countries", "active_only"],
         "notes": "非欧盟商业广告无花费/曝光；热度用投放天数 + 版本数 + 主页粉丝"},
    ]
    return rows + adlib_vendors.status()
