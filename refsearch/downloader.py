"""可选下载模块：yt-dlp 下载并合并为 mp4（默认最高 720p，够拉片用且省空间）。

每条视频在独立子进程里下载并设硬超时：有些站点（如 iSpot.tv）会长时间“连着但不给数据”，
yt-dlp 自身的 socket 超时管不住，只能整体超时后结束进程。"""
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

from . import config
from .searchers import UA, _PRO_UA, canonical, resolve_xinpianchang_mp4

TIMEOUT = 180  # 单条视频最长下载时间（秒）
_TRANSIENT = ("No video formats found", "KeyError", "HTTP Error 412", "HTTP Error 429")
_PLATFORM_PROXY_KEY = {"YouTube": "youtube", "TikTok": "tiktok", "Bilibili": "bilibili",
                       "Google广告透明度": "youtube", "Meta 广告库": "meta"}


# ---------------- 下载缓存：同一视频同一清晰度只下载一次 ----------------
_ORIG_RUNS = config.RUNS_DIR
_IDX = config.RUNS_DIR / "_downloads.json"
_idx_lock = threading.Lock()


def _idx_file() -> Path:
    if _IDX != _ORIG_RUNS / "_downloads.json":
        return _IDX
    return config.RUNS_DIR / "_downloads.json"


