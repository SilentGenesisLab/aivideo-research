"""异步多模态视频理解、统一创意指纹索引与 compact_fast 匹配契约（第一阶段影子运行与受控辅助展示）。

核心设计约束（充分吸收独立验收报告 7 项问题）：
1. 物理隔离与非阻塞：运行于独立 tasks._POOLS['video-insight']，绝不改动主链路排序、分数、选片或下载，绝不自动硬删除候选。
2. 统一低思考索引 Schema（修复验收问题 4）：所有模态（youtube_url / compressed_video / storyboard_grid / cover_only）
   统一使用同一套受 responseSchema 枚举强约束的精简结构与 thinkingBudget=128，无缝生成 compact_fast 单行检索卡。
3. 多路径自适应采集路由（修复验收问题 6）：
   - 标准公开 YouTube 链接 -> 经公网 SSRF 校验后直传 Gemini fileData（免下载、零磁盘）；
   - 本地已下载缓存或可拉流平台（B站/AcFun 等） -> 复用 _ytdlp_safe 拉取 ≤360p 临时流，≤75s 转 240p/12fps 压缩视频，
     >75s 强制切换为带时间戳角标的单张故事板网格拼图（storyboard_grid）并用 ffmpeg 客观切频回填；
   - 受限无法拉流平台（优酷/无 Cookie 抖音/数英等） -> 0 阻塞快速记为 metadata_unwatched，保障同池公平与诚实标注。
4. 证据等级门禁与事实/AI解读分离：
   - 仅 full_multimodal 与 stills_storyboard 允许输出核验关键镜头时间戳（后者显式标注“拼图估计”且清空音频）；
   - cover_only 与 metadata_unwatched 强制清空时间戳、运镜与音频，绝不伪造；
   - 音轨描述统一归入 ai_audio_note（标明“AI视听解读，待人工核实”）；质量风险统一映射为软提示徽标（warn），不做硬屏蔽。
5. 严格枚举与整数槽位防越界匹配（修复验收问题 4 & 7）：
   compact_fast 匹配使用整数候选槽位 cand_idx + responseSchema 约束 + 白名单过滤，彻底杜绝字符串粘连注入。
"""
from __future__ import annotations

import base64
import json
import math
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import config, downloader, images, player, security, stats, tasks
from .searchers import UA, canonical

SCHEMA_VER = "v1.1"
EST_USD_PER_VIDEO_SEC = 0.0003
RESERVE_TTL_S = 1800.0
EST_CALL_COST_USD = 0.0055  # 单次多模态调用保守预估（实测均值 $0.0047，用于跨任务/跨进程原子预留）

_YT_WATCH_RE = re.compile(
    r"^https?://(?:www\.|m\.)?(?:youtube\.com/(?:watch\?.*?v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})(?:[?&/#]|$)",
    re.I,
)
# 在无额外登录态/依赖前提下已知无法稳定直取 MP4 的来源：快速跳过记为未核验，避免空耗子进程超时
_DIRECT_FETCH_PLATFORMS = frozenset({"Bilibili", "bilibili", "AcFun", "acfun", "TikTok", "tiktok", "Vimeo", "vimeo"})

_ACTIVE_RUNS: set[str] = set()
_ACTIVE_LOCK = threading.Lock()

# 统一枚举词表（索引与 compact_fast 匹配严格对齐）
COLOR_FAMILIES = ["blue", "cyan", "white", "ice_silver", "gray", "black", "orange", "brown", "red", "yellow", "green", "pink_purple"]
COLOR_TEMPS = ["cool", "neutral", "warm"]
LIGHTING_KEYS = ["high", "mid", "low"]
PACES = ["slow", "medium", "fast", "unverified"]
CONTENT_FORMS = ["official_tvc", "brand_film", "product_film", "spec_or_portfolio", "stock_footage",
                 "animation_2d_mg", "cg_3d", "tutorial", "review_or_ugc", "event_doc", "tv_rip"]
STYLE_TAGS = ["tech", "luxury", "minimal", "clean_high_key", "cinematic_dark", "macro_sensory",
              "lifestyle", "playful_energetic", "retro", "guofeng_illustration", "mg_animation", "documentary"]
COMPOSITIONS = ["centered", "symmetric", "negative_space", "rule_of_thirds", "extreme_closeup",
                "array_lineup", "dynamic_diagonal", "wide_environmental"]
LIGHTINGS = ["soft_diffused", "hard_contrast", "backlit_rim", "studio_clean", "natural_sunlight", "moody_low_key", "neon_accent"]
CAMERA_MOVES = ["static", "push_in", "pull_out", "pan_tilt", "orbit", "top_down", "macro", "slow_motion", "handheld", "tracking"]
DISPLAY_TYPES = ["hero_packshot", "pouring_or_liquid", "macro_texture", "in_use_demo", "comparison_split", "ingredients", "end_card"]
NARRATIVES = ["problem_solution", "sensory_montage", "vignette_series", "comparison_demo",
              "brand_manifesto", "process_ritual", "animated_story", "single_shot_showcase", "unverified"]
BLOCK_ISSUES = ["title_content_mismatch", "promo_contact_watermark", "unplayable_or_non_video"]
WARN_ISSUES = ["tv_station_logo", "scrolling_ticker", "adjacent_ad_bleed", "uploader_recorder_watermark",
               "low_resolution", "reupload_suspected", "spec_or_portfolio", "stock_footage_no_brand",
               "tutorial_or_talking_head", "ugc_amateur"]

WARN_LABELS_ZH = {
    "title_content_mismatch": "疑似标题与画面不符",
    "promo_contact_watermark": "疑似含引流联系方式水印",
    "unplayable_or_non_video": "画面异常或非有效视频",
    "tv_station_logo": "含电视台标",
    "scrolling_ticker": "含底部跑马灯字幕",
    "adjacent_ad_bleed": "首尾混入相邻贴片",
    "uploader_recorder_watermark": "含上传者/录屏角标",
    "low_resolution": "画质偏低",
    "reupload_suspected": "非官方搬运/转载",
    "spec_or_portfolio": "创作者样片/练习作",
    "stock_footage_no_brand": "无品牌通用空镜素材",
    "tutorial_or_talking_head": "口播教学/讲解形态",
    "ugc_amateur": "素人口播/UGC实拍",
}

STYLE_LABELS_ZH = {
    "tech": "科技感", "luxury": "高端奢华", "minimal": "极简留白", "clean_high_key": "纯净高调",
    "cinematic_dark": "暗调电影感", "macro_sensory": "微距感官", "lifestyle": "生活叙事",
    "playful_energetic": "年轻活力", "retro": "复古质感", "guofeng_illustration": "国风插画",
    "mg_animation": "MG动画", "documentary": "纪实感",
}
TEMP_LABELS_ZH = {"cool": "冷调", "neutral": "中性调", "warm": "暖调"}
KEY_LABELS_ZH = {"high": "高调明亮", "mid": "中调均衡", "low": "低调暗部"}
PACE_LABELS_ZH = {"slow": "慢节奏", "medium": "中等节奏", "fast": "快切节奏"}

FINGERPRINT_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "required": ["quality_gate", "block_triggers", "warn_flags", "title_content_match", "content_forms",
                 "brands_seen", "category_actual", "palette", "color_temperature", "lighting_key",
                 "camera_shots", "pace", "est_cuts_per_10s", "product_display", "audio_summary",
                 "style_tags", "composition", "lighting", "emotion", "narrative_structure", "summary_for_matching"],
    "properties": {
        "quality_gate": {"type": "STRING", "enum": ["pass", "warn", "block", "unverified_partial"]},
        "block_triggers": {"type": "ARRAY", "items": {"type": "STRING", "enum": BLOCK_ISSUES}},
        "warn_flags": {"type": "ARRAY", "items": {"type": "STRING", "enum": WARN_ISSUES}},
        "title_content_match": {"type": "STRING", "enum": ["match", "partial", "mismatch", "unverified"]},
        "content_forms": {"type": "ARRAY", "items": {"type": "STRING", "enum": CONTENT_FORMS}},
        "brands_seen": {"type": "ARRAY", "items": {"type": "STRING"}},
        "category_actual": {"type": "STRING"},
        "palette": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "required": ["color_family", "share"],
                "properties": {
                    "color_family": {"type": "STRING", "enum": COLOR_FAMILIES},
                    "share": {"type": "NUMBER"},
                },
            },
        },
        "color_temperature": {"type": "STRING", "enum": COLOR_TEMPS},
        "lighting_key": {"type": "STRING", "enum": LIGHTING_KEYS},
        "camera_shots": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "required": ["move", "t", "subject"],
                "properties": {
                    "move": {"type": "STRING", "enum": CAMERA_MOVES},
                    "t": {"type": "STRING"},
                    "subject": {"type": "STRING"},
                },
            },
        },
        "pace": {"type": "STRING", "enum": PACES},
        "est_cuts_per_10s": {"type": "NUMBER"},
        "product_display": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "required": ["type", "t", "detail"],
                "properties": {
                    "type": {"type": "STRING", "enum": DISPLAY_TYPES},
                    "t": {"type": "STRING"},
                    "detail": {"type": "STRING"},
                },
            },
        },
        "audio_summary": {"type": "STRING"},
        "style_tags": {"type": "ARRAY", "items": {"type": "STRING", "enum": STYLE_TAGS}},
        "composition": {"type": "ARRAY", "items": {"type": "STRING", "enum": COMPOSITIONS}},
        "lighting": {"type": "ARRAY", "items": {"type": "STRING", "enum": LIGHTINGS}},
        "emotion": {"type": "ARRAY", "items": {"type": "STRING"}},
        "narrative_structure": {"type": "STRING", "enum": NARRATIVES},
        "summary_for_matching": {"type": "STRING"},
    },
}

