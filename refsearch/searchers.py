"""第 2 步：视频平台检索。统一输出 Video 字典。

- YouTube：优先 YouTube Data API（配了 YOUTUBE_API_KEY），失败回退 yt-dlp 的 ytsearch
- Google 广告透明度中心：官方前端 RPC，视频创意里的 YouTube id 直接可下载
- Meta 广告资料库：Graph API ads_archive（需要身份验证过的 access token）
- B 站：官方搜索接口，需 buvid3 + bili_ticket cookie 和 WBI 签名，否则触发风控
"""
import hashlib
import hmac
import html
import json
import random
import re
import threading
import time
import urllib.parse
from contextlib import contextmanager

import requests

from . import config

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36")

# 线程局部调用元信息：reset_call_meta / last_call_meta 都在同一检索工作线程内完成；
# bypass_cache 也作用于当前工作线程，由 pipeline.run_search(..., fresh=True) 在每个工作线程内显式进入。
_CALL_META = threading.local()


def reset_call_meta() -> None:
    _CALL_META.cache_hit = False
    _CALL_META.backend = None
    _CALL_META.fallback_from_api = False


def last_call_meta() -> dict:
    return {
        "cache_hit": bool(getattr(_CALL_META, "cache_hit", False)),
        "backend": getattr(_CALL_META, "backend", None),
        "fallback_from_api": bool(getattr(_CALL_META, "fallback_from_api", False)),
    }


def _cache_bypassed() -> bool:
    return bool(getattr(_CALL_META, "bypass_cache", False))


@contextmanager
def bypass_cache(enabled: bool = True):
    """在当前线程内临时绕过检索结果磁盘缓存（供 --fresh 基线评测与探针使用）。"""
    prev = getattr(_CALL_META, "bypass_cache", False)
    _CALL_META.bypass_cache = bool(enabled)
    try:
        yield
    finally:
        _CALL_META.bypass_cache = prev


def _proxies(platform: str) -> dict | None:
    """只有登记过的平台才走出口代理：抖音/小红书/优酷在国内直连更快。"""
    if platform not in config.PROXY_PLATFORMS:
        return None
    p = config.proxy_for(platform)
    return {"http": p, "https": p} if p else None



def _video(platform, vid, url, title, channel="", duration=None, views=None,
           thumbnail="", description="", published=""):
    return {
        "platform": platform, "id": vid, "url": url, "title": title,
        "channel": channel, "duration": duration, "views": views,
        "thumbnail": thumbnail, "description": (description or "")[:300],
        "published": published,
    }


# ---------------- YouTube ----------------
# Data API 配额按单位计费：search.list = 100，videos.list = 1（每次最多 50 个 id）。
# 默认 10000 单位/天 ≈ 100 次搜索，所以结果要缓存，且当天用完就回退 yt-dlp。
_ORIG_YT_RUNS = config.RUNS_DIR
_YT_QUOTA_FILE = config.RUNS_DIR / "_yt_quota.json"
_YT_CACHE_DIR = config.RUNS_DIR / "_yt_cache"
_yt_lock = threading.Lock()


def _yt_quota_file():
    if _YT_QUOTA_FILE != _ORIG_YT_RUNS / "_yt_quota.json":
        return _YT_QUOTA_FILE
    return config.RUNS_DIR / "_yt_quota.json"


def _yt_cache_key(query: str, limit: int, region: str = "", order: str = "") -> str:
    # 必须带上 region/order：否则 "coffee"(US) 和 "coffee"(KR) 会命中同一份缓存，
    # 用户拿到的是别的国家的结果，而且看不出来。
    return hashlib.sha1(f"{query}|{limit}|{region}|{order}".encode()).hexdigest()


def _yt_cache_get(query: str, limit: int, region: str = "", order: str = "") -> list[dict] | None:
    if _cache_bypassed():
        return None
    p = _YT_CACHE_DIR / f"{_yt_cache_key(query, limit, region, order)}.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() - d.get("t", 0) > config.YOUTUBE_CACHE_TTL:
        return None
    v = d.get("v")
    if v is not None:
        _CALL_META.cache_hit = True
        _CALL_META.backend = d.get("backend") or "cache"
        return [dict(x) for x in v]
    return None


