"""视频类型与筛选：检索前定向（类型词、附加关键词），检索后筛选（类型、必含/排除词、时长、广告正片）。

- 类型由 AI 重排时根据标题/频道/简介判断（看不到画面），AI 失败时用标题关键词兜底。
- 筛选条件随结果保存在 result["filters"]，被筛掉的数量记在 stats["filtered"]。
"""
import re

# key → 显示名、说明、拼检索词用的中英文类型词、标题兜底识别的正则
VIDEO_TYPES = {
    "tvc": {"name": "TVC 广告", "desc": "电视/贴片广告正片，15~60 秒为主",
            "zh": ["TVC", "广告片"], "en": ["TV commercial", "TVC"],
            "re": r"tvc|广告片|电视广告|commercial|\bspot\b|\bad\b|\b(15|30|60)s\b|(15|30|60)秒"},
    "brand": {"name": "品牌片", "desc": "品牌宣传片、品牌形象片、发布会短片",
              "zh": ["品牌片", "品牌宣传片"], "en": ["brand film", "brand campaign"],
              "re": r"品牌片|品牌宣传|形象片|宣传片|brand film|brand video|manifesto|campaign film"},
    "ugc": {"name": "UGC / 达人种草", "desc": "达人口播、真实使用、种草带货类短视频",
            "zh": ["种草", "达人推荐"], "en": ["UGC ad", "TikTok ad"],
            "re": r"种草|好物|安利|口播|达人|ugc|tiktok made me|haul|testimonial"},
    "product": {"name": "产品展示", "desc": "产品功能演示、卖点讲解、电商主图视频",
                "zh": ["产品展示视频", "产品视频"], "en": ["product video", "product demo"],
                "re": r"产品展示|产品视频|主图视频|功能演示|product (video|demo|showcase)|demo"},
    "story": {"name": "剧情广告", "desc": "微电影、剧情短片、情感故事类广告",
              "zh": ["微电影广告", "剧情广告"], "en": ["short film ad", "storytelling ad"],
              "re": r"微电影|剧情|短片|故事|short film|storytelling"},
    "cg": {"name": "CG / 动画", "desc": "三维产品渲染、CG 特效、MG 动画",
           "zh": ["CG广告", "三维产品动画"], "en": ["CGI commercial", "3D product animation"],
           "re": r"\bcg\b|cgi|三维|3d|c4d|动画|渲染|animation|motion graphics"},
    "case": {"name": "案例 / 获奖", "desc": "广告节获奖作品、Case Film 案例视频",
             "zh": ["获奖广告", "广告案例"], "en": ["award winning ad", "case film"],
             "re": r"获奖|戛纳|金狮|one show|cannes|lions|case (film|study|video)|案例"},
    "review": {"name": "开箱测评", "desc": "开箱、测评、对比（非广告，但常用来看卖点怎么讲）",
               "zh": ["开箱测评"], "en": ["unboxing review"],
               "re": r"开箱|测评|评测|对比|上手|体验|unboxing|review|hands.on|vs\.?"},
}
OTHER = "other"
TYPE_NAMES = {**{k: v["name"] for k, v in VIDEO_TYPES.items()}, OTHER: "其他"}
MAX_TYPE_QUERIES = 4  # 类型定向维度每种语言最多几个检索词，控制检索次数
DEFAULT_EXCLUDE = ("合集", "教程", "解说", "盘点", "reaction", "compilation", "tutorial")


def type_list() -> list[dict]:
    return [{"key": k, "name": v["name"], "desc": v["desc"]} for k, v in VIDEO_TYPES.items()]


def _words(x) -> list[str]:
    if isinstance(x, str):
        x = re.split(r"[,，;；\n]+|\s{2,}", x) if re.search(r"[,，;；\n]", x) else x.split()
    return [w.strip() for w in (x or []) if w and w.strip()][:20]


