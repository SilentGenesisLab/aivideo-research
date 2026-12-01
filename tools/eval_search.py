"""D1 搜索质量评测、人工盲评、推荐理由核验与基线对比工具。

支持 6 种模式：
  1. --from-runs <dir_or_json...>   离线零费用分析历史 runs/*/result.json（支持固定用例匹配与业务即席检索稳定 case_id；
                                    历史运行缺少模型/Prompt 记录时严格标为 unknown，绝不拿当前环境配置冒名顶替）
  2. --live [--repeats 2] [--fresh] 真跑固定评测集：独立结果目录（默认 runs/_eval/）、异常隔离 + 增量落盘、YouTube 配额保护；
                                    repeats>=2 默认自动开启 --fresh 防止命中同源磁盘缓存造成伪重复
  3. --live --dry-run               预估 LLM 次数与 YouTube Data API 配额消耗（每次搜索 101 单位），不发起真实请求
  4. --compare <base.json> <new.json>  按 (用例ID, depth) 配对对比，优先输出实际差值、逐用例差值、用例胜率与经验波动带（非严格显著性检验）
  5. --export-review / --score-review  导出隐藏 AI 分数/推荐理由/排名的三维盲评 CSV + 独立关联侧车 .meta.json，
                                       按 (case_id, dim, dim_def_sig, intent_sha, canonical_url) 隔离复用人工标注（防跨维度、防维度定义变更或简报变更串用）
  6. --export-rationale / --score-rationale  独立于三维盲评的推荐理由证据核验（pass / fail / unverified 三态），
                                             严格绑定具体 run_id、出现位置与推荐理由文本，绝不跨轮次盲目复用

退出码约定：
  - 0：全部执行成功
  - 1：没有可执行用例、存在失败轮次（failed_runs 非空）或运行中写盘失败
  - 2：参数错误（未知用例/渠道/核验状态）、缺少或篡改必需评测图、--eval-dir 指向生产目录、输出路径不可写或 YouTube 配额预检超限

注意语言识别口径：
  - 日文检测同时拼接 title + channel + description[:80] 以识别汉字标题里的假名线索，排除「・」「ー」避免误判中文；
  - 拉丁字母启发式仅近似英文（可能包含法/西/德语等拉丁语系），请与 platform_region_mix 联合解读。
"""
import argparse
import csv
import hashlib
import json
import math
import random
import re
import subprocess
import sys
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from refsearch import analyze, config, pipeline, player, rank, searchers, stats  # noqa: E402

DEFAULT_DATASET = ROOT / "tests" / "eval_dataset.json"
DEFAULT_LABELS_STORE = ROOT / "tests" / "eval_labels.csv"
YT_UNITS_PER_SEARCH = 101  # search.list (100) + videos.list (1)

CN_PLATFORMS = frozenset({
    "Bilibili", "抖音", "优酷", "腾讯视频", "爱奇艺", "AcFun",
    "数英", "新片场", "西瓜视频", "微博", "搜狐视频",
    "快手", "小红书", "好看视频", "梨视频", "芒果TV", "美拍", "秒拍", "凤凰视频", "知乎", "百度视频",
})
CN_DOMAINS = (
    "bilibili.com", "douyin.com", "youku.com", "qq.com", "iqiyi.com", "acfun.cn",
    "digitaling.com", "xinpianchang.com", "ixigua.com", "weibo.com", "sohu.com",
    "kuaishou.com", "xiaohongshu.com", "haokan.baidu.com", "baidu.com", "pearvideo.com",
    "mgtv.com", "meipai.com", "miaopai.com", "ifeng.com", "zhihu.com", "tudou.com",
    "163.com", "sina.com.cn", "56.com", "cctv.com", "le.com", "pptv.com",
)
INTL_PLATFORMS = frozenset({
    "YouTube", "Dailymotion", "Vimeo", "iSpot.tv", "Ads of the World",
    "Adweek", "CulturePub", "Google广告透明度", "Meta 广告库", "TikTok",
    "The Drum", "AdForum", "LBB", "shots", "Super Bowl Ads", "Best Ads on TV",
})
INTL_DOMAINS = (
    "youtube.com", "youtu.be", "dailymotion.com", "vimeo.com", "ispot.tv",
    "adsoftheworld.com", "adweek.com", "culturepub.fr", "tiktok.com",
    "instagram.com", "facebook.com", "fb.watch", "twitter.com", "x.com",
    "reddit.com", "linkedin.com", "twitch.tv", "behance.net", "dribbble.com",
    "thedrum.com", "adforum.com", "lbbonline.com", "shots.net",
)

# 仅匹配真实平假名/片假名字母，显式排除中点「・」(U+30FB) 与长音符「ー」(U+30FC)
_RE_KANA = re.compile(r"[\u3041-\u3096\u30a1-\u30fa\u31f0-\u31ff]")
# 包含完整音节、字母以及韩文兼容字母区 U+3130-U+318F
_RE_HANGUL = re.compile(r"[\uac00-\ud7af\u1100-\u11ff\u3130-\u318f]")
_RE_HAN = re.compile(r"[\u4e00-\u9fff]")
_RE_LATIN = re.compile(r"[A-Za-z]")
_RE_THAI = re.compile(r"[\u0e00-\u0e7f]")
_RE_ARABIC = re.compile(r"[\u0600-\u06ff]")
_RE_CYRILLIC = re.compile(r"[\u0400-\u04ff]")
_RE_PUNCT = re.compile(r"[^\w\u4e00-\u9fff\u3041-\u3096\u30a1-\u30fa\uac00-\ud7af]+", re.U)
_RE_SLUG_CLEAN = re.compile(r"[^\w\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]+", re.U)

# 原样保留 16 项核心指标契约，确保历史计分卡与测试完全兼容
CORE_METRICS = (
    ("total_seconds", "总耗时(s)", False),
    ("raw", "原始召回", True),
    ("kept", "保留条数", True),
    ("target_fill_rate", "目标达成率", True),
    ("avg_score", "AI均值分(非降级)", True),
    ("high_score_rate", "高分率(≥7,非降级)", True),
    ("ad_rate", "广告正片率", True),
    ("rank_fallback_rate", "降级占比", False),
    ("embeddable_rate", "可内嵌播放率", True),
    ("unique_platforms", "覆盖平台数", True),
    ("top1_platform_share", "Top1平台占比", False),
    ("near_dup_title_rate", "标题近重复率", False),
    ("lang_match_rate", "目标语种命中率", True),
    ("primary_lang_match_rate", "主语种命中率", True),
    ("market_platform_fit", "目标市场平台契合度", True),
    ("error_count", "异常数", False),
)
DIAGNOSTIC_METRICS = (
    ("dim_coverage_rate", "有效维度覆盖率", True),
    ("effective_high_score_yield", "目标折算高分产出率", True),
    ("non_text_only_rate", "非纯图文案例占比", True),
    ("duration_coverage", "时长元数据覆盖率", True),
    ("views_coverage", "播放量元数据覆盖率", True),
)
LLM_SELF_SCORE_METRICS = frozenset({"avg_score", "high_score_rate", "ad_rate", "effective_high_score_yield"})

# 三维盲评 CSV 字段：严禁包含 AI 分数、推荐理由、是否降级与原始排名；末尾保持 relevant(-3)、human_is_ad(-2)、creative_ref(-1)
BLIND_REVIEW_FIELDS = [
    "review_id", "case_id", "dim", "dim_name", "dim_def_sig", "intent_sha",
    "target_market", "platform", "url", "title", "channel", "note",
    "relevant", "human_is_ad", "creative_ref",
]
LABEL_STORE_FIELDS = [
    "case_id", "dim", "dim_def_sig", "intent_sha", "canonical_url",
    "url", "platform", "title", "relevant", "human_is_ad", "creative_ref", "note", "updated_at",
]
# 独立于盲评的推荐理由证据核验表字段（绑定具体 run_id、occurrence_id 与当次生成的推荐理由文本）
RATIONALE_AUDIT_FIELDS = [
    "rationale_id", "run_id", "occurrence_id", "case_id", "dim", "dim_name", "dim_rank",
    "platform", "url", "title", "channel", "ai_reference", "ai_reason",
    "audit_status", "audit_note",
]


def detect_lang(title: str, channel: str = "", description: str = "") -> str:
    """基于标题 + 频道 + 简介前 80 字的 Unicode 字符集做轻量语种识别（拉丁字母仅近似英文）。"""
    text = f"{title or ''} {channel or ''} {(description or '')[:80]}".strip()
    if not text:
        return "other"
    if len(_RE_KANA.findall(text)) >= 2:
        return "ja"
    if len(_RE_HANGUL.findall(text)) >= 2:
        return "ko"
    if len(_RE_THAI.findall(text)) >= 3:
        return "th"
    if len(_RE_ARABIC.findall(text)) >= 3:
        return "ar"
    if len(_RE_CYRILLIC.findall(text)) >= 3:
        return "ru"
    han_n = len(_RE_HAN.findall(text))
    lat_n = len(_RE_LATIN.findall(text))
    if han_n >= 2 and (han_n >= lat_n * 0.25 or han_n >= 4):
        return "zh"
    if lat_n >= 3:
        return "en"
    return "other"


def platform_region(platform: str) -> str:
    """按平台显示名或 web_cn/web_intl 返回的域名识别国内/海外归属。"""
    if platform in CN_PLATFORMS:
        return "cn"
    if platform in INTL_PLATFORMS:
        return "intl"
    p = (platform or "").strip().lower()
    if not p:
        return "other"
    if any(p == d or p.endswith("." + d) for d in CN_DOMAINS) or p.endswith(".cn"):
        return "cn"
    if any(p == d or p.endswith("." + d) for d in INTL_DOMAINS):
        return "intl"
    return "other"


def _norm_title(title: str) -> str:
    return _RE_PUNCT.sub("", (title or "").lower())


def _near_dup_rate(titles: list[str]) -> float:
    """检测重复/近重复标题占比（规范化完全相同或字符 2-gram Jaccard >= 0.80）。"""
    if len(titles) <= 1:
        return 0.0
    norms = [_norm_title(t) for t in titles]
    grams = [
        {s[i:i + 2] for i in range(len(s) - 1)} if len(s) >= 2 else ({s} if s else set())
        for s in norms
    ]
    dup_count = 0
    for i in range(1, len(norms)):
        ni, gi = norms[i], grams[i]
        if not ni:
            continue
        for j in range(i):
            nj, gj = norms[j], grams[j]
            if not nj:
                continue
            if ni == nj:
                dup_count += 1
                break
            if gi and gj:
                inter = len(gi & gj)
                union = len(gi | gj)
                if union and (inter / union) >= 0.80:
                    dup_count += 1
                    break
    return round(dup_count / len(titles), 4)


def _sha12(*parts: str) -> str:
    h = hashlib.sha1()
    for p in parts:
        h.update((p or "").encode("utf-8"))
        h.update(b"\x00")
    return h.hexdigest()[:12]


def _file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _filters_signature(filters_obj: dict | None) -> str:
    """提取非默认筛选条件指纹；默认空筛选统一返回空串，确保无筛选用例在线与离线口径一致。"""
    if not isinstance(filters_obj, dict):
        return ""
    types = sorted(str(x).strip() for x in (filters_obj.get("types") or []) if str(x).strip())
    kw = sorted(str(x).strip().lower() for x in (filters_obj.get("keywords") or []) if str(x).strip())
    must = sorted(str(x).strip().lower() for x in (filters_obj.get("must") or []) if str(x).strip())
    exc = sorted(str(x).strip().lower() for x in (filters_obj.get("exclude") or []) if str(x).strip())
    min_d = int(filters_obj.get("min_duration") or 0)
    max_d = int(filters_obj.get("max_duration") or 0)
    active_min = min_d if min_d not in (0, 5) else 0
    active_max = max_d if max_d not in (0, 300) else 0
    ad_only = bool(filters_obj.get("ad_only"))
    tmode = str(filters_obj.get("type_mode") or "prefer") if types else ""
    if not (types or kw or must or exc or active_min or active_max or ad_only):
        return ""
    payload = {
        "types": types, "type_mode": tmode, "keywords": kw, "must": must,
        "exclude": exc, "min_duration": active_min, "max_duration": active_max, "ad_only": ad_only,
    }
    return _sha12(json.dumps(payload, sort_keys=True, ensure_ascii=False))


def _derive_case_id(result: dict, case: dict | None = None, result_path: str | Path | None = None) -> str:
    """确定性生成跨轮次稳定的 case_id：
    1. 优先取匹配到的固定评测集 case['id'] 或显式 eval_case_id；
    2. 未匹配固定评测集的真实业务检索：文字模式按 (query_type, 规范化 query) 生成稳定 ID（如 adhoc_product_徕芬高速吹风机_xxxxxxxx），
       图片模式按图片文件 SHA-256 生成 adhoc_image_<sha12>，确保业务案例复跑后可精确配对对比并复用人工标注；
    3. 仅当合成测试对象既无 query 又无可用图片文件时，兜底回退 run_id。
    """
    if case and case.get("id"):
        return str(case["id"]).strip()
    if (result.get("eval_case_id") or "").strip():
        return str(result["eval_case_id"]).strip()

    q = (result.get("query") or "").strip()
    if q:
        q_norm = re.sub(r"\s+", " ", q.lower())
        qtype = (result.get("query_type") or "product").strip().lower()
        slug = _RE_SLUG_CLEAN.sub("_", q_norm).strip("_")[:24] or "query"
        return f"adhoc_{qtype}_{slug}_{_sha12('adhoc_text', qtype, q_norm)[:8]}"

    img_rel = (result.get("image") or "").strip()
    if img_rel:
        img_sha = str(result.get("image_sha256") or "").strip().lower()
        if not img_sha and result_path:
            cand_img = Path(result_path).resolve().parent / img_rel
            if cand_img.is_file():
                img_sha = _file_sha256(cand_img)
        if img_sha:
            return f"adhoc_image_{img_sha[:12]}"

    return str(result.get("run_id") or "unknown")


def _compute_intent_sha(result: dict, case: dict | None = None, result_path: str | Path | None = None) -> str:
    """计算用例检索需求指纹（覆盖模态、检索词/图片内容哈希、query_type、brief、目标市场及筛选条件）。"""
    case = case or {}
    has_img = result.get("image") is not None or case.get("mode") == "image"
    mode = "image" if has_img and not (result.get("query") or "").strip() else "text"
    if mode == "image":
        img_sha = ""
        if result_path and result.get("image"):
            cand_img = Path(result_path).resolve().parent / str(result["image"])
            if cand_img.is_file():
                img_sha = _file_sha256(cand_img)
        if not img_sha and case.get("image_sha256"):
            img_sha = str(case["image_sha256"]).strip().lower()
        if not img_sha and case.get("image"):
            ds_img = ROOT / str(case["image"])
            if ds_img.is_file():
                img_sha = _file_sha256(ds_img)
            else:
                img_sha = str(case["image"]).strip()
        anchor = img_sha or str(result.get("image") or "")
        qtype = "image"
    else:
        anchor = ((result.get("query") if result.get("query") is not None else case.get("query")) or "").strip().lower()
        qtype = ((result.get("query_type") if result.get("query_type") is not None else case.get("query_type"))
                 or "product").strip().lower()
    brief = (result["brief"] if "brief" in result and result["brief"] is not None else case.get("brief")) or ""
    market = (case.get("target_market") or result.get("target_market") or "").strip().upper()
    flt_sig = _filters_signature(result.get("filters") if "filters" in result else case.get("filters"))
    return _sha12(mode, anchor, qtype, str(brief).strip(), market, flt_sig)


