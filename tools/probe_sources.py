"""D1 参考视频检索渠道健康探针：逐渠道真跑单次检索，核查连通性、结果数、耗时与字段完整度。

注意 YouTube Data API 配额：配置了 YOUTUBE_API_KEY 时，一次未命中缓存的 search.list 消耗 100 单位
（每日上限默认 10000 单位）。定时 cron 巡检建议间隔 >= 60 分钟，或加 --skip-yt-api 走 yt-dlp 零配额巡检。

用法：
  python3 tools/probe_sources.py [--sources default|all|bilibili,youtube,...] [--limit 5]
                                 [--max-ms 30000] [--fresh] [--skip-yt-api] [--table] [--no-log]
退出码：0 全部探测渠道正常；1 存在异常渠道
输出追加到 runs/_probe_sources.log（每行一条 JSON）。
"""
import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from refsearch import config, pipeline, player, searchers  # noqa: E402

LOG = config.RUNS_DIR / "_probe_sources.log"
DEFAULT_QUERY_ZH = "咖啡 广告"
DEFAULT_QUERY_EN = "coffee commercial"


def _yt_quota_status() -> dict | None:
    if not config.YOUTUBE_API_KEY:
        return None
    day = time.strftime("%Y-%m-%d")
    try:
        q = json.loads(searchers._YT_QUOTA_FILE.read_text(encoding="utf-8"))
        used = int(q.get(day, 0)) if isinstance(q, dict) else 0
    except (OSError, ValueError, TypeError, AttributeError):
        used = 0
    limit = config.YOUTUBE_DAILY_QUOTA
    return {"day": day, "used": used, "limit": limit,
            "ratio": round(used / limit, 3) if limit else None}


def resolve_source_keys(spec: str) -> list[str]:
    s = (spec or "default").strip().lower()
    if s == "default":
        return list(pipeline.DEFAULT_SOURCES)
    if s == "all":
        return list(searchers.SOURCES.keys())
    keys = [k.strip() for k in spec.split(",") if k.strip()]
    bad = [k for k in keys if k not in searchers.SOURCES]
    if bad:
        raise ValueError(f"未知渠道：{', '.join(bad)}，可用值：{', '.join(searchers.SOURCES)}")
    return keys


def probe_one(key: str, query_zh: str = DEFAULT_QUERY_ZH, query_en: str = DEFAULT_QUERY_EN,
              limit: int = 5, max_ms: int = 30000, fresh: bool = False,
              skip_yt_api: bool = False) -> dict:
    fn, langs, name, group = searchers.SOURCES[key]
    query = query_zh if langs and langs[0] == "zh" else query_en
    searchers.reset_call_meta()
    t0 = time.perf_counter()
    vids: list[dict] = []
    err: str | None = None
    try:
        with searchers.bypass_cache(fresh):
            if key == "youtube" and skip_yt_api:
                vids = searchers.search_youtube(query, limit, skip_api=True)
            else:
                vids = fn(query, limit)
    except Exception as e:
        err = f"{type(e).__name__}: {str(e)[:200]}"
    ms = int((time.perf_counter() - t0) * 1000)
    meta = searchers.last_call_meta()
    cache_hit = meta["cache_hit"]
    backend = meta.get("backend")
    n = len(vids)
    views_ratio = round(sum(1 for v in vids if v.get("views") is not None) / n, 3) if n else 0.0
    duration_ratio = round(sum(1 for v in vids if v.get("duration") is not None) / n, 3) if n else 0.0
    thumb_ratio = round(sum(1 for v in vids if v.get("thumbnail")) / n, 3) if n else 0.0
    embed_ratio = round(
        sum(1 for v in vids if player.embed_url(searchers.canonical(v.get("url") or ""))) / n, 3
    ) if n else 0.0
    reasons = []
    if err:
        reasons.append(err)
    elif n == 0:
        reasons.append("零结果")
    if ms > max_ms:
        reasons.append(f"耗时 {ms}ms 超阈值 {max_ms}ms")
    return {
        "source": key, "name": name, "group": group, "query": query,
        "ok": not reasons, "count": n, "ms": ms, "cache_hit": cache_hit, "backend": backend,
        "views_ratio": views_ratio, "duration_ratio": duration_ratio,
        "thumb_ratio": thumb_ratio, "embed_ratio": embed_ratio,
        "error": err, "reason": "; ".join(reasons) or None,
    }


def format_table(rec: dict) -> str:
    lines = [
        "| 渠道 | 状态 | 条数 | 耗时(ms) | 缓存 | 时长覆盖 | 播放覆盖 | 可内嵌 | 备注 |",
        "|---|---|---:|---:|:---:|---:|---:|---:|---|",
    ]
    for r in rec["by_source"]:
        st = "✅" if r["ok"] else "❌"
        ch = "hit" if r["cache_hit"] else "-"
        lines.append(
            f"| {r['source']} ({r['name']}) | {st} | {r['count']} | {r['ms']} | {ch} | "
            f"{r['duration_ratio']:.0%} | {r['views_ratio']:.0%} | {r['embed_ratio']:.0%} | "
            f"{r['reason'] or ''} |"
        )
    if rec.get("youtube_quota"):
        q = rec["youtube_quota"]
        lines.append(f"\nYouTube Data API 当日配额：{q['used']}/{q['limit']}（{q['day']}）")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="D1 参考视频检索渠道健康探针")
    ap.add_argument("--sources", default="default", help="default / all / 逗号分隔渠道 key")
    ap.add_argument("--limit", type=int, default=5)
    ap.add_argument("--max-ms", type=int, default=30000)
    ap.add_argument("--query-zh", default=DEFAULT_QUERY_ZH)
    ap.add_argument("--query-en", default=DEFAULT_QUERY_EN)
    ap.add_argument("--fresh", action="store_true", help="绕过磁盘缓存测真实链路")
    ap.add_argument("--skip-yt-api", action="store_true", help="YouTube 走 yt-dlp，避免消耗官方 Data API 配额")
    ap.add_argument("--table", action="store_true", help="附加输出 Markdown 表格")
    ap.add_argument("--no-log", action="store_true", help="不写入 runs/_probe_sources.log")
    a = ap.parse_args()

    try:
        keys = resolve_source_keys(a.sources)
    except ValueError as e:
        print(f"参数错误：{e}", file=sys.stderr)
        return 2
    t0 = time.time()
    results = [
        probe_one(k, a.query_zh, a.query_en, a.limit, a.max_ms, fresh=a.fresh, skip_yt_api=a.skip_yt_api)
        for k in keys
    ]
    bad = [r for r in results if not r["ok"]]
    rec = {
        "ts": round(t0, 3),
        "created": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t0)),
        "sources": keys,
        "fresh": a.fresh,
        "skip_yt_api": a.skip_yt_api,
        "total_ms": int((time.time() - t0) * 1000),
        "ok": not bad,
        "ok_count": len(results) - len(bad),
        "fail_count": len(bad),
        "by_source": results,
    }
    if "youtube" in keys:
        ytq = _yt_quota_status()
        if ytq is not None:
            rec["youtube_quota"] = ytq
    if not a.no_log:
        try:
            LOG.parent.mkdir(parents=True, exist_ok=True)
            with open(LOG, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass
    if a.table:
        print(format_table(rec))
    else:
        print(json.dumps(rec, ensure_ascii=False))
    return 0 if rec["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