def _load_idx() -> dict:
    try:
        return json.loads(_idx_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_idx(idx: dict) -> None:
    path = _idx_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def cached_path(url: str, max_height: int | None = None) -> Path | None:
    """已下载过的文件；不指定清晰度时返回清晰度最高的一份。"""
    c = canonical(url)
    idx = _load_idx()
    keys = [f"{c}|{max_height}"] if max_height else sorted(
        (k for k in idx if k.rsplit("|", 1)[0] == c), key=lambda k: int(k.rsplit("|", 1)[1]), reverse=True)
    for k in keys:
        if k in idx and (f := config.RUNS_DIR / idx[k]).is_file():
            return f
    return None


def _remember(url: str, max_height: int, path: Path) -> None:
    with _idx_lock:
        idx = _load_idx()
        idx[f"{canonical(url)}|{max_height}"] = str(path.resolve().relative_to(config.RUNS_DIR.resolve()))
        _write_idx(idx)


def backfill() -> int:
    """把加入缓存功能之前已下载的视频登记进索引（按默认 720p）。"""
    with _idx_lock:
        idx, n = _load_idx(), 0
        for f in config.RUNS_DIR.glob("*/result.json"):
            try:
                r = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            for d in r.get("downloads", []):
                p = f.parent / (d.get("file") or "")
                k = f"{canonical(d['url'])}|720"
                if d.get("ok") and p.is_file() and k not in idx:
                    idx[k] = str(p.resolve().relative_to(config.RUNS_DIR.resolve()))
                    n += 1
        if n:
            _write_idx(idx)
    return n


def _reuse(src: Path, out_dir: Path) -> Path:
    dest = out_dir / src.name
    if dest.resolve() != src.resolve() and not dest.exists():
        try:
            os.link(src, dest)  # 硬链接：不占额外空间
        except OSError:
            shutil.copy2(src, dest)
    return dest


def _safe(name: str, n: int = 60) -> str:
    return re.sub(r'[\\/:*?"<>|#&\s]+', "_", name).strip("_")[:n] or "video"


def _fail(v: dict, error: str) -> dict:
    return {"url": v["url"], "title": v.get("title", ""), "ok": False, "file": None,
            "size_mb": 0, "error": error}


def download(videos: list[dict], out_dir: Path, max_height: int = 720,
             on_progress=None, timeout: int = TIMEOUT) -> list[dict]:
    """逐个下载，单条失败或超时不影响其他。返回每条的 {url, ok, file, error}。"""
    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    for i, v in enumerate(videos, 1):
        if on_progress:
            on_progress(f"下载 {i}/{len(videos)}：{v.get('title','')[:40]}")
        hit = cached_path(v["url"], max_height)
        if hit:
            dest = _reuse(hit, out_dir)
            results.append({"url": v["url"], "title": v.get("title", ""), "ok": True, "file": str(dest),
                            "size_mb": round(dest.stat().st_size / 1e6, 2), "error": None, "cached": True})
            if on_progress:
                on_progress(f"命中下载缓存，直接复用：{v.get('title','')[:40]}")
            continue
        cu = canonical(v["url"])
        target_url = v["url"]
        extra_headers: list[str] = []
        if cu.startswith("https://www.xinpianchang.com/a"):
            xpc = resolve_xinpianchang_mp4(cu, max_height=max_height)
            if not xpc.get("ok") or not xpc.get("src"):
                results.append(_fail(v, xpc.get("error") or "新片场视频流解析失败"))
                continue
            target_url = xpc["src"]
            extra_headers.append("Referer:https://www.xinpianchang.com/")
        elif cu.startswith("https://www.digitaling.com/projects/"):
            from . import player as _pl
            found = _pl._page_embed(cu)
            if not found or not found.get("src"):
                results.append(_fail(v, "该数英案例未包含可下载的独立视频源，请打开原链接观看"))
                continue
            target_url = canonical(found["src"])

        stem = f"{v.get('platform','')}_{_safe(str(v.get('id','') or ''), 40)}_{_safe(v.get('title',''))}"
        cmd = [
            sys.executable, "-m", "refsearch._ytdlp_safe", "--quiet", "--no-warnings", "--no-playlist",
            "-f", f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b",
            "--merge-output-format", "mp4",
            # 优先 H.264 + AAC：AV1/Opus 在 QuickTime、Premiere、剪映里经常打不开
            "-S", "vcodec:h264,acodec:aac",
            "-o", str(out_dir / f"{stem}.%(ext)s"),
            "--retries", "3", "--socket-timeout", "30",
            "--print", "after_move:filepath",
        ]
        if config.ffmpeg_path():
            cmd += ["--ffmpeg-location", config.ffmpeg_path()]
        # 平台名 → 出口配置里的平台键：Google 透明度 / AOTW 返回的是 YouTube 链接时按精确主机名走 youtube 出口
        # 条目带了 region 就用该地区出口（/discover 多地检索的结果），否则按平台默认出口
        t_host = (urlparse(target_url).hostname or "").lower().rstrip(".")
        is_yt = any(t_host == d or t_host.endswith("." + d) for d in ("youtube.com", "youtu.be"))
        is_bili = t_host == "bilibili.com" or t_host.endswith(".bilibili.com")
        _key = _PLATFORM_PROXY_KEY.get(v.get("platform")) or (
            "youtube" if is_yt else "bilibili" if is_bili else None
        )
        if v.get("region"):
            _proxy = config.region_proxy(v["region"], _key or "tiktok", download=True)
        else:
            _proxy = config.proxy_for(_key, download=True) if _key else ""
        if _proxy:
            cmd += ["--proxy", _proxy]
        if v.get("platform") == "TikTok":
            # TikTok 页面和 CDN 对非浏览器 UA 返回 403 / 异常响应
            cmd += ["--user-agent", UA]
        elif cu.startswith("https://www.xinpianchang.com/a"):
            cmd += ["--user-agent", _PRO_UA]
        if v.get("platform") == "Bilibili" or is_bili:
            cmd += ["--add-header", "Referer:https://www.bilibili.com/"]
        for hdr in extra_headers:
            cmd += ["--add-header", hdr]
        if v.get("platform") == "抖音":
            if not Path(config.DOUYIN_COOKIES_FILE).exists():
                results.append(_fail(v, f"抖音下载需要 cookies：{config.DOUYIN_COOKIES_FILE}"))
                continue
            cmd += ["--cookies", config.DOUYIN_COOKIES_FILE]
        cmd.append(target_url)
        try:
            p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            # B 站短时间请求多了会临时不给播放地址（No video formats / KeyError），稍等重试一次
            if p.returncode != 0 and any(x in p.stderr for x in _TRANSIENT):
                if on_progress:
                    on_progress("平台临时限流，15 秒后重试…")
                time.sleep(15)
                p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired:
            for part in out_dir.glob(f"{stem}.*"):  # 清理半成品
                part.unlink(missing_ok=True)
            results.append(_fail(v, f"超过 {timeout} 秒未完成，已放弃"))
            continue
        lines = [l for l in p.stdout.splitlines() if l.strip()]
        path = Path(lines[-1]) if lines else None
        if p.returncode == 0 and path and path.exists():
            try:
                _remember(v["url"], max_height, path)
            except (OSError, ValueError):
                pass
            results.append({"url": v["url"], "title": v.get("title", ""), "ok": True,
                            "file": str(path), "size_mb": round(path.stat().st_size / 1e6, 2),
                            "error": None})
        else:
            err = (p.stderr.strip().splitlines() or ["未知错误"])[-1]
            if "Unsupported URL" in err:
                err = "该网站暂不支持自动下载，请打开原链接观看"
            results.append(_fail(v, err[:300]))
    prune_old_downloads()
    return results


def prune_old_downloads(days: float | None = None) -> int:
    """删除各次检索目录（runs/<时间戳>/）里超过保留天数的视频文件；days<=0 表示不清理。
    中转缓存（_cache）和解析缓存（_resolve）各有自己的容量上限，不在这里处理。返回删除的文件数。"""
    days = config.DOWNLOAD_RETENTION_DAYS if days is None else days
    if not days or days <= 0 or not config.RUNS_DIR.is_dir():
        return 0
    cutoff = time.time() - days * 86400
    n = 0
    touched: set[str] = set()
    for run in config.RUNS_DIR.iterdir():
        if not run.is_dir() or run.name.startswith("_"):
            continue
        for f in run.rglob("*"):
            try:
                if f.is_file() and f.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov") and f.stat().st_mtime < cutoff:
                    f.unlink(missing_ok=True)
                    n += 1
                    touched.add(run.name)
            except OSError:
                pass
    with _idx_lock:
        idx = _load_idx()
        alive = {k: rel for k, rel in idx.items() if (config.RUNS_DIR / rel).is_file()}
        if len(alive) != len(idx):
            _write_idx(alive)
    if touched:
        from . import pipeline
        for rid in touched:
            pipeline.sync_downloads(rid)
    return n
