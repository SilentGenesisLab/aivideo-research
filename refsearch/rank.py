"""第 3 步：让 DeepSeek 基于标题/频道/时长/播放量对候选视频打分，并写出"参考什么"。

注意：模型看不到视频画面，参考点是基于元数据的推断，需要人看片核实。"""
import threading
from concurrent.futures import ThreadPoolExecutor

from . import filters
from .llm import chat_json

TYPES = "；".join(f"{k}={v['name']}（{v['desc']}）" for k, v in filters.VIDEO_TYPES.items()) + "；other=其他（教程、新闻、Vlog、合集、无关）"

SYSTEM = "你是资深广告创意总监，负责从搜索结果里挑出值得拉片学习的参考广告。只输出 JSON。"

PROMPT = """产品：{product}

参考维度「{dim_name}」——要学的是：{what}
{hint}
下面是视频平台的搜索结果（只有元数据，你看不到画面）：
{items}

请逐条评估，输出 JSON：
{{"items": [{{"idx": 序号, "score": 0-10 的整数, "is_ad": true/false, "type": "类型 key",
  "reference": "这条片子具体能参考什么（20~50 字，具体到钩子/情绪/产品露出/镜头/结构）",
  "reason": "打分理由（15 字以内）"}}]}}

打分标准：
- 10：正是该维度要找的广告正片，品牌明确、和产品高度相关
- 6~8：相关的广告片或高质量品牌片
- 3~5：相关但不是广告（测评、开箱、Vlog），或广告合集
- 0~2：无关、搬运营销号、教程、低质内容
is_ad 表示是否是广告/TVC/品牌片本身。
type 从下面选一个最贴切的 key：{types}
每条都必须返回。"""


def score_of(v: dict, default: float = -1.0) -> float:
    """安全读取视频评分：缺失或 None（如 AI 评估降级条目）统一返回 default，避免与数字比较时抛 TypeError。"""
    s = v.get("score")
    return float(s) if s is not None else default


def mark_fallback(v: dict) -> dict:
    """将因 AI 评估异常而未打分的视频标记为降级条目（保持 score=None，不伪造分数）。"""
    v["rank_fallback"] = True
    v["score"] = None
    v["is_ad"] = None
    v["reference"] = v.get("reference") or "（AI 评估失败，按原始顺序降级保留）"
    v["reason"] = v.get("reason") or "AI 打分降级"
    v["vtype"] = v.get("vtype") or filters.guess_type(v)
    return v


def _fmt(v: dict, i: int) -> str:
    dur = f"{v['duration']}s" if v.get("duration") else "?"
    views = v.get("views") if v.get("views") is not None else "?"
    desc = (v.get("description") or "").replace("\n", " ")[:80]
    return (f"[{i}] ({v['platform']}) {v['title']} | 频道:{v.get('channel','')} | "
            f"时长:{dur} | 播放:{views} | 搜索词:{v.get('query','')} | 简介:{desc}")


def _rank_batch(product: str, dim: dict, batch: list[dict], hint: str) -> None:
    items = "\n".join(_fmt(v, i) for i, v in enumerate(batch))
    data = chat_json(SYSTEM, PROMPT.format(product=product, dim_name=dim.get("name", ""),
                                           what=dim.get("what_to_learn", ""), items=items,
                                           hint=f"\n{hint}\n" if hint else "", types=TYPES),
                     pool="rank")
    for r in data.get("items", []):
        try:
            v = batch[int(r["idx"])]
        except (KeyError, ValueError, IndexError, TypeError):
            continue
        v["score"] = int(r.get("score", 0))
        v["rank_fallback"] = False
        v["is_ad"] = bool(r.get("is_ad"))
        v["reference"] = r.get("reference", "")
        v["reason"] = r.get("reason", "")
        t = str(r.get("type", "")).strip().lower()
        v["vtype"] = t if t in filters.TYPE_NAMES else filters.guess_type(v)


def _batch(product, dim, batch, idx, total, hint, on_batch, errors, err_lock):
    try:
        _rank_batch(product, dim, batch, hint)
    except Exception as e:
        msg = f"重排「{dim.get('name', '')}」第 {idx + 1}/{total} 批：{str(e)[:150]}"
        if errors is not None:
            with err_lock:
                errors.append(msg)
        for v in batch:
            mark_fallback(v)
    finally:
        if on_batch:
            on_batch()


def rank_dimension(analysis: dict, dim: dict, videos: list[dict], batch_size: int = 25, hint: str = "",
                   on_batch=None, errors: list[str] | None = None) -> list[dict]:
    p = analysis.get("product", {})
    product = (f"{p.get('brand','')} {p.get('name','')}（{p.get('category','')}）"
               f"卖点：{'、'.join(p.get('selling_points', []))}；调性：{p.get('tone','')}")
    batches = [videos[i:i + batch_size] for i in range(0, len(videos), batch_size)]
    err_lock = threading.Lock()
    total = len(batches)
    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(lambda args: _batch(product, dim, args[1], args[0], total, hint, on_batch, errors, err_lock),
                    enumerate(batches)))
    for v in videos:
        if not v.get("rank_fallback"):
            v.setdefault("rank_fallback", False)
            v.setdefault("score", 0)
            v.setdefault("reference", "")
            v.setdefault("vtype", filters.guess_type(v))
    return sorted(videos, key=lambda v: (not v.get("rank_fallback"), score_of(v), v.get("views") or 0), reverse=True)
