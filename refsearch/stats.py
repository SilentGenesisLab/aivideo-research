"""数据看板：接口调用日志（SQLite）、全部检索结果的视频库索引、概览统计。"""
import json
import os
import sqlite3
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from . import config, filters, tasks
from .searchers import canonical

DB = config.RUNS_DIR / "_stats.sqlite3"
KEEP_DAYS = 90
WEB = "网页"
_lock = threading.Lock()
_inited_db: str | None = None
_vs_writes = 0
_last_prune = 0.0


# ---------------- 接口调用日志 ----------------
def _conn():
    c = sqlite3.connect(DB, timeout=10)
    c.row_factory = sqlite3.Row
    return c


def init():
    global _inited_db, _last_prune
    DB.parent.mkdir(parents=True, exist_ok=True)
    with _lock, _conn() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS requests (
            ts REAL, day TEXT, client TEXT, method TEXT, route TEXT, path TEXT,
            status INTEGER, ms INTEGER, ip TEXT)""")
        c.execute("CREATE INDEX IF NOT EXISTS idx_req_ts ON requests(ts)")
        cutoff = time.time() - KEEP_DAYS * 86400
        c.execute("DELETE FROM requests WHERE ts < ?", (cutoff,))
        # 全域搜索：批次级汇总 + 逐站明细。requests 只有状态码，看不出"哪一站变薄了"
        c.execute("""CREATE TABLE IF NOT EXISTS page_searches (
            ts REAL, day TEXT, batch_id TEXT, client TEXT, query TEXT, ip TEXT,
            sites_requested INTEGER, sites_total INTEGER, sites_normal INTEGER,
            sites_empty INTEGER, sites_never_arrived INTEGER, sites_timeout INTEGER,
            sites_upstream_fail INTEGER, sites_config_error INTEGER,
            total_ms INTEGER, slowest_site TEXT, slowest_ms INTEGER,
            sites_dropped_filter INTEGER, sites_rate_limited INTEGER)""")
        c.execute("""CREATE TABLE IF NOT EXISTS page_search_sites (
            batch_id TEXT, ts REAL, site TEXT, ok INTEGER, count INTEGER,
            error_class TEXT, ms INTEGER, start_ts REAL, end_ts REAL,
            raw_count INTEGER)""")
        # D1 参考视频检索：任务级汇总 + 逐渠道明细（region/languages 面向 Phase 2 预留）
        c.execute("""CREATE TABLE IF NOT EXISTS video_searches (
            ts REAL, day TEXT, run_id TEXT, client TEXT, mode TEXT, query TEXT,
            depth TEXT, target_count INTEGER, sources_count INTEGER,
            raw_count INTEGER, eligible_count INTEGER, kept_count INTEGER,
            error_count INTEGER, rank_fallback INTEGER,
            analyze_ms INTEGER, search_ms INTEGER, rank_ms INTEGER, total_ms INTEGER,
            region TEXT, languages TEXT, status TEXT, error TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS video_search_sources (
            run_id TEXT, ts REAL, day TEXT, source TEXT,
            tasks INTEGER, ok_tasks INTEGER, error_tasks INTEGER, zero_tasks INTEGER,
            skipped_tasks INTEGER, cache_hits INTEGER,
            raw_count INTEGER, kept_count INTEGER, unique_kept INTEGER,
            avg_ms INTEGER, max_ms INTEGER)""")
        # Phase 2B 业务反馈闭环：原始行为事件流 + 按 (run_id, canonical_url) 严格去重的漏斗状态表
        c.execute("""CREATE TABLE IF NOT EXISTS feedback_events (
            ts REAL, day TEXT, run_id TEXT, canonical_url TEXT,
            platform TEXT, dim TEXT, event TEXT, play_mode TEXT,
            dwell_ms INTEGER, played_ms INTEGER,
            rating INTEGER, reason_tag TEXT, note TEXT, client TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS feedback_items (
            run_id TEXT, canonical_url TEXT,
            platform TEXT, dim TEXT, score REAL,
            preview_count INTEGER DEFAULT 0,
            total_dwell_ms INTEGER DEFAULT 0,
            max_dwell_ms INTEGER DEFAULT 0,
            played_samples INTEGER DEFAULT 0,
            total_played_ms INTEGER DEFAULT 0,
            max_played_ms INTEGER DEFAULT 0,
            selected_state INTEGER DEFAULT 0,
            ever_selected INTEGER DEFAULT 0,
            download_req_count INTEGER DEFAULT 0,
            download_ok INTEGER DEFAULT 0,
            rating INTEGER DEFAULT 0,
            reason_tag TEXT DEFAULT '',
            note TEXT DEFAULT '',
            client TEXT DEFAULT '',
            first_ts REAL, updated_ts REAL,
            PRIMARY KEY (run_id, canonical_url))""")
        # Phase 3.1 多模态创意指纹持久化缓存 + 异步运行遥测事件流
        c.execute("""CREATE TABLE IF NOT EXISTS video_insights (
            canonical_url TEXT, model TEXT, schema_ver TEXT,
            platform TEXT, modality TEXT, evidence_level TEXT, risk_level TEXT,
            color_temp TEXT, lighting_key TEXT, pace TEXT,
            primary_colors TEXT, style_tags TEXT, content_forms TEXT,
            category_actual TEXT, compact_card TEXT, insight_json TEXT,
            created_ts REAL, updated_ts REAL, expires_ts REAL,
            PRIMARY KEY (canonical_url, model, schema_ver))""")
        c.execute("""CREATE TABLE IF NOT EXISTS video_insight_events (
            ts REAL, day TEXT, run_id TEXT, canonical_url TEXT,
            platform TEXT, status TEXT, modality TEXT,
            evidence_level TEXT, risk_level TEXT,
            fetch_ms INTEGER, infer_ms INTEGER, total_ms INTEGER,
            prompt_tokens INTEGER, output_tokens INTEGER, thoughts_tokens INTEGER,
            cost_usd REAL, fail_reason TEXT, client TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS video_insight_reservations (
            token TEXT PRIMARY KEY, run_id TEXT, day TEXT,
            reserved_usd REAL, exp_ts REAL)""")
        # 老库补列
        for tbl, col in (("page_searches", "sites_dropped_filter INTEGER"),
                         ("page_searches", "sites_rate_limited INTEGER"),
                         ("page_search_sites", "raw_count INTEGER"),
                         ("video_searches", "region TEXT"),
                         ("video_searches", "languages TEXT"),
                         ("video_searches", "status TEXT"),
                         ("video_searches", "error TEXT"),
                         ("video_search_sources", "skipped_tasks INTEGER"),
                         ("video_search_sources", "cache_hits INTEGER"),
                         ("video_search_sources", "unique_kept INTEGER")):
            cols = {r[1] for r in c.execute("PRAGMA table_info(%s)" % tbl)}
            if col.split()[0] not in cols:
                c.execute("ALTER TABLE %s ADD COLUMN %s" % (tbl, col))
        c.execute("CREATE INDEX IF NOT EXISTS idx_ps_ts ON page_searches(ts)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_pss_batch ON page_search_sites(batch_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_vs_ts ON video_searches(ts)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_vss_ts ON video_search_sources(ts)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_vss_run ON video_search_sources(run_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_fbe_ts ON feedback_events(ts)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_fbe_run ON feedback_events(run_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_fbi_ts ON feedback_items(updated_ts)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_vi_exp ON video_insights(expires_ts)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_vie_ts ON video_insight_events(ts)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_vie_run ON video_insight_events(run_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_vie_day ON video_insight_events(day)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_vir_run ON video_insight_reservations(run_id)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_vir_day ON video_insight_reservations(day)")
        now_ts = time.time()
        c.execute("DELETE FROM page_searches WHERE ts < ?", (cutoff,))
        c.execute("DELETE FROM page_search_sites WHERE ts < ?", (cutoff,))
        c.execute("DELETE FROM video_searches WHERE ts < ?", (cutoff,))
        c.execute("DELETE FROM video_search_sources WHERE ts < ?", (cutoff,))
        c.execute("DELETE FROM feedback_events WHERE ts < ?", (cutoff,))
        c.execute("DELETE FROM feedback_items WHERE updated_ts < ?", (cutoff,))
        c.execute("DELETE FROM video_insights WHERE expires_ts < ?", (now_ts,))
        c.execute("DELETE FROM video_insight_events WHERE ts < ?", (cutoff,))
        c.execute("DELETE FROM video_insight_reservations WHERE exp_ts < ?", (now_ts,))
        _inited_db = str(DB)
        _last_prune = now_ts


def _ensure_init():
    if _inited_db != str(DB):
        init()


def log_request(client: str, method: str, route: str, path: str, status: int, ms: int, ip: str):
    now = time.time()
    try:
        _ensure_init()
        with _lock, _conn() as c:
            c.execute("INSERT INTO requests VALUES (?,?,?,?,?,?,?,?,?)",
                      (now, time.strftime("%Y-%m-%d", time.localtime(now)), client, method, route,
                       path[:300], status, ms, ip))
    except sqlite3.Error:
        pass


def log_page_search(client: str, ip: str, query: str, by_site: list[dict], sites_requested: int,
                    total_ms: int, batch_id: str | None = None) -> None:
    """记录一次全域搜索：批次汇总 + 逐站明细。

    error_class 为 None 才算正常；empty_result（Tavily 真返回 0 条）和 off_domain
    （Tavily 返回了但都是站外结果）要分开计——只看状态码会把它俩都当成成功。
    """
    if not by_site:
        return
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    batch_id = batch_id or by_site[0].get("batch_id") or ""
    cls = Counter(b.get("error_class") for b in by_site)
    slow = max(by_site, key=lambda b: b.get("ms") or 0)
    try:
        _ensure_init()
        with _lock, _conn() as c:
            c.execute("INSERT INTO page_searches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (now, day, batch_id, client, query[:200], ip[:60],
                       sites_requested, len(by_site), cls.get(None, 0),
                       cls.get("empty_result", 0), cls.get("never_arrived", 0),
                       cls.get("timeout", 0), cls.get("upstream_fail", 0),
                       cls.get("config_error", 0) + cls.get("invalid", 0),
                       total_ms, slow.get("site"), slow.get("ms") or 0,
                       cls.get("dropped_by_filter", 0), cls.get("rate_limited", 0)))
            c.executemany(
                "INSERT INTO page_search_sites (batch_id, ts, site, ok, count, error_class,"
                " ms, start_ts, end_ts, raw_count) VALUES (?,?,?,?,?,?,?,?,?,?)",
                [(batch_id, now, b.get("site"), 1 if b.get("ok") else 0,
                  b.get("count") or 0, b.get("error_class"), b.get("ms") or 0,
                  b.get("start_ts") or now, b.get("end_ts") or now,
                  b.get("raw_count")) for b in by_site])
    except sqlite3.Error:
        pass


_VS_COLS = (
    "ts, day, run_id, client, mode, query, depth, target_count, sources_count, "
    "raw_count, eligible_count, kept_count, error_count, rank_fallback, "
    "analyze_ms, search_ms, rank_ms, total_ms, region, languages, status, error"
)


def log_video_search(result: dict) -> None:
    """记录一次 D1 参考视频检索的汇总与逐渠道遥测指标；任何异常均静默记日志，绝不中断检索。"""
    global _vs_writes, _last_prune
    try:
        if result.get("eval_run"):
            return
        _ensure_init()
        now = time.time()
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        st = result.get("stats") or {}
        stage = st.get("stage_seconds") or {}
        opts = result.get("options") or {}
        mode = result.get("query_type") if result.get("query") else "image"
        query_label = (result.get("query") or result.get("brief")
                       or (result.get("analysis") or {}).get("product", {}).get("name") or "")[:200]
        region = str(result.get("region") or opts.get("region") or "")[:32]
        langs_val = result.get("languages") or opts.get("languages") or ""
        languages = ",".join(langs_val) if isinstance(langs_val, (list, tuple)) else str(langs_val)[:64]
        by_source = st.get("by_source") or {}
        rows = by_source.values() if isinstance(by_source, dict) else by_source
        with _lock, _conn() as c:
            c.execute(
                f"INSERT INTO video_searches ({_VS_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (now, day, result.get("run_id", ""), result.get("client") or WEB, mode, query_label,
                 opts.get("depth") or "standard", opts.get("target_count") or 0,
                 len(result.get("sources") or []), st.get("raw") or 0, st.get("eligible") or 0,
                 st.get("kept") or 0, len(result.get("errors") or []), st.get("rank_fallback") or 0,
                 int(round((stage.get("analyze") or 0) * 1000)),
                 int(round((stage.get("search") or 0) * 1000)),
                 int(round((stage.get("rank") or 0) * 1000)),
                 int(round((st.get("seconds") or 0) * 1000)),
                 region, languages, "done", ""),
            )
            c.executemany(
                "INSERT INTO video_search_sources VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [(result.get("run_id", ""), now, day, b.get("source", ""),
                  b.get("tasks") or 0, b.get("ok_tasks") or 0, b.get("error_tasks") or 0,
                  b.get("zero_tasks") or 0, b.get("skipped_tasks") or 0, b.get("cache_hits") or 0,
                  b.get("raw") or 0, b.get("kept") or 0, b.get("unique_kept") or 0,
                  b.get("avg_ms") or 0, b.get("max_ms") or 0)
                 for b in rows if isinstance(b, dict) and b.get("source")],
            )
            _vs_writes += 1
            if _vs_writes % 50 == 0 or (now - _last_prune) > 86400:
                cutoff = now - KEEP_DAYS * 86400
                c.execute("DELETE FROM video_searches WHERE ts < ?", (cutoff,))
                c.execute("DELETE FROM video_search_sources WHERE ts < ?", (cutoff,))
                c.execute("DELETE FROM feedback_events WHERE ts < ?", (cutoff,))
                c.execute("DELETE FROM feedback_items WHERE updated_ts < ?", (cutoff,))
                _last_prune = now
    except Exception as e:
        print(f"[stats] log_video_search 写入失败：{e}", file=sys.stderr)


def log_video_search_error(run_id: str, error: str, *, client: str = "", mode: str = "image",
                           query: str = "", depth: str = "standard", target_count: int | None = None,
                           sources_count: int = 0, raw_count: int = 0,
                           analyze_ms: int = 0, search_ms: int = 0, rank_ms: int = 0,
                           total_ms: int = 0, eval_run: bool = False) -> None:
    """记录一次失败的 D1 参考视频检索；任何异常静默记日志，不影响原异常抛出。"""
    global _vs_writes, _last_prune
    try:
        if eval_run:
            return
        _ensure_init()
        now = time.time()
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        with _lock, _conn() as c:
            c.execute(
                f"INSERT INTO video_searches ({_VS_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (now, day, run_id, client or WEB, mode, (query or "")[:200],
                 depth or "standard", target_count or 0, sources_count,
                 raw_count, 0, 0, 1, 0,
                 analyze_ms, search_ms, rank_ms, total_ms,
                 "", "", "error", str(error)[:500]),
            )
            _vs_writes += 1
            if _vs_writes % 50 == 0 or (now - _last_prune) > 86400:
                cutoff = now - KEEP_DAYS * 86400
                c.execute("DELETE FROM video_searches WHERE ts < ?", (cutoff,))
                c.execute("DELETE FROM video_search_sources WHERE ts < ?", (cutoff,))
                c.execute("DELETE FROM feedback_events WHERE ts < ?", (cutoff,))
                c.execute("DELETE FROM feedback_items WHERE updated_ts < ?", (cutoff,))
                _last_prune = now
    except Exception as e:
        print(f"[stats] log_video_search_error 写入失败：{e}", file=sys.stderr)


def video_search_health(days: int = 7) -> dict:
    """按渠道聚合近 N 天 D1 检索健康指标（成功率、失败日志、报错率、零结果率、缓存命中率、耗时、召回转化）。"""
    _ensure_init()
    since = time.time() - days * 86400
    with _conn() as c:
        summary = dict(c.execute("""
            SELECT COUNT(*) runs,
                   COALESCE(SUM(CASE WHEN COALESCE(status, 'done') = 'done' THEN 1 ELSE 0 END), 0) ok_runs,
                   COALESCE(SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END), 0) failed_runs,
                   COALESCE(SUM(raw_count), 0) raw_total,
                   COALESCE(SUM(kept_count), 0) kept_total,
                   COALESCE(SUM(rank_fallback), 0) fallback_total,
                   COALESCE(SUM(error_count), 0) errors_total,
                   CAST(COALESCE(AVG(CASE WHEN COALESCE(status, 'done') = 'done' THEN analyze_ms END), 0) AS INT) avg_analyze_ms,
                   CAST(COALESCE(AVG(CASE WHEN COALESCE(status, 'done') = 'done' THEN search_ms END), 0) AS INT) avg_search_ms,
                   CAST(COALESCE(AVG(CASE WHEN COALESCE(status, 'done') = 'done' THEN rank_ms END), 0) AS INT) avg_rank_ms,
                   CAST(COALESCE(AVG(CASE WHEN COALESCE(status, 'done') = 'done' THEN total_ms END), 0) AS INT) avg_total_ms
            FROM video_searches WHERE ts >= ?""", (since,)).fetchone())
        summary["success_rate"] = round(summary["ok_runs"] / summary["runs"], 4) if summary["runs"] else None
        recent_errors = [dict(r) for r in c.execute("""
            SELECT ts, run_id, client, mode, query, depth, total_ms, error
            FROM video_searches WHERE ts >= ? AND status = 'error'
            ORDER BY ts DESC LIMIT 20""", (since,))]
        rows = [dict(r) for r in c.execute("""
            SELECT source,
                   COUNT(DISTINCT run_id) runs,
                   SUM(tasks) tasks,
                   SUM(ok_tasks) ok_tasks,
                   SUM(error_tasks) error_tasks,
                   SUM(zero_tasks) zero_tasks,
                   SUM(skipped_tasks) skipped_tasks,
                   SUM(cache_hits) cache_hits,
                   SUM(raw_count) raw_count,
                   SUM(kept_count) kept_count,
                   SUM(unique_kept) unique_kept,
                   CAST(AVG(CASE WHEN (ok_tasks + error_tasks) > 0 THEN avg_ms END) AS INT) avg_ms,
                   MAX(max_ms) max_ms
            FROM video_search_sources WHERE ts >= ?
            GROUP BY source ORDER BY tasks DESC""", (since,))]
    for r in recent_errors:
        r["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.pop("ts")))
    for r in rows:
        executed = (r["ok_tasks"] or 0) + (r["error_tasks"] or 0)
        ok = r["ok_tasks"] or 0
        raw = r["raw_count"] or 0
        r["error_rate"] = round((r["error_tasks"] or 0) / executed, 4) if executed else 0.0
        r["zero_rate"] = round((r["zero_tasks"] or 0) / ok, 4) if ok else 0.0
        r["cache_hit_rate"] = round((r["cache_hits"] or 0) / ok, 4) if ok else 0.0
        r["kept_rate"] = round((r["kept_count"] or 0) / raw, 4) if raw else 0.0
        r["avg_ms"] = r["avg_ms"] or 0
        r["max_ms"] = r["max_ms"] or 0
    return {
        "days": days, "summary": summary, "by_source": rows,
        "recent_errors": recent_errors, "feedback": feedback_summary(days),
        "video_insight": video_insight_telemetry(days),
    }


REASON_LABELS = {
    "mismatch": "标题与画面不符",
    "off_category": "品类/产品线错位",
    "watermark_lowq": "水印引流/画质差",
    "duplicate": "重复/同片搬运",
    "other": "其他问题",
}
_PLAYABLE_VIDEO_MODES = frozenset({"local", "video", "relay"})
_VALID_EVENTS = frozenset({"preview", "select", "unselect", "download_request", "download_ok", "auto_download", "rate"})


def _resolve_run_videos(run_id: str) -> tuple[bool, dict[str, dict]] | None:
    """校验 run_id 并返回 (is_eval, {canonical_url: meta})；非法路径或不存在时返回 None。"""
    rid = (run_id or "").strip()
    if not rid:
        return None
    p = (config.RUNS_DIR / rid / "result.json").resolve()
    if not p.is_relative_to(config.RUNS_DIR.resolve()) or not p.is_file():
        return None
    try:
        r = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if r.get("eval_run") or str(r.get("client") or "").strip():
        return True, {}
    vmap: dict[str, dict] = {}
    for g in r.get("groups", []):
        for v in g.get("videos", []):
            cu = canonical(v.get("url") or "")
            if cu and cu not in vmap:
                vmap[cu] = {
                    "platform": v.get("platform") or "",
                    "dim": g.get("key") or "",
                    "score": v.get("score"),
                    "title": v.get("title") or "",
                }
    return False, vmap


def _upsert_feedback_item(c: sqlite3.Connection, now: float, run_id: str, cu: str, meta: dict,
                          event: str, dwell_ms: int | None, played_ms: int | None,
                          rating: int | None, reason_tag: str, note: str, who: str) -> None:
    c.execute(
        """INSERT INTO feedback_items (run_id, canonical_url, platform, dim, score, client, first_ts, updated_ts)
           VALUES (?,?,?,?,?,?,?,?)
           ON CONFLICT(run_id, canonical_url) DO UPDATE SET
             platform = CASE WHEN excluded.platform != '' THEN excluded.platform ELSE feedback_items.platform END,
             dim = CASE WHEN excluded.dim != '' THEN excluded.dim ELSE feedback_items.dim END,
             score = COALESCE(excluded.score, feedback_items.score),
             updated_ts = excluded.updated_ts""",
        (run_id, cu, meta.get("platform", ""), meta.get("dim", ""), meta.get("score"), who, now, now),
    )
    if event == "preview":
        dw = max(0, dw_raw) if (dw_raw := dwell_ms) is not None else 0
        has_pl = played_ms is not None and played_ms >= 0
        pl = max(0, played_ms) if has_pl else 0
        c.execute(
            """UPDATE feedback_items SET
                 preview_count = preview_count + 1,
                 total_dwell_ms = total_dwell_ms + ?,
                 max_dwell_ms = MAX(max_dwell_ms, ?),
                 played_samples = played_samples + ?,
                 total_played_ms = total_played_ms + ?,
                 max_played_ms = MAX(max_played_ms, ?)
               WHERE run_id = ? AND canonical_url = ?""",
            (dw, dw, 1 if has_pl else 0, pl, pl, run_id, cu),
        )
    elif event == "select":
        c.execute("UPDATE feedback_items SET selected_state = 1, ever_selected = 1 WHERE run_id = ? AND canonical_url = ?",
                  (run_id, cu))
    elif event == "unselect":
        # 尚未提交过手动下载时取消勾选归零净选片态，避免误勾又取消造成选片率虚高
        c.execute("UPDATE feedback_items SET selected_state = CASE WHEN download_req_count > 0 THEN 1 ELSE 0 END "
                  "WHERE run_id = ? AND canonical_url = ?", (run_id, cu))
    elif event == "download_request":
        c.execute("UPDATE feedback_items SET selected_state = 1, ever_selected = 1, "
                  "download_req_count = download_req_count + 1 WHERE run_id = ? AND canonical_url = ?", (run_id, cu))
    elif event == "download_ok":
        c.execute("UPDATE feedback_items SET download_ok = 1 WHERE run_id = ? AND canonical_url = ?", (run_id, cu))
    elif event == "rate" and rating in (-1, 0, 1):
        tag = reason_tag if (rating == -1 and reason_tag in REASON_LABELS) else ""
        c.execute("UPDATE feedback_items SET rating = ?, reason_tag = ?, note = ? WHERE run_id = ? AND canonical_url = ?",
                  (rating, tag, (note or "")[:200], run_id, cu))


def log_feedback(run_id: str, urls: list[str], event: str, *, play_mode: str = "",
                 dwell_ms: int | None = None, played_ms: int | None = None,
                 rating: int | None = None, reason_tag: str = "", note: str = "",
                 client: str = "") -> int:
    """记录用户行为或质量反馈（预览/选片/手动下载/正负评价）。
    - 严格区分窗口可见停留时长(dwell_ms)与真实媒体播放时长(played_ms)：仅 HTML5 <video>(local/video/relay) 接受 played_ms，
      跨域 iframe 与外链打开一律记 played_ms=NULL。
    - 仅计入属于该次检索结果 groups 的候选视频，避免外链条或评测任务污染漏斗分子。"""
    if event not in _VALID_EVENTS or not urls:
        return 0
    resolved = _resolve_run_videos(run_id)
    if not resolved or resolved[0]:
        return 0
    vmap = resolved[1]
    mode = (play_mode or "").strip().lower()[:24]
    clean_dwell = max(0, min(int(dwell_ms), 3_600_000)) if (event == "preview" and dwell_ms is not None and mode != "external") else None
    clean_played = (max(0, min(int(played_ms), 3_600_000))
                    if (event == "preview" and mode in _PLAYABLE_VIDEO_MODES and played_ms is not None) else None)
    clean_rating = int(rating) if (event == "rate" and rating in (-1, 0, 1)) else None
    clean_tag = reason_tag.strip() if (clean_rating == -1 and reason_tag.strip() in REASON_LABELS) else ""
    clean_note = (note or "").strip()[:200]
    who = client or WEB

    matched = []
    seen = set()
    for u in urls:
        cu = canonical((u or "").strip())
        if cu and cu in vmap and cu not in seen:
            seen.add(cu)
            matched.append((cu, vmap[cu]))
    if not matched:
        return 0

    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    try:
        _ensure_init()
        with _lock, _conn() as c:
            for cu, meta in matched:
                c.execute(
                    "INSERT INTO feedback_events VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (now, day, run_id.strip(), cu, meta.get("platform", ""), meta.get("dim", ""),
                     event, mode, clean_dwell, clean_played, clean_rating, clean_tag, clean_note, who),
                )
                if event != "auto_download":
                    _upsert_feedback_item(c, now, run_id.strip(), cu, meta, event,
                                          clean_dwell, clean_played, clean_rating, clean_tag, clean_note, who)
        return len(matched)
    except Exception as e:
        print(f"[stats] log_feedback 写入失败：{e}", file=sys.stderr)
        return 0


def log_download_results(run_id: str, results: list[dict], *, client: str = "") -> None:
    """下载完成后回写成功落盘状态；仅已登记 download_request 的手动下载条目会计入手动选片/下载转化漏斗。"""
    ok_urls = [r["url"] for r in (results or []) if r.get("ok") and r.get("url")]
    if not ok_urls:
        return
    log_feedback(run_id, ok_urls, "download_ok", client=client)


def get_run_feedback(run_id: str, result: dict | None = None) -> dict[str, dict]:
    """返回单次检索各候选视频的已保存反馈状态（同时兼容原始 URL 与规范化 URL 键）。"""
    rid = (run_id or "").strip()
    if not rid:
        return {}
    try:
        _ensure_init()
        with _conn() as c:
            rows = c.execute(
                "SELECT canonical_url, rating, reason_tag, note, preview_count, selected_state, download_ok "
                "FROM feedback_items WHERE run_id = ?", (rid,),
            ).fetchall()
        by_canon = {r["canonical_url"]: dict(r) for r in rows}
        if not result or not by_canon:
            return by_canon
        out = dict(by_canon)
        for g in result.get("groups", []):
            for v in g.get("videos", []):
                u = v.get("url") or ""
                cu = canonical(u)
                if u and cu in by_canon:
                    out[u] = by_canon[cu]
        return out
    except sqlite3.Error:
        return {}


def feedback_summary(days: int = 7) -> dict:
    """统一漏斗与反馈统计口径：
    1. 会话漏斗（按去重 run_id，分母为周期内成功完成的检索数 ok_runs）：成功检索 → 预览 → 净选片 → 发起下载 → 下载成功；
    2. 条目漏斗（按去重 (run_id, canonical_url)，分母为同期成功检索保留视频总数 kept_total）：保留视频 → 预览 → 净选片 → 下载；
    3. 预览时长显式拆分为「窗口可见停留时长(dwell_ms)」与「<video>实际播放时长(played_ms，不含跨域 iframe)」。"""
    _ensure_init()
    since = time.time() - days * 86400
    with _conn() as c:
        cohort_rows = c.execute("""
            SELECT run_id, MAX(kept_count) AS kept_count
            FROM video_searches
            WHERE ts >= ? AND COALESCE(status, 'done') = 'done' AND run_id != ''
            GROUP BY run_id""", (since,)).fetchall()
        cohort = {r["run_id"]: (r["kept_count"] or 0) for r in cohort_rows}
        ok_runs = len(cohort)
        kept_total = sum(cohort.values())

        run_preview = run_select = run_dl_req = run_dl_ok = 0
        item_preview = item_select = item_dl_req = item_dl_ok = 0
        if cohort:
            placeholders = ",".join("?" for _ in cohort)
            c_args = tuple(cohort.keys())
            f_rows = c.execute(f"""
                SELECT run_id,
                       MAX(CASE WHEN preview_count > 0 THEN 1 ELSE 0 END) AS has_prev,
                       MAX(CASE WHEN selected_state = 1 OR download_req_count > 0 THEN 1 ELSE 0 END) AS has_sel,
                       MAX(CASE WHEN download_req_count > 0 THEN 1 ELSE 0 END) AS has_dl,
                       MAX(CASE WHEN download_req_count > 0 AND download_ok = 1 THEN 1 ELSE 0 END) AS has_dl_ok,
                       SUM(CASE WHEN preview_count > 0 THEN 1 ELSE 0 END) AS n_prev,
                       SUM(CASE WHEN selected_state = 1 OR download_req_count > 0 THEN 1 ELSE 0 END) AS n_sel,
                       SUM(CASE WHEN download_req_count > 0 THEN 1 ELSE 0 END) AS n_dl,
                       SUM(CASE WHEN download_req_count > 0 AND download_ok = 1 THEN 1 ELSE 0 END) AS n_dl_ok
                FROM feedback_items WHERE run_id IN ({placeholders})
                GROUP BY run_id""", c_args).fetchall()
            for r in f_rows:
                run_preview += r["has_prev"] or 0
                run_select += r["has_sel"] or 0
                run_dl_req += r["has_dl"] or 0
                run_dl_ok += r["has_dl_ok"] or 0
                item_preview += r["n_prev"] or 0
                item_select += r["n_sel"] or 0
                item_dl_req += r["n_dl"] or 0
                item_dl_ok += r["n_dl_ok"] or 0

        dur_row = dict(c.execute("""
            SELECT COUNT(*) AS preview_events,
                   COALESCE(SUM(CASE WHEN dwell_ms IS NOT NULL AND dwell_ms > 0 THEN 1 ELSE 0 END), 0) AS dwell_events,
                   CAST(COALESCE(AVG(CASE WHEN dwell_ms IS NOT NULL AND dwell_ms > 0 THEN dwell_ms END), 0) AS INT) AS avg_dwell_ms,
                   COALESCE(SUM(CASE WHEN played_ms IS NOT NULL THEN 1 ELSE 0 END), 0) AS played_events,
                   COALESCE(SUM(CASE WHEN played_ms IS NULL THEN 1 ELSE 0 END), 0) AS unmeasured_play_events,
                   CAST(COALESCE(AVG(CASE WHEN played_ms IS NOT NULL THEN played_ms END), 0) AS INT) AS avg_played_ms
            FROM feedback_events WHERE ts >= ? AND event = 'preview'""", (since,)).fetchone())

        rating_rows = c.execute("""
            SELECT rating, reason_tag, COUNT(*) AS cnt
            FROM feedback_items
            WHERE updated_ts >= ? AND rating IN (-1, 1)
            GROUP BY rating, reason_tag""", (since,)).fetchall()
        pos_n = sum(r["cnt"] for r in rating_rows if r["rating"] == 1)
        neg_n = sum(r["cnt"] for r in rating_rows if r["rating"] == -1)
        neg_by_reason = Counter()
        for r in rating_rows:
            if r["rating"] == -1:
                neg_by_reason[r["reason_tag"] or "other"] += r["cnt"]

        neg_items = [dict(r) for r in c.execute("""
            SELECT updated_ts, run_id, canonical_url, platform, dim, score, reason_tag, note, client
            FROM feedback_items
            WHERE updated_ts >= ? AND rating = -1
            ORDER BY updated_ts DESC LIMIT 20""", (since,))]

    title_lookup = {
        (v["run_id"], canonical(v["url"])): v["title"]
        for v in _load_index()["videos"]
    }
    for it in neg_items:
        it["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(it.pop("updated_ts")))
        it["reason_label"] = REASON_LABELS.get(it["reason_tag"] or "", "未分类问题")
        it["title"] = title_lookup.get((it["run_id"], it["canonical_url"]), it["canonical_url"])

    return {
        "days": days,
        "session_funnel": {
            "ok_runs": ok_runs,
            "preview_runs": run_preview,
            "select_runs": run_select,
            "download_runs": run_dl_req,
            "download_ok_runs": run_dl_ok,
            "preview_rate": round(run_preview / ok_runs, 4) if ok_runs else None,
            "select_rate": round(run_select / ok_runs, 4) if ok_runs else None,
            "download_rate": round(run_dl_req / ok_runs, 4) if ok_runs else None,
            "download_ok_rate": round(run_dl_ok / ok_runs, 4) if ok_runs else None,
        },
        "item_funnel": {
            "kept_items": kept_total,
            "preview_items": item_preview,
            "select_items": item_select,
            "download_items": item_dl_req,
            "download_ok_items": item_dl_ok,
            "preview_rate": round(item_preview / kept_total, 4) if kept_total else None,
            "select_rate": round(item_select / kept_total, 4) if kept_total else None,
            "download_rate": round(item_dl_req / kept_total, 4) if kept_total else None,
        },
        "playback": dur_row,
        "ratings": {
            "positive": pos_n,
            "negative": neg_n,
            "by_reason": [[REASON_LABELS.get(k, k), n] for k, n in neg_by_reason.most_common()],
            "recent_negative": neg_items,
        },
    }


# ---------------- 多模态创意指纹缓存、软邻域召回与运行遥测 ----------------
def get_cached_insight(canonical_url: str, model: str, schema_ver: str) -> dict | None:
    """按 (canonical_url, model, schema_ver) 读取未过期的持久化创意指纹。"""
    cu = (canonical_url or "").strip()
    if not cu:
        return None
    now = time.time()
    try:
        _ensure_init()
        with _conn() as c:
            row = c.execute(
                """SELECT modality, compact_card, insight_json, updated_ts
                   FROM video_insights
                   WHERE canonical_url = ? AND model = ? AND schema_ver = ? AND expires_ts > ?""",
                (cu, model, schema_ver, now),
            ).fetchone()
        if not row:
            return None
        ins = json.loads(row["insight_json"])
        if isinstance(ins, dict) and row["compact_card"] and "compact_card" not in ins:
            ins["compact_card"] = row["compact_card"]
        return {
            "modality": row["modality"] or "",
            "compact_card": row["compact_card"] or "",
            "insight": ins,
            "updated_ts": row["updated_ts"],
        }
    except (sqlite3.Error, ValueError, TypeError):
        return None


def save_cached_insight(row: dict) -> None:
    """幂等写入或更新单条视频的持久化创意指纹与结构化软召回列。"""
    cu = (row.get("canonical_url") or "").strip()
    if not cu:
        return
    now = time.time()
    ttl_days = max(1, int(row.get("ttl_days") or config.VIDEO_INSIGHT_CACHE_TTL_DAYS or 30))
    exp = now + ttl_days * 86400
    ins_json = json.dumps(row.get("insight") or {}, ensure_ascii=False)
    try:
        _ensure_init()
        with _lock, _conn() as c:
            c.execute(
                """INSERT INTO video_insights (
                       canonical_url, model, schema_ver, platform, modality, evidence_level, risk_level,
                       color_temp, lighting_key, pace, primary_colors, style_tags, content_forms,
                       category_actual, compact_card, insight_json, created_ts, updated_ts, expires_ts
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(canonical_url, model, schema_ver) DO UPDATE SET
                       platform = excluded.platform,
                       modality = excluded.modality,
                       evidence_level = excluded.evidence_level,
                       risk_level = excluded.risk_level,
                       color_temp = excluded.color_temp,
                       lighting_key = excluded.lighting_key,
                       pace = excluded.pace,
                       primary_colors = excluded.primary_colors,
                       style_tags = excluded.style_tags,
                       content_forms = excluded.content_forms,
                       category_actual = excluded.category_actual,
                       compact_card = excluded.compact_card,
                       insight_json = excluded.insight_json,
                       updated_ts = excluded.updated_ts,
                       expires_ts = excluded.expires_ts""",
                (
                    cu,
                    str(row.get("model") or config.GEMINI_MODEL),
                    str(row.get("schema_ver") or "v1.1"),
                    str(row.get("platform") or ""),
                    str(row.get("modality") or ""),
                    str(row.get("evidence_level") or ""),
                    str(row.get("risk_level") or ""),
                    str(row.get("color_temp") or ""),
                    str(row.get("lighting_key") or ""),
                    str(row.get("pace") or ""),
                    str(row.get("primary_colors") or ""),
                    str(row.get("style_tags") or ""),
                    str(row.get("content_forms") or ""),
                    str(row.get("category_actual") or ""),
                    str(row.get("compact_card") or ""),
                    ins_json,
                    now,
                    now,
                    exp,
                ),
            )
    except Exception as e:
        print(f"[stats] save_cached_insight 写入失败：{e}", file=sys.stderr)


def reserve_insight_budget(
    run_id: str,
    est_usd: float,
    run_cap: float,
    day_cap: float,
    ttl_s: float = 300.0,
) -> tuple[bool, str, str]:
    """跨任务、跨进程 SQLite BEGIN IMMEDIATE 原子预算预留护栏：
    同时强约束单轮上限 run_cap 与全局日上限 day_cap（严禁首条越界绕过），并自动清理超时残留槽位。
    返回 (ok, reject_reason, reservation_token)。"""
    rid = (run_id or "").strip()
    est = max(0.0, float(est_usd))
    if run_cap <= 0.0 or est > run_cap + 1e-9:
        return False, "run_budget_reached", ""
    if day_cap <= 0.0 or est > day_cap + 1e-9:
        return False, "daily_budget_reached", ""

    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    tok = f"{rid}:{now:.6f}:{os.urandom(4).hex()}"
    _ensure_init()
    with _lock:
        c = sqlite3.connect(DB, timeout=15, isolation_level=None)
        try:
            c.execute("BEGIN IMMEDIATE")
            c.execute("DELETE FROM video_insight_reservations WHERE exp_ts < ?", (now,))
            if rid:
                spent_run = float(c.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0.0) FROM video_insight_events WHERE run_id = ?", (rid,)
                ).fetchone()[0] or 0.0)
                res_run = float(c.execute(
                    "SELECT COALESCE(SUM(reserved_usd), 0.0) FROM video_insight_reservations WHERE run_id = ?", (rid,)
                ).fetchone()[0] or 0.0)
                if spent_run + res_run + est > run_cap + 1e-9:
                    c.execute("COMMIT")
                    return False, "run_budget_reached", ""

            spent_day = float(c.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM video_insight_events WHERE day = ?", (day,)
            ).fetchone()[0] or 0.0)
            res_day = float(c.execute(
                "SELECT COALESCE(SUM(reserved_usd), 0.0) FROM video_insight_reservations WHERE day = ?", (day,)
            ).fetchone()[0] or 0.0)
            if spent_day + res_day + est > day_cap + 1e-9:
                c.execute("COMMIT")
                return False, "daily_budget_reached", ""

            c.execute(
                "INSERT INTO video_insight_reservations (token, run_id, day, reserved_usd, exp_ts) VALUES (?,?,?,?,?)",
                (tok, rid, day, est, now + ttl_s),
            )
            c.execute("COMMIT")
            return True, "", tok
        except Exception as e:
            try:
                c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            print(f"[stats] reserve_insight_budget 异常：{e}", file=sys.stderr)
            return False, "budget_lock_error", ""
        finally:
            c.close()


def release_insight_budget(token: str) -> None:
    """幂等释放尚未被 log_insight_event 消费的预算预留槽位。"""
    tok = (token or "").strip()
    if not tok:
        return
    try:
        _ensure_init()
        with _lock, _conn() as c:
            c.execute("DELETE FROM video_insight_reservations WHERE token = ?", (tok,))
    except sqlite3.Error:
        pass


def log_insight_event(
    ev: dict,
    *,
    reservation_token: str = "",
    extra_tokens: list[str] | tuple[str, ...] = (),
) -> None:
    """记录单条视频的多模态分析遥测事件（若附带预留 token 则在同一事务内原子核销全部关联槽位）。"""
    now = time.time()
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    who = str(ev.get("client") or "").strip() or WEB
    toks = [str(t).strip() for t in (reservation_token, *(extra_tokens or ())) if t and str(t).strip()]
    try:
        _ensure_init()
        with _lock, _conn() as c:
            for tok in toks:
                c.execute("DELETE FROM video_insight_reservations WHERE token = ?", (tok,))
            c.execute(
                """INSERT INTO video_insight_events (
                       ts, day, run_id, canonical_url, platform, status, modality,
                       evidence_level, risk_level, fetch_ms, infer_ms, total_ms,
                       prompt_tokens, output_tokens, thoughts_tokens, cost_usd, fail_reason, client
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    now,
                    day,
                    str(ev.get("run_id") or ""),
                    str(ev.get("canonical_url") or ""),
                    str(ev.get("platform") or ""),
                    str(ev.get("status") or ""),
                    str(ev.get("modality") or ""),
                    str(ev.get("evidence_level") or ""),
                    str(ev.get("risk_level") or ""),
                    int(ev.get("fetch_ms") or 0),
                    int(ev.get("infer_ms") or 0),
                    int(ev.get("total_ms") or 0),
                    int(ev.get("prompt_tokens") or 0),
                    int(ev.get("output_tokens") or 0),
                    int(ev.get("thoughts_tokens") or 0),
                    float(ev.get("cost_usd") or 0.0),
                    str(ev.get("fail_reason") or "")[:120],
                    who,
                ),
            )
    except Exception as e:
        print(f"[stats] log_insight_event 写入失败：{e}", file=sys.stderr)


def insight_spent_today(day: str | None = None) -> float:
    """查询当日多模态分析已实际产生的 API 费用（美元）。"""
    target_day = day or time.strftime("%Y-%m-%d", time.localtime())
    try:
        _ensure_init()
        with _conn() as c:
            val = c.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM video_insight_events WHERE day = ?",
                (target_day,),
            ).fetchone()[0]
        return float(val or 0.0)
    except sqlite3.Error:
        return 0.0


def insight_spent_for_run(run_id: str) -> float:
    """查询某次检索关联的多模态分析累计实际消耗（美元）。"""
    rid = (run_id or "").strip()
    if not rid:
        return 0.0
    try:
        _ensure_init()
        with _conn() as c:
            val = c.execute(
                "SELECT COALESCE(SUM(cost_usd), 0.0) FROM video_insight_events WHERE run_id = ?",
                (rid,),
            ).fetchone()[0]
        return float(val or 0.0)
    except sqlite3.Error:
        return 0.0


def recall_insights_soft(
    *,
    color_temp: str = "",
    lighting_key: str = "",
    pace: str = "",
    primary_colors: list[str] | None = None,
    style_tags: list[str] | None = None,
    content_forms: list[str] | None = None,
    exclude_high_risk: bool = True,
    exclude_urls: set[str] | list[str] | None = None,
    model: str | None = None,
    schema_ver: str = "v1.1",
    limit: int = 30,
) -> list[dict]:
    """面向跨会话创意资产池的软邻域预召回（修复独立验收问题 1 & 7）：
    严禁对色温/明暗/节奏做 SQL 等值硬截断（避免丢失 20%~33% 标为 neutral/mid/medium 的临界高价值素材），
    采用邻域加分（如 cool 查询对 cool +2.0、neutral +1.0；high 查询对 high +1.5、mid +0.75）排序输出候选集。
    """
    _ensure_init()
    now = time.time()
    use_model = model or config.GEMINI_MODEL
    excl = {canonical(u) for u in (exclude_urls or []) if u}
    sql = """SELECT canonical_url, platform, modality, evidence_level, risk_level,
                    color_temp, lighting_key, pace, primary_colors, style_tags, content_forms,
                    category_actual, compact_card, insight_json, updated_ts
             FROM video_insights
             WHERE expires_ts > ? AND model = ? AND schema_ver = ?"""
    args: list = [now, use_model, schema_ver]
    if exclude_high_risk:
        sql += " AND risk_level != 'high_risk_warn'"

    with _conn() as c:
        rows = c.execute(sql, args).fetchall()

    want_colors = {x.strip() for x in (primary_colors or []) if x and x.strip()}
    want_styles = {x.strip() for x in (style_tags or []) if x and x.strip()}
    want_forms = {x.strip() for x in (content_forms or []) if x and x.strip()}

    scored: list[tuple[float, float, dict]] = []
    for r in rows:
        cu = r["canonical_url"]
        if cu in excl:
            continue
        sc = 0.0
        rt = r["color_temp"] or ""
        if color_temp:
            if rt == color_temp:
                sc += 2.0
            elif rt == "neutral" or color_temp == "neutral":
                sc += 1.0

        rk = r["lighting_key"] or ""
        if lighting_key:
            if rk == lighting_key:
                sc += 1.5
            elif rk == "mid" or lighting_key == "mid":
                sc += 0.75

        rp = r["pace"] or ""
        if pace and pace != "unverified":
            if rp == pace:
                sc += 1.5
            elif rp in ("medium", "unverified") or pace == "medium":
                sc += 0.75

        if want_colors:
            row_cols = {x for x in (r["primary_colors"] or "").split(",") if x}
            sc += 1.2 * len(want_colors & row_cols)
        if want_styles:
            row_st = {x for x in (r["style_tags"] or "").split(",") if x}
            sc += 1.5 * len(want_styles & row_st)
        if want_forms:
            row_fm = {x for x in (r["content_forms"] or "").split(",") if x}
            sc += 1.0 * len(want_forms & row_fm)

        try:
            ins = json.loads(r["insight_json"]) if r["insight_json"] else {}
        except ValueError:
            ins = {}
        scored.append((
            round(sc, 3),
            float(r["updated_ts"] or 0.0),
            {
                "id": cu,
                "canonical_url": cu,
                "url": cu,
                "platform": r["platform"] or "",
                "modality": r["modality"] or "",
                "evidence_level": r["evidence_level"] or "",
                "risk_level": r["risk_level"] or "",
                "compact_card": r["compact_card"] or "",
                "insight": ins,
                "soft_score": round(sc, 3),
            },
        ))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [item[2] for item in scored[:max(1, limit)]]


def video_insight_telemetry(days: int = 7) -> dict:
    """汇总异步多模态视频理解与创意指纹缓存的真实运行遥测（不预设固定缓存命中率假设）。"""
    _ensure_init()
    now = time.time()
    since = now - days * 86400
    today = time.strftime("%Y-%m-%d", time.localtime(now))

    with _conn() as c:
        evs = [dict(r) for r in c.execute(
            "SELECT * FROM video_insight_events WHERE ts >= ? ORDER BY ts DESC", (since,)
        ).fetchall()]
        alive_cache = c.execute(
            "SELECT COUNT(*) FROM video_insights WHERE expires_ts > ?", (now,)
        ).fetchone()[0]
        today_cost = c.execute(
            "SELECT COALESCE(SUM(cost_usd), 0.0) FROM video_insight_events WHERE day = ?", (today,)
        ).fetchone()[0]

    runs_set = {e["run_id"] for e in evs if e.get("run_id")}
    st_cnt = Counter(e["status"] for e in evs)
    api_evs = [e for e in evs if e["status"] == "api_ok"]
    hit_evs = [e for e in evs if e["status"] == "cache_hit"]
    total_ev = len(evs)
    api_n = st_cnt.get("api_ok", 0)
    hit_n = st_cnt.get("cache_hit", 0)
    skip_n = st_cnt.get("unverified_skip", 0)
    b_skip_n = st_cnt.get("budget_skip", 0)
    err_n = st_cnt.get("error", 0)

    verified_n = sum(1 for e in evs if e.get("evidence_level") in ("full_multimodal", "stills_storyboard"))
    cover_n = sum(1 for e in evs if e.get("evidence_level") == "cover_only")
    eligible_fetch = max(0, total_ev - b_skip_n)

    # 双分母透明披露：
    # 1) empirical_cache_hit_rate = cache_hits / (cache_hits + api_ok)：可解析请求中的真实缓存复用率
    # 2) overall_cache_share = cache_hits / total_events：含不可拉流跳过在内的全量候选缓存占比
    denom_lookup = hit_n + api_n
    emp_hit_rate = round(hit_n / denom_lookup, 4) if denom_lookup > 0 else None
    overall_hit_share = round(hit_n / total_ev, 4) if total_ev > 0 else None

    # 视频获取覆盖率：可核验画面（视频/故事板）占未触发预算熔断候选的比例，同时给全量原始比例
    acq_cov_rate = round(verified_n / eligible_fetch, 4) if eligible_fetch > 0 else None
    raw_ver_rate = round(verified_n / total_ev, 4) if total_ev > 0 else None

    total_cost = round(sum(float(e.get("cost_usd") or 0.0) for e in evs), 6)
    p_tok = sum(int(e.get("prompt_tokens") or 0) for e in evs)
    o_tok = sum(int(e.get("output_tokens") or 0) for e in evs)
    th_tok = sum(int(e.get("thoughts_tokens") or 0) for e in evs)

    def _p90(vals: list[int]) -> int:
        if not vals:
            return 0
        s = sorted(vals)
        idx = min(len(s) - 1, max(0, int(round(0.9 * (len(s) - 1)))))
        return int(s[idx])

    api_tot_ms = [int(e.get("total_ms") or 0) for e in api_evs]
    avg_fetch_ms = int(round(sum(int(e.get("fetch_ms") or 0) for e in api_evs) / api_n)) if api_n else 0
    avg_infer_ms = int(round(sum(int(e.get("infer_ms") or 0) for e in api_evs) / api_n)) if api_n else 0
    avg_total_ms = int(round(sum(api_tot_ms) / api_n)) if api_n else 0
    p90_total_ms = _p90(api_tot_ms)
    hit_avg_ms = int(round(sum(int(e.get("total_ms") or 0) for e in hit_evs) / hit_n)) if hit_n else 0

    mod_grp: dict[str, list[dict]] = defaultdict(list)
    for e in evs:
        mod_grp[e.get("modality") or "unknown"].append(e)
    by_modality = []
    for mod, items in sorted(mod_grp.items(), key=lambda kv: len(kv[1]), reverse=True):
        api_sub = [x for x in items if x["status"] == "api_ok"]
        by_modality.append({
            "modality": mod,
            "count": len(items),
            "api_calls": len(api_sub),
            "cache_hits": sum(1 for x in items if x["status"] == "cache_hit"),
            "avg_fetch_ms": int(round(sum(int(x.get("fetch_ms") or 0) for x in api_sub) / len(api_sub))) if api_sub else 0,
            "avg_infer_ms": int(round(sum(int(x.get("infer_ms") or 0) for x in api_sub) / len(api_sub))) if api_sub else 0,
            "avg_total_ms": int(round(sum(int(x.get("total_ms") or 0) for x in api_sub) / len(api_sub))) if api_sub else 0,
            "cost_usd": round(sum(float(x.get("cost_usd") or 0.0) for x in items), 6),
        })

    pf_grp: dict[str, list[dict]] = defaultdict(list)
    for e in evs:
        pf_grp[e.get("platform") or "未知"].append(e)
    by_platform = []
    for pf, items in sorted(pf_grp.items(), key=lambda kv: len(kv[1]), reverse=True):
        ver = sum(1 for x in items if x.get("evidence_level") in ("full_multimodal", "stills_storyboard"))
        elig = max(0, len(items) - sum(1 for x in items if x["status"] == "budget_skip"))
        by_platform.append({
            "platform": pf,
            "total": len(items),
            "verified": ver,
            "cache_hits": sum(1 for x in items if x["status"] == "cache_hit"),
            "skipped": sum(1 for x in items if x["status"] in ("unverified_skip", "budget_skip")),
            "errors": sum(1 for x in items if x["status"] == "error"),
            "coverage_rate": round(ver / elig, 4) if elig > 0 else None,
        })

    fail_cnt = Counter(e["fail_reason"] for e in evs if e.get("fail_reason"))
    risk_cnt = Counter(e["risk_level"] for e in evs if e.get("risk_level"))

    return {
        "days": days,
        "mode": config.VIDEO_INSIGHT_MODE,
        "model": config.GEMINI_MODEL,
        "run_budget_usd": config.VIDEO_INSIGHT_RUN_BUDGET_USD,
        "daily_budget_usd": config.VIDEO_INSIGHT_DAILY_BUDGET_USD,
        "cached_fingerprints_alive": int(alive_cache or 0),
        "runs_analyzed": len(runs_set),
        "total_events": total_ev,
        "api_ok": api_n,
        "cache_hits": hit_n,
        "verified_candidates": verified_n,
        "cover_only_candidates": cover_n,
        "unverified_skips": skip_n,
        "budget_skips": b_skip_n,
        "errors": err_n,
        "empirical_cache_hit_rate": emp_hit_rate,
        "overall_cache_share": overall_hit_share,
        "acquisition_coverage_rate": acq_cov_rate,
        "raw_verified_rate": raw_ver_rate,
        "total_cost_usd": total_cost,
        "today_cost_usd": round(float(today_cost or 0.0), 6),
        "avg_run_cost_usd": round(total_cost / len(runs_set), 6) if runs_set else 0.0,
        "avg_api_call_cost_usd": round(total_cost / api_n, 6) if api_n else 0.0,
        "tokens": {"prompt": p_tok, "output": o_tok, "thoughts": th_tok},
        "latency": {
            "avg_fetch_ms": avg_fetch_ms,
            "avg_infer_ms": avg_infer_ms,
            "avg_total_ms": avg_total_ms,
            "p90_total_ms": p90_total_ms,
            "cache_hit_avg_ms": hit_avg_ms,
        },
        "by_modality": by_modality,
        "by_platform": by_platform,
        "by_fail_reason": fail_cnt.most_common(12),
        "by_risk_level": risk_cnt.most_common(),
    }


def api_usage(days: int = 7) -> dict:
    _ensure_init()
    since = time.time() - days * 86400
    with _conn() as c:
        by_client = [dict(r) for r in c.execute("""
            SELECT client, COUNT(*) calls, SUM(status >= 400) errors, CAST(AVG(ms) AS INT) avg_ms,
                   MAX(ts) last_ts FROM requests WHERE ts >= ? GROUP BY client ORDER BY calls DESC""", (since,))]
        by_route = [dict(r) for r in c.execute("""
            SELECT method || ' ' || route AS route, COUNT(*) calls, SUM(status >= 400) errors,
                   CAST(AVG(ms) AS INT) avg_ms FROM requests WHERE ts >= ?
            GROUP BY method, route ORDER BY calls DESC""", (since,))]
        by_status = {str(r[0]): r[1] for r in c.execute(
            "SELECT status, COUNT(*) FROM requests WHERE ts >= ? GROUP BY status ORDER BY status", (since,))}
        per_day = {r[0]: r[1] for r in c.execute(
            "SELECT day, COUNT(*) FROM requests WHERE day IS NOT NULL AND ts >= ? GROUP BY day", (since,))}
    for r in by_client:
        r["last"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.pop("last_ts")))
    return {"days": days, "by_client": by_client, "by_route": by_route, "by_status": by_status,
            "per_day": _fill_days(per_day, days), "total": sum(r["calls"] for r in by_client),
            "errors": sum(r["errors"] or 0 for r in by_client)}