MATCH_COMPACT_RESPONSE_SCHEMA = {
    "type": "OBJECT",
    "required": ["candidates"],
    "properties": {
        "candidates": {
            "type": "ARRAY",
            "items": {
                "type": "OBJECT",
                "required": ["cand_idx", "entity_relation", "product_relevance", "creative_match",
                             "transferability", "recommendation_tier", "rank_score",
                             "evidence_timestamps", "transfer_suggestion"],
                "properties": {
                    "cand_idx": {"type": "INTEGER", "description": "候选行开头的整数编号"},
                    "entity_relation": {"type": "STRING", "enum": ["own_product", "same_brand_other_line", "direct_competitor", "same_category", "cross_industry"]},
                    "product_relevance": {
                        "type": "NUMBER",
                        "description": "0.0~10.0十进制评分(严禁1-5分制或全打10)：own_product 8.5~9.8，direct_competitor/same_brand 7.5~9.0，same_category 6.5~8.4，cross_industry必须<=3.0",
                    },
                    "creative_match": {
                        "type": "NUMBER",
                        "description": "0.0~10.0纯视觉/镜头/节奏与需求的真实契合度(拉开梯度，勿全打10)：全部核心要素有镜头实证8.0~9.6，部分契合6.0~7.8，缺关键镜头要素或影调相反<=5.2，未看片<=5.0",
                    },
                    "transferability": {
                        "type": "NUMBER",
                        "description": "0.0~10.0镜头构图与节奏复刻迁移到目标产品的可执行度(保留1位小数，拉开梯度)",
                    },
                    "recommendation_tier": {"type": "STRING", "enum": ["direct_reference", "cross_industry_inspiration", "not_recommended"]},
                    "rank_score": {
                        "type": "NUMBER",
                        "description": "0.0~10.0综合排序分(保留1位小数，避免平局，约0.6*creative_match+0.3*transferability+0.1*product_relevance，direct_reference可+0.3)",
                    },
                    "evidence_timestamps": {"type": "ARRAY", "items": {"type": "STRING"}},
                    "transfer_suggestion": {"type": "STRING"},
                },
            },
        }
    },
}


def scrub(text: str | None) -> str:
    if not text:
        return ""
    key = config.GEMINI_API_KEY
    return text.replace(key, "***") if key else text


def extract_public_youtube_url(url: str) -> str | None:
    """严格正则白名单提取公开标准 YouTube 视频地址（固定重构为标准 https://www.youtube.com/watch?v=<11位ID>，
    由云端 Gemini 服务端拉取，本机不发起连接，避免受本机 DNS 污染或 Fake-IP 影响且零 SSRF 风险）。"""
    u = (url or "").strip()
    m = _YT_WATCH_RE.match(u)
    if not m:
        return None
    vid = m.group(1)
    return f"https://www.youtube.com/watch?v={vid}"


def _parse_mmss(t_str: str | None) -> float | None:
    if not t_str:
        return None
    m = re.search(r"(\d{1,2}):(\d{2})", str(t_str))
    if not m:
        return None
    return int(m.group(1)) * 60.0 + int(m.group(2))