def _dim_role_prefix(dim_key: str, dim_name: str) -> str:
    """提取推荐维度的语义角色前缀，屏蔽同定义下 LLM 动态拼接的具体产品线/竞品枚举后缀，同时捕捉角色定义变更。

    例如：
      - '产品线：小罐装超即溶咖啡' 与 '产品线：冷萃咖啡液' -> 角色同为 '产品线'；
      - 若 Phase 2A.1 将 key='category' 的角色从 '产品线：...' 调整为 '同品类' 或 '场景痛点'，角色前缀即改变；
      - '类型定向：TVC 广告' 保留完整定向类型描述，避免切换目标类型后串用标注。
    """
    dk = (dim_key or "").strip().lower()
    dn = re.sub(r"\s+", " ", (dim_name or "").strip())
    if not dn:
        return dk
    if dk == "type":
        return dn.lower()
    prefix = re.split(r"[：:]", dn, maxsplit=1)[0].strip().lower()
    return prefix or dk


def _compute_dim_def_sig(dim_key: str, dim_name: str, group_obj: dict | None = None,
                         run_dim_schema: str = "", has_own_entity_dim: bool | None = None) -> str:
    """计算推荐维度定义签名（融合维度 key、维度角色定义前缀、同品类是否与本品分流、显式维度元信息及 Schema 版本）。

    当 Phase 2A.1 调整推荐维度定义（如图片模式新增 product 使 category 从含本品变为排他同品类、brand 角色由“品牌官方”改为“本品牌”、
    competitor 改为“代表品牌”、或 --live / --dim-schema 更新拆词提示词）时，dim_def_sig 自动改变，阻断旧标注错误复用。
    """
    dk = (dim_key or "").strip().lower() or "default"
    role_p = _dim_role_prefix(dk, dim_name)
    g = group_obj or {}
    meta_parts = [
        f"{k}={g[k]}" for k in ("role", "dim_version", "schema_version", "definition", "ad_only")
        if g.get(k) not in (None, "")
    ]
    if dk == "category" and has_own_entity_dim is not None:
        meta_parts.append(f"own_split={int(bool(has_own_entity_dim))}")
    explicit_meta = "|".join(meta_parts)
    schema_tag = (run_dim_schema or "").strip() or "unversioned"
    return _sha12(dk, role_p, explicit_meta, schema_tag)


def _extract_run_dim_schema(result: dict, override_schema: str = "") -> str:
    if (override_schema or "").strip():
        return override_schema.strip()
    if (result.get("dim_schema") or "").strip():
        return str(result["dim_schema"]).strip()
    ep = result.get("eval_provenance") or result.get("provenance") or {}
    if isinstance(ep, dict) and (ep.get("dim_defs_sha") or "").strip() not in ("", "unknown", "mixed"):
        return str(ep["dim_defs_sha"]).strip()
    return ""


def _review_id_of(case_id: str, dim_key: str, dim_def_sig: str, intent_sha: str, canonical_url: str) -> str:
    return _sha12(case_id, dim_key, dim_def_sig, intent_sha, canonical_url)


def _rationale_id_of(run_id: str, occurrence_id: str, canonical_url: str, ai_reference: str, ai_reason: str) -> str:
    return _sha12(run_id, occurrence_id, canonical_url, (ai_reference or "").strip(), (ai_reason or "").strip())


def _dataset_meta(dataset_path: str | Path | None, cases: list[dict] | None) -> tuple[str | None, str | None, list[str] | None]:
    ds_ver, ds_sha = None, None
    if dataset_path and Path(dataset_path).is_file():
        try:
            raw_bytes = Path(dataset_path).read_bytes()
            ds_sha = hashlib.sha1(raw_bytes).hexdigest()[:12]
            ds_obj = json.loads(raw_bytes.decode("utf-8"))
            ds_ver = ds_obj.get("version")
        except (OSError, ValueError):
            pass
    exec_case_ids = sorted({str(c["id"]) for c in (cases or []) if isinstance(c, dict) and c.get("id")})
    return ds_ver, ds_sha, (exec_case_ids or None)


def collect_provenance(dataset_path: str | Path | None = None, cases: list[dict] | None = None) -> dict:
    """采集当前进程在线运行（--live）的真实环境模型与提示词版本信息。"""
    commit = ""
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            commit = r.stdout.strip()
    except Exception:
        pass
    ds_ver, ds_sha, exec_case_ids = _dataset_meta(dataset_path, cases)
    return {
        "source": "live_runtime",
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "git_commit": commit or "unknown",
        "vision_model": config.VISION_MODEL or "unknown",
        "text_model": config.TEXT_MODEL or "unknown",
        "analyze_prompt_sha": _sha12(
            analyze.SYSTEM, analyze.PROMPT, analyze.BRAND_PROMPT,
            analyze.PRODUCT_PROMPT, analyze.TEXT_OUTPUT,
        ),
        "dim_defs_sha": _sha12(analyze.PROMPT, analyze.BRAND_PROMPT, analyze.PRODUCT_PROMPT),
        "rank_prompt_sha": _sha12(rank.SYSTEM, rank.PROMPT),
        "dataset_version": ds_ver,
        "dataset_sha": ds_sha,
        "executed_cases": exec_case_ids,
    }


def collect_offline_provenance(results: list[tuple[Path, dict]],
                               dataset_path: str | Path | None = None,
                               cases: list[dict] | None = None) -> dict:
    """从历史 result.json 提取其自带的运行版本记录；缺失字段严格标为 'unknown'，绝不用当前环境配置冒名顶替。"""
    ds_ver, ds_sha, exec_case_ids = _dataset_meta(dataset_path, cases)
    tracked_keys = ("git_commit", "vision_model", "text_model", "analyze_prompt_sha", "dim_defs_sha", "rank_prompt_sha")
    resolved: dict[str, object] = {
        "source": "offline_artifacts",
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "dataset_version": ds_ver,
        "dataset_sha": ds_sha,
        "executed_cases": exec_case_ids,
    }
    observed_details: dict[str, list[str]] = {}
    for k in tracked_keys:
        vals: list[str] = []
        missing = False
        for _, res in results:
            emb = res.get("eval_provenance") or res.get("provenance")
            v = str(emb.get(k) or "").strip() if isinstance(emb, dict) else ""
            if not v or v == "unknown":
                missing = True
            else:
                vals.append(v)
        uniq = sorted(set(vals))
        if not uniq:
            resolved[k] = "unknown"
        elif missing or len(uniq) > 1:
            resolved[k] = "mixed" if len(uniq) > 1 else "unknown"
            observed_details[k] = uniq + (["unknown"] if missing else [])
        else:
            resolved[k] = uniq[0]
    if observed_details:
        resolved["observed_variants"] = observed_details
    return resolved


def _compact_videos(result: dict, dim_schema: str = "") -> list[dict]:
    """提取单轮推荐视频列表，并准确记录维度 key、维度定义签名、维度内排位 dim_rank 与全局排位 global_rank。"""
    groups = result.get("groups") or []
    eff_schema = _extract_run_dim_schema(result, override_schema=dim_schema)
    all_dim_keys = {
        str(d.get("key") or "").strip().lower()
        for d in (*(groups), *((result.get("analysis") or {}).get("dimensions") or []))
        if isinstance(d, dict)
    }
    has_own_entity = bool(all_dim_keys & {"product", "brand"})
    flat: list[dict] = []
    display_pos = 0
    for g_idx, g in enumerate(groups):
        dim_key = str(g.get("key") or g.get("name") or f"dim_{g_idx}").strip()
        dim_name = str(g.get("name") or dim_key).strip()
        d_sig = _compute_dim_def_sig(
            dim_key, dim_name, group_obj=g, run_dim_schema=eff_schema,
            has_own_entity_dim=has_own_entity,
        )
        for d_idx, v in enumerate(g.get("videos") or [], start=1):
            display_pos += 1
            raw_url = v.get("url") or ""
            c_url = searchers.canonical(raw_url) or raw_url
            flat.append({
                "platform": v.get("platform"),
                "url": raw_url,
                "canonical_url": c_url,
                "title": v.get("title"),
                "channel": v.get("channel"),
                "score": v.get("score"),
                "rank_fallback": bool(v.get("rank_fallback")),
                "is_ad": v.get("is_ad"),
                "vtype": v.get("vtype"),
                "reason": v.get("reason"),
                "reference": v.get("reference"),
                "description": v.get("description"),
                "dim_key": dim_key,
                "_dim": dim_name,
                "dim_def_sig": d_sig,
                "dim_rank": d_idx,
                "display_pos": display_pos,
                "_g_idx": g_idx,
            })
    ranked_order = sorted(
        range(len(flat)),
        key=lambda idx: (
            0 if flat[idx]["rank_fallback"] else 1,
            float(flat[idx]["score"]) if (not flat[idx]["rank_fallback"] and flat[idx]["score"] is not None) else -1.0,
            -flat[idx]["_g_idx"],
            -flat[idx]["dim_rank"],
        ),
        reverse=True,
    )
    for g_rank, idx in enumerate(ranked_order, start=1):
        flat[idx]["global_rank"] = g_rank
    for item in flat:
        item.pop("_g_idx", None)
    return flat


def _ensure_video_ranks(vids: list[dict], run_dim_schema: str = "", force_schema: bool = False) -> list[dict]:
    """兼容旧版计分卡中缺少 dim_key / dim_def_sig / dim_rank / global_rank 的紧凑视频列表。"""
    if not vids:
        return []
    has_own_entity = any(
        str(x.get("dim_key") or x.get("dim") or x.get("_dim") or "").strip().lower() in ("product", "brand")
        for x in vids
    )
    dim_counters: dict[str, int] = {}
    dim_order: dict[str, int] = {}
    enriched: list[dict] = []
    for pos, raw_v in enumerate(vids, start=1):
        v = dict(raw_v)
        dk = str(v.get("dim_key") or v.get("dim") or v.get("_dim") or "default").strip()
        dn = str(v.get("_dim") or v.get("dim") or dk).strip()
        g_idx = dim_order.setdefault(dk, len(dim_order))
        dim_counters[dk] = dim_counters.get(dk, 0) + 1
        d_rank = int(v.get("dim_rank") or dim_counters[dk])
        raw_url = v.get("url") or ""
        c_url = v.get("canonical_url") or searchers.canonical(raw_url) or raw_url
        d_sig = str(v.get("dim_def_sig") or "").strip()
        if not d_sig or force_schema:
            d_sig = _compute_dim_def_sig(
                dk, dn, run_dim_schema=run_dim_schema, has_own_entity_dim=has_own_entity,
            )
        v.update({
            "dim_key": dk,
            "_dim": dn,
            "dim_def_sig": d_sig,
            "dim_rank": d_rank,
            "display_pos": int(v.get("display_pos") or pos),
            "canonical_url": c_url,
            "_g_idx": g_idx,
        })
        enriched.append(v)
    if any(not x.get("global_rank") for x in enriched):
        order = sorted(
            range(len(enriched)),
            key=lambda idx: (
                0 if enriched[idx].get("rank_fallback") else 1,
                float(enriched[idx]["score"])
                if (not enriched[idx].get("rank_fallback") and enriched[idx]["score"] is not None) else -1.0,
                -enriched[idx]["_g_idx"],
                -enriched[idx]["dim_rank"],
            ),
            reverse=True,
        )
        for g_rank, idx in enumerate(order, start=1):
            enriched[idx]["global_rank"] = g_rank
    for item in enriched:
        item.pop("_g_idx", None)
    return enriched


def _yt_backend_summary(by_source: dict) -> dict:
    yt = (by_source or {}).get("youtube") or {}
    bks = dict(yt.get("backends") or {})
    api_n = int(bks.get("api") or 0)
    ytdlp_n = int(bks.get("ytdlp") or 0)
    fb_n = int(yt.get("api_fallbacks") or 0)
    return {
        "api": api_n, "ytdlp": ytdlp_n, "cache": int(bks.get("cache") or 0),
        "api_fallbacks": fb_n, "mixed": bool(api_n > 0 and ytdlp_n > 0),
    }


def score_result(result: dict, case: dict | None = None, result_path: str | None = None,
                 dim_schema: str = "") -> dict:
    """从单份 result.json 计算完整质量指标（AI 自评分严格排除 rank_fallback 条目）。"""
    case = case or {}
    st = result.get("stats") or {}
    groups = result.get("groups") or []
    vids = [v for g in groups for v in (g.get("videos") or [])]
    n = len(vids)
    non_fb = [v for v in vids if not v.get("rank_fallback") and v.get("score") is not None]
    fb_n = n - len(non_fb)

    scores = [float(v["score"]) for v in non_fb]
    high_n = sum(1 for s in scores if s >= 7)
    avg_score = round(sum(scores) / len(scores), 3) if scores else None
    high_score_rate = round(high_n / len(scores), 4) if scores else None
    ad_rate = round(sum(1 for v in non_fb if v.get("is_ad")) / len(non_fb), 4) if non_fb else None
    fb_rate = round(fb_n / n, 4) if n else 0.0

    embeddable = sum(1 for v in vids if player.embed_url(searchers.canonical(v.get("url") or "")))
    dur_cov = round(sum(1 for v in vids if v.get("duration") is not None) / n, 4) if n else 0.0
    views_cov = round(sum(1 for v in vids if v.get("views") is not None) / n, 4) if n else 0.0
    non_text_only = sum(
        1 for v in vids
        if not (v.get("platform") == "数英" and (v.get("description") or "").strip() == "图文案例")
    )
    non_text_only_rate = round(non_text_only / n, 4) if n else 0.0

    pf_counts = Counter(v.get("platform") or "unknown" for v in vids)
    top1_share = round(pf_counts.most_common(1)[0][1] / n, 4) if n else 0.0

    reg_counts = Counter(platform_region(v.get("platform") or "") for v in vids)
    cn_share = round(reg_counts.get("cn", 0) / n, 4) if n else 0.0
    intl_share = round(reg_counts.get("intl", 0) / n, 4) if n else 0.0
    market = (case.get("target_market") or "").upper()
    market_fit = None
    if market and n:
        market_fit = cn_share if market == "CN" else intl_share

    target_langs = [x.lower() for x in (case.get("target_languages") or [])]
    lang_counts = Counter(detect_lang(v.get("title", ""), v.get("channel", ""), v.get("description", ""))
                          for v in vids)
    lang_match = None
    primary_lang_match = None
    if target_langs and n:
        lang_match = round(sum(lang_counts.get(lg, 0) for lg in target_langs) / n, 4)
        primary_lang_match = round(lang_counts.get(target_langs[0], 0) / n, 4)

    target = st.get("target") or (result.get("options") or {}).get("target_count")
    target_fill = round(n / target, 4) if target else None
    effective_high_yield = round(high_n / target, 4) if target else None

    total_dims = len(groups) or len((result.get("analysis") or {}).get("dimensions") or [])
    filled_dims = sum(1 for g in groups if g.get("videos"))
    dim_cov = round(filled_dims / total_dims, 4) if total_dims else None

    by_source = st.get("by_source") or {}
    depth = ((result.get("options") or {}).get("depth") or "").strip().lower() or None
    cid = _derive_case_id(result, case, result_path=result_path)
    intent_sha = _compute_intent_sha(result, case, result_path=result_path)
    flt_sig = _filters_signature(result.get("filters") if "filters" in result else case.get("filters"))
    eff_schema = _extract_run_dim_schema(result, override_schema=dim_schema)
    cache_hits = sum(int((s or {}).get("cache_hits") or 0) for s in by_source.values())

    out = {
        "run_id": result.get("run_id", ""),
        "case_id": cid,
        "matched_dataset_case": bool(case.get("id")),
        "mode": case.get("mode") or ("image" if result.get("image") else "text"),
        "dim_schema": eff_schema or None,
        "intent_sha": intent_sha,
        "brief": (result["brief"] if "brief" in result and result["brief"] is not None else case.get("brief")) or "",
        "filters_sha": flt_sig or None,
        "depth": depth,
        "target_market": market or None,
        "target_languages": target_langs,
        "total_seconds": float(st.get("seconds") or 0.0),
        "stage_seconds": st.get("stage_seconds") or {},
        "raw": int(st.get("raw") or 0),
        "eligible": int(st.get("eligible") or 0),
        "kept": n,
        "target": target,
        "target_fill_rate": target_fill,
        "avg_score": avg_score,
        "high_score_rate": high_score_rate,
        "effective_high_score_yield": effective_high_yield,
        "ad_rate": ad_rate,
        "rank_fallback_count": fb_n,
        "rank_fallback_rate": fb_rate,
        "dim_coverage_rate": dim_cov,
        "embeddable_rate": round(embeddable / n, 4) if n else 0.0,
        "non_text_only_rate": non_text_only_rate,
        "duration_coverage": dur_cov,
        "views_coverage": views_cov,
        "unique_platforms": len(pf_counts),
        "top1_platform_share": top1_share,
        "near_dup_title_rate": _near_dup_rate([v.get("title", "") for v in vids]),
        "lang_distribution": dict(lang_counts),
        "lang_match_rate": lang_match,
        "primary_lang_match_rate": primary_lang_match,
        "platform_region_mix": {"cn_share": cn_share, "intl_share": intl_share},
        "market_platform_fit": market_fit,
        "error_count": len(result.get("errors") or []),
        "cache_hits": cache_hits,
        "youtube_backends": _yt_backend_summary(by_source),
        "by_source": by_source,
        "videos": _compact_videos(result, dim_schema=eff_schema),
    }
    if result_path:
        out["result_path"] = str(result_path)
    return out