def recent_requests(limit: int = 100, client: str = "", errors_only: bool = False) -> list[dict]:
    _ensure_init()
    sql, args = "SELECT * FROM requests WHERE 1=1", []
    if client:
        sql += " AND client = ?"
        args.append(client)
    if errors_only:
        sql += " AND status >= 400"
    sql += " ORDER BY ts DESC LIMIT ?"
    args.append(limit)
    with _conn() as c:
        rows = [dict(r) for r in c.execute(sql, args)]
    for r in rows:
        r["time"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r.pop("ts")))
    return rows


def _fill_days(counts: dict, days: int) -> list[dict]:
    today = datetime.now().date()
    return [{"day": d, "count": counts.get(d, 0)}
            for d in ((today - timedelta(days=i)).isoformat() for i in range(days - 1, -1, -1))]


# ---------------- 视频库索引 ----------------
_index = {"sig": None, "runs": [], "videos": []}


def _vids_sig(run_dir) -> tuple[str, ...]:
    vd = run_dir / "videos"
    if not vd.is_dir():
        return ()
    try:
        return tuple(sorted(p.name for p in vd.iterdir() if p.is_file()))
    except OSError:
        return ()


def _load_index():
    from . import pipeline
    files = sorted(config.RUNS_DIR.glob("*/result.json"))
    sig = tuple((f.parent.name, st.st_mtime_ns, st.st_size, _vids_sig(f.parent))
                for f in files if (st := f.stat()))
    if sig == _index["sig"]:
        return _index
    runs, videos = [], []
    for f in files:
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if r.get("eval_run"):
            continue
        p = r.get("analysis", {}).get("product", {})
        dl, dl_canon = {}, {}
        for raw_d in r.get("downloads", []):
            cd = pipeline.check_download(f.parent, raw_d)
            dl[cd["url"]] = cd
            dl_canon.setdefault(canonical(cd["url"]), cd)
        is_ext_tenant = bool(str(r.get("client") or "").strip())
        who = r.get("client") or WEB
        run = {"run_id": r["run_id"], "created": r.get("created", ""), "client": who,
               "web_accessible": not is_ext_tenant,
               "product": p.get("name", ""), "brand": p.get("brand", ""), "category": p.get("category", ""),
               "brief": r.get("brief", ""), "sources": r.get("sources", []), "stats": r.get("stats", {}),
               "kept": 0, "kept_fallback": 0,
               "downloads_ok": sum(1 for d in dl.values() if d.get("ok")), "downloads": len(dl)}
        for g in r.get("groups", []):
            for v in g.get("videos", []):
                run["kept"] += 1
                # AI 评估失败降级保留的未打分条目不入共享视频库与评分分布统计
                if v.get("rank_fallback") or v.get("score") is None:
                    run["kept_fallback"] += 1
                    continue
                d = dl.get(v["url"]) or dl_canon.get(canonical(v["url"]))
                has_dl = bool(d and d.get("ok"))
                videos.append({
                    "run_id": "" if is_ext_tenant else r["run_id"], "created": run["created"], "client": who,
                    "product": run["product"], "brand": run["brand"], "category": run["category"],
                    "dim": g.get("key", ""), "dim_name": g.get("name", ""),
                    **{k: v.get(k) for k in ("platform", "url", "title", "channel", "duration", "views",
                                             "thumbnail", "score", "is_ad", "reference")},
                    # 加类型识别之前的旧结果没有 vtype，按标题关键词粗分
                    "vtype": (vt := v.get("vtype") or filters.guess_type(v)), "vtype_name": filters.TYPE_NAMES[vt],
                    "vtype_guessed": not v.get("vtype"),
                    "downloaded": has_dl,
                    "local": f"/runs/{r['run_id']}/{d['file']}" if (has_dl and not is_ext_tenant) else ""})
        runs.append(run)
    _index.update(sig=sig, runs=runs, videos=videos)
    return _index