def _fmt_mmss(sec: float) -> str:
    sec = max(0.0, float(sec))
    m = int(sec // 60)
    s = int(round(sec - m * 60))
    if s == 60:
        m += 1
        s = 0
    return f"{m:02d}:{s:02d}"


def _probe_and_measure_local_video(video_path: Path) -> dict:
    """仅依赖 config.ffmpeg_path() + Pillow（不依赖 ffprobe 或 numpy），测定视频时长与客观转场切频。"""
    ff = config.ffmpeg_path()
    if not ff or not video_path.is_file():
        return {"duration_s": 0.0, "hard_cuts": [], "soft_cuts": [], "eff_cuts_per_10s": 0.0, "pace": "medium"}

    r = subprocess.run(
        [ff, "-hide_banner", "-i", str(video_path), "-vf", "select='gt(scene,0.27)',showinfo", "-an", "-f", "null", "-"],
        capture_output=True, text=True, timeout=60,
    )
    dur = 0.0
    dm = re.search(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
    if dm:
        dur = int(dm.group(1)) * 3600 + int(dm.group(2)) * 60 + float(dm.group(3))
    hard_cuts = [float(x) for x in re.findall(r"pts_time:([0-9.]+)", r.stderr)]

    # 轻量叠化补充检测：按 1fps 抽小缩略图用 Pillow histogram() 计算 1s 间隔 L1 跳变（零 numpy 依赖）
    soft_cuts: list[float] = []
    if dur > 2.0 and len(hard_cuts) < max(2, int(dur / 8)):
        with tempfile.TemporaryDirectory() as td:
            subprocess.run([ff, "-v", "error", "-i", str(video_path), "-vf", "fps=1,scale=96:-2", f"{td}/f_%04d.jpg"],
                           capture_output=True, timeout=45)
            hists = []
            for fp in sorted(Path(td).glob("*.jpg")):
                try:
                    with Image.open(fp) as im:
                        raw_h = im.convert("RGB").histogram()  # 768 bins
                    tot = max(1, sum(raw_h))
                    hists.append([v / tot for v in raw_h])
                except OSError:
                    continue
            for idx in range(1, len(hists)):
                l1 = sum(abs(a - b) for a, b in zip(hists[idx], hists[idx - 1]))
                t = float(idx)
                if l1 > 0.55 and all(abs(t - hc) > 1.3 for hc in hard_cuts) and all(abs(t - sc) > 1.6 for sc in soft_cuts):
                    soft_cuts.append(t)

    all_events = sorted(hard_cuts + soft_cuts)
    cuts_10s = round(len(all_events) / max(dur, 1.0) * 10.0, 2) if dur > 0 else 0.0
    pace = "fast" if cuts_10s >= 4.5 else ("slow" if cuts_10s < 2.0 else "medium")
    return {
        "duration_s": round(dur, 1),
        "hard_cuts": [round(x, 2) for x in hard_cuts],
        "soft_cuts": [round(x, 2) for x in soft_cuts],
        "all_cuts": [round(x, 2) for x in all_events],
        "eff_cuts_per_10s": cuts_10s,
        "pace": pace,
    }


def _make_compressed_mp4(src: Path, dest: Path) -> bool:
    ff = config.ffmpeg_path()
    if not ff:
        return False
    r = subprocess.run([
        ff, "-v", "error", "-y", "-i", str(src),
        "-vf", "scale=-2:240,fps=12", "-c:v", "libx264", "-crf", "32", "-preset", "veryfast",
        "-c:a", "aac", "-b:a", "48k", "-ac", "1", str(dest),
    ], capture_output=True, timeout=90)
    return r.returncode == 0 and dest.is_file() and dest.stat().st_size > 0


def _make_storyboard_grid(src: Path, dest: Path, dur: float, all_cuts: list[float]) -> list[str]:
    """将长视频抽样 9~12 张混合关键帧，拼合为单张带时间戳角标的 1080px 故事板拼图（输入仅 ~1,100 IMAGE tokens）。"""
    ff = config.ffmpeg_path()
    if not ff or dur <= 0:
        return []
    anchors = [round(dur * q, 2) for q in (0.06, 0.20, 0.35, 0.50, 0.66, 0.82, 0.93)]
    min_gap = max(1.0, dur / 20.0)
    chosen: list[float] = []
    for t in anchors:
        if 0.1 <= t < dur and all(abs(t - c) >= min_gap for c in chosen):
            chosen.append(t)
    step = max(1, len(all_cuts) // 5) if all_cuts else 1
    for t in all_cuts[::step]:
        if len(chosen) >= 12:
            break
        tp = min(dur - 0.3, round(t + 0.35, 2))
        if 0.1 <= tp < dur and all(abs(tp - c) >= min_gap for c in chosen):
            chosen.append(tp)
    chosen = sorted(chosen)[:12]

    try:
        font = ImageFont.truetype("/System/Library/Fonts/PingFang.ttc", 15)
    except OSError:
        font = ImageFont.load_default()

    tiles: list[Image.Image] = []
    stamps: list[str] = []
    cell_w, cols = 360, 3
    with tempfile.TemporaryDirectory() as td:
        for idx, t in enumerate(chosen, 1):
            fp = Path(td) / f"kf_{idx:02d}.jpg"
            subprocess.run([ff, "-v", "error", "-y", "-ss", f"{t:.2f}", "-i", str(src),
                            "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "5", str(fp)],
                           capture_output=True, timeout=20)
            if not fp.is_file():
                continue
            with Image.open(fp) as raw_im:
                im = raw_im.convert("RGB")
            h = max(90, round(im.height * (cell_w / max(1, im.width))))
            im = im.resize((cell_w, h), Image.Resampling.LANCZOS)
            mmss = _fmt_mmss(t)
            stamps.append(mmss)
            dr = ImageDraw.Draw(im)
            dr.rectangle([4, 4, 114, 26], fill=(0, 0, 0))
            dr.text((8, 5), f"#{idx:02d} {mmss}", fill=(255, 230, 0), font=font)
            tiles.append(im)

    if not tiles:
        return []
    cell_h = max(t.height for t in tiles)
    rows = math.ceil(len(tiles) / cols)
    sheet = Image.new("RGB", (cols * cell_w, rows * cell_h), (20, 20, 20))
    for idx, t in enumerate(tiles):
        r_idx, c_idx = divmod(idx, cols)
        sheet.paste(t, (c_idx * cell_w, r_idx * cell_h))
    sheet.save(dest, quality=82)
    return stamps


def _safe_int(val, default: int = 0) -> int:
    if val is None or isinstance(val, bool):
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        try:
            return int(float(val))
        except (TypeError, ValueError):
            return default


def _safe_float(val, default: float | None = None) -> float | None:
    if val is None or isinstance(val, bool):
        return default
    try:
        v = float(val)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _first_num(*vals) -> float | None:
    for v in vals:
        f = _safe_float(v, None)
        if f is not None:
            return f
    return None


def compute_token_cost(prompt_tokens: int = 0, output_tokens: int = 0, thoughts_tokens: int = 0) -> float:
    """按当前模型 Token 单价折算美元费用（供无显式账单金额的上游响应兜底使用）。"""
    p_in = max(0, _safe_int(prompt_tokens, 0))
    p_out = max(0, _safe_int(output_tokens, 0))
    p_th = max(0, _safe_int(thoughts_tokens, 0))
    return (p_in / 1e6) * config.GEMINI_PRICE_IN_PER_1M + ((p_out + p_th) / 1e6) * config.GEMINI_PRICE_OUT_PER_1M


def normalize_call_usage(
    resp: dict | None,
    *,
    cny_per_usd: float = 7.2,
    points_per_usd: float = 0.0,
) -> dict:
    """通道无关的单次模型调用用量与费用归一化（兼容 Google 直连与后续 AI 中台异步任务账单）：
    - 支持顶层扁平字段与嵌套 usage / usageMetadata / result.usage；
    - 优先信任上游显式返回的账单金额（cost_usd，或按汇率/积分比折算的 cost_cny / points），
      即使中台未返回细分 Token 或不含 thoughtsTokenCount 也能如实记账；
    - 当无显式金额字段时，自动回退按 Token 用量与单价折算。
    """
    if not isinstance(resp, dict):
        return {"latency_ms": 0, "prompt_tokens": 0, "output_tokens": 0, "thoughts_tokens": 0, "cost_usd": 0.0}
    res_inner = resp.get("result") if isinstance(resp.get("result"), dict) else {}
    u = resp.get("usage") or resp.get("usageMetadata") or res_inner.get("usage") or {}
    if not isinstance(u, dict):
        u = {}

    p_in = max(0, _safe_int(_first_num(
        resp.get("prompt_tokens"), u.get("prompt_tokens"), u.get("input_tokens"), u.get("promptTokenCount"),
    ), 0))
    p_out = max(0, _safe_int(_first_num(
        resp.get("output_tokens"), u.get("output_tokens"), u.get("completion_tokens"), u.get("candidatesTokenCount"),
    ), 0))
    p_th = max(0, _safe_int(_first_num(
        resp.get("thoughts_tokens"), u.get("thoughts_tokens"), u.get("reasoning_tokens"), u.get("thoughtsTokenCount"),
    ), 0))
    lat_ms = max(0, _safe_int(_first_num(resp.get("latency_ms"), resp.get("infer_ms"), u.get("latency_ms")), 0))

    usd = _first_num(resp.get("cost_usd"), u.get("cost_usd"), res_inner.get("cost_usd"))
    if usd is None:
        cny = _first_num(resp.get("cost_cny"), u.get("cost_cny"), res_inner.get("cost_cny"))
        if cny is None:
            cur = str(resp.get("currency") or u.get("currency") or res_inner.get("currency") or "").strip().upper()
            raw_cost = _first_num(resp.get("cost"), u.get("cost"), res_inner.get("cost"))
            if raw_cost is not None and cur in ("CNY", "RMB"):
                cny = raw_cost
            elif raw_cost is not None and cur == "USD":
                usd = raw_cost
        if usd is None and cny is not None and cny_per_usd > 0:
            usd = cny / float(cny_per_usd)
    if usd is None and points_per_usd > 0:
        pts = _first_num(resp.get("points"), resp.get("cost_points"), u.get("points"), res_inner.get("points"))
        if pts is not None:
            usd = pts / float(points_per_usd)
    if usd is None:
        usd = compute_token_cost(p_in, p_out, p_th)

    return {
        "latency_ms": lat_ms,
        "prompt_tokens": p_in,
        "output_tokens": p_out,
        "thoughts_tokens": p_th,
        "cost_usd": round(max(0.0, float(usd)), 6),
    }


def new_usage_ledger() -> dict:
    """初始化单条候选跨多次调用（主路径 + 降级兜底）的累计账本。"""
    return {
        "calls": 0,
        "billed_calls": 0,
        "infer_ms": 0,
        "prompt_tokens": 0,
        "output_tokens": 0,
        "thoughts_tokens": 0,
        "cost_usd": 0.0,
    }


def record_call_usage(ledger: dict, resp: dict | None, **kw) -> dict:
    """将单次调用（无论成功、解析失败还是降级前调用）的实际消耗累加至候选账本，防止后续调用覆盖漏记账。"""
    u = normalize_call_usage(resp, **kw)
    ledger["calls"] = int(ledger.get("calls", 0)) + 1
    if u["cost_usd"] > 0 or u["prompt_tokens"] > 0 or u["output_tokens"] > 0 or u["thoughts_tokens"] > 0:
        ledger["billed_calls"] = int(ledger.get("billed_calls", 0)) + 1
    ledger["infer_ms"] = int(ledger.get("infer_ms", 0)) + u["latency_ms"]
    ledger["prompt_tokens"] = int(ledger.get("prompt_tokens", 0)) + u["prompt_tokens"]
    ledger["output_tokens"] = int(ledger.get("output_tokens", 0)) + u["output_tokens"]
    ledger["thoughts_tokens"] = int(ledger.get("thoughts_tokens", 0)) + u["thoughts_tokens"]
    ledger["cost_usd"] = round(float(ledger.get("cost_usd", 0.0)) + u["cost_usd"], 6)
    return u


def call_gemini_json(
    parts: list[dict],
    *,
    response_schema: dict | None = None,
    thinking_budget: int | None = None,
    temperature: float = 0.15,
    timeout: int = 180,
    retries: int = 2,
) -> dict:
    """调用 Gemini generateContent 接口（带严格密钥脱敏、responseSchema 约束与精确 Token 计费）。"""
    key = config.GEMINI_API_KEY
    if not key:
        return {"ok": False, "status": None, "latency_ms": 0, "prompt_tokens": 0, "output_tokens": 0,
                "thoughts_tokens": 0, "cost_usd": 0.0, "data": None, "error": "missing_gemini_api_key"}

    gen_cfg: dict = {"temperature": temperature, "responseMimeType": "application/json"}
    if response_schema is not None:
        gen_cfg["responseSchema"] = response_schema
    if thinking_budget is not None:
        gen_cfg["thinkingConfig"] = {"thinkingBudget": int(thinking_budget)}
    gen_cfg["maxOutputTokens"] = config.VIDEO_INSIGHT_MAX_OUTPUT_TOKENS  # 输出也计费，封顶

    url = f"{config.GEMINI_BASE_URL}/models/{config.GEMINI_MODEL}:generateContent"
    payload = json.dumps({"contents": [{"role": "user", "parts": parts}], "generationConfig": gen_cfg}).encode("utf-8")

    attempts = 0
    last_err = ""
    status = None
    t0 = time.time()
    spent = 0.0          # 已经被上游计费的金额（含解析失败的那次），失败也要如实入账
    tok = {"in": 0, "out": 0, "think": 0}
    proxy = config.PLATFORM_PROXY.get("gemini") or config.proxy_for("youtube")
    proxies = {"http": proxy, "https": proxy} if proxy else None  # 国内机房直连 Google 不通，走出口代理
    while attempts <= retries:
        attempts += 1
        try:
            r = requests.post(url, data=payload, timeout=timeout, proxies=proxies,
                              headers={"Content-Type": "application/json", "x-goog-api-key": key})
            status = r.status_code
            if status >= 400:
                last_err = scrub(f"HTTP {status}: {r.text[:300]}")
                if status not in (429, 500, 502, 503, 504):
                    break
            else:
                raw = r.json()
                usage = raw.get("usageMetadata") or {}
                cand = (raw.get("candidates") or [{}])[0]
                text = "".join(p.get("text", "") for p in ((cand.get("content") or {}).get("parts") or [])
                               if not p.get("thought"))
                t_in = int(usage.get("promptTokenCount") or 0)
                t_out = int(usage.get("candidatesTokenCount") or 0)
                t_think = int(usage.get("thoughtsTokenCount") or 0)
                tok["in"] += t_in
                tok["out"] += t_out
                tok["think"] += t_think
                spent += compute_token_cost(t_in, t_out, t_think)
                try:
                    parsed = json.loads(text)
                except ValueError as e:
                    # 模型已经回了 200 并计费：不重发整段视频（重发会再付一次全价），如实记账后返回失败
                    last_err = f"json_decode_error: {str(e)[:160]}; finish={cand.get('finishReason')}"
                    break
                return {
                    "ok": True, "status": status, "latency_ms": int(round((time.time() - t0) * 1000)),
                    "attempts": attempts, "prompt_tokens": tok["in"], "output_tokens": tok["out"],
                    "thoughts_tokens": tok["think"], "cost_usd": round(spent, 6), "data": parsed, "error": None,
                }
        except Exception as e:
            last_err = scrub(f"{type(e).__name__}: {str(e)[:200]}")
        if attempts <= retries:
            time.sleep(2.0 * attempts)

    return {
        "ok": False, "status": status, "latency_ms": int(round((time.time() - t0) * 1000)),
        "attempts": attempts, "prompt_tokens": tok["in"], "output_tokens": tok["out"],
        "thoughts_tokens": tok["think"], "cost_usd": round(spent, 6), "data": None,
        "error": last_err or "unknown_error",
    }


def normalize_insight(raw: dict | None, *, modality: str, duration_s: float = 0.0,
                      offline_metrics: dict | None = None, fail_reason: str = "") -> dict:
    """根据实际输入形态与证据可靠性归一化创意指纹，严格隔离核实事实与 AI 解读，并将风险转为软提示。"""
    if modality == "metadata_unwatched" or not isinstance(raw, dict):
        return {
            "schema_ver": SCHEMA_VER,
            "modality": "metadata_unwatched",
            "duration_s": round(float(duration_s), 1) if duration_s else None,
            "evidence_level": "metadata_unwatched",
            "evidence_badge": "未解析正片（仅凭元数据）",
            "risk_level": "unverified",
            "risk_badges": [],
            "quality_gate_raw": "unverified",
            "title_content_match": "unverified",
            "brands_seen": [],
            "category_actual": "",
            "color_temperature": "",
            "lighting_key": "",
            "palette": [],
            "pace": "unverified",
            "est_cuts_per_10s": None,
            "style_tags": [],
            "style_labels_zh": [],
            "composition": [],
            "lighting": [],
            "content_forms": [],
            "narrative_structure": "unverified",
            "verified_moments": [],
            "ai_audio_note": "",
            "summary_for_matching": "",
            "fail_reason": fail_reason,
        }

    q_gate = str(raw.get("quality_gate") or "pass")
    t_match = str(raw.get("title_content_match") or "unverified")
    blocks = [x for x in (raw.get("block_triggers") or []) if x in WARN_LABELS_ZH]
    warns = [x for x in (raw.get("warn_flags") or []) if x in WARN_LABELS_ZH]

    # 第一阶段严禁自动硬剔除：所有 block / mismatch 均映射为高优风险软提示（high_risk_warn）供人工核实
    if q_gate == "block" or blocks or t_match == "mismatch":
        risk_level = "high_risk_warn"
        if t_match == "mismatch" and "title_content_mismatch" not in blocks:
            blocks = ["title_content_mismatch"] + blocks
    elif warns or q_gate == "warn":
        risk_level = "mild_warn"
    elif modality == "cover_only":
        risk_level = "unverified"
    else:
        risk_level = "clean"

    risk_badges = [WARN_LABELS_ZH[k] for k in dict.fromkeys(blocks + warns) if k in WARN_LABELS_ZH][:4]

    # 证据等级与动态/音频/时间戳信息边界控制
    if modality in ("youtube_url", "compressed_video"):
        ev_level = "full_multimodal"
        ev_badge = "已核验视频画面"
        pace = str(raw.get("pace") or "medium")
        cuts = round(_safe_float(raw.get("est_cuts_per_10s"), 0.0) or 0.0, 2)
        if offline_metrics and offline_metrics.get("duration_s", 0) > 0 and cuts <= 0:
            cuts = offline_metrics["eff_cuts_per_10s"]
            pace = offline_metrics["pace"]
        narr = str(raw.get("narrative_structure") or "unverified")
        au_raw = str(raw.get("audio_summary") or "").strip()
        ai_audio = au_raw[:90] if au_raw.lower() not in ("", "none", "null", "unknown", "无") else ""
        motion_suffix = ""
    elif modality == "storyboard_grid":
        ev_level = "stills_storyboard"
        ev_badge = "已核验关键帧拼图（无音轨）"
        # 修复验收报告问题 1 & E1：故事板拼图强制采用本地 ffmpeg 客观切频，清空一切音频推断
        pace = (offline_metrics or {}).get("pace") or "unverified"
        cuts = (offline_metrics or {}).get("eff_cuts_per_10s")
        narr = str(raw.get("narrative_structure") or "unverified")
        ai_audio = ""
        motion_suffix = "（拼图估计）"
    else:  # cover_only
        ev_level = "cover_only"
        ev_badge = "仅封面弱核验（无时序/音轨）"
        pace = "unverified"
        cuts = None
        narr = "unverified"
        ai_audio = ""
        motion_suffix = ""

    # 整理可展示的关键画面时刻（仅 full_multimodal 与 stills_storyboard 保留有效 mm:ss）
    moments: list[dict] = []
    if ev_level in ("full_multimodal", "stills_storyboard"):
        seen_t: set[str] = set()
        max_dur = float(duration_s or (offline_metrics or {}).get("duration_s") or 3600.0)
        for sh in (raw.get("camera_shots") or []):
            sec = _parse_mmss(sh.get("t"))
            if sec is None or sec > max_dur + 2.0:
                continue
            mmss = _fmt_mmss(sec)
            if mmss in seen_t:
                continue
            seen_t.add(mmss)
            subj = str(sh.get("subject") or "").strip()[:28]
            mv = str(sh.get("move") or "").strip()
            if subj:
                moments.append({
                    "t": mmss, "sec": int(round(sec)), "kind": "camera",
                    "move": mv, "label": f"{subj}{motion_suffix}",
                })
            if len(moments) >= 2:
                break
        for pd in (raw.get("product_display") or []):
            if len(moments) >= 3:
                break
            sec = _parse_mmss(pd.get("t"))
            if sec is None or sec > max_dur + 2.0:
                continue
            mmss = _fmt_mmss(sec)
            if mmss in seen_t:
                continue
            seen_t.add(mmss)
            det = str(pd.get("detail") or pd.get("type") or "").strip()[:28]
            if det:
                moments.append({
                    "t": mmss, "sec": int(round(sec)), "kind": "product",
                    "move": str(pd.get("type") or ""), "label": det,
                })
        moments.sort(key=lambda x: x["sec"])

    c_temp = str(raw.get("color_temperature") or "")
    l_key = str(raw.get("lighting_key") or "")
    styles = [s for s in (raw.get("style_tags") or []) if s in STYLE_LABELS_ZH][:4]
    style_zh = [x for x in ([TEMP_LABELS_ZH.get(c_temp, ""), KEY_LABELS_ZH.get(l_key, ""), PACE_LABELS_ZH.get(pace, "")]
                            + [STYLE_LABELS_ZH[s] for s in styles]) if x]

    palette_clean = [
        {"color_family": str(p.get("color_family")), "share": round(_safe_float(p.get("share"), 0.0) or 0.0, 2)}
        for p in (raw.get("palette") or [])[:4] if isinstance(p, dict) and p.get("color_family") in COLOR_FAMILIES
    ]

    norm_dur = round(_safe_float(duration_s or (offline_metrics or {}).get("duration_s"), 0.0) or 0.0, 1)
    return {
        "schema_ver": SCHEMA_VER,
        "modality": modality,
        "duration_s": norm_dur if norm_dur > 0 else None,
        "evidence_level": ev_level,
        "evidence_badge": ev_badge,
        "risk_level": risk_level,
        "risk_badges": risk_badges,
        "quality_gate_raw": q_gate,
        "title_content_match": t_match,
        "brands_seen": [str(x)[:30] for x in (raw.get("brands_seen") or []) if str(x).strip()][:4],
        "category_actual": str(raw.get("category_actual") or "")[:30],
        "color_temperature": c_temp if c_temp in COLOR_TEMPS else "",
        "lighting_key": l_key if l_key in LIGHTING_KEYS else "",
        "palette": palette_clean,
        "pace": pace if pace in PACES else "unverified",
        "est_cuts_per_10s": cuts,
        "style_tags": styles,
        "style_labels_zh": style_zh[:6],
        "composition": [c for c in (raw.get("composition") or []) if c in COMPOSITIONS][:4],
        "lighting": [l for l in (raw.get("lighting") or []) if l in LIGHTINGS][:4],
        "content_forms": [f for f in (raw.get("content_forms") or []) if f in CONTENT_FORMS][:4],
        "emotion": [str(x)[:16] for x in (raw.get("emotion") or []) if str(x).strip()][:4],
        "narrative_structure": narr if narr in NARRATIVES else "unverified",
        "verified_moments": moments,
        "ai_audio_note": ai_audio,
        "summary_for_matching": str(raw.get("summary_for_matching") or "")[:110],
        "fail_reason": "",
    }


def build_compact_card(insight: dict, title: str = "", platform: str = "", duration_s: float = 0.0) -> str:
    """将统一归一化后的创意指纹序列化为 ~160 tokens 的单行紧凑检索卡（完整对齐实验方案形态、时长与镜头类型字段）。"""
    ev = insight.get("evidence_level") or "metadata_unwatched"
    dur = float(duration_s or insight.get("duration_s") or 0.0)
    dur_str = f"{int(round(dur))}s" if dur > 0 else "未知"
    if ev == "metadata_unwatched":
        return f"状态:未看片(仅元数据) | 平台:{platform} | 时长:{dur_str} | 标题:{(title or '')[:45]}"
    pal = ",".join(f"{p['color_family']}({p['share']})" for p in (insight.get("palette") or [])[:3])
    moms = "; ".join(
        f"{m['t']} {m.get('move') or m.get('kind', '')}:{m['label'][:14]}"
        for m in (insight.get("verified_moments") or [])[:3]
    )
    forms = ",".join(insight.get("content_forms") or []) or "未分类"
    brands = ",".join(insight.get("brands_seen") or []) or "无明确品牌标"
    risks = ",".join(insight.get("risk_badges") or []) or "正常"
    return (
        f"证据:{ev} | 时长:{dur_str} | 形态:{forms} | 风险:{insight.get('risk_level')}({risks}) "
        f"| 实体:{brands}/{insight.get('category_actual') or '未知'} (标题:{(title or '')[:24]}) "
        f"| 色彩:{insight.get('color_temperature')}/{insight.get('lighting_key')}[{pal}] "
        f"| 风格:{','.join(insight.get('style_tags') or [])} | 构图:{','.join(insight.get('composition') or [])} "
        f"| 光影:{','.join(insight.get('lighting') or [])} | 节奏:{insight.get('pace')}({insight.get('est_cuts_per_10s')}/10s) "
        f"| 结构:{insight.get('narrative_structure')} | 镜头:[{moms}] | 摘要:{insight.get('summary_for_matching', '')}"
    )


def _build_extraction_prompt(video_meta: dict, modality: str, stamps: list[str] | None = None) -> str:
    meta_block = (
        f"【平台原始元数据（待核验，严禁盲信标题脑补画面）】\n"
        f"- 平台：{video_meta.get('platform') or '未知'} | 标题：{(video_meta.get('title') or '')[:90]}\n"
        f"- 频道：{(video_meta.get('channel') or '')[:40]} | 标称时长：{video_meta.get('duration') or '未知'}s\n"
        f"- 简介：{(video_meta.get('description') or '')[:140]}\n"
    )
    gate_rule = (
        "【分层判断规则】\n"
        "1. quality_gate='block' 仅限：标题与实际画面完全货不对板、画面硬植商业揽客电话/微信水印、或黑屏损坏。\n"
        "2. 创作者样片(spec_or_portfolio)、无品牌空镜素材(stock_footage_no_brand)、电视台标/跑马灯、转载搬运一律标 'warn'，严禁标 block。\n"
        "3. brands_seen 只写画面真实看到的品牌/Logo；summary_for_matching ≤80字客观概括配色、光影、构图与镜头表现。\n"
    )
    if modality == "storyboard_grid":
        boundary = (
            f"【信息边界】附带图片为全片抽取的关键帧拼图（各格左上角标注时间点：{', '.join(stamps or [])}，无音轨）。"
            "camera_shots 与 product_display 的 t 只能引用上述已标注时间点；audio_summary 必须填 'none'。\n"
        )
    elif modality == "cover_only":
        boundary = (
            "【信息边界】仅提供 1 张单帧封面图，无时序与音轨！camera_shots 与 product_display 填 []，"
            "pace 填 'unverified'，narrative_structure 填 'unverified'，audio_summary 填 'none'。\n"
        )
    else:
        boundary = "请完整观看视频画面与音轨，为代表性的 2~3 个 camera_shots 和 1~2 个 product_display 标注真实 mm:ss 时间点。\n"
    return boundary + gate_rule + meta_block


def _find_existing_local_mp4(url: str, run_dir: Path | None = None) -> Path | None:
    if hit := downloader.cached_path(url):
        if hit.is_file():
            return hit
    if rel_cache := player.cached_file(url):
        p = config.RUNS_DIR / rel_cache.removeprefix("/runs/")
        if p.is_file():
            return p
    if run_dir and (run_dir / "result.json").is_file():
        try:
            r = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
            cu = canonical(url)
            for d in r.get("downloads", []):
                if d.get("ok") and d.get("file") and canonical(d.get("url", "")) == cu:
                    fp = (run_dir / d["file"]).resolve()
                    if fp.is_relative_to(run_dir.resolve()) and fp.is_file():
                        return fp
        except (OSError, ValueError):
            pass
    return None


def _fetch_ephemeral_mp4(video_meta: dict, temp_dir: Path, timeout: int = 45) -> tuple[Path | None, str]:
    """对支持安全拉流的平台使用 _ytdlp_safe 获取 ≤360p 临时流（防 SSRF，兼容 EDGE_MODE 小内存盘）。"""
    pf = (video_meta.get("platform") or "").strip()
    url = (video_meta.get("url") or "").strip()
    if pf == "抖音":
        if not Path(config.DOUYIN_COOKIES_FILE).is_file():
            return None, "platform_cookies_missing:douyin"
    elif pf not in _DIRECT_FETCH_PLATFORMS:
        return None, f"platform_unfetchable:{pf or 'unknown'}"

    try:
        security.check_public_url(url)
    except security.UnsafeURL:
        return None, "unsafe_url_blocked"

    cmd = [
        sys.executable, "-m", "refsearch._ytdlp_safe", "--quiet", "--no-warnings", "--no-playlist",
        "-f", "bv*[height<=360]+ba/b[height<=360]/b[height<=480]/b",
        "--merge-output-format", "mp4", "-S", "vcodec:h264,acodec:aac",
        "-o", str(temp_dir / "src.%(ext)s"),
        "--retries", "1", "--socket-timeout", "15", "--print", "after_move:filepath",
    ]
    if ff := config.ffmpeg_path():
        cmd += ["--ffmpeg-location", ff]
    if pf in ("Bilibili", "bilibili"):
        cmd += ["--add-header", "Referer:https://www.bilibili.com/"]
        if proxy := config.proxy_for("bilibili", download=True):
            cmd += ["--proxy", proxy]
    elif pf in ("TikTok", "tiktok"):
        cmd += ["--user-agent", UA]
        if proxy := config.proxy_for("tiktok", download=True):
            cmd += ["--proxy", proxy]
    elif pf == "抖音":
        cmd += ["--cookies", config.DOUYIN_COOKIES_FILE]
    cmd.append(url)

    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return None, "stream_fetch_timeout"
    lines = [ln.strip() for ln in p.stdout.splitlines() if ln.strip()]
    out_p = Path(lines[-1]) if lines else None
    if p.returncode == 0 and out_p and out_p.is_file() and out_p.stat().st_size > 0:
        return out_p, ""
    return None, "stream_fetch_failed"


def analyze_video_candidate(
    video_meta: dict,
    *,
    run_id: str = "",
    run_dir: Path | None = None,
    client: str = "",
    run_cap: float | None = None,
    day_cap: float | None = None,
) -> dict:
    """对单条候选视频执行缓存查询 -> 熔断/跨进程预算预留 -> 自适应采集 -> Gemini 低思考提取 -> 落库与遥测记录。"""
    url = (video_meta.get("url") or "").strip()
    cu = canonical(url)
    pf = (video_meta.get("platform") or "").strip()
    title = (video_meta.get("title") or "").strip()
    dur_hint = float(video_meta.get("duration") or 0.0)
    t_start = time.time()

    if config.VIDEO_INSIGHT_MODE == "off":
        return normalize_insight(None, modality="metadata_unwatched", fail_reason="mode_off")

    # 1. 持久化创意指纹缓存命中检查
    cached = stats.get_cached_insight(cu, config.GEMINI_MODEL, SCHEMA_VER)
    if cached:
        ins = cached["insight"]
        stats.log_insight_event({
            "run_id": run_id, "canonical_url": cu, "platform": pf, "status": "cache_hit",
            "modality": ins.get("modality") or cached.get("modality") or "",
            "evidence_level": ins.get("evidence_level") or "", "risk_level": ins.get("risk_level") or "",
            "fetch_ms": 0, "infer_ms": 0, "total_ms": int(round((time.time() - t_start) * 1000)),
            "prompt_tokens": 0, "output_tokens": 0, "thoughts_tokens": 0, "cost_usd": 0.0,
            "fail_reason": "", "client": client,
        })
        return ins

    # 2. 路径预判（先排除已知不可直取且本地无缓存的受限平台，不消耗预算槽位）
    yt_url = extract_public_youtube_url(url)
    # YouTube 链接整片直传按全片时长计费：时长未知或超过故事板阈值时不走直传，改走下载 + 故事板关键帧（费用固定）
    if yt_url and not (0 < dur_hint <= config.VIDEO_INSIGHT_STORYBOARD_SEC):
        yt_url = None
    local_mp4 = None if yt_url else _find_existing_local_mp4(url, run_dir)
    if not yt_url and not local_mp4:
        if pf == "抖音" and not Path(config.DOUYIN_COOKIES_FILE).is_file():
            reason = "platform_cookies_missing:douyin"
        elif pf not in _DIRECT_FETCH_PLATFORMS:
            reason = f"platform_unfetchable:{pf or 'unknown'}"
        else:
            reason = ""
        if reason:
            ins = normalize_insight(None, modality="metadata_unwatched", fail_reason=reason)
            stats.log_insight_event({
                "run_id": run_id, "canonical_url": cu, "platform": pf, "status": "unverified_skip",
                "modality": "metadata_unwatched", "evidence_level": "metadata_unwatched", "risk_level": "unverified",
                "fetch_ms": 0, "infer_ms": 0, "total_ms": 0, "cost_usd": 0.0, "fail_reason": reason, "client": client,
            })
            return ins

    # 3. 密钥与跨任务/跨进程 SQLite 原子预算护栏检查（单次默认 $0.12 + 每日默认 $5.0，严禁首条越界放行）
    if not config.GEMINI_API_KEY:
        ins = normalize_insight(None, modality="metadata_unwatched", fail_reason="missing_gemini_api_key")
        stats.log_insight_event({
            "run_id": run_id, "canonical_url": cu, "platform": pf, "status": "unverified_skip",
            "modality": "metadata_unwatched", "evidence_level": "metadata_unwatched", "risk_level": "unverified",
            "fetch_ms": 0, "infer_ms": 0, "total_ms": 0, "cost_usd": 0.0,
            "fail_reason": "missing_gemini_api_key", "client": client,
        })
        return ins

    eff_run_cap = config.VIDEO_INSIGHT_RUN_BUDGET_USD if run_cap is None else float(run_cap)
    eff_day_cap = config.VIDEO_INSIGHT_DAILY_BUDGET_USD if day_cap is None else float(day_cap)
    res_tok = ""
    # 预留按时长估：直传视频约每秒 $0.0003（≈300 token/s × $0.75/1M + 输出），故事板/封面按固定估计
    est = max(EST_CALL_COST_USD, EST_USD_PER_VIDEO_SEC * dur_hint) if yt_url else EST_CALL_COST_USD
    # 预留有效期要覆盖最长调用：(retries+1) × 180s 超时 + 封面兜底一次 + 下载/抽帧
    ok_bud, bud_reason, res_tok = stats.reserve_insight_budget(run_id, est, eff_run_cap, eff_day_cap,
                                                               ttl_s=RESERVE_TTL_S)
    if not ok_bud:
        ins = normalize_insight(None, modality="metadata_unwatched", fail_reason=bud_reason)
        stats.log_insight_event({
            "run_id": run_id, "canonical_url": cu, "platform": pf, "status": "budget_skip",
            "modality": "metadata_unwatched", "evidence_level": "metadata_unwatched", "risk_level": "unverified",
            "fetch_ms": 0, "infer_ms": 0, "total_ms": 0, "cost_usd": 0.0,
            "fail_reason": bud_reason, "client": client,
        })
        return ins

    fetch_ms = 0
    modality = "metadata_unwatched"
    offline_m: dict | None = None
    res_api: dict | None = None
    fail_reason = ""
    ledger = new_usage_ledger()
    held_est = est
    extra_res_toks: list[str] = []
    t_prep0 = time.time()

    try:
        try:
            with tempfile.TemporaryDirectory() as td:
                td_path = Path(td)
                if yt_url:
                    modality = "youtube_url"
                    prompt = _build_extraction_prompt(video_meta, modality)
                    parts = [{"fileData": {"mimeType": "video/*", "fileUri": yt_url}}, {"text": prompt}]
                    res_api = call_gemini_json(
                        parts, response_schema=FINGERPRINT_RESPONSE_SCHEMA,
                        thinking_budget=config.VIDEO_INSIGHT_THINKING_BUDGET,
                    )
                    record_call_usage(ledger, res_api)
                    # 若公开链接受地区/私享限制被拒或解析失败，在未熔断且剩余预算充足的前提下回退外站缩略图弱核验；
                    # 无论降级是否执行或成功，主调用与降级调用已产生的费用及 Token 均在 ledger 中完整累加。
                    if not res_api["ok"] and video_meta.get("thumbnail") and config.VIDEO_INSIGHT_MODE != "off":
                        needed_usd = ledger["cost_usd"] + EST_CALL_COST_USD
                        extra_est = max(0.0, needed_usd - held_est)
                        can_fb = (needed_usd <= eff_run_cap + 1e-9 and needed_usd <= eff_day_cap + 1e-9)
                        if can_fb:
                            ok_fb, _, fb_tok = stats.reserve_insight_budget(
                                run_id, extra_est, eff_run_cap, eff_day_cap, ttl_s=RESERVE_TTL_S,
                            )
                            if ok_fb:
                                extra_res_toks.append(fb_tok)
                                held_est += extra_est
                            else:
                                can_fb = False
                        if can_fb:
                            t_cov0 = time.time()
                            thumb_webp = images.remote_thumb(video_meta["thumbnail"], 480)
                            fetch_ms += int(round((time.time() - t_cov0) * 1000))
                            if thumb_webp and thumb_webp.is_file():
                                cov_jpg = td_path / "cover.jpg"
                                with Image.open(thumb_webp) as im:
                                    im.convert("RGB").save(cov_jpg, quality=82)
                                modality = "cover_only"
                                prompt_cov = _build_extraction_prompt(video_meta, modality)
                                b64 = base64.b64encode(cov_jpg.read_bytes()).decode("ascii")
                                res_api = call_gemini_json(
                                    [{"inlineData": {"mimeType": "image/jpeg", "data": b64}}, {"text": prompt_cov}],
                                    response_schema=FINGERPRINT_RESPONSE_SCHEMA,
                                    thinking_budget=config.VIDEO_INSIGHT_THINKING_BUDGET,
                                )
                                record_call_usage(ledger, res_api)
                else:
                    t_f0 = time.time()
                    if not local_mp4:
                        local_mp4, fail_reason = _fetch_ephemeral_mp4(video_meta, td_path)
                    fetch_ms = int(round((time.time() - t_f0) * 1000))
                    if not local_mp4:
                        ins = normalize_insight(None, modality="metadata_unwatched", fail_reason=fail_reason or "stream_fetch_failed")
                        stats.log_insight_event({
                            "run_id": run_id, "canonical_url": cu, "platform": pf, "status": "unverified_skip",
                            "modality": "metadata_unwatched", "evidence_level": "metadata_unwatched", "risk_level": "unverified",
                            "fetch_ms": fetch_ms, "infer_ms": 0, "total_ms": int(round((time.time() - t_start) * 1000)),
                            "cost_usd": 0.0, "fail_reason": fail_reason or "stream_fetch_failed", "client": client,
                        }, reservation_token=res_tok)
                        res_tok = ""
                        return ins

                    t_m0 = time.time()
                    offline_m = _probe_and_measure_local_video(local_mp4)
                    eff_dur = offline_m["duration_s"] or dur_hint
                    # 长片（>75s）强制路由至带时间戳角标的故事板拼图，规避长视频上传延迟尖峰
                    if eff_dur > config.VIDEO_INSIGHT_STORYBOARD_SEC:
                        grid_jpg = td_path / "grid.jpg"
                        stamps = _make_storyboard_grid(local_mp4, grid_jpg, eff_dur, offline_m["all_cuts"])
                        fetch_ms += int(round((time.time() - t_m0) * 1000))
                        if grid_jpg.is_file() and stamps:
                            modality = "storyboard_grid"
                            b64 = base64.b64encode(grid_jpg.read_bytes()).decode("ascii")
                            prompt = _build_extraction_prompt(video_meta, modality, stamps=stamps)
                            res_api = call_gemini_json(
                                [{"inlineData": {"mimeType": "image/jpeg", "data": b64}}, {"text": prompt}],
                                response_schema=FINGERPRINT_RESPONSE_SCHEMA,
                                thinking_budget=config.VIDEO_INSIGHT_THINKING_BUDGET,
                            )
                            record_call_usage(ledger, res_api)
                        else:
                            fail_reason = "storyboard_build_failed"
                    else:
                        comp_mp4 = td_path / "comp.mp4"
                        ok_comp = _make_compressed_mp4(local_mp4, comp_mp4)
                        use_mp4 = comp_mp4 if ok_comp else local_mp4
                        fetch_ms += int(round((time.time() - t_m0) * 1000))
                        if use_mp4.stat().st_size > 19 * 1024 * 1024:
                            fail_reason = "video_too_large_for_inline"
                        else:
                            modality = "compressed_video"
                            b64 = base64.b64encode(use_mp4.read_bytes()).decode("ascii")
                            vpart: dict = {"inlineData": {"mimeType": "video/mp4", "data": b64}}
                            if offline_m["eff_cuts_per_10s"] >= 8.0:
                                vpart["videoMetadata"] = {"fps": 2.0}
                            prompt = _build_extraction_prompt(video_meta, modality)
                            res_api = call_gemini_json(
                                [vpart, {"text": prompt}],
                                response_schema=FINGERPRINT_RESPONSE_SCHEMA,
                                thinking_budget=config.VIDEO_INSIGHT_THINKING_BUDGET,
                            )
                            record_call_usage(ledger, res_api)
        except subprocess.TimeoutExpired:
            fetch_ms = max(fetch_ms, int(round((time.time() - t_prep0) * 1000)))
            fail_reason = "local_preprocess_timeout"
        except Exception as e:
            fetch_ms = max(fetch_ms, int(round((time.time() - t_prep0) * 1000)))
            fail_reason = f"preprocess_error:{type(e).__name__}"

        ins: dict | None = None
        card = ""
        if res_api and res_api.get("ok"):
            try:
                eff_dur = (offline_m or {}).get("duration_s") or dur_hint
                ins = normalize_insight(res_api["data"], modality=modality, duration_s=eff_dur, offline_metrics=offline_m)
                card = build_compact_card(ins, title=title, platform=pf, duration_s=eff_dur)
                ins["compact_card"] = card
            except Exception as e:
                fail_reason = f"postprocess_error:{type(e).__name__}"
                res_api = {**res_api, "ok": False, "error": fail_reason}

        total_ms = int(round((time.time() - t_start) * 1000))
        if not res_api or not res_api["ok"] or ins is None:
            err_tag = (res_api or {}).get("error") or fail_reason or "gemini_api_failed"
            short_reason = (
                err_tag[:48]
                if err_tag.startswith(("preprocess_error:", "postprocess_error:"))
                else err_tag.split(":", 1)[0][:48]
            )
            ins_err = normalize_insight(None, modality="metadata_unwatched", fail_reason=short_reason)
            stats.log_insight_event({
                "run_id": run_id, "canonical_url": cu, "platform": pf, "status": "error",
                "modality": modality, "evidence_level": "metadata_unwatched", "risk_level": "unverified",
                "fetch_ms": fetch_ms, "infer_ms": ledger["infer_ms"], "total_ms": total_ms,
                "prompt_tokens": ledger["prompt_tokens"],
                "output_tokens": ledger["output_tokens"],
                "thoughts_tokens": ledger["thoughts_tokens"],
                "cost_usd": ledger["cost_usd"],
                "fail_reason": short_reason, "client": client,
            }, reservation_token=res_tok)
            res_tok = ""
            return ins_err

        # 持久化写入 SQLite 创意指纹库（跨搜索、跨会话复用）
        stats.save_cached_insight({
            "canonical_url": cu,
            "model": config.GEMINI_MODEL,
            "schema_ver": SCHEMA_VER,
            "platform": pf,
            "modality": modality,
            "evidence_level": ins["evidence_level"],
            "risk_level": ins["risk_level"],
            "color_temp": ins["color_temperature"],
            "lighting_key": ins["lighting_key"],
            "pace": ins["pace"],
            "primary_colors": ",".join(p["color_family"] for p in ins["palette"][:3]),
            "style_tags": ",".join(ins["style_tags"]),
            "content_forms": ",".join(ins["content_forms"]),
            "category_actual": ins["category_actual"],
            "compact_card": card,
            "insight": ins,
            "ttl_days": config.VIDEO_INSIGHT_CACHE_TTL_DAYS,
        })

        stats.log_insight_event({
            "run_id": run_id, "canonical_url": cu, "platform": pf, "status": "api_ok",
            "modality": modality, "evidence_level": ins["evidence_level"], "risk_level": ins["risk_level"],
            "fetch_ms": fetch_ms, "infer_ms": ledger["infer_ms"], "total_ms": total_ms,
            "prompt_tokens": ledger["prompt_tokens"], "output_tokens": ledger["output_tokens"],
            "thoughts_tokens": ledger["thoughts_tokens"], "cost_usd": ledger["cost_usd"],
            "fail_reason": "", "client": client,
        }, reservation_token=res_tok)
        res_tok = ""
        return ins
    finally:
        if res_tok:
            stats.release_insight_budget(res_tok)
        for etok in extra_res_toks:
            stats.release_insight_budget(etok)


def match_compact_fast(
    *,
    target_brand: str,
    target_product: str,
    target_category: str,
    competitors: list[str] | None,
    fuzzy_brief: str,
    candidates: list[dict],
    top_k: int = 8,
    thinking_budget: int = 256,
) -> dict:
    """生产级紧缩检索卡匹配器（修复独立验收报告问题 4 数据越界与 Schema 断裂）：
    - 输入候选数组每项包含 {id, compact_card, risk_level, evidence_level}；
    - 自动前置软过滤高风险疑似货不对板/引流水印项（或在候选不足时标记提示），仅用整数槽位 [#0..#N-1] 送入模型；
    - 强制启用 MATCH_COMPACT_RESPONSE_SCHEMA 与整数 cand_idx 映射回原始 ID，100% 杜绝脏 ID 注入。
    """
    eligible = [c for c in candidates if c.get("risk_level") != "high_risk_warn"]
    if not eligible:
        return {"ok": True, "cost_usd": 0.0, "latency_ms": 0, "items": [], "filtered_high_risk": len(candidates)}

    lines = []
    for idx, c in enumerate(eligible):
        ins_obj = c.get("insight") or {}
        dur_v = float(c.get("duration") or ins_obj.get("duration_s") or 0.0)
        card = c.get("compact_card") or build_compact_card(ins_obj, c.get("title", ""), c.get("platform", ""), duration_s=dur_v)
        lines.append(f"[#{idx}] {card}")

    comp_str = "、".join((competitors or [])[:6]) or "无"
    prompt = (
        f"你是广告创意参考精排与跨行业灵感匹配引擎（当前仅作离线/预置评估，不直接自动剔除主列表）。"
        f"请根据用户模糊审美需求，对候选卡片按统一 0.0~10.0 十进制量纲严谨打分，选出前 {min(top_k, len(eligible))} 条。\n"
        f"【目标商品】{target_brand} {target_product}（品类：{target_category}；同赛道直接竞品：{comp_str}）\n"
        f"【模糊创意需求】「{fuzzy_brief}」\n"
        f"【严格评分量纲与分层铁律（对齐实验验证方案，严禁 1-5 分制，严禁无差别打满分 10）】\n"
        f"1. 槽位约束：cand_idx 必须严格填写候选行开头的整数编号（0 到 {len(eligible) - 1}）。\n"
        f"2. product_relevance（0.0~10.0 实体相关性，严禁被审美匹配度带偏）：\n"
        f"   - own_product：8.5~9.8；same_brand_other_line / direct_competitor：7.5~9.0；same_category：6.5~8.4；\n"
        f"   - cross_industry（跨行业/跨大类，如吹风机之于咖啡、碳酸饮料之于家电/冲煮咖啡）：product_relevance 必须 <= 3.0！\n"
        f"3. creative_match（0.0~10.0 纯视觉/镜头/节奏契合度，必须拉开梯度）：\n"
        f"   - 8.2~9.6：需求中的核心色彩、光影、镜头类型（如 macro/slow_motion/pouring_or_liquid）与节奏在卡片中有明确实证；\n"
        f"   - 6.0~7.9：主调性相近但缺少部分细节要素；\n"
        f"   - <= 5.2：核心形式或影调不符（例如需求要微距液体慢动作但该片是长剧情人物片且无微距液体镜头；或需求要暗调电影感但该片为高调明亮快切）；\n"
        f"   - 样片(spec_or_portfolio)、无品牌空镜(stock_footage)、含台标片只要真实画面特征高度契合，正常给高 creative_match。\n"
        f"4. 分层门槛（不设跨行业硬配额）：\n"
        f"   - direct_reference：entity_relation != 'cross_industry' 且 product_relevance >= 6.0 且 creative_match >= 6.5；\n"
        f"   - cross_industry_inspiration：entity_relation == 'cross_industry' 且 creative_match >= 7.0 且 transferability >= 6.5；\n"
        f"   - 其余一律标 not_recommended。\n"
        f"5. rank_score（0.0~10.0，保留1位小数）：约 0.6*creative_match + 0.3*transferability + 0.1*product_relevance（direct_reference 可微加 0.3），必须体现候选间真实差距。\n"
        f"6. 反幻觉：若候选状态为“未看片(仅元数据)”或“仅封面弱核验”，evidence_timestamps 必须填 []，creative_match <= 5.0！\n\n"
        + "\n".join(lines)
    )

    res = call_gemini_json(
        [{"text": prompt}],
        response_schema=MATCH_COMPACT_RESPONSE_SCHEMA,
        thinking_budget=thinking_budget,
        temperature=0.1,
    )
    usage = normalize_call_usage(res)
    if not res["ok"] or not isinstance(res.get("data"), dict):
        return {
            "ok": False,
            "cost_usd": usage["cost_usd"],
            "latency_ms": usage["latency_ms"],
            "prompt_tokens": usage["prompt_tokens"],
            "output_tokens": usage["output_tokens"],
            "thoughts_tokens": usage["thoughts_tokens"],
            "items": [],
            "error": res.get("error"),
        }

    raw_items = res["data"].get("candidates") or []
    seen_idx: set[int] = set()
    out_items: list[dict] = []
    mmss_re = re.compile(r"^\d{2}:\d{2}$")

    for r in raw_items:
        if not isinstance(r, dict):
            continue
        idx = r.get("cand_idx")
        if isinstance(idx, bool) or not isinstance(idx, int) or idx < 0 or idx >= len(eligible) or idx in seen_idx:
            continue
        seen_idx.add(idx)
        orig = eligible[idx]
        ev_lvl = orig.get("evidence_level") or (orig.get("insight") or {}).get("evidence_level") or "metadata_unwatched"
        if ev_lvl in ("metadata_unwatched", "cover_only"):
            valid_ts = []
        else:
            valid_ts = [t for t in (r.get("evidence_timestamps") or []) if isinstance(t, str) and mmss_re.match(t.strip())][:3]

        ent_rel = str(r.get("entity_relation") or "cross_industry")
        prod_rel = round(max(0.0, min(10.0, _safe_float(r.get("product_relevance"), 0.0) or 0.0)), 1)
        cre_match = round(max(0.0, min(10.0, _safe_float(r.get("creative_match"), 0.0) or 0.0)), 1)
        trans = round(max(0.0, min(10.0, _safe_float(r.get("transferability"), 0.0) or 0.0)), 1)
        raw_tier = str(r.get("recommendation_tier") or "not_recommended")
        raw_rs = max(0.0, min(10.0, _safe_float(r.get("rank_score"), 0.0) or 0.0))

        # 确定性物理边界校准：跨行业商品相关性硬封顶 <=3.0；未看片创意分硬封顶 <=5.0
        if ent_rel == "cross_industry":
            prod_rel = min(prod_rel, 3.0)
        if ev_lvl == "metadata_unwatched":
            cre_match = min(cre_match, 5.0)
            trans = min(trans, 5.0)

        # 严格对齐实验方案分层准入条件
        if ent_rel == "cross_industry":
            tier = ("cross_industry_inspiration"
                    if (cre_match >= 7.0 and trans >= 6.5 and raw_tier != "not_recommended")
                    else "not_recommended")
        else:
            tier = ("direct_reference"
                    if (prod_rel >= 6.0 and cre_match >= 6.5 and raw_tier != "not_recommended")
                    else "not_recommended")

        formula_rs = 0.60 * cre_match + 0.30 * trans + 0.10 * prod_rel + (0.30 if tier == "direct_reference" else 0.0)
        if tier == "not_recommended":
            rs = round(min(raw_rs if raw_rs > 0 else formula_rs, formula_rs, 5.4), 2)
        elif abs(raw_rs - formula_rs) <= 1.2:
            rs = round(min(10.0, 0.5 * raw_rs + 0.5 * formula_rs), 2)
        else:
            rs = round(min(10.0, formula_rs), 2)

        out_items.append({
            "id": orig.get("id") or orig.get("canonical_url") or orig.get("url"),
            "url": orig.get("url", ""),
            "entity_relation": ent_rel,
            "product_relevance": prod_rel,
            "creative_match": cre_match,
            "transferability": trans,
            "recommendation_tier": tier,
            "rank_score": rs,
            "evidence_level": ev_lvl,
            "evidence_timestamps": valid_ts,
            "transfer_suggestion": scrub(str(r.get("transfer_suggestion") or "").strip()[:80]),
        })

    out_items.sort(key=lambda x: (x["recommendation_tier"] != "not_recommended", x["rank_score"], x["creative_match"]), reverse=True)
    return {
        "ok": True,
        "cost_usd": usage["cost_usd"],
        "latency_ms": usage["latency_ms"],
        "prompt_tokens": usage["prompt_tokens"],
        "output_tokens": usage["output_tokens"],
        "thoughts_tokens": usage["thoughts_tokens"],
        "filtered_high_risk": len(candidates) - len(eligible),
        "items": out_items[:top_k],
    }


def select_priority_candidates(result: dict, max_items: int | None = None) -> tuple[list[dict], list[dict]]:
    """按维度轮询优先抽取各维度头部高分候选（Top-1 -> Top-2 -> Top-3...），去重并跳过降级未评分项。
    返回 (selected_for_analysis, remaining_unselected)。"""
    cap = config.VIDEO_INSIGHT_MAX_PER_RUN if max_items is None else max_items
    groups = result.get("groups") or []
    queues: list[list[dict]] = []
    for g in groups:
        vids = [v for v in (g.get("videos") or []) if not v.get("rank_fallback") and v.get("url")]
        if vids:
            queues.append(list(vids))

    seen_canon: set[str] = set()
    selected: list[dict] = []
    overflow: list[dict] = []

    while any(queues):
        for q in queues:
            if not q:
                continue
            v = q.pop(0)
            cu = canonical(v["url"])
            if not cu or cu in seen_canon:
                continue
            seen_canon.add(cu)
            if len(selected) < cap:
                selected.append(v)
            else:
                overflow.append(v)
    return selected, overflow


def _save_run_insights_atomic(run_id: str, insights_by_canon: dict[str, dict], summary: dict) -> None:
    """在 pipeline._run_lock 分片锁保护下将多模态辅助信息写入 result.json，严禁改动 groups[].videos 顺序或分数。"""
    from . import pipeline

    run_dir = config.RUNS_DIR / run_id
    path = run_dir / "result.json"
    with pipeline._run_lock(run_id):
        if not path.is_file():
            return
        disk = json.loads(path.read_text(encoding="utf-8"))
        merged = dict(disk.get("video_insights") or {})
        merged.update(insights_by_canon)
        # 同时建立原始 URL 映射，方便前端直接按 v.url O(1) 读取
        for g in disk.get("groups") or []:
            for v in g.get("videos") or []:
                u = v.get("url") or ""
                cu = canonical(u)
                if u and cu in merged:
                    merged[u] = merged[cu]
        disk["video_insights"] = merged
        disk["insight_summary"] = summary
        pipeline._write_atomic(path, json.dumps(disk, ensure_ascii=False, indent=2))


def process_run_insights(
    run_id: str,
    progress=None,
    *,
    max_items: int | None = None,
    budget_usd: float | None = None,
) -> dict:
    """执行单次检索结果的异步多模态理解任务（线程安全、预算受控、完全不影响现有主结果与下载）。"""
    from . import pipeline

    run_dir = (config.RUNS_DIR / run_id).resolve()
    if not run_dir.is_relative_to(config.RUNS_DIR.resolve()) or not (run_dir / "result.json").is_file():
        raise FileNotFoundError("找不到该次检索记录")

    if config.VIDEO_INSIGHT_MODE == "off":
        return {"run_id": run_id, "skipped": "mode_off"}

    result = pipeline._load_raw(run_id)
    if result.get("eval_run"):
        return {"run_id": run_id, "skipped": "eval_run"}

    who = str(result.get("client") or "").strip()
    run_cap = (min(max(0.0, float(budget_usd)), config.VIDEO_INSIGHT_RUN_BUDGET_USD)
               if budget_usd is not None else config.VIDEO_INSIGHT_RUN_BUDGET_USD)
    day_cap = config.VIDEO_INSIGHT_DAILY_BUDGET_USD

    selected, overflow = select_priority_candidates(result, max_items=max_items)
    if progress:
        progress(f"多模态理解启动：候选 {len(selected)} 条（预算上限 ${run_cap:.2f}）")

    insights_map: dict[str, dict] = {}
    for v in overflow:
        cu = canonical(v["url"])
        if hit := stats.get_cached_insight(cu, config.GEMINI_MODEL, SCHEMA_VER):
            insights_map[cu] = hit["insight"]
        else:
            insights_map[cu] = normalize_insight(None, modality="metadata_unwatched", fail_reason="outside_top_quota")

    t0 = time.time()
    workers = max(1, min(config.VIDEO_INSIGHT_CONCURRENCY, len(selected) or 1))
    done_n = 0
    with ThreadPoolExecutor(max_workers=workers) as ex:
        fut_map = {
            ex.submit(
                analyze_video_candidate, v,
                run_id=run_id, run_dir=run_dir, client=who,
                run_cap=run_cap, day_cap=day_cap,
            ): v
            for v in selected
        }
        for fut in as_completed(fut_map):
            v = fut_map[fut]
            cu = canonical(v["url"])
            try:
                ins = fut.result()
            except Exception as e:
                ins = normalize_insight(None, modality="metadata_unwatched", fail_reason=scrub(str(e))[:40])
            # 落盘至 result.json 时去掉长检索卡字符串，减小前端 JSON 体积（完整卡片已在 SQLite 缓存中）
            slim = {k: val for k, val in ins.items() if k != "compact_card"}
            insights_map[cu] = slim
            done_n += 1
            if progress:
                progress(f"已处理 {done_n}/{len(selected)}：{v.get('title', '')[:28]} → {slim.get('evidence_badge')}")

    verified_n = sum(1 for x in insights_map.values() if x.get("evidence_level") in ("full_multimodal", "stills_storyboard"))
    warn_n = sum(1 for x in insights_map.values() if x.get("risk_level") in ("high_risk_warn", "mild_warn"))
    summary = {
        "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "mode": config.VIDEO_INSIGHT_MODE,
        "selected_count": len(selected),
        "verified_count": verified_n,
        "warn_count": warn_n,
        "spent_usd": round(stats.insight_spent_for_run(run_id), 5),
        "budget_usd": run_cap,
        "elapsed_s": round(time.time() - t0, 1),
    }
    _save_run_insights_atomic(run_id, insights_map, summary)
    if progress:
        progress(f"完成：已核验画面 {verified_n}/{len(selected)} 条，累计消耗 ${summary['spent_usd']:.4f}")
    return {"run_id": run_id, **summary}


def enqueue_run_insights(run_id: str, *, title: str = "", client: str = "",
                         max_items: int | None = None, budget_usd: float | None = None) -> str | None:
    """将某次检索提交至独立异步队列 video-insight（严格尊重 VIDEO_INSIGHT_MODE=off 紧急熔断，自动防重入）。"""
    if config.VIDEO_INSIGHT_MODE == "off" or not config.GEMINI_API_KEY:
        return None
    rid = (run_id or "").strip()
    if not rid:
        return None
    with _ACTIVE_LOCK:
        if rid in _ACTIVE_RUNS:
            return None
        _ACTIVE_RUNS.add(rid)

    def _job(progress):
        try:
            return process_run_insights(rid, progress, max_items=max_items, budget_usd=budget_usd)
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE_RUNS.discard(rid)

    meta = {"run_id": rid}
    if client:
        meta["client"] = client
    label = f"视频核验：{title[:28]}" if title else f"视频核验：{rid}"
    try:
        return tasks.submit("video-insight", label, _job, meta=meta)
    except Exception:
        with _ACTIVE_LOCK:
            _ACTIVE_RUNS.discard(rid)
        return None
