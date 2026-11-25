"""主流程：识图拆词 → 多平台检索 → 重排 → 报告 → （可选）下载。"""
import json
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config, filters as flt, searchers, stats
from .analyze import analyze_product, analyze_text
from .downloader import download
from .platforms import platform_links
from .rank import mark_fallback, rank_dimension, score_of
from .report import write_markdown
from .searchers import SEARCHERS, SOURCE_NAMES, SOURCES, canonical


def _noop(msg: str) -> None:
    pass


class _Partial:
    """检索中间态：写 runs/<id>/partial.json 供页面提前渲染，并通过 progress.update 上报进度百分比。

    进度划分：识图 0~15%，检索 15~55%（按完成的检索次数），AI 打分 55~98%（按完成的打分批次）。"""

    def __init__(self, run_dir: Path, base: dict, progress):
        self.path, self.data, self.lock = run_dir / "partial.json", base, threading.Lock()
        self.errors: list[str] = []  # 检索线程会并发追加，写盘时取快照
        self.t0 = time.time()
        self.update = getattr(progress, "update", None) or (lambda **kw: None)
        self.last = 0.0

    def set(self, pct: float, stage: str, force: bool = False, **fields):
        with self.lock:
            self.data.update(fields)
            self.data["progress"] = {"pct": round(pct), "stage": stage, "rev": self.data["progress"]["rev"] + 1}
            self.update(pct=pct, stage=stage)
            if force or time.time() - self.last > 1:  # 高频事件（每次检索完成）最多每秒写一次
                self.last = time.time()
                tmp = self.path.with_suffix(".tmp")
                self.data["errors"] = list(self.errors)
                self.data["stats"] = {**self.data["stats"], "seconds": round(time.time() - self.t0, 1)}
                tmp.write_text(json.dumps(self.data, ensure_ascii=False), encoding="utf-8")
                tmp.replace(self.path)

    def done(self):
        self.path.unlink(missing_ok=True)


def load_partial(run_id: str) -> dict | None:
    path = config.RUNS_DIR / run_id / "partial.json"
    if not path.resolve().is_relative_to(config.RUNS_DIR.resolve()):
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# 依赖外部凭证/出口的来源不参与默认检索：gads 限流紧、meta_ads 需要 access token。
# 显式传 sources 时仍可调用。
DEFAULT_SOURCES = tuple(
    k for k in SOURCES if k != "gads" and (k != "meta_ads" or config.META_AD_LIBRARY_TOKEN)
)
# 慢速/强限流渠道：gads 始终慢速限流；meta_ads 仅在未配 Token 走无头浏览器抓取时才属于慢渠道。
SLOW_SOURCES = frozenset({"meta_ads", "gads"})
META_SCRAPE_MAX_QUERIES = 2


def is_slow_source(pf: str) -> bool:
    """判断渠道当前是否处于慢速/强限流模式（配了 Token 的 meta_ads 走 Graph API，不进慢渠道单线程池）。"""
    return pf == "gads" or (pf == "meta_ads" and not config.META_AD_LIBRARY_TOKEN)
_META_DIM_PRIORITY = {k: i for i, k in enumerate(
    ("brand", "product", "competitor", "category", "type", "emotion", "structure", "award")
)}
RANK_BATCH = 25
# 检索深度：每个维度每种语言几个关键词、每个关键词每个渠道取几条、每个维度最多送多少条给 AI 打分（控制成本）
DEPTHS = {
    "quick": {"name": "快速", "queries": 1, "per_query": 6, "candidates": 40, "type_queries": 2},
    "standard": {"name": "标准", "queries": 2, "per_query": 8, "candidates": 90, "type_queries": 4},
    "deep": {"name": "深度", "queries": 3, "per_query": 15, "candidates": 160, "type_queries": 6},
}
MAX_CANDIDATES_CAP = 250
TARGET_RANGE = (5, 200)