def search_videos(q: str = "", platform: str = "", dim: str = "", min_score: float = 0, client: str = "",
                  downloaded: bool = False, dedupe: bool = True, sort: str = "score",
                  limit: int = 60, offset: int = 0, vtype: str = "", ad_only: bool = False,
                  exclude: str = "") -> dict:
    vids = _load_index()["videos"]
    words = [w.lower() for w in q.split() if w]
    bad = [w.lower() for w in exclude.split() if w]
    types = set(vtype.split(",")) - {""}

    def hit(v):
        if platform and v["platform"] != platform or dim and v["dim"] != dim or client and v["client"] != client:
            return False
        if (v["score"] or 0) < min_score or downloaded and not v.get("downloaded") or ad_only and not v["is_ad"]:
            return False
        if types and v["vtype"] not in types:
            return False
        text = " ".join(str(v[k] or "") for k in ("title", "reference", "channel", "product", "brand",
                                                    "category", "platform")).lower()
        return all(w in text for w in words) and not any(w in text for w in bad)

    found = [v for v in vids if hit(v)]
    if dedupe:  # 同一视频出现在多次检索里时只保留一条（优先已下载、分数高的）
        best = {}
        for v in found:
            k = v["url"]
            if k not in best or (bool(v.get("downloaded")), v["score"] or 0) > (bool(best[k].get("downloaded")), best[k]["score"] or 0):
                best[k] = v
        found = list(best.values())
    key = {"score": lambda v: (v["score"] or 0, v["created"]), "new": lambda v: v["created"],
           "views": lambda v: v["views"] or 0}.get(sort, lambda v: v["score"] or 0)
    found.sort(key=key, reverse=True)
    facets = Counter(v["platform"] for v in found)
    type_facets = Counter(v["vtype"] for v in found)
    return {"total": len(found), "items": found[offset:offset + limit],
            "platforms": facets.most_common(),
            "types": [[k, filters.TYPE_NAMES[k], type_facets[k]] for k in filters.TYPE_NAMES if type_facets[k]], "all_platforms": sorted({v["platform"] for v in vids}),
            "clients": sorted({v["client"] for v in vids})}