def _yt_cache_put(query: str, limit: int, videos: list[dict],
                  region: str = "", order: str = "", backend: str = "") -> None:
    try:
        _YT_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        p = _YT_CACHE_DIR / f"{_yt_cache_key(query, limit, region, order)}.json"
        tmp = p.with_suffix(".tmp")
        payload = {"t": time.time(), "v": videos}
        if backend:
            payload["backend"] = backend
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def _yt_take_quota(cost: int) -> bool:
    day = time.strftime("%Y-%m-%d")
    qf = _yt_quota_file()
    with _yt_lock:
        try:
            q = json.loads(qf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            q = {}
        used = q.get(day, 0)
        if used + cost > config.YOUTUBE_DAILY_QUOTA:
            return False
        try:
            qf.parent.mkdir(parents=True, exist_ok=True)
            tmp = qf.with_suffix(".tmp")
            tmp.write_text(json.dumps({day: used + cost}), encoding="utf-8")
            tmp.replace(qf)
        except OSError:
            pass
        return True


def _iso_dur(s: str) -> int | None:
    """PT1M30S → 90"""
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", s or "")
    if not m:
        return None
    d, h, mi, se = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + se


def _youtube_api(query: str, limit: int, region: str = "", order: str = "") -> list[dict]:
    if not _yt_take_quota(100):
        raise RuntimeError("YouTube Data API 当日配额已用完")
    params = {"key": config.YOUTUBE_API_KEY, "part": "snippet", "type": "video",
              "q": query, "maxResults": min(50, max(1, limit))}
    if region:
        params["regionCode"] = region.upper()
    if order:
        params["order"] = order
    r = requests.get("https://www.googleapis.com/youtube/v3/search", timeout=20,
                     proxies=_proxies("youtube"), params=params)
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"].get("message", "YouTube API 错误"))
    entries = j.get("items") or []
    return _yt_enrich(entries)


def _yt_enrich(entries: list[dict]) -> list[dict]:
    """search.list / videos.list 的条目 → 统一字段。videos.list 补时长和播放量，1 单位。"""
    ids = []
    for e in entries:
        vid = e.get("id")
        if isinstance(vid, dict):
            vid = vid.get("videoId")
        if vid:
            ids.append(vid)
    stats = {}
    if ids and _yt_take_quota(1):
        vr = requests.get("https://www.googleapis.com/youtube/v3/videos", timeout=20,
                          proxies=_proxies("youtube"),
                          params={"key": config.YOUTUBE_API_KEY,
                                  "part": "contentDetails,statistics", "id": ",".join(ids)}).json()
        stats = {v["id"]: v for v in vr.get("items") or []}
    out = []
    for e in entries:
        vid = e.get("id")
        if isinstance(vid, dict):
            vid = vid.get("videoId")
        if not vid:
            continue
        sn = e.get("snippet") or {}
        th = sn.get("thumbnails") or {}
        thumb = (th.get("maxres") or th.get("high") or th.get("medium") or th.get("default") or {}).get("url")
        v = stats.get(vid) or {}
        out.append(_video(
            "YouTube", vid, f"https://www.youtube.com/watch?v={vid}", sn.get("title", ""),
            sn.get("channelTitle", ""), _iso_dur((v.get("contentDetails") or {}).get("duration")),
            (v.get("statistics") or {}).get("viewCount"), thumb or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            sn.get("description") or "", (sn.get("publishedAt") or "")[:10],
        ))
    return out


def _youtube_trending(region: str, limit: int = 25, category: str = "") -> list[dict]:
    """某国家/地区的热门视频榜（chart=mostPopular）。

    比 search.list 便宜 100 倍：videos.list 只要 1 单位，search.list 要 100。
    查"某国爆款"应该用这个，而不是拿关键词去搜再按播放量排。
    """
    params = {"key": config.YOUTUBE_API_KEY, "part": "snippet,statistics,contentDetails",
              "chart": "mostPopular", "regionCode": (region or "US").upper(),
              "maxResults": min(50, max(1, limit))}
    if category:
        params["videoCategoryId"] = str(category)
    if not _yt_take_quota(1):
        raise RuntimeError("YouTube Data API 当日配额已用完")
    r = requests.get("https://www.googleapis.com/youtube/v3/videos", timeout=20,
                     proxies=_proxies("youtube"), params=params)
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"].get("message", "YouTube API 错误"))
    # 已带 part=statistics，直接构造，不再多花 1 单位
    out = []
    for e in j.get("items") or []:
        vid = e.get("id")
        sn = e.get("snippet") or {}
        th = sn.get("thumbnails") or {}
        thumb = (th.get("maxres") or th.get("high") or th.get("medium") or th.get("default") or {}).get("url")
        out.append(_video(
            "YouTube", vid, f"https://www.youtube.com/watch?v={vid}", sn.get("title", ""),
            sn.get("channelTitle", ""), _iso_dur((e.get("contentDetails") or {}).get("duration")),
            (e.get("statistics") or {}).get("viewCount"), thumb or f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            sn.get("description") or "", (sn.get("publishedAt") or "")[:10],
        ))
    return out


def _youtube_ytdlp(query: str, limit: int) -> list[dict]:
    import yt_dlp

    opts = {"quiet": True, "no_warnings": True, "extract_flat": True, "skip_download": True}
    proxy = config.proxy_for("youtube")
    if proxy:
        opts["proxy"] = proxy
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(f"ytsearch{limit}:{query}", download=False)
    out = []
    for e in info.get("entries") or []:
        if not e or not e.get("id"):
            continue
        thumbs = e.get("thumbnails") or []
        out.append(_video(
            "YouTube", e["id"], e.get("url") or f"https://www.youtube.com/watch?v={e['id']}",
            e.get("title", ""), e.get("channel") or e.get("uploader") or "",
            int(e["duration"]) if e.get("duration") else None, e.get("view_count"),
            thumbs[-1]["url"] if thumbs else f"https://i.ytimg.com/vi/{e['id']}/hqdefault.jpg",
            e.get("description") or "",
        ))
    return out


def search_youtube(query: str, limit: int = 8, region: str = "", order: str = "",
                   skip_api: bool = False) -> list[dict]:
    """YouTube 检索。

    region（ISO 国家码，如 US/KR/JP）和 order（date/rating/relevance/title/videoCount/viewCount）
    只在配了 YOUTUBE_API_KEY 且 skip_api=False 时生效；没 key 或 skip_api=True 走 yt-dlp 时忽略。
    想要"某国爆款榜"用它下面的 youtube_trending()，那个便宜 100 倍。
    """
    hit = _yt_cache_get(query, limit, region, order)
    if hit is not None:
        return hit
    backend = "ytdlp"
    if config.YOUTUBE_API_KEY and not skip_api:
        try:
            out = _youtube_api(query, limit, region, order)
            backend = "api"
        except Exception:
            _CALL_META.fallback_from_api = True
            out = _youtube_ytdlp(query, limit)
            backend = "ytdlp"
    else:
        out = _youtube_ytdlp(query, limit)
    _CALL_META.backend = backend
    if out:
        _yt_cache_put(query, limit, out, region, order, backend=backend)
    return out


def youtube_trending(region: str = "US", limit: int = 25, category: str = "") -> list[dict]:
    """某国热门视频榜。没配 key 时抛 RuntimeError（该能力只能走官方 API）。"""
    if not config.YOUTUBE_API_KEY:
        raise RuntimeError("需要配置 YOUTUBE_API_KEY 才能取热门榜")
    key = f"__trending__|{region}|{category}"
    hit = _yt_cache_get(key, limit)
    if hit is not None:
        return hit
    out = _youtube_trending(region, limit, category)
    if out:
        _yt_cache_put(key, limit, out)
    return out


# ---------------- Google 广告透明度中心 ----------------
# 没有官方 API，前端走 adstransparency.google.com/anji/_/rpc 的私有 RPC。
# 视频创意本身不直接给 mp4，但预览 JS 里有 YouTube 视频 id，转成 watch 链接后
# 就能复用平台的解析/下载链路（/resolve、下载队列都认识 YouTube）。
_GADS = "https://adstransparency.google.com"
_YTID_RE = re.compile(
    r"(?:i\.ytimg\.com/vi/|youtu\.be/|youtube\.com/(?:watch\?v=|embed/|shorts/))([\w-]{11})")
_MEDIA_RE = re.compile(r'https?://[^\s"\'<>\\]*(?:googlevideo\.com|\.mp4)[^\s"\'<>\\]*')
# Google 对这个私有接口按 IP 限流，短时间批量取创意会被 429：放慢节奏、多出口轮换、结果缓存
_GADS_PACE = {"lock": threading.Lock(), "last": 0.0}
_GADS_GAP = 0.8
_GADS_PROXY_IDX = [0]
_GADS_RATE_HIT = {"t": 0.0}
_GADS_BLOCK = {"until": 0.0}
_GADS_CACHE_DIR = config.RUNS_DIR / "_gads_cache"


def _gads_proxy() -> dict | None:
    """gads 可以配多个出口轮换（GADS_PROXY_URLS），被限流时换下一个。"""
    urls = config.GADS_PROXY_URLS or [config.proxy_for("gads")]
    urls = [u for u in urls if u]
    if not urls:
        return None
    p = urls[_GADS_PROXY_IDX[0] % len(urls)]
    return {"http": p, "https": p}


def _gads_http(method: str, url: str, **kw):
    with _GADS_PACE["lock"]:  # 只拉开请求起点，网络等待不占锁
        wait = _GADS_GAP - (time.time() - _GADS_PACE["last"])
        if wait > 0:
            time.sleep(wait)
        _GADS_PACE["last"] = time.time()
    r = requests.request(method, url, proxies=_gads_proxy(), **kw)
    if r.status_code == 429:
        _GADS_RATE_HIT["t"] = time.time()
        _GADS_BLOCK["until"] = time.time() + 300  # 一段时间内直接放弃，别每个关键词都去撞墙
        _GADS_PROXY_IDX[0] += 1  # 下次换出口
    return r


def _gads_rpc(path: str, body: dict) -> dict:
    for attempt in range(2):
        r = _gads_http("POST", _GADS + path, timeout=25, params={"authuser": ""},
                       data={"f.req": json.dumps(body, separators=(",", ":"))},
                       headers={"User-Agent": UA, "X-Same-Domain": "1",
                                "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
                                "Origin": _GADS, "Referer": _GADS + "/"})
        if r.status_code == 200:
            text = r.text[4:] if r.text.startswith(")]}'") else r.text
            return json.loads(text)
        if r.status_code != 429:
            break
        time.sleep(2.5)
    raise RuntimeError(f"Google 广告透明度接口返回 {r.status_code}")


def _gads_advertiser(query: str) -> tuple[str, str] | None:
    """关键词 → 广告主。品牌名通常在查询开头，所以从短到长试；都不行就当作域名查。
    仅在接口正常返回 200 且确实无广告主时返回 None；全部请求报错或遇到 429 时向上抛出异常。"""
    words = query.split()
    last_err: Exception | None = None
    had_ok = False
    for q in dict.fromkeys([words[0] if words else query, " ".join(words[:2]), query]):
        if not q:
            continue
        try:
            j = _gads_rpc("/anji/_/rpc/SearchService/SearchSuggestions", {"1": q, "2": 10, "3": 0})
            had_ok = True
        except Exception as e:
            last_err = e
            if "429" in str(e):
                raise
            continue
        for s in j.get("1") or []:
            adv = s.get("1") or {}
            if adv.get("2"):
                return adv["2"], adv.get("1", "")
    try:
        j = _gads_rpc("/anji/_/rpc/SearchService/SearchCreatives",
                      {"2": 40, "3": {"12": {"1": query}}, "7": {"1": 1}})
        had_ok = True
    except Exception as e:
        last_err = e
        if not had_ok or "429" in str(e):
            raise
        return None
    for a in j.get("1") or []:
        if a.get("1"):
            return a["1"], a.get("12", "")
    return None


def _gads_media(preview_url: str) -> tuple[str, str]:
    """预览编译产物里挖 YouTube id；挖不到再看有没有直链 mp4。返回 (url, 封面)。"""
    try:
        js = _gads_http("GET", preview_url, timeout=20, headers={"User-Agent": UA}).text
    except Exception:
        return "", ""
    m = _YTID_RE.search(js)
    if m:
        vid = m.group(1)
        return (f"https://www.youtube.com/watch?v={vid}",
                f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg")
    m = _MEDIA_RE.search(js)
    return (m.group(0), "") if m else ("", "")


def _yt_meta(url: str) -> dict:
    try:
        return requests.get("https://www.youtube.com/oembed", timeout=12,
                            proxies=_proxies("youtube"),
                            params={"url": url, "format": "json"}).json()
    except Exception:
        return {}


def _gads_cache_get(query: str, limit: int) -> list[dict] | None:
    if _cache_bypassed():
        return None
    p = _GADS_CACHE_DIR / f"{hashlib.sha1(f'{query}|{limit}'.encode()).hexdigest()}.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if time.time() - d.get("t", 0) <= 21600 and d.get("v") is not None:
        _CALL_META.cache_hit = True
        return [dict(x) for x in d["v"]]
    return None


def _gads_cache_put(query: str, limit: int, videos: list[dict]) -> None:
    try:
        _GADS_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        p = _GADS_CACHE_DIR / f"{hashlib.sha1(f'{query}|{limit}'.encode()).hexdigest()}.json"
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"t": time.time(), "v": videos}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(p)
    except OSError:
        pass


def search_gads(query: str, limit: int = 8) -> list[dict]:
    hit = _gads_cache_get(query, limit)
    if hit is not None:
        return hit
    if time.time() < _GADS_BLOCK["until"]:
        raise RuntimeError("Google 广告透明度触发 429 限流冷却中")
    adv = _gads_advertiser(query)
    if not adv:
        return []
    aid, name = adv
    j = _gads_rpc("/anji/_/rpc/SearchService/SearchCreatives",
                  {"2": min(100, max(limit * 5, 40)),
                   "3": {"12": {"1": "", "2": True}, "13": {"1": [aid]}}, "7": {"1": 1}})
    items = [i for i in (j.get("1") or []) if i.get("4") == 3 and i.get("2")]
    items = items[:min(len(items), max(limit * 3, 12))]

    out, seen = [], set()
    for it in items:  # 逐个取，命中限流就停：创意很多，没必要为凑数把 IP 打黑
        if len(out) >= limit:
            break
        preview = ((it.get("3") or {}).get("1") or {}).get("4") or ""
        if not preview:
            continue
        url, thumb = _gads_media(preview)
        if time.time() - _GADS_RATE_HIT["t"] < 1:  # 刚被限流，这一轮不再请求
            break
        if not url or url in seen:
            continue
        seen.add(url)
        title, channel = "", ""
        if "youtube.com" in url:
            meta = _yt_meta(url)
            title, channel = meta.get("title", ""), meta.get("author_name", "")
        ts = ((it.get("6") or {}).get("1") or "")
        published = time.strftime("%Y-%m-%d", time.localtime(int(ts))) if str(ts).isdigit() else ""
        out.append(_video(
            "Google广告透明度", it["2"], url, title or f"{name} 视频广告", channel or name,
            None, None, thumb,
            "Google 广告透明度中心的在投视频广告（按域名/关键词检索到的创意）", published))
    if out:
        _gads_cache_put(query, limit, out)
    return out


# ---------------- Meta 广告资料库 ----------------
# 官方 Graph API：ads_archive。需要完成身份验证的 access token；
# 国内直连不通，走出口代理。拿不到视频直链时退回 ad_snapshot_url（可打开原广告页）。
_META_VID_RE = re.compile(r'"(?:video_hd_url|video_sd_url|video_url)"\s*:\s*"([^"]+)"')


def _meta_video(snapshot_url: str) -> str:
    if not snapshot_url:
        return ""
    try:
        t = requests.get(snapshot_url, timeout=20, proxies=_proxies("meta"),
                         headers={"User-Agent": UA}).text
    except Exception:
        return ""
    m = _META_VID_RE.search(t)
    return m.group(1).replace("\\/", "/") if m else ""


def search_meta_ads(query: str, limit: int = 8, wait_timeout: float = 90) -> list[dict]:
    hit = _gads_cache_get("meta:" + query, limit)
    if hit is not None:
        return hit
    out = (_meta_graph(query, limit) if config.META_AD_LIBRARY_TOKEN
           else _meta_scrape(query, limit, wait_timeout=wait_timeout))
    if out:
        _gads_cache_put("meta:" + query, limit, out)
    return out


# 没有 access token 时走公开广告库页面：渲染后用位置把 <video> 归属到广告卡片上。
# 只有完成身份验证的开发者账号才能用 Graph API，而验证要等；这条路当天就能用。
_META_CARD_ID = re.compile(r"Library ID:\s*(\d+)")
_META_START = re.compile(r"Started running on (\w{3} \d{1,2}, \d{4})")


def _meta_scrape(query: str, limit: int, wait_timeout: float = 90) -> list[dict]:
    # 先用 adlib 解析页面内嵌的广告 JSON（按曝光排序、带投放天数/版本数）；
    # 页面结构改版导致未解析出记录或字段异常时，再退回按 DOM 位置归属。
    # 无头浏览器槽位繁忙、未安装 playwright、导航超时或出口 IP 被登录墙拦截时直接抛错，避免重复拉起第二次 Chromium。
    country = (config.META_AD_LIBRARY_COUNTRIES or ["US"])[0].strip() or "US"
    got: list[dict] = []
    fallback_dom = False
    # 槽位由 adlib.meta_ads 自己按 wait_timeout 获取；这里不能再套一层，否则嵌套占两个槽位（槽位=1 时必然超时）
    try:
        from . import adlib
        got = adlib.meta_ads(query, country, True, "", limit, slot_wait=wait_timeout)
    except config.BrowserBusyError:
        raise
    except (LookupError, TypeError, ValueError, AttributeError):
        fallback_dom = True
    except Exception as e:
        raise RuntimeError(f"Meta 广告库抓取失败：{str(e)[:200]}") from e
    if got:
        _CALL_META.backend = "adlib_graphql"
        return [_video(
            "Meta 广告库", g["ad_id"],
            (g.get("video_url") or "").split("&bytestart")[0].split("&byteend")[0],
            g["title"][:120] or f"{g['advertiser']} 视频广告",
            g["advertiser"], None, None, g["cover"],
            f"Meta 广告资料库在投视频广告；广告主：{g['advertiser']}；开始投放：{g['first_seen'] or '未知'}，"
            f"已投 {g['active_days'] or '?'} 天，{g['metrics'].get('versions') or 1} 个版本。素材文案：{g.get('body') or g['title']}",
            g["first_seen"]) for g in got if g.get("video_url")]
    out = _meta_scrape_dom(query, limit, wait_timeout=wait_timeout)
    if out or fallback_dom:
        _CALL_META.backend = "dom_fallback"
    return out


def _meta_scrape_dom(query: str, limit: int, wait_timeout: float = 90) -> list[dict]:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise RuntimeError("服务器未安装 playwright，无法抓取 Meta 广告库")
    from .resolve import _chrome_path

    country = (config.META_AD_LIBRARY_COUNTRIES or ["US"])[0].strip() or "US"
    url = ("https://www.facebook.com/ads/library/?active_status=active&ad_type=all"
           f"&country={country}&search_type=keyword_unordered&media_type=video&q={urllib.parse.quote(query)}")
    proxy = config.proxy_for("meta") or config.active_proxy()
    if proxy.startswith("socks5h://"):  # Chromium 不认 socks5h，它不支持代理侧解析 DNS
        proxy = "socks5://" + proxy[len("socks5h://"):]
    with config.browser_slot(timeout=wait_timeout):
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(
                    headless=True,
                    executable_path=_chrome_path(),
                    proxy={"server": proxy} if proxy else None,
                    args=["--no-sandbox", "--disable-dev-shm-usage"],
                )
                try:
                    page = browser.new_context(
                        locale="en-US", viewport={"width": 1400, "height": 1000},
                        user_agent=UA).new_page()
                    page.goto(url, timeout=90000, wait_until="domcontentloaded")
                    page.wait_for_timeout(8000)
                    for _ in range(2):  # 往下滚两屏，够 limit 条就停
                        page.mouse.wheel(0, 2500)
                        page.wait_for_timeout(2200)
                    raw = page.evaluate("""() => {
                      const cards = [];
                      for (const d of document.querySelectorAll('div')) {
                        const t = d.innerText || '';
                        if (!/Library ID:\\s*\\d+/.test(t) || t.length > 1200) continue;
                        const r = d.getBoundingClientRect();
                        cards.push({text: t, top: r.top, bottom: r.bottom});
                      }
                      const vids = [...document.querySelectorAll('video')].map(v => {
                        const r = v.getBoundingClientRect();
                        return {src: v.src || v.currentSrc || '', top: r.top, bottom: r.bottom};
                      });
                      return {cards, vids};
                    }""")
                finally:
                    browser.close()
        except Exception as e:
            raise RuntimeError(f"Meta 广告库抓取失败：{str(e)[:200]}") from e

    out, seen = [], set()
    for v in raw.get("vids") or []:
        if len(out) >= limit or not v.get("src"):
            continue
        mid = (v["top"] + v["bottom"]) / 2
        # 位置落在哪个卡片里就归给谁；卡片有嵌套，取最内层（最矮）的那张
        hits = sorted((c for c in raw.get("cards") or []
                       if c["top"] - 40 <= mid <= c["bottom"] + 40),
                      key=lambda c: c["bottom"] - c["top"])
        if not hits:
            continue
        text = hits[0]["text"]
        m = _META_CARD_ID.search(text)
        if not m or m.group(1) in seen:
            continue
        seen.add(m.group(1))
        lines = [x.strip() for x in text.split("\n") if x.strip()]
        page_name, body = "", ""
        if "Sponsored" in lines:
            i = lines.index("Sponsored")
            page_name = lines[i - 1] if i else ""
            rest = [x for x in lines[i + 1:] if x not in ("See ad details", "Open Dropdown",
                                                          "This ad has multiple versions")]
            body = rest[0] if rest else ""
        start = _META_START.search(text)
        published = ""
        if start:
            try:
                published = time.strftime("%Y-%m-%d", time.strptime(start.group(1), "%b %d, %Y"))
            except ValueError:
                published = ""
        out.append(_video(
            "Meta 广告库", m.group(1), v["src"].split("&bytestart")[0].split("&byteend")[0],
            (body or f"{page_name} 视频广告")[:120], page_name, None, None, "",
            f"Meta 广告资料库在投视频广告；广告主：{page_name}；开始投放：{published or '未知'}。素材文案：{body}",
            published))
    return out


def _meta_graph(query: str, limit: int) -> list[dict]:
    countries = [c.strip() for c in config.META_AD_LIBRARY_COUNTRIES if c.strip()]
    r = requests.get(
        f"https://graph.facebook.com/{config.META_AD_LIBRARY_VERSION}/ads_archive",
        timeout=25, proxies=_proxies("meta"),
        params={"access_token": config.META_AD_LIBRARY_TOKEN, "search_terms": query,
                "ad_reached_countries": json.dumps(countries), "ad_type": "ALL",
                "fields": ("id,page_name,ad_creative_bodies,ad_snapshot_url,"
                           "ad_delivery_start_time,ad_delivery_stop_time,publisher_platforms"),
                "limit": min(50, max(1, limit * 2))})
    j = r.json()
    if "error" in j:
        raise RuntimeError(j["error"].get("message", "Meta 广告资料库错误"))
    out = []
    for it in (j.get("data") or [])[:limit]:
        body = (it.get("ad_creative_bodies") or [""])[0]
        snap = it.get("ad_snapshot_url") or ""
        out.append(_video(
            "Meta 广告库", it.get("id", ""), _meta_video(snap) or snap,
            body[:120] or it.get("page_name", ""), it.get("page_name", ""),
            None, None, "",
            f"Meta 广告资料库在投视频广告；广告主：{it.get('page_name', '')}。素材文案：{body}",
            (it.get("ad_delivery_start_time") or "")[:10],
        ))
    return out


# ---------------- Bilibili ----------------
_MIXIN = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
          33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40, 61,
          26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36,
          20, 34, 44, 52]


