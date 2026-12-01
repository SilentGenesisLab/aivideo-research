"""主流程：识图拆词 → 多平台检索 → 重排 → 报告 → （可选）下载。"""
import json
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import config, filters as flt, searchers, stats
from .analyze import analyze_product, analyze_text, brand_aliases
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
        self.sup_stage = ""  # 补召回阶段的阶段名

    def set(self, pct: float, stage: str, force: bool = False, **fields):
        with self.lock:
            self.data.update(fields)
            # 进度只进不退：补召回阶段复用检索回调时，不会从 ~98% 跳回 55%
            pct = max(pct, self.data["progress"].get("pct") or 0)
            if self.sup_stage and stage.startswith("多平台检索"):
                stage = self.sup_stage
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


def _is_web_owned_meta(meta: dict | None) -> bool:
    """判定运行记录是否归属网页端（排除外部 API Key 租户记录与离线评测记录）。"""
    if not isinstance(meta, dict):
        return False
    return not meta.get("eval_run") and not str(meta.get("client") or "").strip()


def load_partial(run_id: str, *, web_only: bool = False) -> dict | None:
    if not run_id or "/" in run_id or "\\" in run_id or run_id.startswith((".", "_")):
        return None
    path = config.RUNS_DIR / run_id / "partial.json"
    if not path.resolve().is_relative_to(config.RUNS_DIR.resolve()):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if web_only and not _is_web_owned_meta(data):
        return None
    return data


# 依赖外部凭证/出口、高频风控无时长、高噪音垂类或长期零召回的必应代搜渠道不参与默认检索；
# 保留全部键名确保显式传 sources 时 100% 兼容，仅将高召回高时长完整度的新片场纳入默认启用集。
NON_DEFAULT_SOURCES = frozenset({
    "gads", "digitaling", "stash_motion",
    "tencent", "iqiyi", "ispot", "adsoftheworld", "adweek", "culturepub",
})
DEFAULT_SOURCES = tuple(
    k for k in SOURCES
    if k not in NON_DEFAULT_SOURCES and (k != "meta_ads" or config.META_AD_LIBRARY_TOKEN)
)
# 慢速/强限流保护渠道：独立单线程顺序执行（隔离全局礼貌锁，防止占满 12 线程主快池），且单轮首错自动熔断。
SLOW_SOURCES = frozenset({"meta_ads", "gads", "digitaling", "xinpianchang"})
META_SCRAPE_MAX_QUERIES = 2
DIGITALING_MAX_QUERIES = 3
XINPIANCHANG_MAX_QUERIES = 6


def is_slow_source(pf: str) -> bool:
    """判断渠道当前是否处于独立单线程限频/慢速保护模式（配了 Token 的 meta_ads 走 Graph API，不进慢线程池）。"""
    return pf in ("gads", "digitaling", "xinpianchang") or (pf == "meta_ads" and not config.META_AD_LIBRARY_TOKEN)