def normalize(f: dict | None) -> dict:
    """统一筛选参数；缺省值即“不筛选”，旧结果没有该字段时也按此处理。"""
    f = dict(f or {})
    types = [t for t in f.get("types") or [] if t in VIDEO_TYPES]
    mode = f.get("type_mode") if f.get("type_mode") in ("prefer", "only") else "prefer"
    try:
        lo = max(0, int(f.get("min_duration") or 0))
        hi = max(0, int(f.get("max_duration") or 0))
    except (TypeError, ValueError):
        lo, hi = 0, 0
    return {"types": types, "type_mode": mode, "keywords": _words(f.get("keywords")),
            "must": _words(f.get("must")), "exclude": _words(f.get("exclude")),
            "min_duration": lo, "max_duration": hi, "ad_only": bool(f.get("ad_only"))}


def default_filters() -> dict:
    """新建检索任务的默认筛选配置（统一网页端、命令行、编程调用与在线评测的默认排除词口径）。"""
    return normalize({"exclude": list(DEFAULT_EXCLUDE)})


def describe(f: dict) -> str:
    parts = []
    if f["types"]:
        parts.append(("只要" if f["type_mode"] == "only" else "优先") + "、".join(TYPE_NAMES[t] for t in f["types"]))
    if f["keywords"]:
        parts.append("附加词 " + " ".join(f["keywords"]))
    if f["must"]:
        parts.append("必含 " + " / ".join(f["must"]))
    if f["exclude"]:
        parts.append("排除 " + " ".join(f["exclude"]))
    if f["min_duration"] or f["max_duration"]:
        parts.append(f"时长 {f['min_duration']}~{f['max_duration'] or '不限'} 秒")
    if f["ad_only"]:
        parts.append("只要广告正片")
    return "；".join(parts)


# ---------------- 检索前：定向 ----------------
def _is_en(w: str) -> bool:
    return not re.search(r"[一-鿿]", w)


def type_dimension(analysis: dict, f: dict, max_queries: int = MAX_TYPE_QUERIES) -> dict | None:
    """按目标类型和附加关键词拼出一组定向检索词，作为单独的“类型定向”维度。"""
    if not f["types"] and not f["keywords"]:
        return None
    p = analysis.get("product", {})
    core_zh = (p.get("search_zh") or p.get("category") or p.get("name") or "").split("／")[0].split("/")[0].strip()
    core_en = (p.get("search_en") or "").strip() or core_zh
    zh, en = [], []
    for i in range(2):  # 先每种类型取第一个词，名额有剩再取第二个
        for t in f["types"]:
            terms = VIDEO_TYPES[t]
            if i < len(terms["zh"]):
                zh.append(f"{core_zh} {terms['zh'][i]}")
            if i < len(terms["en"]):
                en.append(f"{core_en} {terms['en'][i]}")
    kw = [(w, _is_en(w)) for w in f["keywords"]]  # 附加关键词排在类型词前面，名额优先给它们
    zh = [f"{core_zh} {w}" for w, en_ in kw if not en_] + zh
    en = [f"{core_en} {w}" for w, en_ in kw if en_] + en
    zh, en = list(dict.fromkeys(zh))[:max_queries], list(dict.fromkeys(en))[:max_queries]
    if not zh and en:
        zh = en[:2]
    names = "、".join(TYPE_NAMES[t] for t in f["types"]) or "附加关键词"
    return {"key": "type", "name": f"类型定向：{names}",
            "what_to_learn": f"按指定类型（{names}）直接检索，看同品类在这种形式下怎么拍、怎么讲卖点",
            "queries_zh": zh, "queries_en": en or zh[:2]}


def prompt_hint(f: dict) -> str:
    """写进识图拆词提示词，让 5 个维度的检索词也偏向目标类型。"""
    lines = []
    if f["types"]:
        lines.append("用户想找的视频类型：" + "、".join(
            f"{VIDEO_TYPES[t]['name']}（{VIDEO_TYPES[t]['desc']}，可用词：{'/'.join(VIDEO_TYPES[t]['zh'] + VIDEO_TYPES[t]['en'])}）"
            for t in f["types"]) + "。各维度的搜索词要尽量带上这些类型词，不要只搜泛泛的“广告”。")
    if f["keywords"]:
        lines.append("用户指定的附加关键词：" + "、".join(f["keywords"]) + "，请融入合适维度的搜索词。")
    if f["exclude"]:
        lines.append("用户不想要：" + "、".join(f["exclude"]) + "，搜索词里不要出现。")
    return "\n".join(lines)