def _sample_stats(values: list[float]) -> dict | None:
    """单用例多轮样本统计：使用 ddof=1 样本标准差；仅 1 轮时 std=None（无波动估计）。"""
    if not values:
        return None
    n = len(values)
    mean = sum(values) / n
    if n > 1:
        var = sum((x - mean) ** 2 for x in values) / (n - 1)
        std = round(math.sqrt(var), 4)
    else:
        std = None
    return {
        "mean": round(mean, 4),
        "std": std,
        "min": round(min(values), 4),
        "max": round(max(values), 4),
        "n": n,
    }


def _aggregate_metric_group(runs: list[dict], case_summary: dict, metric_defs: tuple, field_key: str) -> dict:
    out = {}
    for key, _, _ in metric_defs:
        case_means = []
        within_vars = []
        all_vals = []
        for cs in case_summary.values():
            m = cs[field_key].get(key)
            if not m:
                continue
            case_means.append(m["mean"])
            if m["std"] is not None:
                within_vars.append(m["std"] ** 2)
        for r in runs:
            if r.get(key) is not None:
                all_vals.append(float(r[key]))
        if not case_means:
            out[key] = None
            continue
        mean = sum(case_means) / len(case_means)
        within_std = round(math.sqrt(sum(within_vars) / len(within_vars)), 4) if within_vars else None
        out[key] = {
            "mean": round(mean, 4),
            "within_std": within_std,
            "std": within_std,
            "min": round(min(all_vals), 4),
            "max": round(max(all_vals), 4),
            "n": len(all_vals),
            "cases_n": len(case_means),
            "repeated_cases_n": len(within_vars),
        }
    return out


def aggregate_scores(runs: list[dict]) -> dict:
    """按 (case_id, depth) 分组求均值与组内样本标准差（ddof=1），再汇总跨用例均值与合并均方根波动（within_std）。"""
    by_pair: dict[tuple[str, str], list[dict]] = {}
    depths_by_cid: dict[str, set[str]] = {}
    for r in runs:
        cid = r.get("case_id") or r.get("run_id") or "unknown"
        dep = (r.get("depth") or "").strip().lower()
        by_pair.setdefault((cid, dep), []).append(r)
        depths_by_cid.setdefault(cid, set()).add(dep)

    case_summary = {}
    for (cid, dep), cruns in by_pair.items():
        key_name = f"{cid}@{dep}" if (dep and len(depths_by_cid[cid]) > 1) else cid
        case_summary[key_name] = {
            "case_id": cid,
            "depth": dep or None,
            "runs": len(cruns),
            "mode": cruns[0].get("mode"),
            "intent_shas": sorted({str(r.get("intent_sha")) for r in cruns if r.get("intent_sha")}),
            "targets": sorted({int(r["target"]) for r in cruns if r.get("target") is not None}),
            "filters_shas": sorted({str(r["filters_sha"]) for r in cruns if r.get("filters_sha")}),
            "cache_hits": sum(int(r.get("cache_hits") or 0) for r in cruns),
            "target_market": cruns[0].get("target_market"),
            "target_languages": cruns[0].get("target_languages"),
            "metrics": {
                k: _sample_stats([float(r[k]) for r in cruns if r.get(k) is not None])
                for k, _, _ in CORE_METRICS
            },
            "diagnostics": {
                k: _sample_stats([float(r[k]) for r in cruns if r.get(k) is not None])
                for k, _, _ in DIAGNOSTIC_METRICS
            },
        }

    metrics = _aggregate_metric_group(runs, case_summary, CORE_METRICS, "metrics")
    diagnostics = _aggregate_metric_group(runs, case_summary, DIAGNOSTIC_METRICS, "diagnostics")

    src_acc: dict[str, dict] = {}
    yt_bk = {"api": 0, "ytdlp": 0, "cache": 0, "api_fallbacks": 0}
    total_cache_hits = 0
    total_ok_tasks = 0
    for r in runs:
        yb = r.get("youtube_backends") or {}
        for k in yt_bk:
            yt_bk[k] += int(yb.get(k) or 0)
        for pf, s in (r.get("by_source") or {}).items():
            a = src_acc.setdefault(pf, {
                "tasks": 0, "ok_tasks": 0, "error_tasks": 0, "zero_tasks": 0,
                "skipped_tasks": 0, "cache_hits": 0, "raw": 0, "kept": 0,
                "unique_kept": 0, "weighted_ms_sum": 0, "weighted_exec_n": 0,
            })
            for k in ("tasks", "ok_tasks", "error_tasks", "zero_tasks",
                      "skipped_tasks", "cache_hits", "raw", "kept", "unique_kept"):
                a[k] += int(s.get(k) or 0)
            exec_this = int(s.get("ok_tasks") or 0) + int(s.get("error_tasks") or 0)
            if exec_this > 0 and s.get("avg_ms") is not None:
                a["weighted_ms_sum"] += int(s["avg_ms"]) * exec_this
                a["weighted_exec_n"] += exec_this
    by_source = {}
    for pf, a in src_acc.items():
        executed = a["ok_tasks"] + a["error_tasks"]
        ok = a["ok_tasks"]
        total_cache_hits += a["cache_hits"]
        total_ok_tasks += ok
        by_source[pf] = {
            "tasks": a["tasks"], "ok_tasks": ok, "error_tasks": a["error_tasks"],
            "zero_tasks": a["zero_tasks"], "skipped_tasks": a["skipped_tasks"],
            "cache_hits": a["cache_hits"], "raw": a["raw"], "kept": a["kept"],
            "unique_kept": a["unique_kept"],
            "error_rate": round(a["error_tasks"] / executed, 4) if executed else 0.0,
            "zero_rate": round(a["zero_tasks"] / ok, 4) if ok else 0.0,
            "cache_hit_rate": round(a["cache_hits"] / ok, 4) if ok else 0.0,
            "avg_ms": int(round(a["weighted_ms_sum"] / a["weighted_exec_n"])) if a["weighted_exec_n"] else 0,
        }
    yt_bk["mixed"] = bool(yt_bk["api"] > 0 and yt_bk["ytdlp"] > 0)
    repeated_with_cache = [
        lbl for lbl, cs in case_summary.items()
        if cs.get("runs", 0) >= 2 and (cs.get("cache_hits") or 0) > 0
    ]
    return {
        "run_count": len(runs),
        "metrics": metrics,
        "diagnostics": diagnostics,
        "by_case": case_summary,
        "by_source": by_source,
        "youtube_backends": yt_bk,
        "conditions": {
            "depths": sorted({str(r["depth"]) for r in runs if r.get("depth")}),
            "targets": sorted({int(r["target"]) for r in runs if r.get("target") is not None}),
            "filters_shas": sorted({str(r["filters_sha"]) for r in runs if r.get("filters_sha")}),
            "total_cache_hits": total_cache_hits,
            "cache_hit_rate": round(total_cache_hits / total_ok_tasks, 4) if total_ok_tasks else 0.0,
            "repeated_cases_with_cache_hits": repeated_with_cache,
        },
    }


def _eval_signal(delta: float | None, se: float | None, higher_better: bool, z: float = 2.0) -> tuple[str, float | None]:
    """按经验波动带 z*SE 做参考分级（非严格统计显著性检验）；缺波动或零方差返回 n/a。"""
    if delta is None:
        return "缺失", None
    if se is None:
        return "n/a(无波动估计)", None
    thresh = round(z * se, 4)
    if abs(delta) < 1e-6:
        return "=", thresh
    if se <= 1e-9:
        return "n/a(零方差)", 0.0
    if abs(delta) <= thresh:
        return "~波动内", thresh
    improved = (delta > 0) if higher_better else (delta < 0)
    return ("↑显著" if improved else "↓退化"), thresh


def _normalize_case_pairs(sc: dict) -> dict[tuple[str, str], dict]:
    """把计分卡的 aggregate.by_case 规范化为 (case_id, depth) -> entry，支持 --from-runs 与 --live 跨格式精确配对。"""
    raw = (sc.get("aggregate") or {}).get("by_case") or {}
    default_depth = (sc.get("depth") or "").strip().lower()
    out: dict[tuple[str, str], dict] = {}
    for k, entry in raw.items():
        if not isinstance(entry, dict):
            continue
        cid = entry.get("case_id") or k
        dep = (entry.get("depth") or default_depth or "").strip().lower()
        out[(cid, dep)] = entry
    return out


def _pair_label(pair: tuple[str, str], all_pairs: list[tuple[str, str]]) -> str:
    cid, dep = pair
    if dep and sum(1 for c, _ in all_pairs if c == cid) > 1:
        return f"{cid}@{dep}"
    return cid


def _extract_conditions(sc: dict) -> dict:
    agg = sc.get("aggregate") or {}
    cond = dict(agg.get("conditions") or {})
    by_src = agg.get("by_source") or {}
    if "total_cache_hits" not in cond:
        cond["total_cache_hits"] = sum(int((s or {}).get("cache_hits") or 0) for s in by_src.values())
    if "depths" not in cond:
        d = (sc.get("depth") or "").strip().lower()
        cond["depths"] = [d] if d else []
    if "targets" not in cond:
        t = sc.get("target_count")
        cond["targets"] = [int(t)] if t else []
    cond["fresh"] = sc.get("fresh")
    return cond


def _prov_known(val: object) -> bool:
    return bool(val) and str(val).strip() not in ("unknown", "mixed")


def _prov_unknown_tag(val: object) -> bool:
    return str(val or "").strip() in ("unknown", "mixed")


