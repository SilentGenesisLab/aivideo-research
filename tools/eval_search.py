"""D1 搜索质量评测与基线对比工具。

支持 5 种模式：
  1. --from-runs <dir_or_json...>   离线零费用分析历史 runs/*/result.json（可配合 --dataset 自动匹配用例语种/地区）
  2. --live [--repeats 2] [--fresh] 真跑固定评测集：独立结果目录（默认 runs/_eval/）、每轮异常隔离 + 增量落盘、YouTube 配额保护
  3. --live --dry-run               预估 LLM 次数与 YouTube Data API 配额消耗（每次搜索 101 单位），不发起真实请求
  4. --compare <base.json> <new.json>  按 (用例ID, depth) 配对对比，以均值差标准误（2·SE）判定波动带
  5. --export-review / --score-review  导出人工抽样标注 CSV（兼容 --live 与 --from-runs 计分卡）并计算客观精确率

退出码约定：
  - 0：全部执行成功
  - 1：没有可执行用例、存在失败轮次（failed_runs 非空）或运行中写盘失败
  - 2：参数错误（未知用例/渠道）、缺少必需评测图、--eval-dir 指向生产目录、输出路径不可写或 YouTube 配额预检超限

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
LLM_SELF_SCORE_METRICS = frozenset({"avg_score", "high_score_rate", "ad_rate"})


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


def collect_provenance() -> dict:
    commit = ""
    try:
        r = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            commit = r.stdout.strip()
    except Exception:
        pass
    return {
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S"),
        "git_commit": commit,
        "vision_model": config.VISION_MODEL,
        "text_model": config.TEXT_MODEL,
        "analyze_prompt_sha": _sha12(
            analyze.SYSTEM, analyze.PROMPT, analyze.BRAND_PROMPT,
            analyze.PRODUCT_PROMPT, analyze.TEXT_OUTPUT,
        ),
        "rank_prompt_sha": _sha12(rank.SYSTEM, rank.PROMPT),
    }


def _compact_videos(result: dict) -> list[dict]:
    return [
        {**{k: v.get(k) for k in ("platform", "url", "title", "channel", "score",
                                  "rank_fallback", "is_ad", "reference")},
         "_dim": g.get("name", g.get("key", ""))}
        for g in (result.get("groups") or []) for v in (g.get("videos") or [])
    ]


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


def score_result(result: dict, case: dict | None = None, result_path: str | None = None) -> dict:
    """从单份 result.json 计算完整质量指标（AI 自评分严格排除 rank_fallback 条目）。"""
    case = case or {}
    st = result.get("stats") or {}
    vids = [v for g in (result.get("groups") or []) for v in (g.get("videos") or [])]
    n = len(vids)
    non_fb = [v for v in vids if not v.get("rank_fallback") and v.get("score") is not None]
    fb_n = n - len(non_fb)

    scores = [float(v["score"]) for v in non_fb]
    avg_score = round(sum(scores) / len(scores), 3) if scores else None
    high_score_rate = round(sum(1 for s in scores if s >= 7) / len(scores), 4) if scores else None
    ad_rate = round(sum(1 for v in non_fb if v.get("is_ad")) / len(non_fb), 4) if non_fb else None
    fb_rate = round(fb_n / n, 4) if n else 0.0

    embeddable = sum(1 for v in vids if player.embed_url(searchers.canonical(v.get("url") or "")))
    dur_cov = round(sum(1 for v in vids if v.get("duration") is not None) / n, 4) if n else 0.0
    views_cov = round(sum(1 for v in vids if v.get("views") is not None) / n, 4) if n else 0.0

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
    by_source = st.get("by_source") or {}
    depth = ((result.get("options") or {}).get("depth") or "").strip().lower() or None

    out = {
        "run_id": result.get("run_id", ""),
        "case_id": case.get("id") or result.get("run_id", ""),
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
        "ad_rate": ad_rate,
        "rank_fallback_count": fb_n,
        "rank_fallback_rate": fb_rate,
        "embeddable_rate": round(embeddable / n, 4) if n else 0.0,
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
        "youtube_backends": _yt_backend_summary(by_source),
        "by_source": by_source,
        "videos": _compact_videos(result),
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
        # 同一 case_id 仅有一种深度时保持纯净 key=cid，混有多种深度时用 cid@depth 区分，
        # 同时每条记录固定存 case_id 与 depth 字段供 compare_scorecards 精确按 (case_id, depth) 配对。
        key_name = f"{cid}@{dep}" if (dep and len(depths_by_cid[cid]) > 1) else cid
        case_summary[key_name] = {
            "case_id": cid,
            "depth": dep or None,
            "runs": len(cruns),
            "target_market": cruns[0].get("target_market"),
            "target_languages": cruns[0].get("target_languages"),
            "metrics": {
                k: _sample_stats([float(r[k]) for r in cruns if r.get(k) is not None])
                for k, _, _ in CORE_METRICS
            },
        }

    metrics = {}
    for key, _, _ in CORE_METRICS:
        case_means = []
        within_vars = []
        all_vals = []
        for cs in case_summary.values():
            m = cs["metrics"].get(key)
            if not m:
                continue
            case_means.append(m["mean"])
            if m["std"] is not None:
                within_vars.append(m["std"] ** 2)
        for r in runs:
            if r.get(key) is not None:
                all_vals.append(float(r[key]))
        if not case_means:
            metrics[key] = None
            continue
        mean = sum(case_means) / len(case_means)
        # 仅当存在 >= 2 轮重复的用例时才给出真实重复波动估计（合并均方根 std）；否则为 None
        within_std = round(math.sqrt(sum(within_vars) / len(within_vars)), 4) if within_vars else None
        metrics[key] = {
            "mean": round(mean, 4),
            "within_std": within_std,
            "std": within_std,  # 兼容旧字段名，明确只代表用例内重复波动而非用例间方差
            "min": round(min(all_vals), 4),
            "max": round(max(all_vals), 4),
            "n": len(all_vals),
            "cases_n": len(case_means),
            "repeated_cases_n": len(within_vars),
        }

    src_acc: dict[str, dict] = {}
    yt_bk = {"api": 0, "ytdlp": 0, "cache": 0, "api_fallbacks": 0}
    for r in runs:
        yb = r.get("youtube_backends") or {}
        for k in yt_bk:
            yt_bk[k] += int(yb.get(k) or 0)
        for pf, s in (r.get("by_source") or {}).items():
            a = src_acc.setdefault(pf, {
                "tasks": 0, "ok_tasks": 0, "error_tasks": 0, "zero_tasks": 0,
                "skipped_tasks": 0, "cache_hits": 0, "raw": 0, "kept": 0,
                "unique_kept": 0, "ms_list": [],
            })
            for k in ("tasks", "ok_tasks", "error_tasks", "zero_tasks",
                      "skipped_tasks", "cache_hits", "raw", "kept", "unique_kept"):
                a[k] += int(s.get(k) or 0)
            if (s.get("ok_tasks") or 0) + (s.get("error_tasks") or 0) > 0 and s.get("avg_ms") is not None:
                a["ms_list"].append(int(s["avg_ms"]))
    by_source = {}
    for pf, a in src_acc.items():
        executed = a["ok_tasks"] + a["error_tasks"]
        ok = a["ok_tasks"]
        by_source[pf] = {
            "tasks": a["tasks"], "ok_tasks": ok, "error_tasks": a["error_tasks"],
            "zero_tasks": a["zero_tasks"], "skipped_tasks": a["skipped_tasks"],
            "cache_hits": a["cache_hits"], "raw": a["raw"], "kept": a["kept"],
            "unique_kept": a["unique_kept"],
            "error_rate": round(a["error_tasks"] / executed, 4) if executed else 0.0,
            "zero_rate": round(a["zero_tasks"] / ok, 4) if ok else 0.0,
            "cache_hit_rate": round(a["cache_hits"] / ok, 4) if ok else 0.0,
            "avg_ms": int(round(sum(a["ms_list"]) / len(a["ms_list"]))) if a["ms_list"] else 0,
        }
    yt_bk["mixed"] = bool(yt_bk["api"] > 0 and yt_bk["ytdlp"] > 0)
    return {
        "run_count": len(runs),
        "metrics": metrics,
        "by_case": case_summary,
        "by_source": by_source,
        "youtube_backends": yt_bk,
    }


def _rms_within_std(case_map: dict, case_ids: list[str], metric: str) -> float | None:
    vars_ = []
    for cid in case_ids:
        m = ((case_map.get(cid) or {}).get("metrics") or {}).get(metric)
        if m and m.get("std") is not None:
            vars_.append(float(m["std"]) ** 2)
    return round(math.sqrt(sum(vars_) / len(vars_)), 4) if vars_ else None


def _eval_signal(delta: float | None, se: float | None, higher_better: bool, z: float = 2.0) -> tuple[str, float | None]:
    """按均值差标准误 se 与阈值 z*se 判定显著性；缺波动或零方差（se<=1e-9）返回 n/a，避免上限指标误判显著。"""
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


def compare_scorecards(base: dict, cand: dict, z: float = 2.0) -> dict:
    """按 (case_id, depth) 配对对比两份计分卡：
    - 单用例显著性：要求该用例在基线与候选均至少跑 2 轮且标准误 se > 1e-9；
    - 整体显著性：要求基线与候选各自至少有一个公共用例有 >= 2 轮重复波动（若部分用例因失败只剩 1 轮，
      借用该边合并 within_std 按 r=1 计入方差项），且合并标准误 se > 1e-9；
    - 两份计分卡无公共 (case_id, depth) 用例时不做显著性判定（统一标 n/a(无公共用例)）。
    """
    bp = base.get("provenance") or {}
    cp = cand.get("provenance") or {}
    warnings = []
    if bp.get("rank_prompt_sha") and cp.get("rank_prompt_sha") and bp["rank_prompt_sha"] != cp["rank_prompt_sha"]:
        warnings.append(f"重排提示词已变更（{bp['rank_prompt_sha']} → {cp['rank_prompt_sha']}），AI 自评分不可直接横向对比，请以客观指标及人工标注集为准")
    if bp.get("analyze_prompt_sha") and cp.get("analyze_prompt_sha") and bp["analyze_prompt_sha"] != cp["analyze_prompt_sha"]:
        warnings.append(f"拆词提示词已变更（{bp['analyze_prompt_sha']} → {cp['analyze_prompt_sha']}）")
    if bp.get("text_model") and cp.get("text_model") and bp["text_model"] != cp["text_model"]:
        warnings.append(f"文本模型已变更（{bp['text_model']} → {cp['text_model']}），AI 自评分口径可能变化")
    if bp.get("vision_model") and cp.get("vision_model") and bp["vision_model"] != cp["vision_model"]:
        warnings.append(f"视觉模型已变更（{bp['vision_model']} → {cp['vision_model']}）")

    # 配置一致性检查
    if base.get("depth") and cand.get("depth") and base["depth"] != cand["depth"]:
        warnings.append(f"检索深度不一致（基线 {base['depth']} vs 候选 {cand['depth']}）")
    if base.get("sources") and cand.get("sources") and sorted(base["sources"]) != sorted(cand["sources"]):
        warnings.append("检索渠道列表不一致，请确认是否为预期变量")
    if base.get("repeats") and cand.get("repeats") and base["repeats"] != cand["repeats"]:
        warnings.append(f"重复轮数不一致（基线 {base['repeats']} vs 候选 {cand['repeats']}）")

    # YouTube 后端一致性检查（防止配额耗尽静默回退 yt-dlp 污染基线）
    b_yt = (base.get("aggregate") or {}).get("youtube_backends") or {}
    c_yt = (cand.get("aggregate") or {}).get("youtube_backends") or {}
    if b_yt.get("mixed"):
        warnings.append(f"基线内 YouTube 混用了官方 API({b_yt.get('api')}) 与 yt-dlp({b_yt.get('ytdlp')})，分布可能失真")
    if c_yt.get("mixed"):
        warnings.append(f"候选内 YouTube 混用了官方 API({c_yt.get('api')}) 与 yt-dlp({c_yt.get('ytdlp')})，分布可能失真")
    if (b_yt.get("api", 0) > 0) != (c_yt.get("api", 0) > 0) and (b_yt.get("ytdlp", 0) > 0 or c_yt.get("ytdlp", 0) > 0):
        warnings.append("基线与候选的 YouTube 数据源后端不同（官方 API vs yt-dlp）")

    b_pairs = _normalize_case_pairs(base)
    c_pairs = _normalize_case_pairs(cand)
    common_pairs = sorted(set(b_pairs) & set(c_pairs))
    all_pairs = sorted(set(b_pairs) | set(c_pairs))
    only_b = [_pair_label(p, all_pairs) for p in sorted(set(b_pairs) - set(c_pairs))]
    only_c = [_pair_label(p, all_pairs) for p in sorted(set(c_pairs) - set(b_pairs))]
    if not common_pairs:
        warnings.append("两份计分卡没有公共 (用例, 深度) 配对，无法做显著性检验，所有指标判定均标为 n/a(无公共用例)")
    elif only_b or only_c:
        warnings.append(f"用例集合不完全一致（仅基线：{only_b or '无'}；仅候选：{only_c or '无'}），已按 {len(common_pairs)} 个公共用例配对对比")

    common_labels = [_pair_label(p, common_pairs) for p in common_pairs]
    bm = (base.get("aggregate") or {}).get("metrics") or {}
    cm = (cand.get("aggregate") or {}).get("metrics") or {}
    rows = []
    by_case_diff: dict[str, dict] = {lbl: {} for lbl in common_labels}

    for key, label, higher_better in CORE_METRICS:
        se_overall: float | None = None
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
                        "threshold": c_thresh, "signal": c_sig,
                    }
            if paired_entries:
                k = len(paired_entries)
                b_mean = round(sum(mb["mean"] for _, _, mb, _ in paired_entries) / k, 4)
                c_mean = round(sum(mc["mean"] for _, _, _, mc in paired_entries) / k, 4)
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
                    se_overall = math.sqrt(var_sum) / k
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
            "delta": delta, "threshold": threshold, "signal": signal,
        })
    return {
        "warnings": warnings, "common_cases": common_labels, "z": z, "rows": rows,
        "by_case_diff": by_case_diff, "base_provenance": bp, "cand_provenance": cp,
    }


def format_compare_md(comp: dict) -> str:
    lines = ["# 搜索质量对比报告", ""]
    if comp["warnings"]:
        lines.append("> **⚠️ 对比口径警示**")
        for w in comp["warnings"]:
            lines.append(f"> - {w}")
        lines.append("")
    lines += [
        "| 指标 | 基线 (均值 ± 用例内σ) | 候选 (均值 ± 用例内σ) | 配对增量 | 显著门槛(2·SE) | 判定 |",
        "|---|---:|---:|---:|---:|:---:|",
    ]
    def _fmt(m, s):
        if m is None:
            return "-"
        return f"{m:.3f} ± {s:.3f}" if s is not None else f"{m:.3f} (1轮)"
    for r in comp["rows"]:
        d_s = "-" if r["delta"] is None else f"{r['delta']:+.3f}"
        t_s = "-" if r.get("threshold") is None else f"±{r['threshold']:.3f}"
        tag = " *" if r["llm_self_score"] and comp["warnings"] else ""
        lines.append(f"| {r['label']}{tag} | {_fmt(r['base_mean'], r['base_std'])} | "
                     f"{_fmt(r['cand_mean'], r['cand_std'])} | {d_s} | {t_s} | {r['signal']} |")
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
        "cases": n_cases, "repeats": repeats, "total_runs": total_runs, "depth": depth,
        "sources_count": len(sources),
        "est_search_calls": search_per_run * total_runs,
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


def export_review_csv(scorecard: dict, out_path: Path, sample: int = 80, seed: int = 42) -> int:
    """从计分卡分层抽样导出人工标注表（同时支持 --live 与 --from-runs 产出的计分卡）。"""
    buckets: dict[str, list[dict]] = {}
    seen_urls = set()
    for r in scorecard.get("runs") or []:
        cid = r.get("case_id") or r.get("run_id") or "unknown"
        vids = r.get("videos")
        if not vids and r.get("result_path"):
            try:
                loaded = json.loads(Path(r["result_path"]).read_text(encoding="utf-8"))
                vids = _compact_videos(loaded)
            except (OSError, ValueError):
                vids = []
        if not vids and r.get("run_id"):
            try:
                loaded = pipeline.load(r["run_id"])
                vids = _compact_videos(loaded)
            except (OSError, ValueError):
                vids = []
        for v in vids or []:
            u = v.get("url")
            if not u or u in seen_urls:
                continue
            seen_urls.add(u)
            buckets.setdefault(cid, []).append({
                "case_id": cid, "target_market": r.get("target_market") or "",
                "dim": v.get("_dim") or v.get("dim") or "",
                "platform": v.get("platform") or "",
                "score": "" if v.get("score") is None else v["score"],
                "rank_fallback": 1 if v.get("rank_fallback") else 0,
                "ai_is_ad": "" if v.get("is_ad") is None else (1 if v["is_ad"] else 0),
                "url": u, "title": v.get("title") or "", "channel": v.get("channel") or "",
                "reference": v.get("reference") or "",
                "relevant": "", "human_is_ad": "", "note": "",
            })
    rng = random.Random(seed)
    for items in buckets.values():
        rng.shuffle(items)
    picked = []
    keys = sorted(buckets.keys())
    while len(picked) < sample and any(buckets.values()):
        for k in keys:
            if buckets[k] and len(picked) < sample:
                picked.append(buckets[k].pop(0))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["case_id", "target_market", "dim", "platform", "score", "rank_fallback",
              "ai_is_ad", "url", "title", "channel", "reference", "relevant", "human_is_ad", "note"]
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        w.writerows(picked)
    return len(picked)


def score_review_csv(labels_path: Path) -> dict:
    """统计人工标注 CSV 的客观精确率（relevant=1 占比）与广告正片精确率（human_is_ad=1 占比）。"""
    rows = []
    with open(labels_path, "r", encoding="utf-8-sig", newline="") as f:
        for row in csv.DictReader(f):
            rel = (row.get("relevant") or "").strip()
            if rel in ("0", "1"):
                rows.append(row)
    total = len(rows)
    rel_ok = sum(1 for r in rows if r["relevant"].strip() == "1")
    ad_rows = [r for r in rows if (r.get("human_is_ad") or "").strip() in ("0", "1")]
    ad_ok = sum(1 for r in ad_rows if r["human_is_ad"].strip() == "1")

    by_case: dict[str, dict] = {}
    by_platform: dict[str, dict] = {}
    for r in rows:
        is_rel = int(r["relevant"].strip() == "1")
        for bucket, k in ((by_case, r.get("case_id") or "unknown"),
                          (by_platform, r.get("platform") or "unknown")):
            b = bucket.setdefault(k, {"total": 0, "relevant": 0})
            b["total"] += 1
            b["relevant"] += is_rel
    for bucket in (by_case, by_platform):
        for b in bucket.values():
            b["precision"] = round(b["relevant"] / b["total"], 4) if b["total"] else 0.0
    return {
        "labeled_count": total,
        "human_precision": round(rel_ok / total, 4) if total else None,
        "ad_labeled_count": len(ad_rows),
        "human_ad_precision": round(ad_ok / len(ad_rows), 4) if ad_rows else None,
        "by_case": by_case,
        "by_platform": by_platform,
    }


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


def _match_case_for_run(result: dict, cases: list[dict]) -> dict | None:
    """按检索词 + query_type 匹配评测用例；depth 由 score_result 单独存储，配对时按 (case_id, depth) 精确匹配。"""
    q = (result.get("query") or "").strip().lower()
    if not q:
        return None
    qtype = (result.get("query_type") or "product").strip().lower()
    for c in cases:
        if ((c.get("query") or "").strip().lower() == q
                and (c.get("query_type") or "product").strip().lower() == qtype):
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
    """仅清理 eval_dir 下超过 keep_days 天且 result.json 明确带 eval_run=true 的评测子目录。

    三重防误删保护：
    1. 默认 keep_days=0（不自动清理），需显式开启；
    2. eval_dir 等于生产 RUNS_DIR 或其上级目录时直接拒绝；
    3. 绝不凭目录名删除，必须读取 result.json 且验证 eval_run is True（跳过符号链接）。
    """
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
    lines = [
        f"# 搜索质量计分卡（{agg['run_count']} 次成功运行"
        + (f"，{len(sc.get('failed_runs') or [])} 次失败" if sc.get("failed_runs") else "") + "）", "",
        f"- 模型：`vision={sc['provenance'].get('vision_model')}` / `text={sc['provenance'].get('text_model')}`",
        f"- 提示词指纹：`analyze={sc['provenance'].get('analyze_prompt_sha')}` / `rank={sc['provenance'].get('rank_prompt_sha')}`",
    ]
    yt_bk = agg.get("youtube_backends") or {}
    if yt_bk.get("api") or yt_bk.get("ytdlp"):
        lines.append(f"- YouTube 后端：`api={yt_bk['api']}` / `ytdlp={yt_bk['ytdlp']}` / `fallback={yt_bk['api_fallbacks']}`"
                     + ("（⚠️ 混用两种后端）" if yt_bk.get("mixed") else ""))
    lines += [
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
    lines.append("\n> 注：`lang_match_rate` 使用标题+频道+简介前80字 Unicode 字符集识别（已排除「・」「ー」），拉丁字母仅近似英文。")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="D1 搜索质量评测与基线对比工具")
    ap.add_argument("--from-runs", nargs="+", help="离线分析已有 runs/ 目录或 result.json 路径")
    ap.add_argument("--live", action="store_true", help="真跑评测集采集基线（默认隔离写入 runs/_eval/）")
    ap.add_argument("--dataset", default=str(DEFAULT_DATASET))
    ap.add_argument("--cases", default="", help="逗号分隔只跑指定用例 id（不存在的 id 直接报错）")
    ap.add_argument("--depth", default="quick", choices=tuple(pipeline.DEPTHS))
    ap.add_argument("--target-count", type=int, default=50, help="目标结果总数（默认 50，传 0 表示不设目标）")
    ap.add_argument("--sources", default="default", help="default / all / 逗号分隔渠道 key")
    ap.add_argument("--repeats", type=int, default=1, help="每个用例重复次数（正式基线建议 2~3）")
    ap.add_argument("--fresh", action="store_true", help="在每个检索工作线程内绕过磁盘缓存")
    ap.add_argument("--dry-run", action="store_true", help="仅预估成本与 YouTube 配额，不执行")
    ap.add_argument("--yt-reserve", type=int, default=None, help="给生产预留的 YouTube 日配额单位（默认日上限的 20%%，传 0 关闭预留）")
    ap.add_argument("--force", action="store_true", help="YouTube 预计配额超过可用上限时仍强制执行")
    ap.add_argument("--eval-dir", default="", help="--live 独立结果目录（默认 <RUNS_DIR>/_eval）")
    ap.add_argument("--keep-days", type=int, default=0, help="显式开启时清理 --eval-dir 中超过 N 天且带 eval_run=true 的旧评测目录（默认 0=不清理）")
    ap.add_argument("--out", default="", help="输出 JSON/CSV 文件路径")
    ap.add_argument("--compare", nargs=2, metavar=("BASE", "CANDIDATE"), help="按用例配对对比两份 JSON 计分卡")
    ap.add_argument("--export-review", metavar="SCORECARD", help="从计分卡导出人工抽样标注 CSV")
    ap.add_argument("--sample", type=int, default=80)
    ap.add_argument("--score-review", metavar="LABELS_CSV", help="统计人工标注 CSV 客观精确率")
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
        cnt = export_review_csv(sc, out, sample=a.sample)
        print(f"已导出 {cnt} 条待人工标注样本 -> {out}")
        return 0

    if a.score_review:
        res = score_review_csv(Path(a.score_review))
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
        scored = [score_result(r, _match_case_for_run(r, ds_cases), result_path=str(p)) for p, r in results]
        sc = {"mode": "from_runs", "provenance": collect_provenance(),
              "aggregate": aggregate_scores(scored), "runs": scored}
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
        target_count = a.target_count if a.target_count > 0 else None
        cost = estimate_live_cost(cases, a.depth, sources, repeats, yt_reserve=a.yt_reserve)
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

        prov = collect_provenance()
        scored: list[dict] = []
        failed_runs: list[dict] = []
        print(f"[eval] 隔离目录：{eval_dir}；预计 {cost['total_runs']} 次检索、约 {cost['est_llm_calls']} 次 LLM、"
              f"YouTube 配额上限 {cost['est_yt_quota_units']}/{cost['yt_effective_limit']}（今日已用 {cost['yt_used_today']}，生产预留 {cost['yt_reserve']}）",
              file=sys.stderr)

        def _build_sc() -> dict:
            return {
                "mode": "live", "dataset": str(a.dataset), "depth": a.depth,
                "target_count": target_count, "sources": sources, "repeats": repeats,
                "fresh": a.fresh, "eval_dir": str(eval_dir),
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
                        if c.get("mode") == "image":
                            res = pipeline.run_search(
                                str(ROOT / c["image"]), brief=c.get("brief", ""),
                                platforms=tuple(sources), depth=a.depth,
                                target_count=target_count, extra={"eval_run": True}, fresh=a.fresh,
                            )
                        else:
                            res = pipeline.run_search(
                                None, brief=c.get("brief", ""), platforms=tuple(sources),
                                depth=a.depth, target_count=target_count,
                                query=c["query"], query_type=c.get("query_type", "product"),
                                extra={"eval_run": True}, fresh=a.fresh,
                            )
                        item = score_result(res, c, result_path=str(eval_dir / res["run_id"] / "result.json"))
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
                    # 每跑完一轮原子落盘，防止中途故障丢弃已花费配额的结果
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