_BRIEF_RANGE_RE = re.compile(
    r"(?<!前)(?<!第)(\d{1,3})\s*(?:秒|s|sec)?\s*[~～\-—至到]\s*(\d{1,3})\s*(?:秒|s|sec)(?![A-Za-z])"
    r"(?!\s*(?:即溶|速溶|速干|钩子|抓人|开头|吸睛))",
    re.IGNORECASE,
)
_BRIEF_MAX_POST_RE = re.compile(
    r"(?<!前)(?<!第)(\d{1,3})\s*(?:秒|s|sec)\s*(?:以内|以下|之内|或以下|及以下)",
    re.IGNORECASE,
)
_BRIEF_MAX_PRE_RE = re.compile(
    r"(?:不超过|不高于|不多于|最长|最多|上限|小于等于|<=|≤)\s*(\d{1,3})\s*(?:秒|s|sec)(?![A-Za-z])",
    re.IGNORECASE,
)
_BRIEF_MIN_POST_RE = re.compile(
    r"(?<!前)(?<!第)(\d{1,3})\s*(?:秒|s|sec)\s*(?:以上|及以上|起)",
    re.IGNORECASE,
)
_BRIEF_MIN_PRE_RE = re.compile(
    r"(?:不少于|不低于|最短|至少|大于等于|>=|≥)\s*(\d{1,3})\s*(?:秒|s|sec)(?![A-Za-z])",
    re.IGNORECASE,
)


def parse_brief_duration(brief: str) -> tuple[int, int]:
    """解析 Brief 中明确声明的视频时长硬约束 (min_sec, max_sec)；不设额外容差，忽略卖点/前3秒钩子描述。"""
    text = (brief or "").strip()
    if not text:
        return (0, 0)
    if m := _BRIEF_RANGE_RE.search(text):
        a, b = int(m.group(1)), int(m.group(2))
        lo, hi = min(a, b), max(a, b)
        if hi >= 10:
            return (lo, hi)
    lo = hi = 0
    for rx in (_BRIEF_MAX_POST_RE, _BRIEF_MAX_PRE_RE):
        if m := rx.search(text):
            val = int(m.group(1))
            if val >= 10:
                hi = val
                break
    for rx in (_BRIEF_MIN_POST_RE, _BRIEF_MIN_PRE_RE):
        if m := rx.search(text):
            val = int(m.group(1))
            if val >= 10:
                lo = val
                break
    if lo and hi and lo > hi:
        lo = 0
    return (lo, hi)


def has_hard_duration(f: dict) -> bool:
    """判断是否存在用户显式设定或 Brief 声明的硬性时长约束（区别于系统默认 0~300s 兜底）。"""
    if f.get("strict_duration"):
        return True
    lo = int(f.get("min_duration") or 0)
    hi = int(f.get("max_duration") or 0)
    # 上限只有收紧到默认 300 秒以内才算硬约束；调大上限（如 600）是放宽，不应触发封顶/拦截
    return lo not in (0, 5) or 0 < hi < 300


def apply_brief_duration(f: dict, brief: str, max_duration: int = 300, default_max: int = 300) -> dict:
    """当调用方未显式自定义时长筛选时，执行 Brief 中的硬性时长约束；显式筛选参数冲突时以显式参数为准。"""
    out = dict(f)
    explicit_min = out["min_duration"] not in (0, 5)
    explicit_f_max = out["max_duration"] not in (0, default_max)
    explicit_arg_max = max_duration not in (0, default_max)
    if explicit_arg_max and not explicit_f_max:
        out["max_duration"] = max_duration
    if explicit_min or explicit_f_max or explicit_arg_max:
        return out
    b_lo, b_hi = parse_brief_duration(brief)
    if b_lo:
        out["min_duration"] = b_lo
    if b_hi:
        out["max_duration"] = b_hi
        if b_hi == default_max:
            out["strict_duration"] = True
    return out