_META_DIM_PRIORITY = {k: i for i, k in enumerate(
    ("brand", "product", "competitor", "category", "line2", "line3", "type", "emotion", "structure", "benchmark", "award")
)}
_DEDUPE_DIM_TIE = {k: -i for i, k in enumerate(
    ("type", "brand", "product", "competitor", "structure", "emotion", "category", "line2", "line3", "benchmark", "award")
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


def _cap_source_tasks(tasks: list[tuple[str, str, str]], source_key: str,
                      max_queries: int, key_fn) -> list[tuple[str, str, str]]:
    other = [t for t in tasks if t[1] != source_key]
    cand = sorted(
        (t for t in tasks if t[1] == source_key),
        key=lambda t: _META_DIM_PRIORITY.get(t[0], 99),
    )
    picked, seen_k = [], set()
    for t in cand:
        qk = key_fn(t[2])
        if not qk or qk in seen_k:
            continue
        seen_k.add(qk)
        picked.append(t)
        if len(picked) >= max_queries:
            break
    return other + picked


def _plan_digitaling_tasks(tasks: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """数英按维度优先级提取尚未检索过的新核心词，避免跨词/跨维度重复请求同一关键词并严控总请求数。"""
    other = [t for t in tasks if t[1] != "digitaling"]
    cand = sorted(
        (t for t in tasks if t[1] == "digitaling"),
        key=lambda t: _META_DIM_PRIORITY.get(t[0], 99),
    )
    picked: list[tuple[str, str, str]] = []
    seen_tokens: set[str] = set()
    for dim_k, pf, q in cand:
        new_toks = [tok for tok in searchers._digitaling_tokens(q) if tok.lower() not in seen_tokens]
        if not new_toks:
            continue
        seen_tokens.update(tok.lower() for tok in new_toks)
        picked.append((dim_k, pf, " ".join(new_toks)))
        if len(picked) >= DIGITALING_MAX_QUERIES:
            break
    return other + picked


def _plan_xinpianchang_tasks(tasks: list[tuple[str, str, str]]) -> list[tuple[str, str, str]]:
    """新片场纳入独立单线程限频池：优先保证各维度首词覆盖，再按维度优先级补齐至最多 6 个去重检索词。"""
    other = [t for t in tasks if t[1] != "xinpianchang"]
    per_dim_seen: dict[str, int] = {}
    indexed = []
    for t in tasks:
        if t[1] != "xinpianchang":
            continue
        idx = per_dim_seen.get(t[0], 0)
        per_dim_seen[t[0]] = idx + 1
        indexed.append((idx, _META_DIM_PRIORITY.get(t[0], 99), t))
    indexed.sort(key=lambda x: (x[0], x[1]))
    picked: list[tuple[str, str, str]] = []
    seen_q: set[str] = set()
    for _, _, t in indexed:
        qk = re.sub(r"\s+", " ", t[2].strip().lower())
        if not qk or qk in seen_q:
            continue
        seen_q.add(qk)
        picked.append(t)
        if len(picked) >= XINPIANCHANG_MAX_QUERIES:
            break
    return other + picked


def _plan_tasks(dimensions: list[dict], platforms: list[str]) -> list[tuple[str, str, str]]:
    """生成 (dim_key, source_key, query) 检索任务；对新片场、数英及无 Token 的 meta_ads 抓取模式按优先级限词去重。"""
    raw_tasks = [
        (d["key"], pf, q)
        for d in dimensions
        for pf in platforms
        for lang in SEARCHERS[pf][1]
        for q in d.get(f"queries_{lang}", [])
        if q
    ]
    if "xinpianchang" in platforms:
        raw_tasks = _plan_xinpianchang_tasks(raw_tasks)
    if "digitaling" in platforms:
        raw_tasks = _plan_digitaling_tasks(raw_tasks)
    if "meta_ads" in platforms and not config.META_AD_LIBRARY_TOKEN:
        raw_tasks = _cap_source_tasks(
            raw_tasks, "meta_ads", META_SCRAPE_MAX_QUERIES,
            lambda q: q.strip().lower(),
        )
    return raw_tasks


def run_search(image_path: str | None, brief: str = "", platforms=DEFAULT_SOURCES,
               per_query: int | None = None, max_duration: int = 300, top_per_dim: int = 10,
               min_score: int = 6, download_mode: str = "none", download_top: int = 5,
               max_height: int = 720, filters: dict | None = None, extra: dict | None = None,
               depth: str = "standard", target_count: int | None = None, progress=_noop,
               query: str | None = None, query_type: str | None = None,
               fresh: bool = False) -> dict:
    """image_path 与 query 二选一：传产品图按图识别；不传图时按 query（品牌名 / 产品名，query_type=brand/product）文字检索。
    extra：要并入结果的调用方信息（如 client、external_id），中间态里也会带上。
    depth：检索深度 quick/standard/deep；per_query 不传时取深度的默认值。
    target_count：目标结果总数，给了就按它在各维度间分配（覆盖 top_per_dim），达标视频不够时会少于目标。
    fresh：true 时在每个检索工作线程内绕过结果磁盘缓存（供基线评测使用，不影响其他并发请求）。"""
    if not image_path and not (query or "").strip():
        raise ValueError("产品图与检索词至少要有一个")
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
    base_f = flt.default_filters() if filters is None else flt.normalize(filters)
    f = flt.apply_brief_duration(base_f, brief, max_duration)
    eff_max_dur = f["max_duration"] or max_duration
    options["max_duration"] = eff_max_dur
    platforms = [p for p in platforms if p in SEARCHERS]
    text = {"query": query.strip(), "query_type": query_type} if not image_path else {}
    part = None
    t_analyze = t_search = t_rank = 0.0
    analyze_sec = search_sec = rank_sec = 0.0
    raw: list[dict] = []
    try:
        img_copy = None
        if image_path:
            img_copy = run_dir / f"product{Path(image_path).suffix or '.jpg'}"
            shutil.copy(image_path, img_copy)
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
            if (why := flt.pre_filter(v, f, eff_max_dur)):
                dropped.setdefault(why, set()).add(v["url"])
                continue
            if v.get("source"):
                url_sources.setdefault(v["url"], set()).add(v["source"])
            by_dim.setdefault(v["dim"], {}).setdefault(v["url"], v)

        # 实体维度归口：仅调整 brand/product 与同品类(category/line2/line3) 之间的错位，不触碰 emotion/structure 等创意属性维度
        _reconcile_entity_dims(by_dim, analysis)

        # 没有候选的维度直接标记完成，不再显示“检索中”
        part.set(55, "去重筛选", force=True, groups=[{**g, "pending": bool(by_dim.get(g["key"]))} for g in part.data["groups"]])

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
                                      hint=flt.rank_hint(f), brief=brief, on_batch=batch_done, errors=dim_errs)
                flt.cap_unknown_duration(vids, f)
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

        # 跨维度去重：同一条视频只保留在得分最高的维度；同分时实体本品/竞品优先于泛品类；真实打分永远优于降级拷贝
        best: dict[str, tuple[tuple[int, float, int], str]] = {}
        for key, vids in ranked.items():
            for v in vids:
                rank_key = (0 if v.get("rank_fallback") else 1, score_of(v), _DEDUPE_DIM_TIE.get(key, -99))
                if v["url"] not in best or rank_key > best[v["url"]][0]:
                    best[v["url"]] = (rank_key, key)

        # 重排后筛选：类型、广告正片、最低分（降级条目单独进 fallback_pool，不伪造分数）
        scored_eligible: dict[str, list[dict]] = {}
        fallback_pool: dict[str, list[dict]] = {}
        for d in analysis["dimensions"]:
            real_vids, fb_vids = [], []
            for v in ranked.get(d["key"], []):
                if best.get(v["url"], ((0, -1.0, -99), None))[1] != d["key"]:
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

        # 保守跨平台近似去重：合并同标题主干且已知时长差 <=2s 的同片搬运，避免重复占位（保留不同时长剪辑版）
        all_real = [v for vids in scored_eligible.values() for v in vids]
        kept_real_urls = {v["url"] for v in _dedupe_near_identical(all_real)}
        for k, vids in list(scored_eligible.items()):
            for v in vids:
                if v["url"] not in kept_real_urls:
                    dropped.setdefault("duplicate", set()).add(v["url"])
            scored_eligible[k] = [v for v in vids if v["url"] in kept_real_urls]

        # 空维度不降标防护：① 先从同视频多维达标的余量维度回拨；② 创意维度仍为 0 时做一次同约束核心品类补召回（严守 min_score 与硬筛选）
        _rebalance_empty_dims(scored_eligible, fallback_pool, ranked, analysis["dimensions"], f, min_score, per_dim)
        still_empty = [
            d for d in analysis["dimensions"]
            if d["key"] in ("emotion", "structure", "benchmark")
            and not scored_eligible.get(d["key"]) and not fallback_pool.get(d["key"])
            and any(scored_eligible.values())
        ]
        if still_empty:
            sup_fast = [pf for pf in ("youtube", "bilibili", "youku", "douyin", "acfun") if pf in platforms and not is_slow_source(pf)][:4]
            core_zh = (p.get("search_zh") or p.get("name") or "").split("／")[0].split("/")[0].strip()
            core_en = (p.get("search_en") or core_zh).strip()
            if sup_fast and (core_zh or core_en):
                sup_tasks = []
                for d in still_empty:
                    q_zh = f"{core_zh} 短片 广告".strip() if core_zh else ""
                    q_en = f"{core_en} short ad".strip() if core_en else ""
                    for pf in sup_fast:
                        for lang in SEARCHERS[pf][1]:
                            q_sup = q_zh if lang == "zh" else q_en
                            if q_sup:
                                sup_tasks.append((d["key"], pf, q_sup))
                if sup_tasks:
                    part.sup_stage = f"补召回：{len(still_empty)} 个空维度再检索一次"
                    tasks.extend(sup_tasks)
                    for pf in sup_fast:
                        src_stats[pf]["tasks"] = sum(1 for t in tasks if t[1] == pf)
                    seen_urls = set(best.keys()) | set().union(*(dropped.values() or [set()]))
                    sup_by_dim: dict[str, dict[str, dict]] = {}
                    with ThreadPoolExecutor(max_workers=min(8, len(sup_tasks))) as sup_ex:
                        for vids in sup_ex.map(do, sup_tasks):
                            raw.extend(vids)
                            for v in vids:
                                v["url"] = canonical(v["url"])
                                if v["url"] in seen_urls:
                                    continue
                                if (why := flt.pre_filter(v, f, eff_max_dur)):
                                    dropped.setdefault(why, set()).add(v["url"])
                                    continue
                                if v.get("source"):
                                    url_sources.setdefault(v["url"], set()).add(v["source"])
                                sup_by_dim.setdefault(v["dim"], {}).setdefault(v["url"], v)
                    for d in still_empty:
                        dk = d["key"]
                        sup_list = _balanced(list(sup_by_dim.get(dk, {}).values()), RANK_BATCH, keep_order=True)
                        if not sup_list:
                            continue
                        dim_errs: list[str] = []
                        try:
                            sup_ranked = rank_dimension(analysis, d, sup_list, batch_size=RANK_BATCH,
                                                        hint=flt.rank_hint(f), brief=brief, errors=dim_errs)
                            flt.cap_unknown_duration(sup_ranked, f)
                        except Exception as e:
                            dim_errs.append(f"补召回重排「{d.get('name')}」：{str(e)[:150]}")
                            sup_ranked = []
                        if dim_errs:
                            errors.extend(dim_errs)
                        valid_sup = []
                        for v in sup_ranked:
                            if v.get("rank_fallback"):
                                continue
                            why = flt.post_filter(v, f) or ("score" if score_of(v) < min_score else None)
                            if why:
                                dropped.setdefault(why, set()).add(v["url"])
                            else:
                                v["vtype_name"] = flt.TYPE_NAMES.get(v.get("vtype"), "其他")
                                valid_sup.append(v)
                        if valid_sup:
                            merged_all = [v for vs in scored_eligible.values() for v in vs] + valid_sup
                            dedup_urls = {v["url"] for v in _dedupe_near_identical(merged_all)}
                            scored_eligible[dk] = [v for v in valid_sup if v["url"] in dedup_urls]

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
    except Exception as e:
        if part is not None:
            part.done()
        if t_analyze and not analyze_sec:
            analyze_sec = round(time.time() - t_analyze, 2)
        elif t_search and not search_sec:
            search_sec = round(time.time() - t_search, 2)
        elif t_rank and not rank_sec:
            rank_sec = round(time.time() - t_rank, 2)
        stats.log_video_search_error(
            run_id, str(e),
            client=(extra or {}).get("client") or "",
            mode=(query_type or "product") if not image_path else "image",
            query=(query or "").strip() or brief,
            depth=depth, target_count=target_count,
            sources_count=len(platforms),
            raw_count=len(raw),
            analyze_ms=int(round(analyze_sec * 1000)),
            search_ms=int(round(search_sec * 1000)),
            rank_ms=int(round(rank_sec * 1000)),
            total_ms=int(round((time.time() - t0) * 1000)),
            eval_run=bool((extra or {}).get("eval_run")),
        )
        raise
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


def _rebalance_empty_dims(scored_eligible: dict[str, list[dict]], fallback_pool: dict[str, list[dict]],
                          ranked: dict[str, list[dict]], dimensions: list[dict],
                          f: dict, min_score: int, per_dim: int) -> None:
    """当某维度因跨维去重被拥有富余名额的维度抽空时，仅回拨在该维度本身已达标（>=min_score 且通过筛选）的条目。"""
    for d in dimensions:
        dk = d["key"]
        if scored_eligible.get(dk) or fallback_pool.get(dk):
            continue
        for cand in ranked.get(dk, []):
            if cand.get("rank_fallback") or flt.post_filter(cand, f) or score_of(cand) < min_score:
                continue
            url = cand["url"]
            donor = next(
                (ok for ok, ovs in scored_eligible.items()
                 if ok != dk and len(ovs) > max(1, min(per_dim, 2)) and any(x["url"] == url for x in ovs)),
                None,
            )
            if donor:
                scored_eligible[donor] = [x for x in scored_eligible[donor] if x["url"] != url]
                cand["vtype_name"] = flt.TYPE_NAMES.get(cand.get("vtype"), "其他")
                scored_eligible[dk] = [cand]
                break


def _matches_aliases(v: dict, aliases: list[str], include_desc: bool = False) -> bool:
    parts = [v.get("title") or "", v.get("channel") or "", v.get("url") or ""]
    if include_desc:
        parts.append(v.get("description") or "")
    text = " ".join(parts)
    low = text.lower()
    compact = re.sub(r"[\s._-]+", "", low)
    for a in aliases:
        a_low = a.lower().strip()
        if not a_low:
            continue
        if re.search(r"[\u4e00-\u9fff]", a_low):
            if a_low in low:
                return True
        elif " " in a_low:
            if a_low in low or re.sub(r"\s+", "", a_low) in compact:
                return True
        elif len(a_low) >= 5:
            if re.search(rf"(?<![a-z0-9]){re.escape(a_low)}", low):
                return True
        else:
            if re.search(rf"(?<![a-z0-9]){re.escape(a_low)}(?![a-z0-9])", low):
                return True
    return False


def _reconcile_entity_dims(by_dim: dict[str, dict[str, dict]], analysis: dict) -> None:
    """校正实体关系维度（brand/product 与 category/line2/line3），不干预 emotion/structure 等创意属性维度。"""
    aliases = brand_aliases(analysis.get("product") or {})
    if not aliases:
        return
    dim_keys = [d.get("key") for d in analysis.get("dimensions") or []]
    self_key = "brand" if "brand" in dim_keys else ("product" if "product" in dim_keys else None)
    if not self_key:
        return
    has_cat = "category" in dim_keys

    # 1. 本品牌/本品维度中完全未出现目标品牌（标题/频道/URL/简介均不命中）的视频移出，必要时转入 category 评估
    for url, v in list(by_dim.get(self_key, {}).items()):
        if not _matches_aliases(v, aliases, include_desc=True):
            by_dim[self_key].pop(url, None)
            if has_cat and url not in by_dim.get("category", {}):
                moved = dict(v, dim="category")
                by_dim.setdefault("category", {})[url] = moved

    # 2. 同品类/产品线维度中标题或频道明确命中本品牌的视频，统一归口至本品/本品牌维度
    for pk in ("category", "line2", "line3"):
        if pk not in by_dim:
            continue
        for url, v in list(by_dim[pk].items()):
            if _matches_aliases(v, aliases, include_desc=False):
                by_dim[pk].pop(url, None)
                if url not in by_dim.get(self_key, {}):
                    moved = dict(v, dim=self_key)
                    by_dim.setdefault(self_key, {})[url] = moved


_UPLOAD_TAG_RE = re.compile(
    r"\[[^\]]*\]|【[^】]*】|\((?:19|20)\d{2}\)|（(?:19|20)\d{2}）"
    r"|\(\s*\d+\s*[:：]\s*\d+\s*\)|（\s*\d+\s*[:：]\s*\d+\s*）"
    r"|\(\s*(?:hd|4k|1080p|720p|高清|超清|标清)\s*\)|（\s*(?:hd|4k|1080p|720p|高清|超清|标清)\s*）",
    re.IGNORECASE,
)
_QUALITY_SUFFIX_RE = re.compile(r"(?:高清版|超清版|标清版|蓝光版|高清|超清|标清|1080p|720p|4k)+$", re.IGNORECASE)


def _norm_title_core(title: str) -> str:
    s = _UPLOAD_TAG_RE.sub(" ", title or "")
    s = re.sub(r"[^\w\u4e00-\u9fff]+", "", s.lower())
    s = _QUALITY_SUFFIX_RE.sub("", s)
    cjk_n = len(re.findall(r"[\u4e00-\u9fff]", s))
    return s if (cjk_n * 2 + (len(s) - cjk_n)) >= 8 else ""


def _dedupe_near_identical(vids: list[dict]) -> list[dict]:
    """保守跨平台近似去重：仅合并标题主干一致且已知正数时长差 <=2 秒的重复上传，保留高分版本与不同剪辑时长。"""
    if len(vids) <= 1:
        return list(vids)
    order = sorted(
        range(len(vids)),
        key=lambda i: (not vids[i].get("rank_fallback"), score_of(vids[i]), vids[i].get("views") or 0),
        reverse=True,
    )
    seen_cores: dict[str, list[float]] = {}
    keep_idx: set[int] = set()
    for i in order:
        v = vids[i]
        d = v.get("duration")
        core = _norm_title_core(v.get("title") or "")
        if core and d is not None and d > 0:
            prev_durs = seen_cores.get(core, [])
            if any(abs(float(d) - pd) <= 2 for pd in prev_durs):
                continue
            seen_cores.setdefault(core, []).append(float(d))
        keep_idx.add(i)
    return [vids[i] for i in order if i in keep_idx]


def _balanced(vids: list[dict], n: int, keep_order: bool = False) -> list[dict]:
    """质量优先的平台轮询：仅允许与第 N 名边际分差 <=1 的候选参与跨平台轮换，防止低分边缘渠道挤掉高分结果。"""
    if n <= 0 or not vids:
        return []
    if keep_order or len(vids) <= n:
        queues: dict[str, list[dict]] = {}
        for v in vids:
            queues.setdefault(v["platform"], []).append(v)
        picked = []
        while len(picked) < n and any(queues.values()):
            for q in queues.values():
                if q and len(picked) < n:
                    picked.append(q.pop(0))
        return picked if keep_order else sorted(
            picked, key=lambda v: (not v.get("rank_fallback"), score_of(v), v.get("views") or 0), reverse=True
        )

    ordered = sorted(vids, key=lambda v: (not v.get("rank_fallback"), score_of(v), v.get("views") or 0), reverse=True)
    floor = score_of(ordered[n - 1]) - 1
    primary = [v for v in ordered if not v.get("rank_fallback") and score_of(v) >= floor]
    queues = {}
    for v in primary:
        queues.setdefault(v["platform"], []).append(v)
    picked = []
    picked_ids: set[int] = set()
    while len(picked) < n and any(queues.values()):
        for q in queues.values():
            if q and len(picked) < n:
                item = q.pop(0)
                picked.append(item)
                picked_ids.add(id(item))
    if len(picked) < n:
        for v in ordered:
            if id(v) not in picked_ids:
                picked.append(v)
                if len(picked) >= n:
                    break
    return sorted(picked, key=lambda v: (not v.get("rank_fallback"), score_of(v), v.get("views") or 0), reverse=True)


_RUN_LOCKS = tuple(threading.RLock() for _ in range(64))
EXPIRED_DOWNLOAD_ERR = "下载文件已过期或被清理，请重新下载"


def _run_lock(run_id: str) -> threading.RLock:
    return _RUN_LOCKS[hash(run_id) % 64]


def _write_atomic(path: Path, text: str) -> None:
    tmp = path.parent / f".{path.name}.{threading.get_ident()}.tmp"
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(path)


def check_download(run_dir: Path, d: dict) -> dict:
    if not d.get("ok"):
        return d
    rel = d.get("file")
    target = (run_dir / rel).resolve() if rel else None
    if target and target.is_relative_to(run_dir.resolve()) and target.is_file():
        return d
    return {**d, "ok": False, "file": None, "size_mb": 0, "expired": True, "error": EXPIRED_DOWNLOAD_ERR}


def refresh_downloads(result: dict) -> dict:
    if not result.get("downloads"):
        return result
    run_dir = config.RUNS_DIR / result["run_id"]
    result["downloads"] = [check_download(run_dir, d) for d in result["downloads"]]
    return result


def _merge_downloads(run_dir: Path, existing: list[dict], incoming: list[dict]) -> list[dict]:
    new_keys = {canonical(r["url"]) for r in incoming}
    kept = [check_download(run_dir, d) for d in existing if canonical(d["url"]) not in new_keys]
    return kept + incoming


def _load_raw(run_id: str) -> dict:
    path = config.RUNS_DIR / run_id / "result.json"
    if not path.resolve().is_relative_to(config.RUNS_DIR.resolve()):
        raise ValueError("非法 run_id")
    return json.loads(path.read_text(encoding="utf-8"))


def _save_downloads(result: dict, incoming: list[dict]) -> None:
    run_id = result["run_id"]
    run_dir = config.RUNS_DIR / run_id
    with _run_lock(run_id):
        try:
            disk = _load_raw(run_id)
        except (OSError, ValueError):
            disk = result
        merged = _merge_downloads(run_dir, disk.get("downloads", []), incoming)
        disk["downloads"] = merged
        result["downloads"] = merged
        save(disk)


def sync_downloads(run_id: str) -> bool:
    """清理过期下载文件后，同步更新磁盘上的 result.json 与 report.md。"""
    with _run_lock(run_id):
        try:
            r = _load_raw(run_id)
        except (OSError, ValueError):
            return False
        old = r.get("downloads", [])
        if not old:
            return False
        run_dir = config.RUNS_DIR / run_id
        updated = [check_download(run_dir, d) for d in old]
        if updated != old:
            r["downloads"] = updated
            save(r)
            return True
        return False


def download_into(result: dict, videos: list[dict], max_height: int = 720, progress=_noop) -> list[dict]:
    run_dir = config.RUNS_DIR / result["run_id"]
    if config.EDGE_MODE:
        # 本机不存视频本体：保持返回结构不变，标明由边缘端下载，不去源站拉字节
        progress("④ 本服务不存视频本体：请在 4090 用 tools/edge_fetch.py 直连下载并分析")
        res = [{"url": v["url"], "title": v.get("title", ""), "ok": False, "file": None, "size_mb": 0,
                "edge": True, "error": "本服务不存视频本体，请在 4090 用 edge_fetch.py 下载（国内站直连源站）"}
               for v in videos]
        _save_downloads(result, res)
        return res
    progress(f"④ 开始下载 {len(videos)} 条视频…")
    res = download(videos, run_dir / "videos", max_height, progress)
    for r in res:
        if r["file"]:
            r["file"] = str(Path(r["file"]).relative_to(run_dir))
    _save_downloads(result, res)
    if not result.get("eval_run"):
        stats.log_download_results(result["run_id"], res, client=result.get("client") or "")
    ok = sum(r["ok"] for r in res)
    progress(f"下载完成：成功 {ok}/{len(res)}")
    return res


def save(result: dict) -> None:
    run_id = result["run_id"]
    run_dir = config.RUNS_DIR / run_id
    with _run_lock(run_id):
        _write_atomic(run_dir / "result.json", json.dumps(result, ensure_ascii=False, indent=2))
        tmp_md = run_dir / f".report.md.{threading.get_ident()}.tmp"
        write_markdown(result, tmp_md)
        tmp_md.replace(run_dir / "report.md")


def list_runs(*, web_only: bool = False) -> list[dict]:
    """历史检索摘要，最新的在前；web_only=True 时仅返回网页端自有（无外部 client 租户标识且非评测）的记录。"""
    out = []
    for f in sorted(config.RUNS_DIR.glob("*/result.json"), reverse=True):
        if f.parent.name.startswith((".", "_")):
            continue
        try:
            r = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if r.get("eval_run") or (web_only and not _is_web_owned_meta(r)):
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
            "downloads": sum(1 for d in r.get("downloads", []) if check_download(f.parent, d).get("ok")),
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


def is_web_run(run_id: str) -> bool:
    """校验 run_id 是否为合法的网页端自有运行目录（拦截内部目录、评测目录及其他 API 租户目录）。"""
    if not run_id or "/" in run_id or "\\" in run_id or ".." in run_id or run_id.startswith((".", "_")):
        return False
    run_dir = (config.RUNS_DIR / run_id).resolve()
    if not run_dir.is_relative_to(config.RUNS_DIR.resolve()) or not run_dir.is_dir():
        return False
    for name in ("result.json", "partial.json"):
        p = run_dir / name
        if p.is_file():
            try:
                return _is_web_owned_meta(json.loads(p.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                return False
    return False


def load(run_id: str) -> dict:
    return refresh_downloads(_load_raw(run_id))


def load_web(run_id: str) -> dict:
    """网页端专用读取：拒绝读取外部 API 租户或评测运行产物。"""
    if not is_web_run(run_id):
        raise FileNotFoundError("找不到该次检索")
    r = load(run_id)
    if not _is_web_owned_meta(r):
        raise FileNotFoundError("找不到该次检索")
    return r


def find_videos(result: dict, urls: list[str]) -> list[dict]:
    exact, canon = {}, {}
    for g in result.get("groups", []):
        for v in g.get("videos", []):
            exact.setdefault(v["url"], v)
            canon.setdefault(canonical(v["url"]), v)
    out, seen = [], set()
    for u in urls:
        v = exact.get(u) or canon.get(canonical(u))
        if v and v["url"] not in seen:
            seen.add(v["url"])
            out.append(v)
    return out