def allocate(eligible: dict[str, list], total: int) -> dict[str, int]:
    """把目标总数轮流分给各维度；某维度达标视频不够时，名额让给还有余量的维度。"""
    alloc = {k: 0 for k in eligible}
    while total > 0:
        moved = False
        for k, vids in eligible.items():
            if total > 0 and alloc[k] < len(vids):
                alloc[k] += 1
                total -= 1
                moved = True
        if not moved:
            break
    return alloc


def _plan_tasks(dimensions: list[dict], platforms: list[str]) -> list[tuple[str, str, str]]:
    """生成 (dim_key, source_key, query) 检索任务；无 Token 的 meta_ads 抓取模式限词并按维度优先级去重。"""
    raw_tasks = [
        (d["key"], pf, q)
        for d in dimensions
        for pf in platforms
        for lang in SEARCHERS[pf][1]
        for q in d.get(f"queries_{lang}", [])
        if q
    ]
    if "meta_ads" not in platforms or config.META_AD_LIBRARY_TOKEN:
        return raw_tasks
    other = [t for t in raw_tasks if t[1] != "meta_ads"]
    meta_all = sorted(
        (t for t in raw_tasks if t[1] == "meta_ads"),
        key=lambda t: _META_DIM_PRIORITY.get(t[0], 99),
    )
    meta_picked, seen_q = [], set()
    for t in meta_all:
        qk = t[2].strip().lower()
        if qk in seen_q:
            continue
        seen_q.add(qk)
        meta_picked.append(t)
        if len(meta_picked) >= META_SCRAPE_MAX_QUERIES:
            break
    return other + meta_picked