def rank_hint(f: dict) -> str:
    lines = []
    if f["types"]:
        names = "、".join(TYPE_NAMES[t] for t in f["types"])
        if f["type_mode"] == "only":
            lines.append(f"用户只要这些类型：{names}。属于这些类型的按相关度正常打分（即使不是广告正片也可以高分）；不属于的最高 3 分。")
        else:
            lines.append(f"用户优先要这些类型：{names}。属于这些类型的按相关度正常打分（即使不是广告正片也可以高分），其他类型适当降分。")
    lo, hi = f.get("min_duration") or 0, f.get("max_duration") or 0
    if has_hard_duration(f):
        if lo not in (0, 5) and hi and hi != 300:
            dur_desc = f"{lo}~{hi} 秒"
        elif hi and (hi != 300 or f.get("strict_duration")):
            dur_desc = f"{hi} 秒以内"
        else:
            dur_desc = f"{lo} 秒以上"
        lines.append(
            f"硬性时长要求：{dur_desc}。若某条候选显示「时长:未知」（如案例文章页或投放广告库未返回视频秒数），"
            f"因无法核实是否符合时长约束，评分最高不超过 7 分，且必须在 reference 末尾注明「（时长未知，需看片确认）」。"
        )
    return "\n".join(lines)


# ---------------- 检索后：筛选 ----------------
_PRO_DURATION_GUARD_SOURCES = frozenset({"xinpianchang", "digitaling", "stash_motion", "adsoftheworld"})
_PRO_DURATION_GUARD_PLATFORMS = frozenset({"新片场", "数英", "Ads of the World", "Vimeo"})


def guess_type(v: dict) -> str:
    text = f"{v.get('title', '')} {v.get('channel', '')} {v.get('description', '')}".lower()
    for k in ("case", "tvc", "brand", "ugc", "review", "cg", "story", "product"):  # 明确写了“广告片/TVC”的优先
        if re.search(VIDEO_TYPES[k]["re"], text):
            return k
    return OTHER


def _text(v: dict) -> str:
    return f"{v.get('title', '')} {v.get('channel', '')} {v.get('description', '')}".lower()


def pre_filter(v: dict, f: dict, default_max: int) -> str | None:
    """重排前的硬筛选（省掉 AI 打分成本）。
    本分支收窄硬时长未知拦截范围至新增/改造专业渠道（新片场/数英/Stash/AOTW），保持投放侧广告库及既有渠道兼容（全局治理留待 P0）。"""
    d = v.get("duration")
    hi = f["max_duration"] or default_max
    if d is None:
        src = v.get("source")
        in_pro_scope = (src in _PRO_DURATION_GUARD_SOURCES) if src else (v.get("platform") in _PRO_DURATION_GUARD_PLATFORMS)
        if has_hard_duration(f) and in_pro_scope:
            return "duration"
    elif d <= 0 or d < max(5, f["min_duration"]) or (hi and d > hi):
        return "duration"
    text = _text(v)
    if any(w.lower() in text for w in f["exclude"]):
        return "exclude"
    if f["must"] and not any(w.lower() in text for w in f["must"]):
        return "must"
    return None


def cap_unknown_duration(videos: list[dict], f: dict) -> list[dict]:
    """硬时长约束下兼容放行的未知时长条目（如 Meta / Google 投放广告库），不得视为已满足硬时长要求：
    代码层确定性封顶最高 7 分并强制补注「（时长未知，需看片确认）」。"""
    if not has_hard_duration(f):
        return videos
    for v in videos:
        if v.get("duration") is None and not v.get("rank_fallback"):
            if v.get("score") is not None and v["score"] > 7:
                v["score"] = 7
            ref = (v.get("reference") or "").strip()
            if "时长未知" not in ref:
                v["reference"] = f"{ref}（时长未知，需看片确认）" if ref else "（时长未知，需看片确认）"
    return videos


def post_filter(v: dict, f: dict) -> str | None:
    """重排后的筛选：类型、广告正片。"""
    if f["types"] and f["type_mode"] == "only" and v.get("vtype") not in f["types"]:
        return "type"
    if f["ad_only"] and not v.get("is_ad"):
        return "ad"
    return None


FILTER_REASONS = {"duration": "时长不符", "exclude": "含排除词", "must": "不含必含词",
                  "type": "类型不符", "ad": "非广告正片", "score": "评分过低", "duplicate": "近似重复"}