def compare_scorecards(base: dict, cand: dict, z: float = 2.0) -> dict:
    """按 (case_id, depth) 配对对比两份计分卡：
    - 优先输出实际配对均值差（delta）、逐用例差值（by_case_diff）、用例胜率（case_win_loss）及跨用例差值离散度（case_delta_std）；
    - 参考经验波动带采用保守包络 SE = max(within_se, paired_case_se)（不构成严格的统计假设检验）；
    - 严格区分已知版本变更与历史离线 unknown 版本信息，不将 unknown 当作相同版本放行。
    """
    bp = base.get("provenance") or {}
    cp = cand.get("provenance") or {}
    b_cond = _extract_conditions(base)
    c_cond = _extract_conditions(cand)
    warnings = []
    ai_score_comparable = True
    core_comparable = True

    if _prov_unknown_tag(bp.get("rank_prompt_sha")) or _prov_unknown_tag(cp.get("rank_prompt_sha")):
        ai_score_comparable = False
        warnings.append(
            f"重排提示词版本未知或混杂（基线 {bp.get('rank_prompt_sha')} vs 候选 {cp.get('rank_prompt_sha')}），"
            "无法确认 AI 自评分同口径，请以客观指标及人工标注为准"
        )
    elif _prov_known(bp.get("rank_prompt_sha")) and _prov_known(cp.get("rank_prompt_sha")) and bp["rank_prompt_sha"] != cp["rank_prompt_sha"]:
        ai_score_comparable = False
        warnings.append(f"重排提示词已变更（{bp['rank_prompt_sha']} → {cp['rank_prompt_sha']}），AI 自评分不可直接横向对比，请以客观指标及人工标注集为准")

    if _prov_unknown_tag(bp.get("analyze_prompt_sha")) or _prov_unknown_tag(cp.get("analyze_prompt_sha")):
        warnings.append(f"拆词提示词版本未知或混杂（基线 {bp.get('analyze_prompt_sha')} vs 候选 {cp.get('analyze_prompt_sha')}）")
    elif _prov_known(bp.get("analyze_prompt_sha")) and _prov_known(cp.get("analyze_prompt_sha")) and bp["analyze_prompt_sha"] != cp["analyze_prompt_sha"]:
        warnings.append(f"拆词提示词已变更（{bp['analyze_prompt_sha']} → {cp['analyze_prompt_sha']}）")

    if _prov_unknown_tag(bp.get("text_model")) or _prov_unknown_tag(cp.get("text_model")):
        ai_score_comparable = False
        warnings.append(f"文本模型版本未知或混杂（基线 {bp.get('text_model')} vs 候选 {cp.get('text_model')}），AI 自评分不可直接横向对比")
    elif _prov_known(bp.get("text_model")) and _prov_known(cp.get("text_model")) and bp["text_model"] != cp["text_model"]:
        ai_score_comparable = False
        warnings.append(f"文本模型已变更（{bp['text_model']} → {cp['text_model']}），AI 自评分口径可能变化")

    if _prov_unknown_tag(bp.get("vision_model")) or _prov_unknown_tag(cp.get("vision_model")):
        warnings.append(f"视觉模型版本未知或混杂（基线 {bp.get('vision_model')} vs 候选 {cp.get('vision_model')}）")
    elif _prov_known(bp.get("vision_model")) and _prov_known(cp.get("vision_model")) and bp["vision_model"] != cp["vision_model"]:
        warnings.append(f"视觉模型已变更（{bp['vision_model']} → {cp['vision_model']}）")

    if _prov_known(bp.get("dataset_sha")) and _prov_known(cp.get("dataset_sha")) and bp["dataset_sha"] != cp["dataset_sha"]:
        warnings.append(f"评测集文件指纹已变更（{bp['dataset_sha']} → {cp['dataset_sha']}），请核查用例简报或测试图是否改动")

    if base.get("depth") and cand.get("depth") and base["depth"] != cand["depth"]:
        core_comparable = False
        warnings.append(f"检索深度不一致（基线 {base['depth']} vs 候选 {cand['depth']}）")
    elif b_cond.get("depths") and c_cond.get("depths") and b_cond["depths"] != c_cond["depths"]:
        warnings.append(f"实际运行深度集合不一致（基线 {b_cond['depths']} vs 候选 {c_cond['depths']}）")

    if b_cond.get("targets") and c_cond.get("targets") and b_cond["targets"] != c_cond["targets"]:
        core_comparable = False
        warnings.append(f"目标保留条数 target_count 不一致（基线 {b_cond['targets']} vs 候选 {c_cond['targets']}）")
    if b_cond.get("filters_shas") != c_cond.get("filters_shas"):
        core_comparable = False
        warnings.append(f"附加筛选条件 filters 不一致（基线 {b_cond.get('filters_shas') or '无'} vs 候选 {c_cond.get('filters_shas') or '无'}）")
    if base.get("sources") and cand.get("sources") and sorted(base["sources"]) != sorted(cand["sources"]):
        core_comparable = False
        warnings.append("检索渠道列表不一致，请确认是否为预期变量")
    if base.get("repeats") and cand.get("repeats") and base["repeats"] != cand["repeats"]:
        warnings.append(f"重复轮数不一致（基线 {base['repeats']} vs 候选 {cand['repeats']}）")

    bf, cf = b_cond.get("fresh"), c_cond.get("fresh")
    if isinstance(bf, bool) and isinstance(cf, bool) and bf != cf:
        warnings.append(f"缓存绕过设置不一致（基线 fresh={bf} vs 候选 fresh={cf}），耗时与召回波动受缓存影响")
    elif (bf == "unknown" and cf is not None) or (cf == "unknown" and bf is not None):
        if bf != cf:
            warnings.append(f"缓存绕过条件存在历史未知项（基线 fresh={bf} vs 候选 fresh={cf}）")
    b_ch = int(b_cond.get("total_cache_hits") or 0)
    c_ch = int(c_cond.get("total_cache_hits") or 0)
    b_rep_ch = b_cond.get("repeated_cases_with_cache_hits") or []
    c_rep_ch = c_cond.get("repeated_cases_with_cache_hits") or []
    if b_rep_ch or c_rep_ch:
        warnings.append(
            f"检测到多轮重复评测中命中磁盘缓存（基线 {len(b_rep_ch)} 个用例 / 候选 {len(c_rep_ch)} 个用例，总命中 {b_ch}/{c_ch} 次），"
            "组内波动 σ 存在伪重复低估风险，请使用 --fresh 重采正式基线"
        )
    elif b_ch > 0 or c_ch > 0:
        warnings.append(f"运行中存在检索磁盘缓存命中（基线 {b_ch} 次 / 候选 {c_ch} 次），耗时指标不可作为冷启动基准")

    b_yt = (base.get("aggregate") or {}).get("youtube_backends") or {}
    c_yt = (cand.get("aggregate") or {}).get("youtube_backends") or {}
    if b_yt.get("mixed"):
        warnings.append(f"基线内 YouTube 混用了官方 API({b_yt.get('api')}) 与 yt-dlp({b_yt.get('ytdlp')})，分布可能失真")
    if c_yt.get("mixed"):
        warnings.append(f"候选内 YouTube 混用了官方 API({c_yt.get('api')}) 与 yt-dlp({c_yt.get('ytdlp')})，分布可能失真")
    if (b_yt.get("api", 0) > 0) != (c_yt.get("api", 0) > 0) and (b_yt.get("ytdlp", 0) > 0 or c_yt.get("ytdlp", 0) > 0):
        core_comparable = False
        warnings.append("基线与候选的 YouTube 数据源后端不同（官方 API vs yt-dlp）")

    b_pairs = _normalize_case_pairs(base)
    c_pairs = _normalize_case_pairs(cand)
    common_pairs = sorted(set(b_pairs) & set(c_pairs))
    all_pairs = sorted(set(b_pairs) | set(c_pairs))
    only_b = [_pair_label(p, all_pairs) for p in sorted(set(b_pairs) - set(c_pairs))]
    only_c = [_pair_label(p, all_pairs) for p in sorted(set(c_pairs) - set(b_pairs))]
    if not common_pairs:
        core_comparable = False
        warnings.append("两份计分卡没有公共 (用例, 深度) 配对，无法做配对对比，所有指标判定均标为 n/a(无公共用例)")
    elif only_b or only_c:
        warnings.append(f"用例集合不完全一致（仅基线：{only_b or '无'}；仅候选：{only_c or '无'}），已按 {len(common_pairs)} 个公共用例配对对比")

    intent_changed = []
    for pair in common_pairs:
        bi = b_pairs[pair].get("intent_shas") or []
        ci = c_pairs[pair].get("intent_shas") or []
        if bi and ci and set(bi) != set(ci):
            intent_changed.append(_pair_label(pair, common_pairs))
    if intent_changed:
        core_comparable = False
        warnings.append(f"公共用例的检索需求（简报/测试图/筛选条件）已变更：{intent_changed}")

    if common_pairs and len(common_pairs) < 5:
        warnings.append(
            f"当前公共配对用例仅 {len(common_pairs)} 个（小样本），经验波动带(2·SE)仅供参考而非严格显著性检验，请优先查看逐用例差值与胜率"
        )

    common_labels = [_pair_label(p, common_pairs) for p in common_pairs]
    bm = (base.get("aggregate") or {}).get("metrics") or {}
    cm = (cand.get("aggregate") or {}).get("metrics") or {}
    rows = []
    by_case_diff: dict[str, dict] = {lbl: {} for lbl in common_labels}

    for key, label, higher_better in CORE_METRICS:
        se_overall: float | None = None
        within_se: float | None = None
        paired_se: float | None = None
        case_delta_std: float | None = None
        win_loss: dict | None = None
        se_source: str | None = None
        no_common = not common_pairs

        if common_pairs:
            paired_entries = []
            for pair, lbl in zip(common_pairs, common_labels):
                mb = ((b_pairs[pair].get("metrics") or {}).get(key))
                mc = ((c_pairs[pair].get("metrics") or {}).get(key))
                if mb and mc:
                    paired_entries.append((pair, lbl, mb, mc))
                    c_delta = round(mc["mean"] - mb["mean"], 4)
                    if mb.get("std") is not None and mc.get("std") is not None and mb.get("n", 0) >= 2 and mc.get("n", 0) >= 2:
                        c_se = math.sqrt((mb["std"] ** 2) / mb["n"] + (mc["std"] ** 2) / mc["n"])
                    else:
                        c_se = None
                    c_sig, c_thresh = _eval_signal(c_delta, c_se, higher_better, z=z)
                    by_case_diff[lbl][key] = {
                        "base": mb["mean"], "cand": mc["mean"], "delta": c_delta,
                        "base_n": mb.get("n", 1), "cand_n": mc.get("n", 1),
                        "threshold": c_thresh, "signal": c_sig,
                    }
            if paired_entries:
                k = len(paired_entries)
                b_mean = round(sum(mb["mean"] for _, _, mb, _ in paired_entries) / k, 4)
                c_mean = round(sum(mc["mean"] for _, _, _, mc in paired_entries) / k, 4)
                case_deltas = [mc["mean"] - mb["mean"] for _, _, mb, mc in paired_entries]
                mean_d = sum(case_deltas) / k
                up_n = sum(1 for d in case_deltas if abs(d) >= 1e-6 and ((d > 0) if higher_better else (d < 0)))
                down_n = sum(1 for d in case_deltas if abs(d) >= 1e-6 and not ((d > 0) if higher_better else (d < 0)))
                flat_n = k - up_n - down_n
                win_loss = {
                    "improved": up_n, "degraded": down_n, "unchanged": flat_n, "total": k,
                    "win_rate": round(up_n / k, 4),
                }
                if k >= 2:
                    d_var = sum((d - mean_d) ** 2 for d in case_deltas) / (k - 1)
                    case_delta_std = round(math.sqrt(d_var), 4)
                    paired_se = math.sqrt(d_var / k)

                b_vars = [float(mb["std"]) ** 2 for _, _, mb, _ in paired_entries if mb.get("std") is not None]
                c_vars = [float(mc["std"]) ** 2 for _, _, _, mc in paired_entries if mc.get("std") is not None]
                b_std = round(math.sqrt(sum(b_vars) / len(b_vars)), 4) if b_vars else None
                c_std = round(math.sqrt(sum(c_vars) / len(c_vars)), 4) if c_vars else None
                if b_std is not None and c_std is not None:
                    var_sum = 0.0
                    for _, _, mb, mc in paired_entries:
                        sb = mb["std"] if mb.get("std") is not None else b_std
                        sc = mc["std"] if mc.get("std") is not None else c_std
                        rb = max(1, int(mb.get("n") or 1))
                        rc = max(1, int(mc.get("n") or 1))
                        var_sum += (sb ** 2) / rb + (sc ** 2) / rc
                    within_se = math.sqrt(var_sum) / k
                    if paired_se is not None and paired_se > within_se:
                        se_overall = paired_se
                        se_source = "paired_case_se"
                    else:
                        se_overall = within_se
                        se_source = "within_se"
            else:
                b_entry, c_entry = bm.get(key), cm.get(key)
                if not b_entry and not c_entry:
                    continue
                b_mean = b_entry["mean"] if b_entry else None
                c_mean = c_entry["mean"] if c_entry else None
                b_std = b_entry.get("within_std") if b_entry else None
                c_std = c_entry.get("within_std") if c_entry else None
        else:
            b_entry, c_entry = bm.get(key), cm.get(key)
            if not b_entry and not c_entry:
                continue
            b_mean = b_entry["mean"] if b_entry else None
            c_mean = c_entry["mean"] if c_entry else None
            b_std = b_entry.get("within_std") if b_entry else None
            c_std = c_entry.get("within_std") if c_entry else None

        delta = round(c_mean - b_mean, 4) if (b_mean is not None and c_mean is not None) else None
        if no_common and delta is not None:
            signal, threshold = "n/a(无公共用例)", None
        else:
            signal, threshold = _eval_signal(delta, se_overall, higher_better, z=z)

        rows.append({
            "metric": key, "label": label, "higher_better": higher_better,
            "llm_self_score": key in LLM_SELF_SCORE_METRICS,
            "base_mean": b_mean, "base_std": b_std,
            "cand_mean": c_mean, "cand_std": c_std,
            "delta": delta,
            "case_win_loss": win_loss,
            "case_delta_std": case_delta_std,
            "within_se": round(within_se, 4) if within_se is not None else None,
            "paired_case_se": round(paired_se, 4) if paired_se is not None else None,
            "se_source": se_source,
            "threshold": threshold,
            "signal": signal,
        })
    return {
        "methodology_note": (
            "本报告优先呈现实际配对差值、逐用例差值、用例胜率（优/劣/平）与不确定性范围。"
            "2·SE 经验波动带（取组内重复 SE 与跨用例差值 SE 的较大值）仅用于筛查超出日常波动的变化，不构成严格的统计假设检验。"
        ),
        "comparability": {
            "core_objective_comparable": core_comparable,
            "ai_self_score_comparable": core_comparable and ai_score_comparable,
            "base_conditions": b_cond,
            "cand_conditions": c_cond,
        },
        "warnings": warnings,
        "common_cases": common_labels,
        "z": z,
        "rows": rows,
        "by_case_diff": by_case_diff,
        "base_provenance": bp,
        "cand_provenance": cp,
    }