def run_search(image_path: str | None, brief: str = "", platforms=DEFAULT_SOURCES,
               per_query: int | None = None, max_duration: int = 300, top_per_dim: int = 10,
               min_score: int = 5, download_mode: str = "none", download_top: int = 5,
               max_height: int = 720, filters: dict | None = None, extra: dict | None = None,
               depth: str = "standard", target_count: int | None = None, progress=_noop,
               query: str | None = None, query_type: str | None = None,
               fresh: bool = False) -> dict:
    """image_path 与 query 二选一：传产品图按图识别；不传图时按 query（品牌名 / 产品名，query_type=brand/product）文字检索。
    extra：要并入结果的调用方信息（如 client、external_id），中间态里也会带上。
    depth：检索深度 quick/standard/deep；per_query 不传时取深度的默认值。
    target_count：目标结果总数，给了就按它在各维度间分配（覆盖 top_per_dim），达标视频不够时会少于目标。
    fresh：true 时在每个检索工作线程内绕过结果磁盘缓存（供基线评测使用，不影响其他并发请求）。"""
    dp = DEPTHS.get(depth) or DEPTHS["standard"]
    depth = depth if depth in DEPTHS else "standard"
    per_query = per_query or dp["per_query"]
    if target_count:
        target_count = max(TARGET_RANGE[0], min(TARGET_RANGE[1], int(target_count)))
    options = {"depth": depth, "target_count": target_count, "per_query": per_query, "top_per_dim": top_per_dim,
               "min_score": min_score, "max_duration": max_duration}
    t0 = time.time()
    config.RUNS_DIR.mkdir(parents=True, exist_ok=True)
    base = time.strftime("%Y%m%d-%H%M%S")
    for i in range(100):  # 多个任务同一秒开始时，目录名加序号避免互相覆盖
        run_id = base if i == 0 else f"{base}-{i}"
        run_dir = config.RUNS_DIR / run_id
        try:
            run_dir.mkdir()
            break
        except FileExistsError:
            continue
    img_copy = None
    if image_path:
        img_copy = run_dir / f"product{Path(image_path).suffix or '.jpg'}"
        shutil.copy(image_path, img_copy)
    elif not (query or "").strip():
        raise ValueError("产品图与检索词至少要有一个")
    text = {"query": query.strip(), "query_type": query_type} if not image_path else {}
    f = flt.normalize(filters)
    platforms = [p for p in platforms if p in SEARCHERS]
    part = _Partial(run_dir, {
        "run_id": run_id, "created": time.strftime("%Y-%m-%d %H:%M:%S"), "image": img_copy.name if img_copy else None,
        "brief": brief, "sources": list(platforms), "filters": f, "options": options, **text, **(extra or {}),
        "analysis": None, "groups": [], "platform_links": [], "errors": [], "downloads": [],
        "stats": {"queries": 0, "raw": 0, "kept": 0, "seconds": 0},
        "searched": {}, "progress": {"pct": 0, "stage": "", "rev": 0}}, progress)
    getattr(progress, "update", lambda **kw: None)(run_id=run_id)

    # 1. 识图拆词
    t_analyze = time.time()
    progress("① 识别产品并拆解关键词…" if img_copy else f"① 分析{'品牌' if query_type == 'brand' else '产品'}「{query.strip()}」并拆解关键词…")
    part.set(3, "识别产品" if img_copy else "分析检索词", force=True)
    if flt.describe(f):
        progress(f"筛选条件：{flt.describe(f)}")
    if img_copy:
        analysis = analyze_product(str(img_copy), brief, flt.prompt_hint(f), n_queries=dp["queries"])
    else:
        analysis = analyze_text(query, query_type, brief, flt.prompt_hint(f), n_queries=dp["queries"])
    if (td := flt.type_dimension(analysis, f, dp["type_queries"])):
        analysis["dimensions"].insert(0, td)
    analyze_sec = round(time.time() - t_analyze, 2)
    p = analysis["product"]
    progress(f"识别为：{p.get('brand','')} {p.get('name','')}（{p.get('category','')}），"
             f"{len(analysis['dimensions'])} 个参考维度")

    # 2. 检索：每个来源只搜它擅长的语言；快渠道 12 线程并发，慢渠道按来源各 1 线程顺序执行防自抢与阻塞主池
    t_search = time.time()
    tasks = _plan_tasks(analysis["dimensions"], platforms)
    progress(f"② 在 {'、'.join(SOURCE_NAMES[p] for p in platforms)} 上并发执行 {len(tasks)} 次检索…")

    errors = part.errors
    links = platform_links(analysis)
    pending = [{**d, "videos": [], "pending": True} for d in analysis["dimensions"]]
    part.set(15, "多平台检索", force=True, analysis=analysis, groups=pending, platform_links=links,
             stats={"queries": len(tasks), "raw": 0, "kept": 0, "seconds": 0})
    searched: dict[str, int] = {}
    n_done = [0]
    src_stats: dict[str, dict] = {
        pf: {
            "source": pf, "name": SOURCE_NAMES[pf],
            "tasks": sum(1 for t in tasks if t[1] == pf),
            "ok_tasks": 0, "error_tasks": 0, "zero_tasks": 0,
            "skipped_tasks": 0, "cache_hits": 0,
            "raw": 0, "kept": 0, "unique_kept": 0,
            "_total_ms": 0, "_exec_tasks": 0, "max_ms": 0, "avg_ms": 0, "avg_score": None,
        }
        for pf in platforms
    }
    tripped: dict[str, str] = {}
    busy_noted: set[str] = set()

    def do(task, is_slow: bool = False):
        key, pf, q = task
        vids = []
        with part.lock:
            already_tripped = tripped.get(pf)
        if already_tripped is not None:
            with part.lock:
                src_stats[pf]["skipped_tasks"] += 1
                n_done[0] += 1
                raw_n = sum(searched.values())
            part.set(15 + 40 * n_done[0] / max(1, len(tasks)), f"多平台检索 {n_done[0]}/{len(tasks)}",
                     searched=dict(searched), stats={**part.data["stats"], "raw": raw_n})
            return []

        searchers.reset_call_meta()
        ts0 = time.perf_counter()
        skipped_busy = False
        err_msg = None
        cache_hit = False
        backend = None
        fallback_from_api = False
        try:
            with searchers.bypass_cache(fresh):
                vids = SEARCHERS[pf][0](q, per_query)
            meta = searchers.last_call_meta()
            cache_hit = meta["cache_hit"]
            backend = meta.get("backend")
            fallback_from_api = bool(meta.get("fallback_from_api"))
            for v in vids:
                v["query"], v["dim"], v["source"] = q, key, pf
        except config.BrowserBusyError:
            skipped_busy = True
        except Exception as e:
            err_msg = str(e)[:150]
        ms = int((time.perf_counter() - ts0) * 1000)

        with part.lock:
            st = src_stats[pf]
            if skipped_busy:
                st["skipped_tasks"] += 1
                if pf not in busy_noted:
                    busy_noted.add(pf)
                    errors.append(f"{SOURCE_NAMES[pf]}：无头浏览器槽位繁忙，已跳过部分检索")
            elif err_msg is not None:
                st["error_tasks"] += 1
                st["_total_ms"] += ms
                st["_exec_tasks"] += 1
                if ms > st["max_ms"]:
                    st["max_ms"] = ms
                if is_slow:
                    if pf not in tripped:
                        tripped[pf] = err_msg
                        errors.append(f"{SOURCE_NAMES[pf]} 「{q}」：{err_msg}（本次剩余关键词已跳过）")
                else:
                    errors.append(f"{SOURCE_NAMES[pf]} 「{q}」：{err_msg}")
            else:
                st["ok_tasks"] += 1
                st["_total_ms"] += ms
                st["_exec_tasks"] += 1
                if ms > st["max_ms"]:
                    st["max_ms"] = ms
                if cache_hit:
                    st["cache_hits"] += 1
                if backend:
                    bks = st.setdefault("backends", {})
                    bks[backend] = bks.get(backend, 0) + 1
                if fallback_from_api:
                    st["api_fallbacks"] = st.get("api_fallbacks", 0) + 1
                if not vids:
                    st["zero_tasks"] += 1
                st["raw"] += len(vids)
            n_done[0] += 1
            searched[SOURCE_NAMES[pf]] = searched.get(SOURCE_NAMES[pf], 0) + len(vids)
            raw_n = sum(searched.values())
        part.set(15 + 40 * n_done[0] / max(1, len(tasks)), f"多平台检索 {n_done[0]}/{len(tasks)}",
                 searched=dict(searched), stats={**part.data["stats"], "raw": raw_n})
        return vids

    fast_tasks = [t for t in tasks if not is_slow_source(t[1])]
    slow_by_source: dict[str, list[tuple[str, str, str]]] = {}
    for t in tasks:
        if is_slow_source(t[1]):
            slow_by_source.setdefault(t[1], []).append(t)

    def run_slow_source(pf: str, pf_tasks: list[tuple[str, str, str]]) -> list[dict]:
        collected = []
        for idx, t in enumerate(pf_tasks):
            collected.extend(do(t, is_slow=True))
            # Meta 抓取两词之间短暂让出槽位，避免连续抢占导致等待中的在线抖音解析饿死
            if (pf == "meta_ads" and not config.META_AD_LIBRARY_TOKEN
                    and idx + 1 < len(pf_tasks) and pf not in tripped):
                time.sleep(0.5)
        return collected

    raw: list[dict] = []
    if slow_by_source:
        with ThreadPoolExecutor(max_workers=12) as fast_ex, \
             ThreadPoolExecutor(max_workers=len(slow_by_source)) as slow_ex:
            slow_futs = [slow_ex.submit(run_slow_source, pf, pts) for pf, pts in slow_by_source.items()]
            fast_res = list(fast_ex.map(do, fast_tasks)) if fast_tasks else []
            for vids in fast_res:
                raw.extend(vids)
            for fut in slow_futs:
                raw.extend(fut.result())
    elif fast_tasks:
        with ThreadPoolExecutor(max_workers=12) as fast_ex:
            for vids in fast_ex.map(do, fast_tasks):
                raw.extend(vids)

    search_sec = round(time.time() - t_search, 2)
    # 渠道“成功但一条没有”往往是接口失效或被限流，不能当作正常结果静默吞掉
    for pf in platforms:
        name = SOURCE_NAMES[pf]
        st = src_stats[pf]
        if (st["tasks"] and st["ok_tasks"] > 0 and st["raw"] == 0
                and st["error_tasks"] == 0 and not any(e.startswith(name + " ") or e.startswith(name + "：") for e in errors)):
            errors.append(f"{name}：{st['ok_tasks']} 次检索全部返回 0 条，该渠道可能失效或被限流")
    progress(f"共获得 {len(raw)} 条原始结果" + (f"，{len(errors)} 次检索异常" if errors else ""))

    # 去重 + 硬筛选：时长（太长的多为合集/长视频，太短的多为片段）、排除词、必含词
    # 同步记录每个规范化 URL 命中了哪些渠道，保证入选归因与线程先后无关
    by_dim: dict[str, dict[str, dict]] = {}
    url_sources: dict[str, set[str]] = {}
    dropped: dict[str, set] = {}
    for v in raw:
        v["url"] = canonical(v["url"])
        if (why := flt.pre_filter(v, f, max_duration)):
            dropped.setdefault(why, set()).add(v["url"])
            continue
        if v.get("source"):
            url_sources.setdefault(v["url"], set()).add(v["source"])
        by_dim.setdefault(v["dim"], {}).setdefault(v["url"], v)

    # 没有候选的维度直接标记完成，不再显示“检索中”
    part.set(55, "去重筛选", force=True, groups=[{**g, "pending": g["key"] in by_dim} for g in part.data["groups"]])

    # 3. 重排（各维度并行）
    t_rank = time.time()
    progress("③ AI 评估相关性并标注参考点…")
    dims = [d for d in analysis["dimensions"] if by_dim.get(d["key"])]
    n_dims = max(1, len(analysis["dimensions"]))
    per_dim = -(-target_count // n_dims) if target_count else top_per_dim  # 每个维度名义名额（show 与最终补缺共用口径）
    fb_cap = per_dim // 2  # 单维度降级补缺上限（名额为 1 时为 0，绝不让单条维度全变成降级条目）
    # 候选至少是名额的 3 倍，才挑得出够数的达标视频
    max_cands = min(MAX_CANDIDATES_CAP, max(dp["candidates"], per_dim * 3))
    cands = {d["key"]: _balanced(list(by_dim[d["key"]].values()), max_cands, keep_order=True) for d in dims}
    n_batches = sum(-(-len(c) // RANK_BATCH) for c in cands.values())
    b_done, shown = [0], set()
    part.set(55, "AI 评估", force=True)

    def batch_done():
        with part.lock:
            b_done[0] += 1
        part.set(55 + 43 * b_done[0] / max(1, n_batches), f"AI 评估 {b_done[0]}/{n_batches} 批")

    def show(key, vids):
        """某个维度打完分就先放进中间态（最终结果还会做跨维度去重，条目可能略有变化）。"""
        with part.lock:
            real_keep = [
                v for v in vids
                if v["url"] not in shown and not v.get("rank_fallback")
                and not flt.post_filter(v, f) and score_of(v) >= min_score
            ]
            keep = _balanced(real_keep, per_dim)
            if len(keep) < per_dim and fb_cap > 0:
                fb_need = min(per_dim - len(keep), fb_cap)
                fb_keep = [
                    v for v in vids
                    if v["url"] not in shown and v.get("rank_fallback")
                    and not flt.post_filter(v, f)
                ]
                keep = keep + _balanced(fb_keep, fb_need, keep_order=True)
            shown.update(v["url"] for v in keep)
            for v in keep:
                v["vtype_name"] = flt.TYPE_NAMES.get(v.get("vtype"), "其他")
            groups = [{**g, "videos": keep, "pending": False} if g["key"] == key else g
                      for g in part.data["groups"]]
            kept = sum(len(g["videos"]) for g in groups)
        part.set(part.data["progress"]["pct"], part.data["progress"]["stage"], force=True,
                 groups=groups, stats={**part.data["stats"], "kept": kept})

    def rank(d):
        dim_errs: list[str] = []
        try:
            vids = rank_dimension(analysis, d, cands[d["key"]], batch_size=RANK_BATCH,
                                  hint=flt.rank_hint(f), on_batch=batch_done, errors=dim_errs)
        except Exception as e:
            dim_errs.append(f"重排「{d.get('name')}」：{str(e)[:150]}")
            vids = [mark_fallback(v) for v in cands[d["key"]]]
        if dim_errs:
            with part.lock:
                errors.extend(dim_errs)
        show(d["key"], vids)
        return d["key"], vids

    with ThreadPoolExecutor(max_workers=5) as ex:
        ranked = dict(ex.map(rank, dims))
    rank_sec = round(time.time() - t_rank, 2)

    # 跨维度去重：同一条视频只保留在得分最高的维度；任何真实打分永远优于降级拷贝
    best: dict[str, tuple[tuple[int, float], str]] = {}
    for key, vids in ranked.items():
        for v in vids:
            rank_key = (0 if v.get("rank_fallback") else 1, score_of(v))
            if v["url"] not in best or rank_key > best[v["url"]][0]:
                best[v["url"]] = (rank_key, key)

    # 重排后筛选：类型、广告正片、最低分（降级条目单独进 fallback_pool，不伪造分数）
    scored_eligible: dict[str, list[dict]] = {}
    fallback_pool: dict[str, list[dict]] = {}
    for d in analysis["dimensions"]:
        real_vids, fb_vids = [], []
        for v in ranked.get(d["key"], []):
            if best.get(v["url"], ((0, -1.0), None))[1] != d["key"]:
                continue
            if v.get("rank_fallback"):
                why = flt.post_filter(v, f)
                if why:
                    dropped.setdefault(why, set()).add(v["url"])
                else:
                    v["vtype_name"] = flt.TYPE_NAMES.get(v.get("vtype"), "其他")
                    fb_vids.append(v)
            else:
                why = flt.post_filter(v, f) or ("score" if score_of(v) < min_score else None)
                if why:
                    dropped.setdefault(why, set()).add(v["url"])
                else:
                    v["vtype_name"] = flt.TYPE_NAMES.get(v.get("vtype"), "其他")
                    real_vids.append(v)
        scored_eligible[d["key"]] = real_vids
        fallback_pool[d["key"]] = fb_vids

    # 名额分配：按名义名额 per_dim 计算降级补缺上限 fb_cap = per_dim // 2（与 show() 一致），
    # 仅在真实达标数不足 per_dim 时补缺；剩余名额全部用 allocate() 分给真实达标维度。
    fb_need = {
        k: min(len(fallback_pool[k]), max(0, per_dim - len(scored_eligible[k])), fb_cap)
        for k in scored_eligible
    }
    if target_count:
        fb_budget = min(sum(fb_need.values()), target_count // 2)
        fb_quota = (allocate({k: fallback_pool[k][:fb_need[k]] for k in scored_eligible}, fb_budget)
                    if fb_budget > 0 else {k: 0 for k in scored_eligible})
        scored_quota = allocate(scored_eligible, max(0, target_count - sum(fb_quota.values())))
    else:
        scored_quota = {k: top_per_dim for k in scored_eligible}
        fb_quota = fb_need

    groups = []
    for d in analysis["dimensions"]:
        k = d["key"]
        picked_real = _balanced(scored_eligible[k], scored_quota[k])
        picked_fb = _balanced(fallback_pool[k], fb_quota[k], keep_order=True) if fb_quota[k] > 0 else []
        vids_out = picked_real + picked_fb
        for v in vids_out:
            srcs = sorted(url_sources.get(v["url"], set()) or ({v["source"]} if v.get("source") else set()))
            if srcs:
                v["sources"] = srcs
        groups.append({**d, "videos": vids_out})

    # 回填逐渠道入选统计（确定性多渠道归因）与平均耗时（排除 skipped_tasks）
    src_scores: dict[str, list[float]] = {pf: [] for pf in platforms}
    kept_vids = [v for g in groups for v in g["videos"]]
    for v in kept_vids:
        hit_srcs = [s for s in (v.get("sources") or ([v["source"]] if v.get("source") else [])) if s in src_stats]
        for s in hit_srcs:
            src_stats[s]["kept"] += 1
            if len(hit_srcs) == 1:
                src_stats[s]["unique_kept"] += 1
            if not v.get("rank_fallback") and v.get("score") is not None:
                src_scores[s].append(float(v["score"]))

    by_source_out = {}
    for pf, st in src_stats.items():
        exec_n = st.pop("_exec_tasks")
        total_ms = st.pop("_total_ms")
        st["avg_ms"] = int(round(total_ms / exec_n)) if exec_n else 0
        sc_list = src_scores.get(pf) or []
        st["avg_score"] = round(sum(sc_list) / len(sc_list), 2) if sc_list else None
        by_source_out[pf] = st

    rank_fallback_count = sum(1 for v in kept_vids if v.get("rank_fallback"))
    result = {
        "run_id": run_id, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "image": img_copy.name if img_copy else None, "brief": brief, "sources": list(platforms), "analysis": analysis,
        "filters": f, "options": options, **text,
        "groups": groups, "platform_links": links, **(extra or {}),
        "stats": {"queries": len(tasks), "raw": len(raw),
                  "kept": len(kept_vids), "target": target_count,
                  "eligible": sum(len(v) for v in scored_eligible.values()),
                  "rank_fallback": rank_fallback_count,
                  "filtered": {k: len(v) for k, v in dropped.items()},
                  "stage_seconds": {"analyze": analyze_sec, "search": search_sec, "rank": rank_sec},
                  "by_source": by_source_out,
                  "seconds": round(time.time() - t0, 1)},
        "errors": errors, "downloads": [],
    }
    save(result)
    part.done()
    stats.log_video_search(result)
    progress(f"完成检索：保留 {result['stats']['kept']} 条参考视频"
             + (f"（含 {rank_fallback_count} 条降级）" if rank_fallback_count else "")
             + (f"（目标 {target_count} 条）" if target_count else "") + f"，用时 {result['stats']['seconds']}s")

    # 4. 可选下载（自动下载跳过 AI 评估降级条目）
    if download_mode != "none":
        all_vids = sorted((v for g in groups for v in g["videos"] if not v.get("rank_fallback")),
                          key=score_of, reverse=True)
        pick = all_vids if download_mode == "all" else all_vids[:download_top]
        if pick:
            download_into(result, pick, max_height, progress)
    return result


def _balanced(vids: list[dict], n: int, keep_order: bool = False) -> list[dict]:
    """按平台轮流取结果，避免某个平台霸榜；默认最终按分数排序（真实分优于降级条目）。"""
    queues: dict[str, list[dict]] = {}
    for v in vids:  # vids 已按分数降序
        queues.setdefault(v["platform"], []).append(v)
    picked = []
    while len(picked) < n and any(queues.values()):
        for q in queues.values():
            if q and len(picked) < n:
                picked.append(q.pop(0))
    return picked if keep_order else sorted(
        picked, key=lambda v: (not v.get("rank_fallback"), score_of(v)), reverse=True
    )


def download_into(result: dict, videos: list[dict], max_height: int = 720, progress=_noop) -> list[dict]:
    run_dir = config.RUNS_DIR / result["run_id"]
    if config.EDGE_MODE:
        # 本机不存视频本体：保持返回结构不变，标明由边缘端下载，不去源站拉字节
        progress("④ 本服务不存视频本体：请在 4090 用 tools/edge_fetch.py 直连下载并分析")
        res = [{"url": v["url"], "title": v.get("title", ""), "ok": False, "file": None, "size_mb": 0,
                "edge": True, "error": "本服务不存视频本体，请在 4090 用 edge_fetch.py 下载（国内站直连源站）"}
               for v in videos]
        result["downloads"] = [d for d in result.get("downloads", [])
                               if d["url"] not in {r["url"] for r in res}] + res
        save(result)
        return res
    progress(f"④ 开始下载 {len(videos)} 条视频…")
    res = download(videos, run_dir / "videos", max_height, progress)
    for r in res:
        if r["file"]:
            r["file"] = str(Path(r["file"]).relative_to(run_dir))
    result["downloads"] = [d for d in result.get("downloads", [])
                           if d["url"] not in {r["url"] for r in res}] + res
    save(result)
    ok = sum(r["ok"] for r in res)
    progress(f"下载完成：成功 {ok}/{len(res)}")
    return res


def save(result: dict) -> None:
    run_dir = config.RUNS_DIR / result["run_id"]
    (run_dir / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    write_markdown(result, run_dir / "report.md")


def list_runs() -> list[dict]:
    """历史检索摘要，最新的在前。"""
    out = []
    for f in sorted(config.RUNS_DIR.glob("*/result.json"), reverse=True):
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        p = r.get("analysis", {}).get("product", {})
        vids = [v for g in r.get("groups", []) for v in g.get("videos", [])]
        has_img = r.get("image", "product.jpg") is not None  # 文字检索没有产品图
        out.append({
            "run_id": r["run_id"], "created": r.get("created", ""), "brief": r.get("brief", "") or r.get("query", ""),
            "image": f"/runs/{r['run_id']}/{r.get('image', 'product.jpg')}" if has_img else "",
            "thumb": f"/img?run={r['run_id']}&w=160" if has_img else "",
            "query": r.get("query"), "query_type": r.get("query_type"),
            "product": f"{p.get('brand', '')} {p.get('name', '')}".strip(),
            "category": p.get("category", ""), "kept": len(vids),
            "filters": flt.describe(flt.normalize(r.get("filters"))),
            "platforms": sorted({v["platform"] for v in vids}),
            "downloads": sum(1 for d in r.get("downloads", []) if d.get("ok")),
        })
    return out


def run_image(run_id: str) -> Path:
    """该次检索的产品图；文字检索没有图，抛 FileNotFoundError（调用方改用 run_query）。"""
    result = load(run_id)
    if result.get("image", "product.jpg") is None:
        raise FileNotFoundError("文字检索没有产品图")
    return config.RUNS_DIR / run_id / result.get("image", "product.jpg")


def run_query(run_id: str) -> tuple[str, str] | None:
    """文字检索的 (query, query_type)；图片检索返回 None。"""
    r = load(run_id)
    return (r["query"], r.get("query_type") or "product") if r.get("query") else None


def load(run_id: str) -> dict:
    path = config.RUNS_DIR / run_id / "result.json"
    if not path.resolve().is_relative_to(config.RUNS_DIR.resolve()):
        raise ValueError("非法 run_id")
    return json.loads(path.read_text(encoding="utf-8"))


def find_videos(result: dict, urls: list[str]) -> list[dict]:
    idx = {v["url"]: v for g in result["groups"] for v in g["videos"]}
    return [idx[u] for u in urls if u in idx]