class _Bili:
    """维护一个带风控 cookie 和 WBI 密钥的会话，串行请求以免触发限流。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.session = None
        self.mixin_key = None
        self.created = 0.0

    def _init(self):
        s = requests.Session()
        s.headers.update({"User-Agent": UA, "Referer": "https://search.bilibili.com/"})
        if config.BILIBILI_COOKIE:
            # 已登录用户的 cookie，风控宽松得多
            for kv in config.BILIBILI_COOKIE.split(";"):
                if "=" in kv:
                    k, v = kv.strip().split("=", 1)
                    s.cookies.set(k, v, domain=".bilibili.com")
        s.get("https://www.bilibili.com/", timeout=15)
        if "buvid3" not in s.cookies:
            spi = s.get("https://api.bilibili.com/x/frontend/finger/spi", timeout=15).json()["data"]
            s.cookies.set("buvid3", spi["b_3"], domain=".bilibili.com")
            s.cookies.set("buvid4", spi["b_4"], domain=".bilibili.com")
        ts = int(time.time())
        sign = hmac.new(b"XgwSnGZ1p", f"ts{ts}".encode(), hashlib.sha256).hexdigest()
        tk = s.post("https://api.bilibili.com/bapis/bilibili.api.ticket.v1.Ticket/GenWebTicket",
                    params={"key_id": "ec02", "hexsign": sign, "context[ts]": ts, "csrf": ""},
                    timeout=15).json()
        if tk.get("code") == 0:
            s.cookies.set("bili_ticket", tk["data"]["ticket"], domain=".bilibili.com")
        wbi = s.get("https://api.bilibili.com/x/web-interface/nav", timeout=15).json()["data"]["wbi_img"]
        key = lambda u: u.rsplit("/", 1)[1].split(".")[0]
        raw = key(wbi["img_url"]) + key(wbi["sub_url"])
        self.mixin_key = "".join(raw[i] for i in _MIXIN)[:32]
        self.session = s
        self.created = time.time()

    def _get(self, path: str, params: dict) -> dict:
        params = {**params, "wts": int(time.time())}
        q = urllib.parse.urlencode(sorted(params.items()))
        params["w_rid"] = hashlib.md5((q + self.mixin_key).encode()).hexdigest()
        return self.session.get(f"https://api.bilibili.com{path}", params=params, timeout=15).json()

    def _try(self, query: str) -> list | None:
        """依次尝试两个搜索接口；被风控（返回 v_voucher）或凭证失效时重建会话后重试。"""
        r = self._get("/x/web-interface/wbi/search/type",
                      {"search_type": "video", "keyword": query, "page": 1})
        data = r.get("data") or {}
        if r.get("code") == 0 and "result" in data:
            return data["result"] or []
        # code!=0 或 code==0 但无 result（命中 v_voucher 风控）均需重建会话刷新 buvid3 / bili_ticket
        self._init()
        time.sleep(1)
        r = self._get("/x/web-interface/wbi/search/all/v2", {"keyword": query})
        data = r.get("data") or {}
        if r.get("code") == 0 and "result" in data:
            for blk in data["result"] or []:
                if blk.get("result_type") == "video":
                    return blk.get("data") or []
            return []
        self.session = None
        return None

    def search(self, query: str, limit: int) -> list[dict]:
        with self.lock:
            items = None
            for attempt in range(2):
                if not self.session or time.time() - self.created > 1800:
                    self._init()
                items = self._try(query)
                if items is not None:
                    break
                time.sleep(4 * (attempt + 1))  # 风控冷却
            time.sleep(1.2 + random.random())  # 礼貌间隔，降低触发风控概率
            if items is None:
                hint = "" if config.BILIBILI_COOKIE else "（可在 .env 配置 BILIBILI_COOKIE 缓解）"
                raise RuntimeError(f"B 站风控拦截{hint}")
            data = {"result": items}
        out = []
        for v in (data.get("result") or [])[:limit]:
            pic = v.get("pic", "")
            out.append(_video(
                "Bilibili", v["bvid"], f"https://www.bilibili.com/video/{v['bvid']}",
                html.unescape(re.sub(r"<[^>]+>", "", v.get("title", ""))),
                v.get("author", ""), _dur(v.get("duration")), v.get("play"),
                ("https:" + pic) if pic.startswith("//") else pic,
                v.get("description", ""),
                time.strftime("%Y-%m-%d", time.localtime(v["pubdate"])) if v.get("pubdate") else "",
            ))
        return out


def _dur(s) -> int | None:
    if not s:
        return None
    try:
        parts = [int(p) for p in str(s).split(":")]
    except ValueError:
        return None
    sec = 0
    for p in parts:
        sec = sec * 60 + p
    return sec


_bili = _Bili()


_bili_blocked_until = 0.0


def search_bilibili(query: str, limit: int = 8) -> list[dict]:
    """优先用 B 站官方接口（有播放量、发布时间）；被风控时改走必应检索 B 站视频，
    并熔断 10 分钟，期间直接走必应，避免每次都白等退避重试。"""
    global _bili_blocked_until
    if time.time() >= _bili_blocked_until:
        try:
            return _bili.search(query, limit)
        except RuntimeError:
            _bili_blocked_until = time.time() + 600
    return _bing_site(query, limit, "bilibili.com", ("bilibili", "B站"))


# ---------------- 必应视频（聚合多个视频站） ----------------
# 必应视频结果页的每条结果都带 vrhm 属性（JSON），含真实地址、时长、标题、缩略图 id。
# 中文站（cn.bing.com）主要覆盖 B 站 / 抖音 / 爱奇艺 / 腾讯视频；
# 国际站（www.bing.com）能覆盖 iSpot.tv、Ads of the World、CulturePub 等广告库。
_DOMAINS = {
    "bilibili.com": "Bilibili", "douyin.com": "抖音", "iqiyi.com": "爱奇艺", "v.qq.com": "腾讯视频",
    "youku.com": "优酷", "ixigua.com": "西瓜视频", "sohu.com": "搜狐视频", "weibo.com": "微博",
    "youtube.com": "YouTube", "vimeo.com": "Vimeo", "ispot.tv": "iSpot.tv",
    "adsoftheworld.com": "Ads of the World", "culturepub.fr": "CulturePub", "thedrum.com": "The Drum",
    "adforum.com": "AdForum", "lbbonline.com": "LBB", "shots.net": "shots",
    "adweek.com": "Adweek", "xinpianchang.com": "新片场", "digitaling.com": "数英", "acfun.cn": "AcFun",
    "dailymotion.com": "Dailymotion", "superbowl-ads.com": "Super Bowl Ads", "bestadsontv.com": "Best Ads on TV",
}
_bing_lock = threading.Semaphore(4)  # 限制并发，避免被必应限流
_bing_session = requests.Session()
_bing_session.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})


def _platform_of(url: str) -> str:
    host = urllib.parse.urlparse(url).netloc.lower()
    for dom, name in _DOMAINS.items():
        if host == dom or host.endswith("." + dom):
            return name
    return host.removeprefix("www.")


def _bing_videos(host: str, query: str, limit: int, only: str | None = None) -> list[dict]:
    with _bing_lock:
        r = _bing_session.get(f"https://{host}/videos/search", params={"q": query}, timeout=15)
    r.raise_for_status()
    t = r.text
    out, seen = [], set()
    for raw in re.findall(r'vrhm="([^"]+)"', t):
        try:
            i = json.loads(html.unescape(raw))
        except ValueError:
            continue
        url = i.get("purl") or i.get("pgurl") or ""
        if not url.startswith("http") or url in seen:
            continue
        if only and only not in url:
            continue
        seen.add(url)
        m = re.match(r"更多\s*(.+?)\s*视频$|More from\s*(.+)$", (i.get("capt") or {}).get("crtnamemore", ""))
        channel = (m.group(1) or m.group(2)) if m else ""
        c = canonical(url)
        vid = _vid_of(c)
        out.append(_video(
            _platform_of(url), vid, c, html.unescape(i.get("vt", "")), channel,
            _dur(i.get("du")), None,
            f"https://tse1.mm.bing.net/th?id={i['thid']}&w=480&h=270&c=7" if i.get("thid") else "",
        ))
        if len(out) >= limit:
            break
    return out


_GENERIC_TERMS = re.compile(r"广告片|广告|宣传片|短片|视频|测评|开箱|tvc|抖音|douyin")


def _title_matches(title: str, query: str) -> bool:
    """标题是否和检索词相关。
    先看空格分出的词是否出现在标题里；中文关键词常常不带空格（“元气森林气泡水广告”整个当一个词，
    永远不会出现在标题里），所以再去掉“广告/视频”这类泛词，拆成 2 字组，命中 2 个以上就算相关。"""
    t, q = title.lower(), query.lower()
    if any(w in t for w in q.split() if len(w) >= 2):
        return True
    core = re.sub(r"\s+", "", _GENERIC_TERMS.sub("", q))
    grams = {core[i:i + 2] for i in range(len(core) - 1)}
    return bool(grams) and sum(g in t for g in grams) >= min(2, len(grams))


def _bing_site(query: str, limit: int, only: str, suffixes: tuple[str, ...],
               host: str = "cn.bing.com") -> list[dict]:
    """借必应视频检索某个站点：依次尝试几种后缀写法，只保留标题含关键词的结果。
    必应对个别写法会“跑偏”（返回无关视频），所以要做相关性过滤并换写法补足；
    各后缀单独容错，仅当全部后缀均报错且未拿到任何结果时才向上抛异常。"""
    out, seen = [], set()
    last_err: Exception | None = None
    for suffix in suffixes:
        try:
            vids = _bing_videos(host, f"{query} {suffix}", limit * 3, only=only)
        except Exception as e:
            last_err = e
            continue
        for v in vids:
            if v["url"] not in seen and _title_matches(v["title"], query):
                seen.add(v["url"])
                out.append(v)
        if len(out) >= min(3, limit):
            break
    if not out and last_err is not None:
        raise last_err
    return out[:limit]


def search_douyin(query: str, limit: int = 8) -> list[dict]:
    """抖音站内搜索有强反爬，借必应视频检索抖音视频（site: 前缀实测不稳定）。"""
    return _bing_site(query, limit, "douyin.com", ("抖音", "douyin"))


def search_web_cn(query: str, limit: int = 8) -> list[dict]:
    return _bing_videos("cn.bing.com", query, limit)


def search_web_intl(query: str, limit: int = 8) -> list[dict]:
    return _bing_videos("www.bing.com", query, limit)


_TRACKING_PARAMS = {"fbclid", "gclid", "msclkid", "mc_cid", "mc_eid", "ref"}
_AD_LIB_DOMAINS = ("ispot.tv", "adsoftheworld.com", "adweek.com", "culturepub.fr")
_YT_EMBED_RESERVED = {"videoseries", "live_stream"}
_BILI_HOSTS = {"bilibili.com", "www.bilibili.com", "m.bilibili.com"}
_YT_HOSTS = {
    "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com",
    "youtube-nocookie.com", "www.youtube-nocookie.com",
}
_YT_V_PATHS = {
    "", "/", "/watch", "/watch/", "/watch_popup", "/watch_popup/",
    "/embed", "/embed/", "/watch.php", "/watch.php/",
}
_DOUYIN_HOSTS = {
    "douyin.com", "www.douyin.com", "m.douyin.com", "jingxuan.douyin.com",
    "iesdouyin.com", "www.iesdouyin.com",
}
_YOUKU_HOSTS = {"youku.com", "www.youku.com", "v.youku.com", "m.youku.com"}
_ACFUN_HOSTS = {"acfun.cn", "www.acfun.cn", "m.acfun.cn"}
_DM_HOSTS = {"dailymotion.com", "www.dailymotion.com"}
_DIGITALING_HOSTS = {"digitaling.com", "www.digitaling.com", "m.digitaling.com"}
_IQIYI_HOSTS = {"iqiyi.com", "www.iqiyi.com", "m.iqiyi.com"}
_QQ_MOBILE_PLAY_PATHS = {"/play.html", "/x/m/play", "/x/m/play/", "/z/msite/play-short/index.html"}
_XPC_HOSTS = {"xinpianchang.com", "www.xinpianchang.com", "m.xinpianchang.com"}
_VIMEO_HOSTS = {"vimeo.com", "www.vimeo.com"}


_DM_PLAYER_PATH_RE = re.compile(r"^/player(?:/[0-9A-Za-z_-]+)?\.html/?$", re.I)


def _qs_int(qs: dict[str, list[str]], *names: str) -> int | None:
    """大小写不敏感地读取首个纯数字查询参数值。"""
    lower = {k.lower(): v for k, v in qs.items()}
    for name in names:
        raw = (lower.get(name.lower()) or [""])[0]
        if re.fullmatch(r"\d+", raw):
            return int(raw)
    return None


def _bili_params(qs: dict[str, list[str]], allow_page_alias: bool = False) -> list[tuple[str, int]]:
    """提取 B 站分集标识参数：cid / episodeId（>0）与 p>=2（p=1 为默认第一集省去）。"""
    cid = _qs_int(qs, "cid")
    ep = _qs_int(qs, "episodeId")
    p = _qs_int(qs, "p", "page") if allow_page_alias else _qs_int(qs, "p")
    params: list[tuple[str, int]] = []
    if cid and cid > 0:
        params.append(("cid", cid))
    if ep and ep > 0:
        params.append(("episodeId", ep))
    if p and p >= 2:
        params.append(("p", p))
    return params


def canonical(url: str) -> str:
    """统一地址，便于跨来源去重与下载缓存复用。

    只处理 http(s)（及协议相对 //）链接，按精确播放子域名与播放路径白名单规范化；
    API 接口页、搜索页、未登记站点以及含签名/鉴权参数的直链一律原样返回。
    """
    raw = url.strip() if isinstance(url, str) else ""
    if not raw:
        return url
    if raw.startswith("//") and not raw.startswith("///"):
        raw = "https:" + raw
    try:
        u = urllib.parse.urlparse(raw)
        host = (u.hostname or "").lower()
    except ValueError:
        return url
    if u.scheme.lower() not in ("http", "https") or not host:
        return url
    # 合法 FQDN 域名末尾允许带一个 DNS 根点（如 www.youtube.com.）；双点等非法形式直接拒收
    if host.endswith("."):
        host = host[:-1]
    if not host or host.endswith("."):
        return url
    path = u.path
    qs = urllib.parse.parse_qs(u.query)

    # B 站：主站/移动站播放路径（/video/、/s/video/、/medialist/play/、/list/）与 player.bilibili.com 播放器页
    # 保留 p>=2；若带 cid 或 episodeId，则在 player.bilibili.com（或主站）中保留这些分集参数，绝不把不同分集合成同一 BV
    if host in _BILI_HOSTS:
        m = (re.fullmatch(r"/(?:s/)?video/[Bb][Vv]([0-9A-Za-z]{10})(?:\.html|/index\.html)?/?", path)
             or re.fullmatch(r"/(?:medialist/play|list)/(?:watchlater|ml\d+)/[Bb][Vv]([0-9A-Za-z]{10})/?", path, re.I))
        if m:
            params = _bili_params(qs)
            suffix = f"?{urllib.parse.urlencode(params)}" if params else ""
            return f"https://www.bilibili.com/video/BV{m.group(1)}{suffix}"
        if re.fullmatch(r"/list/(?:watchlater|ml\d+|\d+)/?", path, re.I):
            bvid = (qs.get("bvid") or [""])[0]
            m = re.fullmatch(r"[Bb][Vv]([0-9A-Za-z]{10})", bvid)
            if m:
                params = _bili_params(qs)
                suffix = f"?{urllib.parse.urlencode(params)}" if params else ""
                return f"https://www.bilibili.com/video/BV{m.group(1)}{suffix}"
        return url
    if host == "player.bilibili.com":
        if path.lower() in ("/player.html", "/blackboard/html5mobileplayer.html"):
            bvid = (qs.get("bvid") or [""])[0]
            m = re.fullmatch(r"[Bb][Vv]([0-9A-Za-z]{10})", bvid)
            if m:
                bv = f"BV{m.group(1)}"
                params = _bili_params(qs, allow_page_alias=True)
                if any(k in ("cid", "episodeId") for k, _ in params):
                    q = urllib.parse.urlencode([("bvid", bv), *params])
                    return f"https://player.bilibili.com/player.html?{q}"
                suffix = f"?{urllib.parse.urlencode(params)}" if params else ""
                return f"https://www.bilibili.com/video/{bv}{suffix}"
        return url

    # YouTube：仅播放域名的白名单播放路径读 ?v=，外加 shorts/embed/live/v/youtu.be 与站内 attribution_link
    # 明确排除 /embed/videoseries（播放列表）与 /embed/live_stream（频道直播）两个 11 位保留路径
    if host in ("youtu.be", "www.youtu.be"):
        m = re.fullmatch(r"/([\w-]{11})/?", path)
        if m:
            return f"https://www.youtube.com/watch?v={m.group(1)}"
        return url
    if host in _YT_HOSTS:
        pl = path.lower()
        if pl in _YT_V_PATHS:
            v = (qs.get("v") or [""])[0]
            if re.fullmatch(r"[\w-]{11}", v):
                return f"https://www.youtube.com/watch?v={v}"
        if pl in ("/attribution_link", "/attribution_link/"):
            inner = (qs.get("u") or [""])[0].strip()
            if inner.startswith("/") and not inner.startswith("//"):
                inner_path = urllib.parse.urlparse(inner).path.lower()
                if inner_path not in ("/attribution_link", "/attribution_link/"):
                    resolved = canonical("https://www.youtube.com" + inner)
                    if resolved.startswith("https://www.youtube.com/watch?v="):
                        return resolved
            return url
        m = re.fullmatch(r"/(shorts|embed|live|v)/([\w-]{11})/?", path, re.I)
        if m and not (m.group(1).lower() == "embed" and m.group(2).lower() in _YT_EMBED_RESERVED):
            return f"https://www.youtube.com/watch?v={m.group(2)}"
        return url

    # 抖音：仅播放域名（不含 api./creator.）与 open.douyin.com/player/video，真实 ID ≥ 15 位
    if host in _DOUYIN_HOSTS:
        m = re.search(r"/(?:video|shipin)/(\d{15,})(?:\.html)?(?:/|$)", path)
        if m:
            return f"https://www.douyin.com/video/{m.group(1)}"
        mid = (qs.get("modal_id") or [""])[0]
        if re.fullmatch(r"\d{15,}", mid):
            return f"https://www.douyin.com/video/{mid}"
        return url
    if host == "open.douyin.com":
        if path.lower() in ("/player/video", "/player/video/"):
            vid = (qs.get("vid") or [""])[0]
            if re.fullmatch(r"\d{15,}", vid):
                return f"https://www.douyin.com/video/{vid}"
        return url

    # 优酷：覆盖 PC(/v_show/)、移动(/video/、/alipay_video/)与 player，保留 Base64 末尾 ==（兼容 %3D）
    if host in _YOUKU_HOSTS:
        unquoted = urllib.parse.unquote(path)
        m = re.search(r"/(?:v_show|video|alipay_video)/id_([A-Za-z0-9_=]+)(?:\.html)?(?:/|$)", unquoted)
        if m:
            return f"https://v.youku.com/v_show/id_{m.group(1)}.html"
        return url
    if host == "player.youku.com":
        unquoted = urllib.parse.unquote(path)
        m = re.fullmatch(r"/embed/([A-Za-z0-9_=]+)/?", unquoted)
        if m:
            return f"https://v.youku.com/v_show/id_{m.group(1)}.html"
        return url

    # AcFun：仅视频页 /v/ac<id>、/player/ac<id>、/v/?ac=<id>（不动文章 /a/ 与分 P _2）
    if host in _ACFUN_HOSTS:
        m = re.fullmatch(r"/(?:v|player)/ac(\d+)/?", path)
        if m:
            return f"https://www.acfun.cn/v/ac{m.group(1)}"
        if path in ("/v", "/v/"):
            ac = (qs.get("ac") or [""])[0]
            if re.fullmatch(r"\d+", ac):
                return f"https://www.acfun.cn/v/ac{ac}"
        return url

    # Dailymotion / dai.ly（排除 api.dailymotion.com；播放器支持 /player.html 与 /player/<player_id>.html）
    if host in ("dai.ly", "www.dai.ly"):
        m = re.fullmatch(r"/([0-9A-Za-z]+)/?", path)
        if m:
            return f"https://www.dailymotion.com/video/{m.group(1)}"
        return url
    if host in _DM_HOSTS:
        m = re.match(r"^/(?:embed/|[a-z]{2}(?:-[a-z]{2})?/)?video/([0-9A-Za-z]+)(?:[_/]|$)", path, re.I)
        if m:
            return f"https://www.dailymotion.com/video/{m.group(1)}"
        if _DM_PLAYER_PATH_RE.fullmatch(path):
            vid = (qs.get("video") or [""])[0]
            if re.fullmatch(r"[0-9A-Za-z]+", vid):
                return f"https://www.dailymotion.com/video/{vid}"
        return url
    if host == "geo.dailymotion.com":
        if _DM_PLAYER_PATH_RE.fullmatch(path):
            vid = (qs.get("video") or [""])[0]
            if re.fullmatch(r"[0-9A-Za-z]+", vid):
                return f"https://www.dailymotion.com/video/{vid}"
        return url

    # 数英：项目案例页（兼容无 .html 写法）
    if host in _DIGITALING_HOSTS:
        m = re.fullmatch(r"/projects/(\d+)(?:\.html)?/?", path)
        if m:
            return f"https://www.digitaling.com/projects/{m.group(1)}.html"
        return url

    # 爱奇艺：单条视频页 v_ / w_（不动专辑 a_）
    if host in _IQIYI_HOSTS:
        m = re.fullmatch(r"/([vw]_[0-9A-Za-z]+)\.html/?", path)
        if m:
            return f"https://www.iqiyi.com/{m.group(1)}.html"
        return url

    # 腾讯视频：PC page/cover/iframe + 移动端严格限白名单播放路径（绝不吃 search.html 等非播放页）
    if host in ("v.qq.com", "m.v.qq.com"):
        m = re.fullmatch(r"/x/page/([0-9A-Za-z]{11})\.html/?", path)
        if m:
            return f"https://v.qq.com/x/page/{m.group(1)}.html"
        m = re.fullmatch(r"/x/cover/([0-9A-Za-z]+)/([0-9A-Za-z]{11})\.html/?", path)
        if m:
            return f"https://v.qq.com/x/cover/{m.group(1)}/{m.group(2)}.html"
        if path.startswith("/txp/iframe/player.html"):
            vid = (qs.get("vid") or [""])[0]
            if re.fullmatch(r"[0-9A-Za-z]{11}", vid):
                return f"https://v.qq.com/x/page/{vid}.html"
        if host == "m.v.qq.com" and path.lower() in _QQ_MOBILE_PLAY_PATHS:
            vid = (qs.get("vid") or [""])[0]
            if re.fullmatch(r"[0-9A-Za-z]{11}", vid):
                cid = (qs.get("cid") or [""])[0]
                if re.fullmatch(r"[0-9A-Za-z]+", cid):
                    return f"https://v.qq.com/x/cover/{cid}/{vid}.html"
                return f"https://v.qq.com/x/page/{vid}.html"
        return url

    # 新片场：作品页 /a<id>
    if host in _XPC_HOSTS:
        m = re.fullmatch(r"/a(\d+)/?", path)
        if m:
            return f"https://www.xinpianchang.com/a{m.group(1)}"
        return url

    # Vimeo：仅公开单视频页（不含 api.vimeo.com），严禁丢弃未公开视频的 hash 令牌（/id/hash 或 ?h= / ?H=）
    if host in _VIMEO_HOSTS or host == "player.vimeo.com":
        if any(k.lower() == "h" for k in qs):
            return url
        if host == "player.vimeo.com":
            m = re.fullmatch(r"/video/(\d+)/?", path)
        else:
            m = re.fullmatch(
                r"/(?:channels/[^/]+/|groups/[^/]+/videos/|(?:album|showcase)/\d+/video/|ondemand/[^/]+/)?(\d+)/?",
                path,
            )
        if m:
            return f"https://vimeo.com/{m.group(1)}"
        return url

    # 海外广告库：仅裸域与 www.，统一裸域到 www.，仅清已知追踪参数（含必应 msclkid）、锚点与末尾斜杠
    if host in _AD_LIB_DOMAINS or host.removeprefix("www.") in _AD_LIB_DOMAINS:
        canon_host = f"www.{host}" if host in _AD_LIB_DOMAINS else host
        kept = [(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True)
                if k.lower() not in _TRACKING_PARAMS and not k.lower().startswith("utm_")]
        clean_path = path.rstrip("/") or "/"
        query = urllib.parse.urlencode(kept)
        return urllib.parse.urlunparse(("https", canon_host, clean_path, "", query, ""))

    return url


def _vid_of(url: str) -> str:
    """从规范化后的视频 URL 提取干净的视频 ID（不含查询串/锚点/.html，可用于下载文件名）。

    B 站分集（p>=2 / cid / episodeId）会附加 _p2 / _c<cid> / _ep<id> 后缀，防止同 BV 不同分集下载撞名；
    Vimeo 未公开视频取数字视频 ID，不把私密 hash 写进文件名。
    """
    try:
        u = urllib.parse.urlparse(url)
        host = (u.hostname or "").lower().removesuffix(".")
    except ValueError:
        return hashlib.sha1(str(url).encode()).hexdigest()[:12]
    path = u.path
    qs = urllib.parse.parse_qs(u.query)
    if host in _BILI_HOSTS or host == "player.bilibili.com":
        bv = None
        m = re.search(r"(?<![0-9A-Za-z])[Bb][Vv]([0-9A-Za-z]{10})(?![0-9A-Za-z])", path)
        if m:
            bv = f"BV{m.group(1)}"
        else:
            bvid = (qs.get("bvid") or [""])[0]
            m = re.fullmatch(r"[Bb][Vv]([0-9A-Za-z]{10})", bvid)
            if m:
                bv = f"BV{m.group(1)}"
        if bv:
            tags = {"cid": "c", "episodeId": "ep", "p": "p"}
            params = _bili_params(qs, allow_page_alias=host == "player.bilibili.com")
            suffix = "".join(f"_{tags[k]}{val}" for k, val in params)
            return bv + suffix
    if host in _YT_HOSTS:
        v = (qs.get("v") or [""])[0]
        if re.fullmatch(r"[\w-]{11}", v):
            return v
    if host in _YOUKU_HOSTS:
        m = re.search(r"/id_([A-Za-z0-9_=]+)(?:\.html)?(?:/|$)", urllib.parse.unquote(path))
        if m:
            return m.group(1)
    if host in _VIMEO_HOSTS or host == "player.vimeo.com":
        m = re.search(r"/(?:video/|videos/)?(\d+)(?:/|$)", path)
        if m:
            return m.group(1)
    seg = path.rstrip("/").rsplit("/", 1)[-1]
    seg = re.sub(r"\.html?$", "", seg, flags=re.I)
    return seg or hashlib.sha1(url.encode()).hexdigest()[:12]


# ---------------- 各站自有搜索接口 ----------------
_direct = requests.Session()
_direct.headers.update({"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"})


def search_youku(query: str, limit: int = 8) -> list[dict]:
    """优酷搜索接口：收录大量电视广告（卫视/央视播出版）。"""
    r = _direct.get("https://search.youku.com/api/search", params={"keyword": query, "pg": 1},
                    timeout=15)
    r.raise_for_status()
    j = r.json()
    out = []
    for comp in j.get("pageComponentList") or []:
        for block in (comp.get("componentMap") or {}).values():
            for d in (block.get("data") if isinstance(block, dict) else None) or []:
                vid = d.get("videoId")
                title = (d.get("titleDTO") or {}).get("displayName", "")
                if not vid or not title:
                    continue
                shot = d.get("screenShotDTO") or {}
                out.append(_video("优酷", vid, f"https://v.youku.com/v_show/id_{vid}.html", title,
                                  d.get("userName", ""), _dur(shot.get("rightBottomText")), None,
                                  shot.get("thumbUrl", ""), published=d.get("publishTime", "")))
    return out[:limit]


def _acfun_title(log: str) -> str | None:
    """从卡片的 data-click-log（JSON）里取标题。以前用正则截到 "}'> 为止，标题里带双引号时会一路吃进后面的
    网页源码；现在按 JSON 解析，解析不了再退回正则，并丢弃含尖括号或过长的结果。"""
    try:
        title = json.loads(html.unescape(log)).get("title")
    except (ValueError, AttributeError):
        m = re.search(r'"title":"(.*)"\}\s*$', log, re.S)
        title = html.unescape(m.group(1)) if m else None
    if not isinstance(title, str):
        return None
    title = title.strip()
    return title if title and len(title) <= 200 and "<" not in title and ">" not in title else None


def search_acfun(query: str, limit: int = 8) -> list[dict]:
    r = _direct.get("https://www.acfun.cn/search", params={"keyword": query}, timeout=15)
    r.raise_for_status()
    t = r.text.replace('\\"', '"').replace("\\/", "/")
    return _parse_acfun(t, limit)


def _parse_acfun(t: str, limit: int = 8) -> list[dict]:
    out, seen = [], set()
    pat = (r'<a href="/v/ac(\d+)"[^>]*data-click-log=\'([^\']*)\'>\s*<img src="([^"]+)"'
           r'.*?video__duration">([\d:]+)<')
    for ac, log, img, dur in re.findall(pat, t, re.S):
        title = _acfun_title(log)
        if ac in seen or not title:
            continue
        seen.add(ac)
        out.append(_video("AcFun", f"ac{ac}", f"https://www.acfun.cn/v/ac{ac}",
                          title, "", _dur(dur), None, img.split("?")[0]))
    return out[:limit]


def search_dailymotion(query: str, limit: int = 8) -> list[dict]:
    r = _direct.get("https://api.dailymotion.com/videos", params={
        "search": query, "limit": limit,
        "fields": "id,title,duration,views_total,thumbnail_480_url,owner.screenname,created_time"},
        timeout=15)
    r.raise_for_status()
    j = r.json()
    return [_video("Dailymotion", v["id"], f"https://www.dailymotion.com/video/{v['id']}", v["title"],
                   v.get("owner.screenname", ""), v.get("duration"), v.get("views_total"),
                   v.get("thumbnail_480_url", ""), "",
                   time.strftime("%Y-%m-%d", time.localtime(v["created_time"])) if v.get("created_time") else "")
            for v in j.get("list", [])]


# ---------------- 专业广告案例与创意短片渠道（新片场 / 数英 / Stash & Motionographer / AOTW） ----------------
_PRO_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")
_PRO_TTL_FAST = 6 * 3600
_PRO_TTL_CURATED = 24 * 3600
_PRO_TTL_NEGATIVE = 3600  # 确定性 4xx 负缓存有效期设为 1 小时：消除串行重试，同时避免短期权限变更或区域拦截锁死整天
_VIMEO_NEG_STATUSES = frozenset({401, 403, 404, 410})
_XPC_LOCK = threading.Lock()
_xpc_last_ts = 0.0
_DIG_LOCK = threading.Lock()
_dig_last_ts = 0.0
_digitaling_blocked_until = 0.0
_WP_SEM = threading.Semaphore(3)
_AOTW_SEM = threading.Semaphore(2)

_PRO_GENERIC_WORD_RE = re.compile(
    r"^(?:广告片?|商业广告|品牌广告|产品广告|宣传片|创意短片|短片|视频|创意|获奖案例|获奖|案例|实拍|拍摄|"
    r"tvc|ad|ads|commercial|video|videos|film)$",
    re.I,
)
_PRO_STRIP_SUFFIX_RE = re.compile(
    r"(商业广告|品牌广告|产品广告|广告片|广告|宣传片|创意短片|短片|视频|获奖案例|TVC|tvc)(?=$|\s)",
)


def _pro_cache_dir():
    return config.RUNS_DIR / "_pro_cache"


def _pro_cache_get(ns: str, key: str, ttl: int, neg_ttl: int | None = None):
    if _cache_bypassed():
        return None
    fp = _pro_cache_dir() / f"{ns}_{hashlib.sha1(key.encode()).hexdigest()[:16]}.json"
    try:
        d = json.loads(fp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if "v" not in d:
        return None
    val = d["v"]
    eff_ttl = neg_ttl if (neg_ttl is not None and val == {}) else ttl
    if time.time() - d.get("t", 0) > eff_ttl:
        return None
    if isinstance(val, list):
        return [dict(x) if isinstance(x, dict) else x for x in val]
    if isinstance(val, dict):
        return dict(val)
    return val


def _pro_cache_put(ns: str, key: str, value) -> None:
    # 空列表多半是风控空壳页 / 详情全超时，不缓存，否则一次临时失败会让这个词 6~24 小时都是 0 条
    if isinstance(value, list) and not value:
        return
    try:
        cdir = _pro_cache_dir()
        cdir.mkdir(parents=True, exist_ok=True)
        fp = cdir / f"{ns}_{hashlib.sha1(key.encode()).hexdigest()[:16]}.json"
        stored = [dict(x) if isinstance(x, dict) else x for x in value] if isinstance(value, list) else value
        tmp = fp.with_suffix(".tmp")
        tmp.write_text(json.dumps({"t": time.time(), "v": stored}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(fp)
    except OSError:
        pass


def _norm_https(url: str | None) -> str:
    u = (url or "").strip()
    if u.startswith("//") and not u.startswith("///"):
        return "https:" + u
    if u.startswith("http://") and any(d in u for d in ("xpccdn.com", "xinpianchang.com", "digitaling.com", "vimeocdn.com")):
        return "https://" + u[7:]
    return u


def _polite_wait(host: str) -> None:
    """对新片场与数英实施站点级最小请求间隔，防止并发突发请求触发空壳页或 WAF 403。"""
    global _xpc_last_ts, _dig_last_ts
    if "xinpianchang.com" in host and "mod-api" not in host:
        with _XPC_LOCK:
            gap = 0.85 - (time.time() - _xpc_last_ts)
            if gap > 0:
                time.sleep(gap)
            _xpc_last_ts = time.time()
    elif "digitaling.com" in host:
        with _DIG_LOCK:
            gap = 1.2 - (time.time() - _dig_last_ts)
            if gap > 0:
                time.sleep(gap)
            _dig_last_ts = time.time()


# 国内站直连；其余（Stash / Motionographer / Ads of the World / Vimeo oEmbed）在国内机房直连不通，走出口代理
_PRO_DIRECT_HOSTS = ("xinpianchang.com", "xpccdn.com", "digitaling.com")


def _pro_proxies(host: str) -> dict | None:
    if host == "" or any(host == h or host.endswith("." + h) for h in _PRO_DIRECT_HOSTS):
        return None
    p = config.PLATFORM_PROXY.get("pro_intl") or config.proxy_for("youtube")
    return {"http": p, "https": p} if p else None


def _stateless_get(url: str, params: dict | None = None, timeout: float = 12.0,
                   max_bytes: int = 3 * 1024 * 1024) -> str:
    """无状态安全礼貌拉取（不累积跨页追踪 Cookie），统一委托 security.safe_get 逐跳执行公网 DNS 与对端套接口 IP 核验。
    海外站点走出口代理（代理端解析域名，跳过本机 DNS 判定）。"""
    from . import security
    req = requests.PreparedRequest()
    req.prepare_url(url, params)
    cur = req.url or url
    headers = {"User-Agent": _PRO_UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    host = (urllib.parse.urlparse(cur).hostname or "").lower()
    _polite_wait(urllib.parse.urlparse(cur).netloc.lower())
    final_url, status, _, body = security.safe_get(
        cur, headers=headers, timeout=timeout, max_redirects=4, max_bytes=max_bytes,
        proxies=_pro_proxies(host),
    )
    if status >= 400:
        resp = requests.Response()
        resp.status_code = status
        resp.url = final_url
        raise requests.HTTPError(f"HTTP {status} for {urllib.parse.urlparse(final_url).netloc}", response=resp)
    return body.decode("utf-8", errors="replace")


def parse_xinpianchang_ssr(raw_html: str, limit: int = 8) -> list[dict]:
    """解析新片场 /search Next.js RSC 流，兼容不同字段顺序并归一化封面与毫秒时长。"""
    unesc = raw_html.replace('\\"', '"').replace("\\/", "/")
    out, seen = [], set()
    for aid in dict.fromkeys(re.findall(r'/a(\d{6,12})(?=["\'/?#<\s])', unesc)):
        if aid in seen:
            continue
        pos = unesc.find(f'"id":{aid}')
        if pos < 0:
            pos = unesc.find(f"/a{aid}")
        if pos < 0:
            continue
        chunk = unesc[max(0, pos - 350):min(len(unesc), pos + 1400)]
        t_m = re.search(r'"title"\s*:\s*"([^"]{2,140})"', chunk) or re.search(r'alt="([^"]{2,140})"', chunk)
        if not t_m:
            continue
        title = re.sub(r"<[^>]+>", "", html.unescape(t_m.group(1))).strip()
        if not title or title in ("新片场", "作品", "发现"):
            continue
        cov_m = (
            re.search(r'"cover"\s*:\s*"((?:https?:)?//[^"]+)"', chunk)
            or re.search(r'src="((?:https?:)?//(?:oss-xpc|cs\.xinpianchang\.com)[^"]+)"', chunk)
        )
        dur_m = re.search(r'"duration"\s*:\s*(\d+)', chunk)
        view_m = re.search(r'"count_view"\s*:\s*(\d+)', chunk) or re.search(r'"play_count"\s*:\s*(\d+)', chunk)
        user_m = re.search(r'"username"\s*:\s*"([^"]{1,50})"', chunk)
        pub_m = re.search(r'"publish_time"\s*:\s*(\d{9,13})', chunk)

        dur = int(dur_m.group(1)) if dur_m else None
        # 2026-12-01 实测搜索页与媒体接口的 duration 都是秒；保留 >7200 视为毫秒的兜底（兼容个别毫秒变体）。
        # 误判只发生在 2 小时以上的长片或 7.2 秒以内的毫秒值，新片场上几乎没有
        if dur and dur > 7200:
            dur //= 1000
        views = int(view_m.group(1)) if view_m else None
        published = ""
        if pub_m:
            ts = int(pub_m.group(1))
            if ts > 10_000_000_000:
                ts //= 1000
            published = time.strftime("%Y-%m-%d", time.localtime(ts))

        seen.add(aid)
        out.append(_video(
            "新片场", f"a{aid}", f"https://www.xinpianchang.com/a{aid}",
            title, user_m.group(1) if user_m else "新片场创作人",
            dur, views, _norm_https(cov_m.group(1) if cov_m else ""),
            "新片场商业短片/创作人作品", published,
        ))
        if len(out) >= limit:
            break
    return out


def search_xinpianchang(query: str, limit: int = 8) -> list[dict]:
    """新片场公开 SSR 检索：直接解析 /search 作品列表，替代原 0 召回的必应站内代搜。"""
    kw = re.sub(r"\s+", " ", (query or "").strip())
    if not kw:
        return []
    cached = _pro_cache_get("xpc", kw, ttl=_PRO_TTL_FAST)
    if cached is not None:
        _CALL_META.cache_hit = True
        _CALL_META.backend = "xpc_ssr"
        return cached[:limit]
    raw_html = _stateless_get("https://www.xinpianchang.com/search", params={"kw": kw}, timeout=12)
    items = parse_xinpianchang_ssr(raw_html, limit=max(limit, 12))
    _pro_cache_put("xpc", kw, items)
    _CALL_META.backend = "xpc_ssr"
    return [dict(x) for x in items[:limit]]


def resolve_xinpianchang_mp4(url: str, max_height: int = 720) -> dict:
    """从新片场公开作品页提取播放器 vid/appKey 并获取免登录 720p/360p MP4 直链。
    严格遵守平台权限边界：仅使用公开 progressive 非空直链，不绕过 1080p/4K 登录门禁。"""
    u = canonical(url)
    m = re.fullmatch(r"https://www\.xinpianchang\.com/a(\d+)", u or "")
    if not m:
        return {"ok": False, "error": "不是有效的新片场作品页地址"}
    ck = f"{m.group(1)}|{max_height}"
    cached = _pro_cache_get("xpc_mp4", ck, ttl=1800)
    if isinstance(cached, dict) and cached.get("ok") and cached.get("src"):
        return cached
    try:
        page_html = _stateless_get(u, timeout=10)
        unesc = page_html.replace('\\"', '"').replace("\\/", "/")
        vids = re.findall(r'"vid"\s*:\s*"([A-Za-z0-9_-]{6,40})"', unesc)
        keys = re.findall(r'"appKey"\s*:\s*"([A-Za-z0-9_-]{8,40})"', unesc)
        if not vids or not keys:
            return {"ok": False, "error": "页面未公开播放器凭证（可能需登录或仅图文作品）"}
        media_txt = _stateless_get(
            f"https://mod-api.xinpianchang.com/mod/api/v2/media/{vids[0]}",
            params={"appKey": keys[0]}, timeout=8, max_bytes=512 * 1024,
        )
        from . import security
        data = (json.loads(media_txt).get("data") or {})
        prog = ((data.get("resource") or {}).get("progressive")) or []
        playable = []
        for item in prog:
            mp4_url = _norm_https(item.get("url"))
            if not mp4_url or not mp4_url.startswith(("https://", "http://")):
                continue  # 1080p/4K 在免登态下 url 为空，直接跳过
            mp4_host = (urllib.parse.urlparse(mp4_url).hostname or "").lower().rstrip(".")
            if not (mp4_host == "xinpianchang.com" or mp4_host.endswith((".xinpianchang.com", ".xpccdn.com"))):
                continue
            try:
                security.check_public_url(mp4_url)
            except security.UnsafeURL:
                continue
            playable.append({
                "url": mp4_url,
                "height": int(item.get("height") or 0),
                "width": int(item.get("width") or 0),
                "profile": item.get("profile") or "",
            })
        if not playable:
            return {"ok": False, "error": "该作品未开放免登预览流"}
        under_cap = [x for x in playable if 0 < x["height"] <= max_height]
        chosen = (max(under_cap, key=lambda x: x["height"])
                  if under_cap else min(playable, key=lambda x: x["height"] or 9999))
        dur = data.get("duration")
        if isinstance(dur, int) and dur > 7200:  # 实测是秒；>7200 视为毫秒的兜底，见 parse_xinpianchang_ssr
            dur //= 1000
        res = {
            "ok": True,
            "src": chosen["url"],
            "height": chosen["height"],
            "width": chosen["width"],
            "profile": chosen["profile"],
            "duration": dur,
        }
        _pro_cache_put("xpc_mp4", ck, res)
        return dict(res)
    except Exception as e:
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:160]}"}


def _digitaling_tokens(query: str) -> list[str]:
    """数英 /search/projects 对多词空格整串子串匹配极易返回 0 条；剥离广告泛词后提取最多 2 个核心词。"""
    cleaned = _PRO_STRIP_SUFFIX_RE.sub(" ", (query or "").strip())
    raw_tokens = [w.strip() for w in re.split(r"[\s/|+、，,]+", cleaned) if w.strip()]
    core = [w for w in raw_tokens if not _PRO_GENERIC_WORD_RE.fullmatch(w) and len(w) >= 2]
    if not core:
        fallback = [w.strip() for w in re.split(r"[\s/|+、，,]+", (query or "").strip())
                    if w.strip() and not _PRO_GENERIC_WORD_RE.fullmatch(w)]
        core = fallback or ([query.strip()] if (query or "").strip() else [])
    return list(dict.fromkeys(core))[:2]


def search_digitaling(query: str, limit: int = 8) -> list[dict]:
    """数英：国内品牌营销与 TVC 案例库。按核心词检索、补齐 https 封面、优先含视频案例，带 403/429 冷却保护。"""
    global _digitaling_blocked_until
    tokens = _digitaling_tokens(query)
    if not tokens:
        return []
    ck = "|".join(tokens)
    cached = _pro_cache_get("dig2", ck, ttl=_PRO_TTL_CURATED)
    if cached is not None:
        _CALL_META.cache_hit = True
        _CALL_META.backend = "digitaling_v2"
        return cached[:limit]
    if time.time() < _digitaling_blocked_until:
        raise RuntimeError("数英网触发访问频控冷却中，已暂缓请求")

    pat = (r'<a href="(https://www\.digitaling\.com/projects/(\d+)\.html)"[^>]*class="thumb[^"]*">'
           r'\s*<img src="([^"]*)" alt="([^"]*)"')
    out, seen = [], set()
    for tok in tokens:
        try:
            t = _stateless_get("https://www.digitaling.com/search/projects", params={"kw": tok}, timeout=15)
        except requests.HTTPError as e:
            sc = getattr(e.response, "status_code", None)
            if sc in (403, 429):
                _digitaling_blocked_until = time.time() + 600
                raise
            if out:
                break
            raise
        except Exception:
            if out:
                break
            raise
        matches = list(re.finditer(pat, t))
        for idx, m in enumerate(matches):
            url, pid, img, title = m.groups()
            if pid in seen:
                continue
            seen.add(pid)
            end_bound = min(m.end() + 320, matches[idx + 1].start() if idx + 1 < len(matches) else len(t))
            has_video = "gicon_video" in t[m.end():end_bound]
            out.append(_video(
                "数英", pid, url,
                re.sub(r"<[^>]+>", "", html.unescape(title)).strip(), "",
                None, None, _norm_https(img),
                "含视频" if has_video else "图文案例",
            ))
    out.sort(key=lambda v: v["description"] != "含视频")
    _pro_cache_put("dig2", ck, out[:20])
    _CALL_META.backend = "digitaling_v2"
    return [dict(x) for x in out[:limit]]


def _vimeo_oembed(vimeo_id: str) -> dict | None:
    cached = _pro_cache_get("voe", vimeo_id, ttl=_PRO_TTL_CURATED, neg_ttl=_PRO_TTL_NEGATIVE)
    if cached is not None:
        return cached or None
    try:
        txt = _stateless_get(
            "https://vimeo.com/api/oembed.json",
            params={"url": f"https://vimeo.com/{vimeo_id}"},
            timeout=6, max_bytes=256 * 1024,
        )
        j = json.loads(txt)
        if not j.get("title"):
            _pro_cache_put("voe", vimeo_id, {})
            return None
        info = {
            "title": j.get("title"),
            "author_name": j.get("author_name") or "",
            "duration": j.get("duration"),
            "thumbnail_url": _norm_https(j.get("thumbnail_url")),
        }
        _pro_cache_put("voe", vimeo_id, info)
        return info
    except requests.HTTPError as e:
        if getattr(e.response, "status_code", None) in _VIMEO_NEG_STATUSES:
            _pro_cache_put("voe", vimeo_id, {})
        return None
    except Exception:
        return None


def _pro_yt_id(v: dict) -> str | None:
    m = re.fullmatch(r"https://www\.youtube\.com/watch\?v=([\w-]{11})", canonical(v.get("url") or ""))
    return m.group(1) if m else None


def _enrich_pro_youtube_durations(videos: list[dict]) -> list[dict]:
    """当配置 YOUTUBE_API_KEY 时，用 videos.list（最多 50 个 ID 仅耗 1 单位配额）批量补齐 Stash / AOTW 内嵌 YouTube 时长。
    严格遵循生产出口代理约定（_proxies('youtube')）、配额账本（_yt_take_quota(1)）及本地 24h 正缓存 / 1h 负缓存。"""
    targets: list[tuple[dict, str]] = []
    for v in videos:
        if v.get("duration") is None and (yid := _pro_yt_id(v)):
            targets.append((v, yid))
    if not targets:
        return videos

    resolved: dict[str, dict] = {}
    missing_ids: list[str] = []
    seen_missing: set[str] = set()
    for _, yid in targets:
        cached = _pro_cache_get("yt_dur", yid, ttl=_PRO_TTL_CURATED, neg_ttl=_PRO_TTL_NEGATIVE)
        if cached is not None:
            if cached:
                resolved[yid] = cached
            continue
        if yid not in seen_missing:
            seen_missing.add(yid)
            missing_ids.append(yid)

    if missing_ids and config.YOUTUBE_API_KEY:
        for i in range(0, len(missing_ids), 50):
            chunk = missing_ids[i:i + 50]
            if not _yt_take_quota(1):
                break
            try:
                r = requests.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    timeout=10,
                    proxies=_proxies("youtube"),
                    params={
                        "key": config.YOUTUBE_API_KEY,
                        "part": "contentDetails,statistics",
                        "id": ",".join(chunk),
                    },
                )
                if r.status_code != 200:
                    continue
                j = r.json()
                if "error" in j:
                    continue
            except Exception:
                continue
            by_id = {it["id"]: it for it in (j.get("items") or []) if it.get("id")}
            for yid in chunk:
                it = by_id.get(yid)
                dur = _iso_dur((it.get("contentDetails") or {}).get("duration")) if it else None
                vc = (it.get("statistics") or {}).get("viewCount") if it else None
                views = int(vc) if (vc is not None and str(vc).isdigit()) else None
                if dur and dur > 0:
                    info = {"duration": dur, "views": views}
                    _pro_cache_put("yt_dur", yid, info)
                    resolved[yid] = info
                else:
                    _pro_cache_put("yt_dur", yid, {})

    for v, yid in targets:
        if info := resolved.get(yid):
            v["duration"] = info["duration"]
            if v.get("views") is None and info.get("views") is not None:
                v["views"] = info["views"]
    return videos


def parse_wp_curated_posts(posts: list[dict], site_label: str, enrich_vimeo: bool = True) -> list[dict]:
    """从 Stash Media / Motionographer 的 WordPress REST 文章中提取内嵌 Vimeo / YouTube 短片。"""
    out, seen = [], set()
    for p in posts:
        content = (p.get("content") or {}).get("rendered") or ""
        post_title = html.unescape(re.sub(r"<[^>]+>", "", (p.get("title") or {}).get("rendered") or "")).strip()
        excerpt = html.unescape(re.sub(r"<[^>]+>", "", (p.get("excerpt") or {}).get("rendered") or "")).strip()[:200]
        pub_date = (p.get("date") or "")[:10]
        imgs = re.findall(r'<img[^>]+src="([^"]+)"', content)
        fallback_img = _norm_https(imgs[0].replace("&#038;", "&")) if imgs else ""

        vimeos = list(dict.fromkeys(re.findall(r'(?:player\.)?vimeo\.com/(?:video/)?(\d{7,11})', content)))
        yts = list(dict.fromkeys(re.findall(r'(?:youtube\.com/(?:watch\?v=|embed/)|youtu\.be/)([\w-]{11})', content)))

        for vid in vimeos[:2]:
            u = f"https://vimeo.com/{vid}"
            if u in seen:
                continue
            seen.add(u)
            oe = _vimeo_oembed(vid) if enrich_vimeo else None
            if enrich_vimeo and oe is None:
                continue  # 私密或已删除视频不入候选池
            out.append(_video(
                "Vimeo", vid, u,
                (oe.get("title") if oe else None) or post_title,
                (oe.get("author_name") if oe else None) or site_label,
                oe.get("duration") if oe else None,
                None,
                (oe.get("thumbnail_url") if oe else None) or fallback_img,
                f"[{site_label} 精选] {post_title} — {excerpt}".strip(" —"),
                pub_date,
            ))
        for yid in yts[:2]:
            if yid in _YT_EMBED_RESERVED:
                continue
            u = f"https://www.youtube.com/watch?v={yid}"
            if u in seen:
                continue
            seen.add(u)
            out.append(_video(
                "YouTube", yid, u,
                post_title, site_label, None, None,
                f"https://i.ytimg.com/vi/{yid}/hqdefault.jpg",
                f"[{site_label} 精选] {excerpt}".strip(),
                pub_date,
            ))
    return out


def _stash_motion_kw(raw_kw: str) -> str:
    """将冗长英文拆词收敛为适合 Stash / Motionographer WP 全文检索的核心词，避免泛词导致 0 命中。"""
    cleaned = re.sub(
        r"\b(?:ads?|commercials?|tvc|videos?|spots?|films?|product|brand|official|"
        r"high[-\s]speed|freeze[-\s]dried|instant|specialty)\b",
        " ", raw_kw, flags=re.I,
    )
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned if len(cleaned) >= 2 else raw_kw


def search_stash_motion(query: str, limit: int = 8) -> list[dict]:
    """Stash Media + Motionographer 策展库：公开 WP REST API 提取全球商业视效/品牌短片并富化 Vimeo 元数据。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    raw_kw = re.sub(r"\s+", " ", (query or "").strip())
    if not raw_kw:
        return []
    kw = _stash_motion_kw(raw_kw)

    cached = _pro_cache_get("stash_motion", kw, ttl=_PRO_TTL_CURATED)
    if cached is not None:
        _CALL_META.cache_hit = True
        _CALL_META.backend = "wp_oembed"
        return cached[:limit]

    sites = (
        ("Stash Media", "https://www.stashmedia.tv/wp-json/wp/v2/posts"),
        ("Motionographer", "https://motionographer.com/wp-json/wp/v2/posts"),
    )

    def run_once(q_str: str) -> tuple[list[dict], Exception | None]:
        items, seen_u = [], set()
        err: Exception | None = None

        def fetch_site(label: str, ep: str) -> list[dict]:
            with _WP_SEM:
                txt = _stateless_get(ep, params={"search": q_str, "per_page": 5}, timeout=10)
            return parse_wp_curated_posts(json.loads(txt), label, enrich_vimeo=True)

        with ThreadPoolExecutor(max_workers=2) as pool:
            futs = {pool.submit(fetch_site, lbl, ep): lbl for lbl, ep in sites}
            for fut in as_completed(futs):
                try:
                    for v in fut.result():
                        cu = canonical(v["url"])
                        if cu not in seen_u:
                            seen_u.add(cu)
                            items.append(v)
                except Exception as e:
                    err = e
        return items, err

    out, last_err = run_once(kw)
    # 若多词小写品类短语（无大写专有品牌词）因修饰词过严返回 0 条，退回首个核心品类词补查一次
    words = kw.split()
    if not out and last_err is None and len(words) >= 2 and kw == kw.lower() and len(words[0]) >= 4:
        out, last_err = run_once(words[0])
    if not out and last_err is not None:
        raise last_err
    out = _enrich_pro_youtube_durations(out[:16])
    _pro_cache_put("stash_motion", kw, out)
    _CALL_META.backend = "wp_oembed"
    return [dict(x) for x in out[:limit]]


