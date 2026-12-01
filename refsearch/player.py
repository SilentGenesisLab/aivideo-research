"""站内播放：把视频地址换成可内嵌的官方播放器地址；换不了的，由服务器用安全受限的 yt-dlp
下载一份低清缓存（中转播放），页面用 <video> 直接播放。"""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import requests

from . import config, downloader, security
from .searchers import UA, canonical

CACHE_DIR = config.RUNS_DIR / "_cache"
CACHE_LIMIT = config.PLAY_CACHE_LIMIT_MB * 1024 ** 2  # 中转缓存上限（默认 3GB，可用 PLAY_CACHE_LIMIT_MB 调），超出删最旧的
RELAY_HEIGHT = 480

# (地址匹配, 官方内嵌播放器)
_RULES = [
    (r"youtube\.com/watch\?.*?v=([\w-]{11})|youtu\.be/([\w-]{11})|youtube\.com/(?:shorts|embed)/([\w-]{11})",
     "https://www.youtube.com/embed/{}?autoplay=1&rel=0"),
    (r"bilibili\.com/video/(BV\w{10})|player\.bilibili\.com/(?:player|blackboard/html5mobileplayer)\.html\?[^#]*?\bbvid=(BV\w{10})",
     "https://player.bilibili.com/player.html?bvid={}&autoplay=1&high_quality=1&danmaku=0"),
    (r"youku\.com/v_show/id_(\w+)|player\.youku\.com/embed/(\w+)",
     "https://player.youku.com/embed/{}"),
    (r"v\.qq\.com/(?:x/page|x/cover/\w+)/(\w{11})\.html|v\.qq\.com/txp/iframe/player\.html\?vid=(\w{11})",
     "https://v.qq.com/txp/iframe/player.html?vid={}&autoplay=1"),
    (r"douyin\.com/video/(\d{15,})",
     "https://open.douyin.com/player/video?vid={}&autoplay=1"),
    (r"dailymotion\.com/video/(\w+)|dai\.ly/(\w+)",
     "https://www.dailymotion.com/embed/video/{}?autoplay=1"),
    (r"acfun\.cn/v/ac(\d+)",
     "https://www.acfun.cn/player/ac{}"),
    (r"player\.vimeo\.com/video/(\d+)|vimeo\.com/(\d+)",
     "https://player.vimeo.com/video/{}?autoplay=1"),
]


def embed_url(url: str) -> str | None:
    for pat, tpl in _RULES:
        m = re.search(pat, url or "")
        if m:
            out = tpl.format(next(g for g in m.groups() if g))
            if "player.bilibili.com/" in out:
                u = url or ""
                cm = re.search(r"[?&]cid=(\d+)(?:&|$)", u, re.I)
                if cm and int(cm.group(1)) > 0:
                    out += f"&cid={int(cm.group(1))}"
                em = re.search(r"[?&]episodeId=(\d+)(?:&|$)", u, re.I)
                if em and int(em.group(1)) > 0:
                    out += f"&episodeId={int(em.group(1))}"
                pm = re.search(r"[?&](?:p|page)=(\d+)(?:&|$)", u, re.I)
                if pm and int(pm.group(1)) >= 2:
                    out += f"&p={int(pm.group(1))}"
            return out
    return None


def _page_embed(url: str) -> dict | None:
    """案例页（数英、Adweek 等）里通常嵌着腾讯/优酷/YouTube 播放器或 mp4，经安全公网拉取后挖出来。"""
    try:
        _, status, hdrs, raw = security.safe_get(
            url, headers={"User-Agent": UA}, timeout=10, max_redirects=4, max_bytes=512 * 1024,
        )
    except (requests.RequestException, security.UnsafeURL):
        return None
    if status != 200:
        return None
    ctype = hdrs.get("content-type", "text/html").lower()
    if "html" not in ctype and "text/" not in ctype:
        return None
    text = raw.decode("utf-8", errors="ignore")
    for src in re.findall(r'<iframe[^>]+src="([^"]+)"', text):
        src = src.replace("&amp;", "&")
        src = "https:" + src if src.startswith("//") else src
        if e := embed_url(src):
            return {"kind": "iframe", "src": e}
    m = re.search(r'https?://[^"\'\s<>]+?\.mp4(?:\?[^"\'\s<>]*)?', text)
    if m:
        mp4_url = m.group(0).replace("&amp;", "&")
        try:
            security.check_public_url(mp4_url)
            return {"kind": "video", "src": mp4_url}
        except security.UnsafeURL:
            return None
    return None