def format_compare_md(comp: dict) -> str:
    lines = [
        "# 搜索质量 A/B 配对对比报告",
        "",
        f"> 说明：{comp.get('methodology_note', '')}",
        "",
    ]
    if comp["warnings"]:
        lines.append("> **⚠️ 可比性与样本口径提示**")
        for w in comp["warnings"]:
            lines.append(f"> - {w}")
        lines.append("")
    lines += [
        "| 指标 | 基线 (均值 ± 用例内σ) | 候选 (均值 ± 用例内σ) | 实际差值 | 用例胜率(优/劣/平) | 跨用例差值σ | 经验波动带(2·SE) | 参考分级 |",
        "|---|---:|---:|---:|:---:|---:|---:|:---:|",
    ]

    def _fmt(m, s):
        if m is None:
            return "-"
        return f"{m:.3f} ± {s:.3f}" if s is not None else f"{m:.3f} (1轮)"

    for r in comp["rows"]:
        d_s = "-" if r["delta"] is None else f"{r['delta']:+.3f}"
        wl = r.get("case_win_loss")
        wl_s = f"{wl['improved']}/{wl['degraded']}/{wl['unchanged']}" if wl else "-"
        cds_s = "-" if r.get("case_delta_std") is None else f"{r['case_delta_std']:.3f}"
        t_s = "-" if r.get("threshold") is None else f"±{r['threshold']:.3f}"
        tag = " *" if r["llm_self_score"] and not (comp.get("comparability") or {}).get("ai_self_score_comparable", True) else ""
        lines.append(
            f"| {r['label']}{tag} | {_fmt(r['base_mean'], r['base_std'])} | "
            f"{_fmt(r['cand_mean'], r['cand_std'])} | {d_s} | {wl_s} | {cds_s} | {t_s} | {r['signal']} |"
        )

    if comp.get("common_cases") and comp.get("by_case_diff"):
        focus_keys = ("kept", "target_fill_rate", "avg_score", "primary_lang_match_rate", "market_platform_fit", "error_count")
        present_keys = [
            (k, lbl) for k, lbl, _ in CORE_METRICS
            if k in focus_keys and any(k in (comp["by_case_diff"].get(c) or {}) for c in comp["common_cases"])
        ]
        if present_keys:
            lines += ["", "## 逐用例核心差值明细（候选 - 基线）", ""]
            hdr = "| 用例 | " + " | ".join(lbl for _, lbl in present_keys) + " |"
            sep = "|---|" + "|".join("---:" for _ in present_keys) + "|"
            lines += [hdr, sep]
            for c_lbl in comp["common_cases"]:
                cd = comp["by_case_diff"].get(c_lbl) or {}
                cells = []
                for k, _ in present_keys:
                    ent = cd.get(k)
                    cells.append("-" if not ent or ent.get("delta") is None else f"{ent['delta']:+.3f}")
                lines.append(f"| `{c_lbl}` | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _yt_quota_used_today() -> int:
    day = time.strftime("%Y-%m-%d")
    try:
        q = json.loads(searchers._YT_QUOTA_FILE.read_text(encoding="utf-8"))
        return int(q.get(day, 0)) if isinstance(q, dict) else 0
    except (OSError, ValueError, TypeError, AttributeError):
        return 0


def estimate_live_cost(cases: list[dict], depth: str, sources: list[str], repeats: int,
                       yt_reserve: int | None = None) -> dict:
    """估算 --live 的 LLM 请求数、检索任务数与 YouTube Data API 配额消耗（101 单位/次搜索），默认预留 20% 给生产。"""
    dp = pipeline.DEPTHS.get(depth) or pipeline.DEPTHS["standard"]
    n_dims = 5
    q_per_lang = dp["queries"]
    n_cases = len(cases)
    n_image_cases = sum(1 for c in cases if c.get("mode") == "image")
    total_runs = n_cases * repeats
    langs_total = sum(len(searchers.SOURCES[s][1]) for s in sources if s in searchers.SOURCES)
    search_per_run = n_dims * q_per_lang * langs_total
    yt_calls_per_run = (n_dims * q_per_lang * len(searchers.SOURCES["youtube"][1])
                        if "youtube" in sources else 0)
    yt_units_total = yt_calls_per_run * total_runs * YT_UNITS_PER_SEARCH
    rank_batches_per_run = n_dims * math.ceil(dp["candidates"] / pipeline.RANK_BATCH)
    used_today = _yt_quota_used_today() if config.YOUTUBE_API_KEY else 0
    daily = config.YOUTUBE_DAILY_QUOTA
    reserve = int(round(daily * 0.2)) if yt_reserve is None else max(0, int(yt_reserve))
    effective_limit = max(0, daily - reserve)
    return {
        "cases": n_cases,
        "text_cases": n_cases - n_image_cases,
        "image_cases": n_image_cases,
        "repeats": repeats,
        "total_runs": total_runs,
        "depth": depth,
        "sources_count": len(sources),
        "est_search_calls": search_per_run * total_runs,
        "est_vision_llm_calls": n_image_cases * repeats,
        "est_llm_calls": (1 + rank_batches_per_run) * total_runs,
        "est_yt_search_calls": yt_calls_per_run * total_runs,
        "yt_units_per_search": YT_UNITS_PER_SEARCH,
        "est_yt_quota_units": yt_units_total,
        "yt_used_today": used_today,
        "yt_daily_quota": daily,
        "yt_reserve": reserve,
        "yt_effective_limit": effective_limit,
        "yt_projected_total": used_today + yt_units_total,
        "yt_quota_share": round(yt_units_total / daily, 3) if daily else None,
        "note": f"按 search.list(100)+videos.list(1)=101 单位/次估算；默认给生产预留 {reserve} 单位（日上限 20%）。",
    }


# ---------------- 三维人工盲评导出、防串用标注库与客观计分 ----------------

def _meta_path_for_review(csv_path: Path) -> Path:
    return csv_path.with_suffix(".meta.json")


def _parse_bin_label(val: object) -> int | None:
    s = str(val if val is not None else "").strip()
    if s == "1":
        return 1
    if s == "0":
        return 0
    return None


def load_labels_store(store_path: Path | None) -> dict[tuple[str, str, str, str, str], dict]:
    """加载持久化人工标注库，唯一主键为 (case_id, dim_key, dim_def_sig, intent_sha, canonical_url)。"""
    if not store_path or not store_path.is_file():
        return {}
    out: dict[tuple[str, str, str, str, str], dict] = {}
    with open(store_path, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            cid = (row.get("case_id") or "").strip()
            dim = (row.get("dim") or "").strip()
            dsig = (row.get("dim_def_sig") or "").strip()
            isha = (row.get("intent_sha") or "").strip()
            raw_u = (row.get("canonical_url") or row.get("url") or "").strip()
            c_url = searchers.canonical(raw_u) or raw_u
            if not (cid and dim and c_url):
                continue
            out[(cid, dim, dsig, isha, c_url)] = {
                "case_id": cid,
                "dim": dim,
                "dim_def_sig": dsig,
                "intent_sha": isha,
                "canonical_url": c_url,
                "url": (row.get("url") or c_url).strip(),
                "platform": (row.get("platform") or "").strip(),
                "title": (row.get("title") or "").strip(),
                "relevant": _parse_bin_label(row.get("relevant")),
                "human_is_ad": _parse_bin_label(row.get("human_is_ad")),
                "creative_ref": _parse_bin_label(row.get("creative_ref")),
                "note": (row.get("note") or "").strip(),
                "updated_at": (row.get("updated_at") or "").strip(),
            }
    return out


def merge_labels_store(review_csv: Path, store_path: Path) -> dict:
    """将人工填写的盲评 CSV 按 (case_id, dim, dim_def_sig, intent_sha, canonical_url) 幂等合并进可复用标注库。"""
    store = load_labels_store(store_path)
    added, updated, ignored = 0, 0, 0
    now_s = time.strftime("%Y-%m-%d %H:%M:%S")
    with open(review_csv, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            rel = _parse_bin_label(row.get("relevant"))
            had = _parse_bin_label(row.get("human_is_ad"))
            cref = _parse_bin_label(row.get("creative_ref"))
            if rel is None and had is None and cref is None:
                ignored += 1
                continue
            cid = (row.get("case_id") or "").strip()
            dim = (row.get("dim") or "").strip()
            dn = (row.get("dim_name") or dim).strip()
            dsig = (row.get("dim_def_sig") or "").strip() or _compute_dim_def_sig(dim, dn)
            isha = (row.get("intent_sha") or "").strip()
            raw_u = (row.get("canonical_url") or row.get("url") or "").strip()
            c_url = searchers.canonical(raw_u) or raw_u
            if not (cid and dim and c_url):
                ignored += 1
                continue
            key = (cid, dim, dsig, isha, c_url)
            prev = store.get(key) or {}
            merged = {
                "case_id": cid,
                "dim": dim,
                "dim_def_sig": dsig,
                "intent_sha": isha,
                "canonical_url": c_url,
                "url": (row.get("url") or prev.get("url") or c_url).strip(),
                "platform": (row.get("platform") or prev.get("platform") or "").strip(),
                "title": (row.get("title") or prev.get("title") or "").strip(),
                "relevant": rel if rel is not None else prev.get("relevant"),
                "human_is_ad": had if had is not None else prev.get("human_is_ad"),
                "creative_ref": cref if cref is not None else prev.get("creative_ref"),
                "note": (row.get("note") or prev.get("note") or "").strip(),
                "updated_at": now_s,
            }
            if key in store:
                updated += 1
            else:
                added += 1
            store[key] = merged

    store_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = store_path.with_suffix(store_path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.DictWriter(f, fieldnames=LABEL_STORE_FIELDS)
            w.writeheader()
            for k in sorted(store):
                ent = store[k]
                w.writerow({
                    **ent,
                    "relevant": "" if ent["relevant"] is None else ent["relevant"],
                    "human_is_ad": "" if ent["human_is_ad"] is None else ent["human_is_ad"],
                    "creative_ref": "" if ent["creative_ref"] is None else ent["creative_ref"],
                })
        tmp.replace(store_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {"added": added, "updated": updated, "ignored_blank": ignored, "total_in_store": len(store)}


def _collect_occurrences(scorecard: dict, dim_schema: str = "") -> list[dict]:
    """收集计分卡中每一次推荐出现的完整上下文，绝不跨轮次、跨维度覆盖。"""
    occurrences: list[dict] = []
    sc_prov = scorecard.get("provenance") or {}
    sc_dim_schema = str(dim_schema or "").strip()
    if not sc_dim_schema and _prov_known(sc_prov.get("dim_defs_sha")):
        sc_dim_schema = str(sc_prov["dim_defs_sha"]).strip()

    for r_idx, r in enumerate(scorecard.get("runs") or [], start=1):
        cid = str(r.get("case_id") or r.get("run_id") or "unknown").strip()
        run_id = str(r.get("run_id") or f"run_{r_idx}").strip()
        rep = int(r.get("repeat") or r_idx)
        run_schema = str(dim_schema or r.get("dim_schema") or sc_dim_schema or "").strip()
        vids = r.get("videos")
        loaded_res = None
        if not vids and r.get("result_path"):
            try:
                loaded_res = json.loads(Path(r["result_path"]).read_text(encoding="utf-8"))
                run_schema = _extract_run_dim_schema(loaded_res, override_schema=run_schema)
                vids = _compact_videos(loaded_res, dim_schema=run_schema)
            except (OSError, ValueError):
                vids = []
        if not vids and r.get("run_id"):
            try:
                loaded_res = pipeline.load(r["run_id"])
                run_schema = _extract_run_dim_schema(loaded_res, override_schema=run_schema)
                vids = _compact_videos(loaded_res, dim_schema=run_schema)
            except (OSError, ValueError):
                vids = []
        vids = _ensure_video_ranks(vids or [], run_dim_schema=run_schema, force_schema=bool(dim_schema.strip()))

        isha = str(r.get("intent_sha") or "").strip()
        if not isha:
            if loaded_res is not None:
                isha = _compute_intent_sha(loaded_res, {"id": cid, "target_market": r.get("target_market")}, r.get("result_path"))
            else:
                isha = _sha12("legacy", cid, str(r.get("target_market") or ""), str(r.get("brief") or ""), str(r.get("filters_sha") or ""))

        for v in vids:
            raw_u = str(v.get("url") or "").strip()
            if not raw_u:
                continue
            c_url = str(v.get("canonical_url") or searchers.canonical(raw_u) or raw_u).strip()
            dim_key = str(v.get("dim_key") or v.get("dim") or v.get("_dim") or "default").strip()
            dim_name = str(v.get("_dim") or v.get("dim") or dim_key).strip()
            d_sig = str(v.get("dim_def_sig") or "").strip() or _compute_dim_def_sig(dim_key, dim_name, run_dim_schema=run_schema)
            d_rank = int(v.get("dim_rank") or 1)
            g_rank = int(v.get("global_rank") or 1)
            d_pos = int(v.get("display_pos") or 1)
            rev_id = _review_id_of(cid, dim_key, d_sig, isha, c_url)
            occ_id = f"{run_id}:r{rep}:{dim_key}:{d_rank}"
            ai_ref = (v.get("reference") or "").replace("\r", " ").replace("\n", " ").strip()
            ai_rsn = (v.get("reason") or "").replace("\r", " ").replace("\n", " ").strip()
            occurrences.append({
                "occurrence_id": occ_id,
                "review_id": rev_id,
                "rationale_id": _rationale_id_of(run_id, occ_id, c_url, ai_ref, ai_rsn),
                "run_id": run_id,
                "repeat": rep,
                "case_id": cid,
                "intent_sha": isha,
                "target_market": r.get("target_market") or "",
                "brief": r.get("brief") or "",
                "dim_key": dim_key,
                "dim_name": dim_name,
                "dim_def_sig": d_sig,
                "dim_rank": d_rank,
                "global_rank": g_rank,
                "display_pos": d_pos,
                "platform": v.get("platform") or "",
                "url": raw_u,
                "canonical_url": c_url,
                "title": (v.get("title") or "").replace("\r", " ").replace("\n", " "),
                "channel": (v.get("channel") or "").replace("\r", " ").replace("\n", " "),
                "ai_score": v.get("score"),
                "ai_is_ad": v.get("is_ad"),
                "rank_fallback": bool(v.get("rank_fallback")),
                "ai_vtype": v.get("vtype") or "",
                "ai_reason": ai_rsn,
                "ai_reference": ai_ref,
            })
    return occurrences


def export_review_csv(scorecard: dict, out_path: Path, sample: int = 80, seed: int = 42,
                      labels_store: Path | None = None, meta_out: Path | None = None,
                      dim_schema: str = "") -> int:
    """导出三维人工盲评 CSV（隐藏 AI 分数、推荐理由与原始排名），并在同目录写出独立关联侧车 .meta.json。"""
    occurrences = _collect_occurrences(scorecard, dim_schema=dim_schema)
    existing_labels = load_labels_store(labels_store)

    targets_by_rev: dict[str, dict] = {}
    occ_by_rev: dict[str, list[dict]] = {}
    skipped_labeled = 0

    for occ in occurrences:
        rev_id = occ["review_id"]
        occ_by_rev.setdefault(rev_id, []).append(occ)
        if rev_id in targets_by_rev:
            continue
        lkey = (occ["case_id"], occ["dim_key"], occ["dim_def_sig"], occ["intent_sha"], occ["canonical_url"])
        prev = existing_labels.get(lkey)
        if (prev and prev.get("relevant") is not None
                and prev.get("human_is_ad") is not None
                and prev.get("creative_ref") is not None):
            skipped_labeled += 1
            continue
        targets_by_rev[rev_id] = {
            "review_id": rev_id,
            "case_id": occ["case_id"],
            "dim": occ["dim_key"],
            "dim_name": occ["dim_name"],
            "dim_def_sig": occ["dim_def_sig"],
            "intent_sha": occ["intent_sha"],
            "target_market": occ["target_market"],
            "platform": occ["platform"],
            "url": occ["url"],
            "title": occ["title"],
            "channel": occ["channel"],
            "note": prev["note"] if prev and prev.get("note") else "",
            "relevant": "" if not prev or prev.get("relevant") is None else prev["relevant"],
            "human_is_ad": "" if not prev or prev.get("human_is_ad") is None else prev["human_is_ad"],
            "creative_ref": "" if not prev or prev.get("creative_ref") is None else prev["creative_ref"],
        }

    rng = random.Random(seed)
    min_ranks: dict[str, tuple[int, int]] = {}
    for rev_id, occs in occ_by_rev.items():
        min_ranks[rev_id] = (
            min(int(o.get("dim_rank") or 9999) for o in occs),
            min(int(o.get("global_rank") or 9999) for o in occs),
        )

    by_case_all: dict[str, list[dict]] = {}
    for item in targets_by_rev.values():
        by_case_all.setdefault(item["case_id"], []).append(item)

    c_keys = sorted(by_case_all.keys())
    quotas = {cid: 0 for cid in c_keys}
    rem = sample
    while rem > 0:
        progressed = False
        for cid in c_keys:
            if rem > 0 and quotas[cid] < len(by_case_all[cid]):
                quotas[cid] += 1
                rem -= 1
                progressed = True
        if not progressed:
            break

    picked: list[dict] = []
    for cid in c_keys:
        q = quotas[cid]
        if q <= 0:
            continue
        pool = list(by_case_all[cid])
        if q >= len(pool):
            chosen = pool
        else:
            top_quota = (q + 1) // 2
            by_dim_sorted: dict[str, list[dict]] = {}
            for it in sorted(pool, key=lambda x: (*min_ranks.get(x["review_id"], (9999, 9999)), x["review_id"])):
                by_dim_sorted.setdefault(it["dim"], []).append(it)
            chosen_ids: set[str] = set()
            chosen = []
            d_keys = sorted(by_dim_sorted.keys())
            while len(chosen) < top_quota and any(by_dim_sorted.values()):
                for dk in d_keys:
                    if by_dim_sorted[dk] and len(chosen) < top_quota:
                        cand_it = by_dim_sorted[dk].pop(0)
                        chosen.append(cand_it)
                        chosen_ids.add(cand_it["review_id"])
            rest = [it for it in pool if it["review_id"] not in chosen_ids]
            rng.shuffle(rest)
            chosen.extend(rest[: q - len(chosen)])
        rng.shuffle(chosen)
        picked.extend(chosen)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=BLIND_REVIEW_FIELDS)
        w.writeheader()
        w.writerows(picked)

    meta_path = meta_out or _meta_path_for_review(out_path)
    meta_payload = {
        "schema_version": "1.1",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "review_csv": str(out_path),
        "sample_requested": sample,
        "seed": seed,
        "exported_count": len(picked),
        "skipped_already_labeled": skipped_labeled,
        "total_occurrences": len(occurrences),
        "unique_review_targets": len(occ_by_rev),
        "exported_review_ids": [r["review_id"] for r in picked],
        "occurrences": occurrences,
    }
    _write_json_atomic(meta_path, meta_payload)
    return len(picked)


def _eval_slice(occ_list: list[dict], resolve_label) -> dict:
    """统计指定推荐出现切片的三维人工准确率与标注覆盖率（未标注条目绝不默认判对或判错）。"""
    total = len(occ_list)
    axes = {}
    for col, key in (("relevant", "relevance"), ("human_is_ad", "is_ad"), ("creative_ref", "creative_value")):
        vals = [
            lbl[col] for o in occ_list
            if (lbl := resolve_label(o)) is not None and lbl.get(col) in (0, 1)
        ]
        lab_n = len(vals)
        pos_n = sum(vals)
        axes[key] = {
            "precision": round(pos_n / lab_n, 4) if lab_n else None,
            "positive": pos_n,
            "labeled": lab_n,
            "unlabeled": total - lab_n,
            "total": total,
            "coverage": round(lab_n / total, 4) if total else None,
        }
    return {
        "total_occurrences": total,
        "relevance": axes["relevance"],
        "is_ad": axes["is_ad"],
        "creative_value": axes["creative_value"],
    }


def score_review_csv(labels_path: Path, meta_path: Path | None = None,
                     scorecard: dict | None = None, labels_store_path: Path | None = None,
                     top_ks: tuple[int, ...] = (1, 3, 5), dim_schema: str = "") -> dict:
    """计算人工盲评准确率、维度内/全局 Top-K 准确率、分维度准确率、标注覆盖率及 AI 高分误判率。"""
    by_rev_id: dict[str, dict] = {}
    by_full_key: dict[tuple[str, str, str, str, str], dict] = {}
    by_legacy_tuple: dict[tuple[str, str, str], dict] = {}
    loose_index: dict[tuple[str, str, str], list[tuple[str, str]]] = {}

    if labels_store_path and labels_store_path.is_file():
        for k, ent in load_labels_store(labels_store_path).items():
            by_full_key[k] = ent
            loose_index.setdefault((k[0], k[1], k[4]), []).append((k[2], k[3]))
            by_rev_id[_review_id_of(k[0], k[1], k[2], k[3], k[4])] = ent

    csv_rows_all = []
    with open(labels_path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fields_set = set(reader.fieldnames or [])
        has_intent_col = "intent_sha" in fields_set
        has_dsig_col = "dim_def_sig" in fields_set
        for row in reader:
            csv_rows_all.append(row)
            rel = _parse_bin_label(row.get("relevant"))
            had = _parse_bin_label(row.get("human_is_ad"))
            cref = _parse_bin_label(row.get("creative_ref"))
            if rel is None and had is None and cref is None:
                continue
            cid = (row.get("case_id") or "").strip()
            dim = (row.get("dim") or "").strip()
            dsig = (row.get("dim_def_sig") or "").strip()
            isha = (row.get("intent_sha") or "").strip()
            raw_u = (row.get("canonical_url") or row.get("url") or "").strip()
            c_url = searchers.canonical(raw_u) or raw_u
            rev_id = (row.get("review_id") or "").strip()
            rec = {
                "case_id": cid, "dim": dim, "dim_def_sig": dsig, "intent_sha": isha,
                "canonical_url": c_url, "relevant": rel, "human_is_ad": had, "creative_ref": cref,
                "platform": (row.get("platform") or "").strip(),
            }
            if rev_id:
                by_rev_id[rev_id] = rec
            if cid and dim and c_url:
                by_full_key[(cid, dim, dsig, isha, c_url)] = rec
                loose_index.setdefault((cid, dim, c_url), []).append((dsig, isha))
                if not has_intent_col and not has_dsig_col:
                    by_legacy_tuple[(cid, dim, c_url)] = rec

    rel_rows = [r for r in csv_rows_all if _parse_bin_label(r.get("relevant")) is not None]
    ad_rows = [r for r in csv_rows_all if _parse_bin_label(r.get("human_is_ad")) is not None]
    cre_rows = [r for r in csv_rows_all if _parse_bin_label(r.get("creative_ref")) is not None]
    total_csv = len(csv_rows_all)
    rel_ok = sum(1 for r in rel_rows if _parse_bin_label(r.get("relevant")) == 1)
    ad_ok = sum(1 for r in ad_rows if _parse_bin_label(r.get("human_is_ad")) == 1)
    cre_ok = sum(1 for r in cre_rows if _parse_bin_label(r.get("creative_ref")) == 1)

    by_case: dict[str, dict] = {}
    by_platform: dict[str, dict] = {}
    for r in csv_rows_all:
        cid_k = (r.get("case_id") or "unknown").strip() or "unknown"
        pf_k = (r.get("platform") or "unknown").strip() or "unknown"
        rel_v = _parse_bin_label(r.get("relevant"))
        for bucket, k in ((by_case, cid_k), (by_platform, pf_k)):
            b = bucket.setdefault(k, {"candidates_in_csv": 0, "total": 0, "relevant": 0})
            b["candidates_in_csv"] += 1
            if rel_v is not None:
                b["total"] += 1
                b["relevant"] += rel_v
    for bucket in (by_case, by_platform):
        for b in bucket.values():
            b["precision"] = round(b["relevant"] / b["total"], 4) if b["total"] else None
            b["coverage_in_csv"] = round(b["total"] / b["candidates_in_csv"], 4) if b["candidates_in_csv"] else None

    occurrences: list[dict] = []
    meta_source = None
    if scorecard is not None:
        occurrences = _collect_occurrences(scorecard, dim_schema=dim_schema)
        meta_source = "scorecard"
    else:
        cand_meta = meta_path or _meta_path_for_review(labels_path)
        if cand_meta and cand_meta.is_file():
            try:
                meta_obj = json.loads(cand_meta.read_text(encoding="utf-8"))
                occurrences = list(meta_obj.get("occurrences") or [])
                meta_source = str(cand_meta)
            except (OSError, ValueError):
                occurrences = []

    def _resolve_label(occ: dict) -> dict | None:
        rid = occ.get("review_id")
        if rid and rid in by_rev_id:
            return by_rev_id[rid]
        f_key = (occ["case_id"], occ["dim_key"], occ.get("dim_def_sig", ""), occ["intent_sha"], occ["canonical_url"])
        if f_key in by_full_key:
            return by_full_key[f_key]
        return by_legacy_tuple.get((occ["case_id"], occ["dim_key"], occ["canonical_url"]))

    linked_block: dict
    if occurrences:
        mismatched_skipped = 0
        for o in occurrences:
            if _resolve_label(o) is None and (o["case_id"], o["dim_key"], o["canonical_url"]) in loose_index:
                mismatched_skipped += 1

        overall_occ = _eval_slice(occurrences, _resolve_label)
        dim_top_k = {
            f"top_{k}": _eval_slice([o for o in occurrences if int(o.get("dim_rank") or 9999) <= k], _resolve_label)
            for k in top_ks
        }
        global_ks = tuple(dict.fromkeys((*top_ks, 10)))
        global_top_k = {
            f"top_{k}": _eval_slice([o for o in occurrences if int(o.get("global_rank") or 9999) <= k], _resolve_label)
            for k in global_ks
        }
        dims_grouped: dict[str, list[dict]] = {}
        cases_grouped: dict[str, list[dict]] = {}
        pfs_grouped: dict[str, list[dict]] = {}
        for o in occurrences:
            dims_grouped.setdefault(o["dim_key"], []).append(o)
            cases_grouped.setdefault(o["case_id"], []).append(o)
            pfs_grouped.setdefault(o["platform"] or "unknown", []).append(o)
        by_dim_occ = {dk: _eval_slice(ol, _resolve_label) for dk, ol in sorted(dims_grouped.items())}
        by_case_occ = {ck: _eval_slice(ol, _resolve_label) for ck, ol in sorted(cases_grouped.items())}
        by_pf_occ = {pk: _eval_slice(ol, _resolve_label) for pk, ol in sorted(pfs_grouped.items())}

        ai_high = [
            o for o in occurrences
            if not o.get("rank_fallback") and o.get("ai_score") is not None and float(o["ai_score"]) >= 7
        ]
        ai_high_rel = [(o, lbl) for o in ai_high if (lbl := _resolve_label(o)) and lbl.get("relevant") in (0, 1)]
        ai_high_fp = [o for o, lbl in ai_high_rel if lbl["relevant"] == 0]

        ai_high_cre = [
            (o, lbl) for o in ai_high
            if (lbl := _resolve_label(o)) and lbl.get("relevant") in (0, 1) and lbl.get("creative_ref") in (0, 1)
        ]
        ai_high_no_cre = [o for o, lbl in ai_high_cre if (lbl["relevant"] == 0 or lbl["creative_ref"] == 0)]

        ai_ad_pos = [o for o in occurrences if not o.get("rank_fallback") and o.get("ai_is_ad") is True]
        ai_ad_lbl = [(o, lbl) for o in ai_ad_pos if (lbl := _resolve_label(o)) and lbl.get("human_is_ad") in (0, 1)]
        ai_ad_fp = [o for o, lbl in ai_ad_lbl if lbl["human_is_ad"] == 0]

        fp_examples = []
        seen_fp = set()
        for o in (*ai_high_fp, *ai_high_no_cre, *ai_ad_fp):
            if o["occurrence_id"] in seen_fp:
                continue
            seen_fp.add(o["occurrence_id"])
            lbl = _resolve_label(o) or {}
            fp_examples.append({
                "run_id": o["run_id"],
                "case_id": o["case_id"],
                "dim_key": o["dim_key"],
                "dim_rank": o["dim_rank"],
                "global_rank": o["global_rank"],
                "platform": o["platform"],
                "url": o["url"],
                "title": o["title"],
                "ai_score": o["ai_score"],
                "ai_is_ad": o["ai_is_ad"],
                "human_relevant": lbl.get("relevant"),
                "human_is_ad": lbl.get("human_is_ad"),
                "human_creative_ref": lbl.get("creative_ref"),
            })
            if len(fp_examples) >= 10:
                break

        linked_block = {
            "available": True,
            "meta_source": meta_source,
            "mismatched_labels_skipped": mismatched_skipped,
            "overall_occurrences": overall_occ,
            "dim_top_k": dim_top_k,
            "global_top_k": global_top_k,
            "by_dim": by_dim_occ,
            "by_case_occurrences": by_case_occ,
            "by_platform_occurrences": by_pf_occ,
            "ai_calibration": {
                "high_score_threshold": 7,
                "high_score_irrelevant": {
                    "false_positive_rate": round(len(ai_high_fp) / len(ai_high_rel), 4) if ai_high_rel else None,
                    "misjudged": len(ai_high_fp),
                    "labeled": len(ai_high_rel),
                    "total_ai_high_score": len(ai_high),
                    "coverage": round(len(ai_high_rel) / len(ai_high), 4) if ai_high else None,
                },
                "high_score_no_creative_value": {
                    "false_positive_rate": round(len(ai_high_no_cre) / len(ai_high_cre), 4) if ai_high_cre else None,
                    "misjudged": len(ai_high_no_cre),
                    "labeled": len(ai_high_cre),
                    "total_ai_high_score": len(ai_high),
                    "coverage": round(len(ai_high_cre) / len(ai_high), 4) if ai_high else None,
                },
                "ai_is_ad_misjudged": {
                    "false_positive_rate": round(len(ai_ad_fp) / len(ai_ad_lbl), 4) if ai_ad_lbl else None,
                    "misjudged": len(ai_ad_fp),
                    "labeled": len(ai_ad_lbl),
                    "total_ai_ad": len(ai_ad_pos),
                    "coverage": round(len(ai_ad_lbl) / len(ai_ad_pos), 4) if ai_ad_pos else None,
                },
                "false_positive_examples": fp_examples,
            },
        }
    else:
        linked_block = {
            "available": False,
            "reason": "未找到关联的 .meta.json 或 --scorecard，仅返回 CSV 表内样本统计（无原始排位与 AI 分对照）",
        }

    return {
        "report_type": "human_review_evaluation",
        "scope_definitions": {
            "unlabeled_policy": "未标注条目（空值）严格保持未标状态，绝不默认判对或判错；所有准确率均以已标注数为分母并同步报告标注覆盖率（coverage = labeled / total）。",
            "reuse_granularity": "(case_id, dim_key, dim_def_sig, intent_sha, canonical_url)：同时绑定用例意图指纹与推荐维度定义签名，防止跨维度、维度定义调整或简报变更后错误复用旧标注。",
            "dim_top_k": "单次运行内每个推荐维度（group）前 K 名（dim_rank <= K）的推荐出现记录。",
            "global_top_k": "单次运行内全部保留视频按（非降级优先 → AI评分降序 → 维度序 → 维度内序）排序后的前 K 名（global_rank <= K）。",
        },
        "csv_row_count": total_csv,
        "labeled_count": len(rel_rows),
        "csv_relevance_coverage": round(len(rel_rows) / total_csv, 4) if total_csv else None,
        "human_precision": round(rel_ok / len(rel_rows), 4) if rel_rows else None,
        "ad_labeled_count": len(ad_rows),
        "csv_ad_coverage": round(len(ad_rows) / total_csv, 4) if total_csv else None,
        "human_ad_precision": round(ad_ok / len(ad_rows), 4) if ad_rows else None,
        "creative_labeled_count": len(cre_rows),
        "csv_creative_coverage": round(len(cre_rows) / total_csv, 4) if total_csv else None,
        "human_creative_precision": round(cre_ok / len(cre_rows), 4) if cre_rows else None,
        "by_case": by_case,
        "by_platform": by_platform,
        "linked_evaluation": linked_block,
    }


def format_human_review_md(hr: dict) -> str:
    """将人工评测报告格式化为简明可读的 Markdown（同时展示准确率与标注覆盖率）。"""
    def _cell(axis: dict) -> str:
        p, cov, lab, tot = axis.get("precision"), axis.get("coverage"), axis.get("labeled", 0), axis.get("total", 0)
        if p is None:
            return f"n/a (0/{tot}, 0.0%)"
        return f"{p:.1%} ({lab}/{tot}, 覆盖 {cov:.1%})"

    lines = [
        "# 人工盲评与 AI 误判校准报告",
        "",
        f"- 盲评表总行数：`{hr['csv_row_count']}`",
        f"- 表内相关性准确率：`{hr['human_precision'] if hr['human_precision'] is not None else 'n/a'}`（已标 `{hr['labeled_count']}/{hr['csv_row_count']}`，覆盖率 `{hr['csv_relevance_coverage']}`）",
        f"- 表内广告正片准确率：`{hr['human_ad_precision'] if hr['human_ad_precision'] is not None else 'n/a'}`（已标 `{hr['ad_labeled_count']}/{hr['csv_row_count']}`，覆盖率 `{hr['csv_ad_coverage']}`）",
        f"- 表内创意参考价值率：`{hr['human_creative_precision'] if hr['human_creative_precision'] is not None else 'n/a'}`（已标 `{hr['creative_labeled_count']}/{hr['csv_row_count']}`，覆盖率 `{hr['csv_creative_coverage']}`）",
    ]
    lk = hr.get("linked_evaluation") or {}
    if not lk.get("available"):
        lines += ["", f"> {lk.get('reason', '')}"]
        return "\n".join(lines)

    if lk.get("mismatched_labels_skipped"):
        lines.append(f"- 维度定义或需求变更已隔离旧标注：`{lk['mismatched_labels_skipped']}` 条")

    ov = lk["overall_occurrences"]
    lines += [
        "",
        "## 1. 全量出现与 Top-K 准确率（均附带标注覆盖率）",
        "",
        "| 统计范围 | 商品/意图相关率 (已标/总数, 覆盖率) | 广告正片率 (已标/总数, 覆盖率) | 创意参考价值率 (已标/总数, 覆盖率) |",
        "|---|---|---|---|",
        f"| 全部推荐出现 (`overall`) | {_cell(ov['relevance'])} | {_cell(ov['is_ad'])} | {_cell(ov['creative_value'])} |",
    ]
    for k_name, s in lk["dim_top_k"].items():
        lines.append(f"| 维度内 `{k_name}` (`dim_rank`) | {_cell(s['relevance'])} | {_cell(s['is_ad'])} | {_cell(s['creative_value'])} |")
    for k_name, s in lk["global_top_k"].items():
        lines.append(f"| 单轮全局 `{k_name}` (`global_rank`) | {_cell(s['relevance'])} | {_cell(s['is_ad'])} | {_cell(s['creative_value'])} |")

    lines += [
        "",
        "## 2. 分推荐维度准确率（`by_dim`）",
        "",
        "| 维度 Key | 商品/意图相关率 | 广告正片率 | 创意参考价值率 |",
        "|---|---|---|---|",
    ]
    for dk, s in lk["by_dim"].items():
        lines.append(f"| `{dk}` | {_cell(s['relevance'])} | {_cell(s['is_ad'])} | {_cell(s['creative_value'])} |")

    cal = lk["ai_calibration"]
    hi_irr = cal["high_score_irrelevant"]
    hi_nc = cal["high_score_no_creative_value"]
    ad_fp = cal["ai_is_ad_misjudged"]

    def _fp_line(label: str, d: dict, total_key: str) -> str:
        r = d.get("false_positive_rate")
        cov = d.get("coverage")
        tot = d.get(total_key, 0)
        if r is None:
            return f"- {label}：`n/a`（已标 `0/{tot}`）"
        return f"- {label}：**`{r:.1%}`**（误判 `{d['misjudged']}/{d['labeled']}`，占全部 AI 命中 `{tot}` 条的核验覆盖率 `{cov:.1%}`）"

    lines += [
        "",
        "## 3. AI 高分与广告判别误判审计（`ai_calibration`）",
        "",
        _fp_line("AI 高分（≥7）但商品/意图不相关误判率", hi_irr, "total_ai_high_score"),
        _fp_line("AI 高分（≥7）但无相关性或无创意参考价值误判率", hi_nc, "total_ai_high_score"),
        _fp_line("AI 判为广告正片（`is_ad=true`）但人工判非广告误判率", ad_fp, "total_ai_ad"),
    ]
    return "\n".join(lines)


# ---------------- 独立推荐理由证据核验（pass / fail / unverified，不跨轮次复用） ----------------

def _parse_rationale_status(val: object) -> str:
    """解析推荐理由核验状态：仅允许通过(pass/1)、不通过(fail/0)、未核验(空/unverified)三态。"""
    s = str(val if val is not None else "").strip().lower()
    if s in ("", "unverified", "未核验"):
        return "unverified"
    if s in ("pass", "1", "true", "通过"):
        return "pass"
    if s in ("fail", "0", "false", "不通过"):
        return "fail"
    raise ValueError(f"非法的推荐理由核验状态 {val!r}，仅允许 pass(1) / fail(0) / unverified(留空)")


def _eligible_rationale_occurrences(occurrences: list[dict]) -> list[dict]:
    return [
        o for o in occurrences
        if not o.get("rank_fallback") and (o.get("ai_reference") or o.get("ai_reason"))
    ]


def export_rationale_csv(scorecard: dict, out_path: Path, sample: int = 40, seed: int = 42,
                         meta_out: Path | None = None) -> int:
    """导出独立于三维盲评的推荐理由证据核验表（含具体 run_id 与当次生成的 ai_reference / ai_reason）。

    每条记录以 rationale_id = sha12(run_id, occurrence_id, canonical_url, ai_reference, ai_reason) 唯一标识，
    严格绑定当次运行实例与文本内容，绝不跨轮次复用。
    """
    eligible = _eligible_rationale_occurrences(_collect_occurrences(scorecard))
    rng = random.Random(seed)
    by_case: dict[str, list[dict]] = {}
    for o in eligible:
        by_case.setdefault(o["case_id"], []).append(o)
    for items in by_case.values():
        rng.shuffle(items)

    picked_occs: list[dict] = []
    c_keys = sorted(by_case.keys())
    while len(picked_occs) < sample and any(by_case.values()):
        for ck in c_keys:
            if by_case[ck] and len(picked_occs) < sample:
                picked_occs.append(by_case[ck].pop(0))

    rows = [
        {
            "rationale_id": o["rationale_id"],
            "run_id": o["run_id"],
            "occurrence_id": o["occurrence_id"],
            "case_id": o["case_id"],
            "dim": o["dim_key"],
            "dim_name": o["dim_name"],
            "dim_rank": o["dim_rank"],
            "platform": o["platform"],
            "url": o["url"],
            "title": o["title"],
            "channel": o["channel"],
            "ai_reference": o["ai_reference"],
            "ai_reason": o["ai_reason"],
            "audit_status": "",
            "audit_note": "",
        }
        for o in picked_occs
    ]
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=RATIONALE_AUDIT_FIELDS)
        w.writeheader()
        w.writerows(rows)

    meta_path = meta_out or _meta_path_for_review(out_path)
    _write_json_atomic(meta_path, {
        "schema_version": "1.0",
        "audit_type": "rationale_evidence",
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "rationale_csv": str(out_path),
        "exported_count": len(rows),
        "total_eligible_occurrences": len(eligible),
        "eligible_occurrences": eligible,
    })
    return len(rows)


def _rationale_slice(items: list[dict], status_of) -> dict:
    total = len(items)
    statuses = [status_of(x) for x in items]
    p_n = sum(1 for s in statuses if s == "pass")
    f_n = sum(1 for s in statuses if s == "fail")
    v_n = p_n + f_n
    return {
        "pass": p_n,
        "fail": f_n,
        "verified": v_n,
        "unverified": total - v_n,
        "total": total,
        "verification_coverage": round(v_n / total, 4) if total else None,
        "pass_rate": round(p_n / v_n, 4) if v_n else None,
        "fail_rate": round(f_n / v_n, 4) if v_n else None,
    }


def score_rationale_csv(audit_csv: Path, meta_path: Path | None = None,
                        scorecard: dict | None = None) -> dict:
    """统计推荐理由证据核验结果（pass / fail / unverified），严格按 (rationale_id, run_id) 关联，不跨轮次复用。"""
    by_rat_id: dict[str, dict] = {}
    csv_rows = []
    with open(audit_csv, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            st = _parse_rationale_status(row.get("audit_status"))
            rid = (row.get("rationale_id") or "").strip()
            run_id = (row.get("run_id") or "").strip()
            occ_id = (row.get("occurrence_id") or "").strip()
            raw_u = (row.get("url") or "").strip()
            c_url = searchers.canonical(raw_u) or raw_u
            ai_ref = (row.get("ai_reference") or "").strip()
            ai_rsn = (row.get("ai_reason") or "").strip()
            if not rid and run_id and occ_id:
                rid = _rationale_id_of(run_id, occ_id, c_url, ai_ref, ai_rsn)
            rec = {
                "rationale_id": rid,
                "run_id": run_id,
                "occurrence_id": occ_id,
                "case_id": (row.get("case_id") or "unknown").strip(),
                "dim": (row.get("dim") or "default").strip(),
                "url": raw_u,
                "title": (row.get("title") or "").strip(),
                "ai_reference": ai_ref,
                "audit_status": st,
                "audit_note": (row.get("audit_note") or "").strip(),
            }
            csv_rows.append(rec)
            if rid and st in ("pass", "fail"):
                by_rat_id[rid] = rec

    csv_summary = _rationale_slice(csv_rows, lambda r: r["audit_status"])

    eligible: list[dict] = []
    if scorecard is not None:
        eligible = _eligible_rationale_occurrences(_collect_occurrences(scorecard))
    else:
        cand_meta = meta_path or _meta_path_for_review(audit_csv)
        if cand_meta and cand_meta.is_file():
            try:
                m_obj = json.loads(cand_meta.read_text(encoding="utf-8"))
                eligible = list(m_obj.get("eligible_occurrences") or [])
            except (OSError, ValueError):
                eligible = []

    def _occ_status(occ: dict) -> str:
        ent = by_rat_id.get(occ.get("rationale_id", ""))
        if ent and ent["run_id"] == occ["run_id"]:
            return ent["audit_status"]
        return "unverified"

    failed_examples = [
        {
            "run_id": r["run_id"], "case_id": r["case_id"], "dim": r["dim"],
            "url": r["url"], "title": r["title"], "ai_reference": r["ai_reference"],
            "audit_note": r["audit_note"],
        }
        for r in csv_rows if r["audit_status"] == "fail"
    ][:10]

    run_block: dict
    if eligible:
        by_dim = {}
        by_case = {}
        for o in eligible:
            by_dim.setdefault(o["dim_key"], []).append(o)
            by_case.setdefault(o["case_id"], []).append(o)
        run_block = {
            "available": True,
            "overall": _rationale_slice(eligible, _occ_status),
            "by_dim": {k: _rationale_slice(v, _occ_status) for k, v in sorted(by_dim.items())},
            "by_case": {k: _rationale_slice(v, _occ_status) for k, v in sorted(by_case.items())},
        }
    else:
        run_block = {"available": False}

    return {
        "report_type": "rationale_evidence_audit",
        "policy": "按具体 run_id + occurrence_id + 推荐理由文本哈希（rationale_id）精确关联，仅限当次运行有效，不跨轮次复用；unverified 保持中立。",
        "csv_summary": csv_summary,
        "run_level": run_block,
        "failed_examples": failed_examples,
    }


def format_rationale_audit_md(rep: dict) -> str:
    cs = rep["csv_summary"]
    pr = f"{cs['pass_rate']:.1%}" if cs["pass_rate"] is not None else "n/a"
    fr = f"{cs['fail_rate']:.1%}" if cs["fail_rate"] is not None else "n/a"
    cov = f"{cs['verification_coverage']:.1%}" if cs["verification_coverage"] is not None else "n/a"
    lines = [
        "# 推荐理由证据核验报告（单次运行绑定，不跨轮次复用）",
        "",
        f"- 核验表样本数：`{cs['total']}`（通过 `{cs['pass']}` / 不通过 `{cs['fail']}` / 未核验 `{cs['unverified']}`，表内核验率 `{cov}`）",
        f"- 已核验样本通过率：**`{pr}`**；证据不符/幻觉率：**`{fr}`**",
    ]
    rl = rep.get("run_level") or {}
    if rl.get("available"):
        ov = rl["overall"]
        ov_cov = f"{ov['verification_coverage']:.1%}" if ov["verification_coverage"] is not None else "n/a"
        ov_pr = f"{ov['pass_rate']:.1%}" if ov["pass_rate"] is not None else "n/a"
        lines.append(f"- 占全量含理由推荐条目（`{ov['total']}` 条）核验覆盖率：`{ov_cov}`（`{ov['verified']}/{ov['total']}`，通过率 `{ov_pr}`）")
    return "\n".join(lines)


def _load_results_from_paths(paths: list[str]) -> list[tuple[Path, dict]]:
    files: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            files.extend(sorted(p.glob("*/result.json")))
            if (p / "result.json").is_file():
                files.append(p / "result.json")
        elif p.is_file():
            files.append(p)
    seen, out = set(), []
    for f in files:
        rf = str(f.resolve())
        if rf in seen:
            continue
        seen.add(rf)
        try:
            out.append((f.resolve(), json.loads(f.read_text(encoding="utf-8"))))
        except (OSError, ValueError):
            continue
    return out


def _match_case_for_run(result: dict, cases: list[dict], result_path: str | Path | None = None) -> dict | None:
    """按显式 eval_case_id、文字 (query, query_type) 或图片 SHA-256 / brief 匹配评测集用例。"""
    explicit_id = (result.get("eval_case_id") or "").strip()
    if explicit_id:
        for c in cases:
            if c.get("id") == explicit_id:
                return c

    q = (result.get("query") or "").strip().lower()
    if q:
        qtype = (result.get("query_type") or "product").strip().lower()
        for c in cases:
            if (c.get("mode", "text") != "image"
                    and (c.get("query") or "").strip().lower() == q
                    and (c.get("query_type") or "product").strip().lower() == qtype):
                return c
        return None

    if result.get("image"):
        run_img_sha = ""
        if result_path:
            cand_img = Path(result_path).resolve().parent / str(result["image"])
            if cand_img.is_file():
                run_img_sha = _file_sha256(cand_img)
        if run_img_sha:
            for c in cases:
                if c.get("mode") != "image":
                    continue
                c_sha = (c.get("image_sha256") or "").strip().lower()
                if not c_sha and c.get("image") and (ROOT / c["image"]).is_file():
                    c_sha = _file_sha256(ROOT / c["image"])
                if c_sha and c_sha == run_img_sha:
                    return c
        rbrief = (result.get("brief") or "").strip()
        if rbrief:
            for c in cases:
                if c.get("mode") == "image" and (c.get("brief") or "").strip() == rbrief:
                    return c
    return None


def _validate_eval_dir(eval_dir: Path, prod_runs_dir: Path | None = None) -> None:
    """禁止 eval_dir 指向生产 RUNS_DIR 或其上级目录，杜绝误写与误删生产历史。"""
    prod = (prod_runs_dir or config.RUNS_DIR).resolve()
    target = eval_dir.resolve()
    if target == prod or prod.is_relative_to(target):
        raise ValueError(
            f"--eval-dir（{target}）不能等于生产 RUNS_DIR（{prod}）或其上级目录，请使用独立子目录如 {prod / '_eval'}"
        )


def _check_writable_file(path: Path) -> None:
    """开跑前校验输出文件路径可写，避免花掉配额后落盘才失败。"""
    if path.exists() and path.is_dir():
        raise OSError(f"输出路径是目录而非文件：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    probe = path.with_suffix(path.suffix + ".writecheck")
    try:
        probe.write_text("", encoding="utf-8")
    finally:
        probe.unlink(missing_ok=True)


def _write_json_atomic(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _prune_eval_runs(eval_dir: Path, keep_days: int, prod_runs_dir: Path | None = None) -> int:
    """仅清理 eval_dir 下超过 keep_days 天且 result.json 明确带 eval_run=true 的评测子目录。"""
    if keep_days <= 0 or not eval_dir.is_dir():
        return 0
    _validate_eval_dir(eval_dir, prod_runs_dir=prod_runs_dir)
    import shutil
    cutoff = time.time() - keep_days * 86400
    removed = 0
    for child in eval_dir.iterdir():
        if child.is_symlink() or not child.is_dir():
            continue
        res_file = child / "result.json"
        if not res_file.is_file() or res_file.is_symlink():
            continue
        try:
            if child.stat().st_mtime >= cutoff:
                continue
            data = json.loads(res_file.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("eval_run") is not True:
                continue
            shutil.rmtree(child)
            removed += 1
        except (OSError, ValueError):
            continue
    return removed


@contextmanager
def isolated_eval_env(eval_dir: Path):
    """隔离 --live 的结果目录；重定向 stats.DB 仅作兜底防御（eval_run=True 已直接跳过 log_video_search）。"""
    eval_dir.mkdir(parents=True, exist_ok=True)
    orig_runs = config.RUNS_DIR
    orig_db = stats.DB
    orig_inited = stats._inited_db
    config.RUNS_DIR = eval_dir
    stats.DB = eval_dir / "_eval_stats.sqlite3"
    stats._inited_db = None
    try:
        yield eval_dir
    finally:
        config.RUNS_DIR = orig_runs
        stats.DB = orig_db
        stats._inited_db = orig_inited


def _format_scorecard_md(sc: dict) -> str:
    agg = sc["aggregate"]
    prov = sc.get("provenance") or {}
    cond = agg.get("conditions") or {}
    lines = [
        f"# 搜索质量计分卡（{agg['run_count']} 次成功运行"
        + (f"，{len(sc.get('failed_runs') or [])} 次失败" if sc.get("failed_runs") else "") + "）", "",
        f"- 模型：`vision={prov.get('vision_model', 'unknown')}` / `text={prov.get('text_model', 'unknown')}`",
        f"- 提示词指纹：`analyze={prov.get('analyze_prompt_sha', 'unknown')}` / `rank={prov.get('rank_prompt_sha', 'unknown')}`",
    ]
    if prov.get("dataset_sha"):
        lines.append(f"- 评测集：`version={prov.get('dataset_version')}` / `sha={prov.get('dataset_sha')}`")
    lines.append(
        f"- 运行条件：`depths={cond.get('depths') or 'unknown'}` / `targets={cond.get('targets') or 'default'}` / "
        f"`fresh={sc.get('fresh', 'unknown')}` / `cache_hits={cond.get('total_cache_hits', 0)}`"
    )
    yt_bk = agg.get("youtube_backends") or {}
    if yt_bk.get("api") or yt_bk.get("ytdlp"):
        lines.append(f"- YouTube 后端：`api={yt_bk['api']}` / `ytdlp={yt_bk['ytdlp']}` / `fallback={yt_bk['api_fallbacks']}`"
                     + ("（⚠️ 混用两种后端）" if yt_bk.get("mixed") else ""))
    if cond.get("repeated_cases_with_cache_hits"):
        lines.append(f"- ⚠️ 缓存伪重复警示：{cond['repeated_cases_with_cache_hits']} 在多轮重复中命中磁盘缓存，组内σ可能偏低")
    lines += [
        "",
        "## 核心指标（CORE_METRICS，历史兼容）",
        "",
        "| 指标 | 均值 | 用例内σ | 最小 | 最大 | 样本数 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    for key, label, _ in CORE_METRICS:
        m = agg["metrics"].get(key)
        if not m:
            continue
        std_s = f"{m['within_std']:.3f}" if m.get("within_std") is not None else "n/a(1轮)"
        lines.append(f"| {label} | {m['mean']:.3f} | {std_s} | {m['min']:.3f} | {m['max']:.3f} | {m['n']} |")

    diag = agg.get("diagnostics") or {}
    if any(diag.values()):
        lines += [
            "",
            "## 补充结构诊断指标（DIAGNOSTIC_METRICS）",
            "",
            "| 指标 | 均值 | 用例内σ | 最小 | 最大 | 样本数 |",
            "|---|---:|---:|---:|---:|---:|",
        ]
        for key, label, _ in DIAGNOSTIC_METRICS:
            m = diag.get(key)
            if not m:
                continue
            std_s = f"{m['within_std']:.3f}" if m.get("within_std") is not None else "n/a(1轮)"
            lines.append(f"| {label} | {m['mean']:.3f} | {std_s} | {m['min']:.3f} | {m['max']:.3f} | {m['n']} |")

    lines.append(
        "\n> 可比性说明：历史横向对比须对齐评测集指纹、模型、Prompt 指纹、检索深度/目标数、附加筛选与缓存条件；"
        "AI 自评分仅在同模型同重排提示词下可参考，跨版本验收请以独立保存的人工盲评报告为准。"
    )
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="D1 搜索质量评测、人工盲评、推荐理由核验与基线对比工具")
    ap.add_argument("--from-runs", nargs="+", help="离线分析已有 runs/ 目录或 result.json 路径")
    ap.add_argument("--live", action="store_true", help="真跑评测集采集基线（默认隔离写入 runs/_eval/）")
    ap.add_argument("--dataset", default=str(DEFAULT_DATASET))
    ap.add_argument("--cases", default="", help="逗号分隔只跑指定用例 id（不存在的 id 直接报错）")
    ap.add_argument("--depth", default="quick", choices=tuple(pipeline.DEPTHS))
    ap.add_argument("--target-count", type=int, default=50, help="目标结果总数（默认 50，传 0 表示不设目标）")
    ap.add_argument("--sources", default="default", help="default / all / 逗号分隔渠道 key")
    ap.add_argument("--repeats", type=int, default=1, help="每个用例重复次数（>=2 时默认开启 --fresh 防止缓存伪重复）")
    ap.add_argument("--fresh", action="store_true", help="在每个检索工作线程内绕过磁盘缓存")
    ap.add_argument("--allow-cache-in-repeats", action="store_true", help="仅在显式评测缓存行为时允许 repeats>=2 复用磁盘缓存")
    ap.add_argument("--dry-run", action="store_true", help="仅预估成本与 YouTube 配额，不执行")
    ap.add_argument("--yt-reserve", type=int, default=None, help="给生产预留的 YouTube 日配额单位（默认日上限的 20%%，传 0 关闭预留）")
    ap.add_argument("--force", action="store_true", help="YouTube 预计配额超过可用上限时仍强制执行")
    ap.add_argument("--eval-dir", default="", help="--live 独立结果目录（默认 <RUNS_DIR>/_eval）")
    ap.add_argument("--keep-days", type=int, default=0, help="显式开启时清理 --eval-dir 中超过 N 天且带 eval_run=true 的旧评测目录（默认 0=不清理）")
    ap.add_argument("--out", default="", help="输出 JSON/CSV 文件路径（人工评测与 AI 计分卡分别独立保存）")
    ap.add_argument("--compare", nargs=2, metavar=("BASE", "CANDIDATE"), help="按用例配对对比两份 JSON 计分卡")
    ap.add_argument("--dim-schema", default="", help="可选显式指定推荐维度定义版本标识（维度规则大改时隔离旧标注）")
    ap.add_argument("--export-review", metavar="SCORECARD", help="从计分卡导出隐藏 AI 分数与原始排名的三维盲评 CSV")
    ap.add_argument("--sample", type=int, default=80)
    ap.add_argument("--seed", type=int, default=42, help="抽样与乱序随机种子（默认 42）")
    ap.add_argument("--labels-store", default=str(DEFAULT_LABELS_STORE),
                    help="可复用人工标注 CSV 路径（默认 tests/eval_labels.csv，传空串禁用增量去重）")
    ap.add_argument("--meta", default="", help="显式指定关联侧车 .meta.json 路径（默认与 CSV 同目录同名）")
    ap.add_argument("--score-review", metavar="LABELS_CSV", help="统计三维盲评 CSV 的客观准确率与 AI 高分误判率")
    ap.add_argument("--scorecard", default="", help="评分时可选关联的计分卡 JSON")
    ap.add_argument("--merge-to", default="", help="--score-review 时将有效标注幂等合并写入指定标注库 CSV")
    ap.add_argument("--export-rationale", metavar="SCORECARD", help="导出独立于三维盲评的推荐理由证据核验 CSV（绑定单次运行）")
    ap.add_argument("--score-rationale", metavar="RATIONALE_CSV", help="统计推荐理由证据核验结果（pass / fail / unverified）")
    ap.add_argument("--md", action="store_true", help="--score-review 或 --score-rationale 输出 Markdown 格式报告")
    a = ap.parse_args()

    if a.compare:
        base = json.loads(Path(a.compare[0]).read_text(encoding="utf-8"))
        cand = json.loads(Path(a.compare[1]).read_text(encoding="utf-8"))
        comp = compare_scorecards(base, cand)
        print(format_compare_md(comp))
        if a.out:
            _write_json_atomic(Path(a.out), comp)
        return 0

    if a.export_review:
        sc = json.loads(Path(a.export_review).read_text(encoding="utf-8"))
        out = Path(a.out) if a.out else (config.RUNS_DIR / "_eval" / "review_sheet.csv")
        store_p = Path(a.labels_store) if a.labels_store.strip() else None
        meta_p = Path(a.meta) if a.meta.strip() else _meta_path_for_review(out)
        cnt = export_review_csv(
            sc, out, sample=a.sample, seed=a.seed, labels_store=store_p,
            meta_out=meta_p, dim_schema=a.dim_schema,
        )
        print(f"已导出 {cnt} 条盲评待标样本 -> {out}（关联侧车：{meta_p}）")
        return 0

    if a.score_review:
        lbl_path = Path(a.score_review)
        meta_p = Path(a.meta) if a.meta.strip() else None
        sc_obj = json.loads(Path(a.scorecard).read_text(encoding="utf-8")) if a.scorecard.strip() else None
        store_p = Path(a.labels_store) if (a.labels_store.strip() and Path(a.labels_store).resolve() != lbl_path.resolve()) else None
        res = score_review_csv(
            lbl_path, meta_path=meta_p, scorecard=sc_obj,
            labels_store_path=store_p, dim_schema=a.dim_schema,
        )
        if a.merge_to.strip():
            res["merged_store"] = merge_labels_store(lbl_path, Path(a.merge_to))
        if a.out:
            _write_json_atomic(Path(a.out), res)
        if a.md:
            print(format_human_review_md(res))
        else:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if a.export_rationale:
        sc = json.loads(Path(a.export_rationale).read_text(encoding="utf-8"))
        out = Path(a.out) if a.out else (config.RUNS_DIR / "_eval" / "rationale_audit.csv")
        meta_p = Path(a.meta) if a.meta.strip() else _meta_path_for_review(out)
        cnt = export_rationale_csv(sc, out, sample=a.sample, seed=a.seed, meta_out=meta_p)
        print(f"已导出 {cnt} 条推荐理由证据核验样本 -> {out}（关联侧车：{meta_p}）")
        return 0

    if a.score_rationale:
        rat_path = Path(a.score_rationale)
        meta_p = Path(a.meta) if a.meta.strip() else None
        sc_obj = json.loads(Path(a.scorecard).read_text(encoding="utf-8")) if a.scorecard.strip() else None
        try:
            res = score_rationale_csv(rat_path, meta_path=meta_p, scorecard=sc_obj)
        except ValueError as e:
            print(f"参数错误：{e}", file=sys.stderr)
            return 2
        if a.out:
            _write_json_atomic(Path(a.out), res)
        if a.md:
            print(format_rationale_audit_md(res))
        else:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if a.from_runs:
        results = _load_results_from_paths(a.from_runs)
        if not results:
            print("未找到任何有效 result.json", file=sys.stderr)
            return 1
        ds_cases = []
        if a.dataset and Path(a.dataset).is_file():
            try:
                ds_cases = json.loads(Path(a.dataset).read_text(encoding="utf-8")).get("cases") or []
            except (OSError, ValueError):
                ds_cases = []
        matched_pairs = [(p, r, _match_case_for_run(r, ds_cases, result_path=p)) for p, r in results]
        scored = [score_result(r, mc, result_path=str(p), dim_schema=a.dim_schema) for p, r, mc in matched_pairs]
        matched_cases = [mc for _, _, mc in matched_pairs if mc]
        all_have_fresh = all(isinstance(r.get("fresh"), bool) for _, r in results)
        fresh_vals = {r.get("fresh") for _, r in results if isinstance(r.get("fresh"), bool)}
        offline_fresh = next(iter(fresh_vals)) if (all_have_fresh and len(fresh_vals) == 1) else "unknown"
        sc = {
            "mode": "from_runs",
            "dataset": str(a.dataset) if a.dataset else None,
            "fresh": offline_fresh,
            "provenance": collect_offline_provenance(results, a.dataset, matched_cases),
            "aggregate": aggregate_scores(scored),
            "runs": scored,
        }
        if a.out:
            _write_json_atomic(Path(a.out), sc)
        print(_format_scorecard_md(sc))
        return 0

    if a.live:
        ds = json.loads(Path(a.dataset).read_text(encoding="utf-8"))
        all_cases = ds.get("cases") or []
        valid_ids = [c["id"] for c in all_cases]
        wanted = [c.strip() for c in a.cases.split(",") if c.strip()]
        bad_ids = [cid for cid in wanted if cid not in valid_ids]
        if bad_ids:
            print(f"未知用例 ID：{', '.join(bad_ids)}；可用值：{', '.join(valid_ids)}", file=sys.stderr)
            return 2
        wanted_set = set(wanted)
        cases = []
        for c in all_cases:
            if wanted_set and c["id"] not in wanted_set:
                continue
            if c.get("mode") == "image":
                img_p = ROOT / c["image"]
                if not img_p.is_file():
                    if c.get("optional"):
                        print(f"[skip] 可选图片用例 {c['id']} 缺少图片：{img_p}", file=sys.stderr)
                        continue
                    print(f"中止：必需图片用例 {c['id']} 缺少图片文件：{img_p}", file=sys.stderr)
                    return 2
                expected_sha = (c.get("image_sha256") or "").strip().lower()
                if expected_sha and _file_sha256(img_p) != expected_sha:
                    print(f"中止：图片用例 {c['id']} 文件哈希与评测集不一致：{img_p}", file=sys.stderr)
                    return 2
            cases.append(c)
        if not cases:
            print("没有可执行的评测用例", file=sys.stderr)
            return 1
        sources = (list(pipeline.DEFAULT_SOURCES) if a.sources == "default"
                   else list(searchers.SOURCES) if a.sources == "all"
                   else [s.strip() for s in a.sources.split(",") if s.strip()])
        bad_srcs = [s for s in sources if s not in searchers.SOURCES]
        if bad_srcs:
            print(f"未知渠道：{', '.join(bad_srcs)}；可用值：{', '.join(searchers.SOURCES)}", file=sys.stderr)
            return 2
        repeats = max(1, a.repeats)
        effective_fresh = bool(a.fresh or (repeats >= 2 and not a.allow_cache_in_repeats))
        if repeats >= 2 and not a.fresh and not a.allow_cache_in_repeats:
            print(
                "[eval] 提示：--repeats >= 2 已自动开启 --fresh 绕过检索磁盘缓存，防止重复轮次命中同源缓存造成伪重复"
                "（如需测试缓存行为可传 --allow-cache-in-repeats）。",
                file=sys.stderr,
            )
        target_count = a.target_count if a.target_count > 0 else None
        cost = estimate_live_cost(cases, a.depth, sources, repeats, yt_reserve=a.yt_reserve)
        cost["effective_fresh"] = effective_fresh
        if a.dry_run:
            print(json.dumps(cost, ensure_ascii=False, indent=2))
            return 0
        if (config.YOUTUBE_API_KEY and "youtube" in sources
                and cost["yt_projected_total"] > cost["yt_effective_limit"] and not a.force):
            print(
                f"中止：今日已用 YouTube 配额 {cost['yt_used_today']} + 本次预计 {cost['est_yt_quota_units']} "
                f"= {cost['yt_projected_total']} > 评测可用上限 {cost['yt_effective_limit']} "
                f"（日上限 {cost['yt_daily_quota']} − 生产预留 {cost['yt_reserve']}）。"
                "配额耗尽后将静默回退 yt-dlp 影响生产与基线。请缩减 --cases / --repeats、调小 --yt-reserve 或加 --force。",
                file=sys.stderr,
            )
            return 2

        eval_dir = Path(a.eval_dir) if a.eval_dir else (config.RUNS_DIR / "_eval")
        try:
            _validate_eval_dir(eval_dir)
        except ValueError as e:
            print(f"中止：{e}", file=sys.stderr)
            return 2
        out_path = Path(a.out) if a.out else (eval_dir / f"scorecard_{time.strftime('%Y%m%d-%H%M%S')}.json")
        try:
            _check_writable_file(out_path)
        except OSError as e:
            print(f"中止：输出路径不可写（{e}）", file=sys.stderr)
            return 2
        if a.keep_days > 0:
            _prune_eval_runs(eval_dir, a.keep_days)

        prov = collect_provenance(a.dataset, cases)
        scored: list[dict] = []
        failed_runs: list[dict] = []
        print(f"[eval] 隔离目录：{eval_dir}；预计 {cost['total_runs']} 次检索（含图片 {cost['image_cases'] * repeats} 次）、"
              f"约 {cost['est_llm_calls']} 次 LLM、fresh={effective_fresh}、"
              f"YouTube 配额上限 {cost['est_yt_quota_units']}/{cost['yt_effective_limit']}（今日已用 {cost['yt_used_today']}，生产预留 {cost['yt_reserve']}）",
              file=sys.stderr)

        def _build_sc() -> dict:
            return {
                "mode": "live", "dataset": str(a.dataset), "depth": a.depth,
                "target_count": target_count, "sources": sources, "repeats": repeats,
                "fresh": effective_fresh, "eval_dir": str(eval_dir),
                "provenance": prov, "cost_estimate": cost,
                "aggregate": aggregate_scores(scored),
                "runs": scored, "failed_runs": failed_runs,
            }

        write_failed = False
        with isolated_eval_env(eval_dir):
            for c in cases:
                for rep in range(repeats):
                    print(f"[eval] {c['id']} ({rep + 1}/{repeats})...", file=sys.stderr)
                    try:
                        extra_meta = {
                            "eval_run": True,
                            "eval_case_id": c["id"],
                            "fresh": effective_fresh,
                            "eval_provenance": prov,
                        }
                        if c.get("mode") == "image":
                            res = pipeline.run_search(
                                str(ROOT / c["image"]), brief=c.get("brief", ""),
                                platforms=tuple(sources), depth=a.depth,
                                target_count=target_count, extra=extra_meta, fresh=effective_fresh,
                            )
                        else:
                            res = pipeline.run_search(
                                None, brief=c.get("brief", ""), platforms=tuple(sources),
                                depth=a.depth, target_count=target_count,
                                query=c["query"], query_type=c.get("query_type", "product"),
                                extra=extra_meta, fresh=effective_fresh,
                            )
                        item = score_result(
                            res, c, result_path=str(eval_dir / res["run_id"] / "result.json"),
                            dim_schema=a.dim_schema,
                        )
                        item["repeat"] = rep + 1
                        scored.append(item)
                    except Exception as e:
                        err_rec = {
                            "case_id": c["id"], "repeat": rep + 1, "status": "error",
                            "error": f"{type(e).__name__}: {str(e)[:300]}",
                        }
                        failed_runs.append(err_rec)
                        print(f"[eval] ⚠️ {c['id']} 第 {rep + 1} 轮失败（已隔离并保留已完成结果）：{err_rec['error']}",
                              file=sys.stderr)
                    try:
                        _write_json_atomic(out_path, _build_sc())
                    except OSError as e:
                        write_failed = True
                        print(f"[eval] ⚠️ 写入计分卡失败：{e}", file=sys.stderr)

        sc = _build_sc()
        print(_format_scorecard_md(sc))
        print(f"\n计分卡已保存：{out_path}", file=sys.stderr)
        return 0 if (scored and not failed_runs and not write_failed) else 1

    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