def parse_aotw_campaign_detail(campaign_url: str, raw_html: str) -> dict | None:
    """解析 Ads of the World 公开战役详情页，仅提取含内嵌 YouTube / Vimeo 的视频广告案例。"""
    t_m = re.search(r"<title>(.*?)</title>", raw_html, re.S)
    title = html.unescape(t_m.group(1).split("•")[0].strip()) if t_m else ""
    og_img = re.search(r'property="og:image"\s+content="([^"]+)"', raw_html)
    og_desc = re.search(r'property="og:description"\s+content="([^"]+)"', raw_html)
    agency_m = re.search(r'href="/agencies/[^"]+"[^>]*>([^<]{2,60})<', raw_html)

    vimeos = list(dict.fromkeys(re.findall(r'(?:player\.)?vimeo\.com/(?:video/)?(\d{7,11})', raw_html)))
    yts = [y for y in dict.fromkeys(re.findall(r'(?:youtube\.com/(?:watch\?v=|embed/)|youtu\.be/)([\w-]{11})', raw_html))
           if y not in _YT_EMBED_RESERVED]
    if not vimeos and not yts:
        return None  # 纯平面/海报案例不混入视频推荐池

    channel = html.unescape(agency_m.group(1).strip()) if agency_m else "Ads of the World"
    desc = html.unescape(og_desc.group(1).strip())[:200] if og_desc else "Ads of the World 全球广告案例"
    if yts:
        yid = yts[0]
        return _video(
            "Ads of the World", yid, f"https://www.youtube.com/watch?v={yid}",
            title or yid, channel, None, None,
            _norm_https(og_img.group(1)) if og_img else f"https://i.ytimg.com/vi/{yid}/hqdefault.jpg",
            f"{desc}（案例页：{campaign_url}）",
        )
    vid = vimeos[0]
    oe = _vimeo_oembed(vid)
    if oe is None:
        return None
    return _video(
        "Ads of the World", vid, f"https://vimeo.com/{vid}",
        title or oe.get("title") or vid,
        channel or oe.get("author_name") or "Ads of the World",
        oe.get("duration"), None,
        oe.get("thumbnail_url") or (_norm_https(og_img.group(1)) if og_img else ""),
        f"{desc}（案例页：{campaign_url}）",
    )


