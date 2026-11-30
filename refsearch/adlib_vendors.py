"""商业广告情报库适配层：配了 key 才启用，返回和 adlib 一样的统一字段（score 由 adlib 统一算）。

2026-11-30 调研结论（详见接入文档「广告情报」）：
- Foreplay（$99/月 10 万条起，自助）：Meta 为主的爆款库，能按 longest_running 排、按投放天数筛，
  带转写；没有曝光/花费/互动。FOREPLAY_API_KEY。
- ScrapeCreators（一次性买 credit，$47/2.5 万次，永不过期）：Meta 广告库可按曝光排序
  （sort_by=total_impressions），TikTok 官方广告库（只覆盖欧盟+英国等，不含美国）带
  first/last_shown、预估受众。SCRAPECREATORS_API_KEY。
- PiPiADS / BigSpy：官网没有可购买的 API（PiPiADS 据称企业版找销售），暂不接。
"""
import os
import time

import requests

from . import adlib

DAY = 86400
TIMEOUT = 40


def _env(k: str) -> str:
    return os.environ.get(k, "").strip()


def _ts(v) -> int:
    """秒或毫秒 → 秒。"""
    try:
        v = int(v)
    except (TypeError, ValueError):
        return 0
    return v // 1000 if v > 10 ** 11 else v


# ---------------- Foreplay ----------------
FOREPLAY = "https://public.api.foreplay.co"
FOREPLAY_ORDERS = {"active_days": "longest_running", "recent": "newest"}


def _foreplay_days(rd) -> int | None:
    if isinstance(rd, dict):
        for k in ("days", "value", "total_days"):
            if isinstance(rd.get(k), (int, float)):
                return int(rd[k])
    if isinstance(rd, (int, float)):
        return int(rd)
    return None