def _direct(url: str) -> str | None:
    """用安全受限的 yt-dlp 只解析不下载，找一个浏览器能直接播放的单文件（音画一体的公网 http 直链）。"""
    cmd = [sys.executable, "-m", "refsearch._ytdlp_safe", "-J", "--no-playlist", "--no-warnings",
           "--socket-timeout", "15"]
    if p := _host_proxy(url):
        cmd += ["--proxy", p]
    try:
        p2 = subprocess.run(cmd + [url], capture_output=True, text=True, timeout=40)
        info = json.loads(p2.stdout) if p2.returncode == 0 else {}
    except (subprocess.TimeoutExpired, ValueError):
        return None
    ok = [f for f in info.get("formats") or [info]
          if f.get("url") and f.get("protocol", "https") in ("http", "https")
          and f.get("vcodec") != "none" and f.get("acodec") != "none"
          and f.get("ext") in ("mp4", "webm", "m4v", "unknown_video", None)]
    if not ok:
        return None
    small = [f for f in ok if (f.get("height") or 0) <= 720]
    chosen = (max(small, key=lambda f: f.get("height") or 0) if small else ok[0])["url"]
    try:
        security.check_public_url(chosen)
    except security.UnsafeURL:
        return None
    return chosen


def _host_proxy(url: str) -> str:
    """按域名挑出口：Facebook 的 CDN 只认 8.217 那条直连，YouTube 只认干净 IP。"""
    host = urlparse(url).netloc.lower()
    if "fbcdn" in host or "facebook.com" in host:
        return config.proxy_for("meta")
    if "googlevideo" in host or "youtube" in host or "ytimg" in host:
        return config.proxy_for("youtube")
    return ""


def _cache_dir() -> Path:
    return config.RUNS_DIR / "_cache"


def _stage_to_cache(src_file: Path, url: str) -> str:
    """将已下载视频零拷贝硬链接至公共播放缓存 _cache，避免向页面或其他租户暴露原始 run_id 目录路径。"""
    cdir = _cache_dir()
    cdir.mkdir(parents=True, exist_ok=True)
    dest = cdir / f"cached_{_key(url)}_x.mp4"
    if not dest.is_file():
        try:
            os.link(src_file, dest)
        except OSError:
            shutil.copy2(src_file, dest)
    else:
        dest.touch()
    return f"/runs/_cache/{dest.name}"


def resolve(url: str) -> dict:
    """返回 {kind: iframe|video|relay, src}；入口强制校验公网地址防止 SSRF。"""
    security.check_public_url(url)
    if (f := downloader.cached_path(url)) and f.suffix.lower() == ".mp4" and f.is_file():
        return {"kind": "video", "src": _stage_to_cache(f, url), "local": True}
    if e := embed_url(url):
        return {"kind": "iframe", "src": e}
    if cached := cached_file(url):
        return {"kind": "video", "src": cached}
    cu = canonical(url)
    if cu.startswith("https://www.xinpianchang.com/a"):
        # 新片场 CDN (xpccdn.com) 强校验 Referer: https://www.xinpianchang.com/，浏览器跨域 <video> 直连会返 403；
        # 直接走服务端中转拉取免登 360p/720p 缓存至 _cache，兼顾 Web 原生播放埋点与 /api/v1 签名直链交付。
        return {"kind": "relay", "src": None}
    if "iqiyi.com" not in urlparse(url).netloc:
        if found := _page_embed(url):
            return found
    if src := _direct(url):
        return {"kind": "video", "src": src}
    return {"kind": "relay", "src": None}


def _key(url: str) -> str:
    return hashlib.sha1(url.encode()).hexdigest()[:16]


def cached_file(url: str) -> str | None:
    for f in _cache_dir().glob(f"*_{_key(url)}_x.mp4"):
        f.touch()
        return f"/runs/_cache/{f.name}"
    return None


def _prune():
    files = sorted(_cache_dir().glob("*.mp4"), key=lambda f: f.stat().st_mtime)
    total = sum(f.stat().st_size for f in files)
    while files and total > CACHE_LIMIT:
        f = files.pop(0)
        total -= f.stat().st_size
        f.unlink(missing_ok=True)


def relay(url: str, progress=None) -> dict:
    """服务器下载 480p 缓存后返回播放地址；强制校验公网地址与安全子进程防护。"""
    try:
        security.check_public_url(url)
    except security.UnsafeURL as e:
        return {"ok": False, "error": str(e)}
    if cached := cached_file(url):
        return {"ok": True, "src": cached}
    if progress:
        progress("服务器正在拉取视频（通常 10~60 秒）…")
    t = time.time()
    cdir = _cache_dir()
    res = downloader.download([{"url": url, "platform": "Bilibili" if "bilibili.com" in url else "relay",
                                "id": f"{_key(url)}_x", "title": "relay"}],
                              cdir, max_height=RELAY_HEIGHT, timeout=300)[0]
    if not res["ok"]:
        return {"ok": False, "error": res["error"]}
    f = Path(res["file"])
    want = cdir / f"relay_{_key(url)}_x.mp4"
    if f.resolve() != want.resolve():
        f.replace(want)
        try:  # 下载器按改名前的文件记了缓存索引，改名后要更新，否则索引指向不存在的文件、缓存永不命中
            downloader._remember(url, RELAY_HEIGHT, want)
        except (OSError, ValueError):
            pass
    _prune()
    if progress:
        progress(f"拉取完成，用时 {time.time() - t:.0f}s")
    return {"ok": True, "src": cached_file(url)}