def search_adsoftheworld(query: str, limit: int = 6) -> list[dict]:
    """Ads of the World 公开战役库直连检索（替代原 0 召回的必应代搜，默认关闭供按需启用）。"""
    from concurrent.futures import ThreadPoolExecutor
    kw = re.sub(r"\b(?:ad|ads|commercial|tvc|video|videos)\b", " ", (query or ""), flags=re.I)
    kw = re.sub(r"\s+", " ", kw).strip() or (query or "").strip()
    if not kw:
        return []
    cached = _pro_cache_get("aotw2", kw, ttl=_PRO_TTL_CURATED)
    if cached is not None:
        _CALL_META.cache_hit = True
        _CALL_META.backend = "aotw_direct"
        return cached[:limit]

    with _AOTW_SEM:
        listing = _stateless_get("https://www.adsoftheworld.com/campaigns", params={"search": kw}, timeout=12)
    slugs = list(dict.fromkeys(re.findall(
        r'href="((?:https://www\.adsoftheworld\.com)?/campaigns/[a-z0-9-]{5,120})"', listing
    )))
    urls = [
        s if s.startswith("http") else f"https://www.adsoftheworld.com{s}"
        for s in slugs
        if not any(x in s for x in ("/campaigns/new", "/campaigns/popular", "/campaigns/highlighted"))
    ][:min(max(limit, 4), 6)]

    def fetch_one(u: str) -> dict | None:
        try:
            with _AOTW_SEM:
                dt = _stateless_get(u, timeout=10)
            return parse_aotw_campaign_detail(u, dt)
        except Exception:
            return None

    out, seen = [], set()
    with ThreadPoolExecutor(max_workers=2) as pool:
        for item in pool.map(fetch_one, urls):
            if item and item["url"] not in seen:
                seen.add(item["url"])
                out.append(item)
    out = _enrich_pro_youtube_durations(out)
    _pro_cache_put("aotw2", kw, out)
    _CALL_META.backend = "aotw_direct"
    return [dict(x) for x in out[:limit]]