def _foreplay_norm(a: dict) -> dict:
    start = _ts(a.get("started_running"))
    days = _foreplay_days(a.get("running_duration"))
    if days is None and start:
        days = max(1, int((time.time() - start) // DAY) + 1)
    url = a.get("video") or ""
    for c in a.get("cards") or []:
        if not url and isinstance(c, dict) and c.get("video"):
            url = c["video"]
    return {
        "source": "foreplay", "platform": ", ".join(a.get("publisher_platform") or []) or "Meta",
        "ad_id": str(a.get("ad_id") or a.get("id")),
        "url": a.get("foreplay_url") or (f"https://www.facebook.com/ads/library/?id={a['ad_id']}" if a.get("ad_id") else ""),
        "title": (a.get("headline") or a.get("name") or "")[:300],
        "body": (a.get("description") or "")[:1000],
        "advertiser": a.get("name") or "", "advertiser_id": str(a.get("brand_id") or ""),
        "landing_page": a.get("link_url") or "", "cta": a.get("cta_title") or a.get("cta_type") or "",
        "countries": [], "industry": ", ".join(a.get("niches") or []),
        "objective": "", "placements": [p.title() for p in a.get("publisher_platform") or []],
        "first_seen": adlib._day(start), "first_seen_basis": "delivery_start" if start else "",
        "last_seen": adlib._day(time.time()) if a.get("live") else "",
        "is_active": a.get("live"), "active_days": days, "active_days_basis": "delivery" if days else "",
        "metrics": {"emotional_drivers": a.get("emotional_drivers"), "persona": a.get("persona"),
                    "video_duration": a.get("video_duration")},
        "video_url": url, "video_quality": "", "video_expires": None,
        "cover": a.get("thumbnail") or "", "duration": a.get("video_duration"), "width": None, "height": None,
        "transcript": (a.get("full_transcription") or "")[:4000],
    }


def _foreplay(spec: dict, limit: int) -> list[dict]:
    order = FOREPLAY_ORDERS.get(spec.get("sort") or "") or ("most_relevant" if spec.get("keyword") else "longest_running")
    params: list[tuple] = [("limit", min(250, limit)), ("order", order), ("display_format", "video")]
    if spec.get("keyword"):
        params.append(("query", spec["keyword"]))
    if spec.get("active_only", True):
        params.append(("live", "true"))
    if spec.get("min_active_days"):
        params.append(("running_duration_min_days", spec["min_active_days"]))
    if spec.get("max_active_days"):
        params.append(("running_duration_max_days", spec["max_active_days"]))
    if spec.get("window_days"):
        params.append(("start_date", time.strftime("%Y-%m-%d", time.localtime(time.time() - spec["window_days"] * DAY))))
    path = "/api/discovery/ads"
    if spec.get("advertiser_id"):
        path = "/api/brand/getAdsByPageId"
        params = [p for p in params if p[0] != "query"] + [("page_id", spec["advertiser_id"])]
    r = requests.get(FOREPLAY + path, params=params, timeout=TIMEOUT,
                     headers={"Authorization": f"Bearer {_env('FOREPLAY_API_KEY')}"})
    j = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
    if r.status_code != 200 or j.get("error"):
        raise RuntimeError(f"Foreplay {r.status_code}：{str(j.get('error') or j.get('detail') or r.text)[:200]}")
    return [_foreplay_norm(a) for a in (j.get("data") or [])[:limit]]


# ---------------- ScrapeCreators ----------------
SC = "https://api.scrapecreators.com"


def _sc_get(path: str, params: dict) -> dict:
    r = requests.get(SC + path, params=params, timeout=TIMEOUT,
                     headers={"x-api-key": _env("SCRAPECREATORS_API_KEY")})
    try:
        j = r.json()
    except ValueError:
        j = {}
    if r.status_code != 200 or j.get("success") is False:
        raise RuntimeError(f"ScrapeCreators {r.status_code}：{str(j.get('message') or j.get('error') or r.text)[:200]}")
    return j


def _sc_meta(spec: dict, limit: int) -> list[dict]:
    """Meta 广告库，按曝光从高到低排（我们自己的公开页抓取默认是相关度）。每页 1 credit。"""
    out: list[dict] = []
    for c in (spec.get("countries") or ["ALL"])[:10]:
        params = {"sort_by": "total_impressions", "country": c.upper(), "media_type": "VIDEO",
                  "status": "ACTIVE" if spec.get("active_only", True) else "ALL"}
        if spec.get("advertiser_id"):
            path, params = "/v1/facebook/adLibrary/company/ads", {**params, "pageId": spec["advertiser_id"]}
        elif spec.get("keyword"):
            path, params = "/v1/facebook/adLibrary/search/ads", {**params, "query": spec["keyword"]}
        else:
            raise RuntimeError("ScrapeCreators Meta 需要 keyword 或 advertiser_id")
        got, cursor = [], None
        while len(got) < limit:
            j = _sc_get(path, {**params, **({"cursor": cursor} if cursor else {})})
            rows = j.get("searchResults") or j.get("results") or []
            got += rows
            cursor = j.get("cursor")
            if not rows or not cursor:
                break
        for i, o in enumerate(got[:limit], 1):
            it = adlib._meta_norm(o, c.upper())
            it["source"] = "sc_meta"
            it["metrics"]["impressions_rank"] = i  # 按曝光排序的名次
            out.append(it)
    return out


def _sc_tiktok(spec: dict, limit: int) -> list[dict]:
    """TikTok 官方广告库（欧盟/英国/瑞士/土耳其等，不含美国），按最近展示排序。"""
    if not spec.get("keyword") and not spec.get("advertiser_name"):
        raise RuntimeError("ScrapeCreators TikTok 广告库需要 keyword")
    params = {"query": spec.get("keyword")} if spec.get("keyword") else {"advertiser_name": spec["advertiser_name"]}
    eu = [c for c in (spec.get("countries") or []) if c.upper() not in ("US", "CA", "BR", "MX", "JP", "KR")]
    if eu and len(eu) == 1:
        params["region"] = eu[0].upper()
    if spec.get("window_days"):
        now = int(time.time())
        params.update(start_time=now - spec["window_days"] * DAY, end_time=now)
    rows, cursor = [], None
    while len(rows) < limit:
        j = _sc_get("/v1/tiktok/ad-library/search", {**params, **({"cursor": cursor} if cursor else {})})
        rows += j.get("ads") or []
        cursor = j.get("cursor") if j.get("has_more") else None
        if not cursor:
            break
    out = []
    for a in rows[:limit]:
        first, last = _ts(a.get("first_shown_date")), _ts(a.get("last_shown_date"))
        v = (a.get("videos") or [{}])[0]
        out.append({
            "source": "sc_tiktok", "platform": "TikTok", "ad_id": str(a.get("id")),
            "url": a.get("url") or "", "title": a.get("name") or "", "advertiser": a.get("name") or "",
            "advertiser_id": str(a.get("adv_biz_ids") or ""), "landing_page": "", "cta": "",
            "countries": [params["region"]] if params.get("region") else [], "industry": "", "objective": "",
            "placements": ["TikTok"],
            "first_seen": adlib._day(first), "first_seen_basis": "delivery_start" if first else "",
            "last_seen": adlib._day(last), "is_active": None,
            "active_days": max(1, int((last - first) // DAY) + 1) if first and last else None,
            "active_days_basis": "delivery" if first and last else "",
            "metrics": {"impressions": a.get("impression") or None, "audience": a.get("estimated_audience"),
                        "spend": a.get("spent") or None},
            "video_url": v.get("video_url") or "", "video_quality": "", "video_expires": None,
            "cover": v.get("cover_img") or "", "duration": None, "width": None, "height": None,
        })
    return out


VENDORS: dict[str, dict] = {
    "foreplay": {"name": "Foreplay 广告情报库", "env": "FOREPLAY_API_KEY", "fetch": _foreplay,
                 "notes": "Meta 为主；按投放天数排序/筛选，带转写；没有曝光/花费。$99/月 10 万条起"},
    "sc_meta": {"name": "ScrapeCreators · Meta 广告库（按曝光排序）", "env": "SCRAPECREATORS_API_KEY",
                "fetch": _sc_meta, "notes": "每页 1 credit；sort_by=total_impressions"},
    "sc_tiktok": {"name": "ScrapeCreators · TikTok 官方广告库（欧盟/英国）", "env": "SCRAPECREATORS_API_KEY",
                  "fetch": _sc_tiktok, "notes": "不含美国；带首次/最近展示日期、预估受众"},
}


def status() -> list[dict]:
    return [{"key": k, "name": v["name"], "kind": "vendor", "enabled": bool(_env(v["env"])),
             "needs": "" if _env(v["env"]) else f".env 配 {v['env']}", "filters": [],
             "notes": v["notes"]} for k, v in VENDORS.items()]


def search(key: str, spec: dict, limit: int) -> list[dict]:
    v = VENDORS[key]
    if not _env(v["env"]):
        raise RuntimeError(f"{v['name']} 未配置：.env 里加 {v['env']}")
    return v["fetch"](spec, limit)