# ---------------- 概览 ----------------
def _secs(a: str | None, b: str | None) -> float | None:
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds()
    except (TypeError, ValueError):
        return None


def overview(days: int = 30) -> dict:
    idx = _load_index()
    runs, vids = idx["runs"], idx["videos"]
    today = datetime.now().strftime("%Y-%m-%d")
    week = (datetime.now() - timedelta(days=6)).strftime("%Y-%m-%d")
    per_day = Counter(r["created"][:10] for r in runs)
    by_client = Counter(r["client"] for r in runs)
    uniq = {v["url"]: v for v in vids}

    all_tasks = [t for t in tasks.recent(limit=100000) if t["kind"] == "search"]
    finished = [t for t in all_tasks if t["status"] in ("done", "error")]
    durs = [d for t in finished if t["status"] == "done" and (d := _secs(t["started"], t["finished"]))]
    waits = [d for t in finished if (d := _secs(t["created"], t["started"])) is not None]

    usage = api_usage(7)
    with _conn() as c:
        api_today = c.execute("SELECT COUNT(*) FROM requests WHERE day = ?", (today,)).fetchone()[0]

    return {
        "kpi": {
            "runs_total": len(runs), "runs_today": per_day.get(today, 0),
            "runs_7d": sum(n for d, n in per_day.items() if d >= week),
            "videos_unique": len(uniq), "videos_ad": sum(1 for v in uniq.values() if v["is_ad"]),
            "videos_downloaded": sum(1 for v in uniq.values() if v.get("downloaded")),
            "avg_kept": round(sum(r["kept"] for r in runs) / len(runs), 1) if runs else 0,
            "task_success_rate": round(100 * sum(t["status"] == "done" for t in finished) / len(finished), 1)
            if finished else None,
            "task_avg_seconds": round(sum(durs) / len(durs)) if durs else None,
            "task_avg_wait": round(sum(waits) / len(waits)) if waits else None,
            "tasks_active": sum(t["status"] in ("queued", "running") for t in all_tasks),
            "api_calls_today": api_today, "api_calls_7d": usage["total"], "api_errors_7d": usage["errors"],
        },
        "runs_per_day": _fill_days(per_day, days),
        "by_client": by_client.most_common(),
        "by_platform": Counter(v["platform"] for v in uniq.values()).most_common(20),
        "by_dimension": Counter(v["dim_name"] for v in vids).most_common(),
        "by_type": Counter(v["vtype_name"] for v in uniq.values()).most_common(),
        "by_category": Counter((r["category"] or "未识别").split("／")[0].split("/")[0].strip()[:16]
                               for r in runs).most_common(10),
        "score_hist": [{"score": s, "count": sum(1 for v in uniq.values() if round(v["score"] or 0) == s)}
                       for s in range(5, 11)],
        "recent_runs": sorted(runs, key=lambda r: r["created"], reverse=True)[:8],
    }


def task_log(limit: int = 200, client: str = "", kind: str = "", status: str = "") -> list[dict]:
    out = []
    for t in tasks.recent(limit=100000):
        who = t["meta"].get("client") or WEB
        if client and who != client or kind and t["kind"] != kind or status and t["status"] != status:
            continue
        is_ext = bool(str(t["meta"].get("client") or "").strip())
        out.append({**t, "client": who, "web_accessible": not is_ext,
                    "can_retry": t.get("can_retry", False) and not is_ext,
                    "wait": _secs(t["created"], t["started"]),
                    "duration": _secs(t["started"], t["finished"]),
                    "external_id": t["meta"].get("external_id"),
                    "platforms": len(t["meta"].get("platforms", []))})
        if len(out) >= limit:
            break
    return out