# 借必应定向检索的站点：(站点域名, 关键词后缀, 必应站点)
def _site(only, suffixes, host="cn.bing.com"):
    return lambda query, limit=8: _bing_site(query, limit, only, suffixes, host)


# key → (函数, 搜哪种语言的关键词, 显示名, 分组)
SOURCES = {
    # 国内视频平台
    "bilibili": (search_bilibili, ("zh",), "B 站", "国内视频"),
    "douyin": (search_douyin, ("zh",), "抖音", "国内视频"),
    "youku": (search_youku, ("zh",), "优酷", "国内视频"),
    "tencent": (_site("v.qq.com", ("腾讯", "腾讯视频")), ("zh",), "腾讯视频", "国内视频"),
    "iqiyi": (_site("iqiyi.com", ("爱奇艺", "iqiyi")), ("zh",), "爱奇艺", "国内视频"),
    "acfun": (search_acfun, ("zh",), "AcFun", "国内视频"),
    "web_cn": (search_web_cn, ("zh",), "全网视频（中文）", "国内视频"),
    # 海外视频平台
    "youtube": (search_youtube, ("en", "zh"), "YouTube", "海外视频"),
    "dailymotion": (search_dailymotion, ("en",), "Dailymotion", "海外视频"),
    "web_intl": (search_web_intl, ("en",), "全网视频（海外）", "海外视频"),
    # 广告案例库
    "digitaling": (search_digitaling, ("zh",), "数英", "广告案例库"),
    "xinpianchang": (search_xinpianchang, ("zh",), "新片场", "广告案例库"),
    "stash_motion": (search_stash_motion, ("en",), "Stash & Motionographer", "广告案例库"),
    "ispot": (_site("ispot.tv", ("ispot tv spot",), "www.bing.com"), ("en",), "iSpot.tv", "广告案例库"),
    "adsoftheworld": (search_adsoftheworld, ("en",), "Ads of the World", "广告案例库"),
    "adweek": (_site("adweek.com", ("adweek video", "adweek"), "www.bing.com"), ("en",), "Adweek", "广告案例库"),
    "culturepub": (_site("culturepub.fr", ("culturepub",), "www.bing.com"), ("en",), "CulturePub", "广告案例库"),
    # 投放侧广告库：看竞品正在投什么
    "gads": (search_gads, ("en",), "Google 广告透明度", "广告案例库"),
    "meta_ads": (search_meta_ads, ("en",), "Meta 广告库", "广告案例库"),
}
SEARCHERS = {k: (v[0], v[1]) for k, v in SOURCES.items()}
SOURCE_NAMES = {k: v[2] for k, v in SOURCES.items()}
