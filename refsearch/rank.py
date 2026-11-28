"""第 3 步：让模型仅基于标题/频道/时长/播放量/发布时间/简介对候选视频客观打分，并写出有据可查的参考说明。

注意：模型看不到视频画面与音轨，禁止编造未出现在元数据中的视听细节，无法核实之处须注明“需看片确认”。"""
import threading
from concurrent.futures import ThreadPoolExecutor

from . import filters
from .llm import chat_json

TYPES = "；".join(f"{k}={v['name']}（{v['desc']}）" for k, v in filters.VIDEO_TYPES.items()) + "；other=其他（教程、新闻、Vlog、合集、无关）"

SYSTEM = (
    "你是严谨的资深广告创意与营销策划总监，负责仅凭搜索元数据客观筛选参考视频。"
    "严禁编造元数据未提及的画面、镜头、声音或营销细节，只输出 JSON。"
)

PROMPT = """产品：{product}
{brief_block}参考维度「{dim_name}」——参考目标（what_to_learn）：{what}
{dim_rule}{hint}
下面是视频平台的搜索结果（只有元数据，你看不到画面）：
{items}

请逐条评估，输出 JSON：
{{"items": [{{"idx": 序号, "score": 0-10 的整数, "is_ad": true/false, "type": "类型 key",
  "reference": "基于已有元数据的客观参考说明（20~55 字，未核实的视听内容须注明需看片确认）",
  "reason": "打分依据（18 字以内）"}}]}}

评估与写作铁律：
1. 严禁编造与复读（reference 必须有据可查）：
   - 你只能看到标题、频道、时长、播放量、发布时间与简介，看不到画面与声音。
   - 严禁编造元数据未明确写出的画面元素（如水珠/气泡/冰块/发丝特写）、运镜方式（如一镜到底/推拉快切）、光影色调、BGM/音效/ASMR 或转化效果；严禁把上面的 what_to_learn 改写复读成该视频已具备的内容。
   - reference 必须优先提炼标题/频道/时长/简介中已明示的具体营销信息（如标题钩子话术、代言/联名、使用场景、核心卖点词、时长规格）说明可借鉴之处；仅对元数据未体现的画面运镜或声音表现补充标注「需看片确认」，禁止用千篇一律的“需看片确认”替代相关性判断。
2. 发布身份与实体边界：
   - 标题或简介出现品牌名不代表属于品牌官方发布；频道为第三方媒体、收录号或带 Via/Repost/转载 的，严禁写成「官方片/官方发布」。
   - 严格核对品类与产品线边界（如搜吹风机却命中同品牌电动牙刷、搜茶饮命中啤酒、搜速溶/咖啡液产品线却命中无品牌意式拉花或磨豆空镜素材），错位或无品牌泛素材最高不超过 4~5 分。
3. 商业广告属性（is_ad）与参考价值（score）解耦：
   - is_ad=true 仅限商业广告正片、TVC、品牌宣传片或官方产品广告；达人种草/UGC、产品开箱测评、第三方器材测试样片、广告案例拆解图文一律标 is_ad=false。
   - 不要一刀切排斥非广告视频：is_ad=false 的优质达人种草、产品实拍、契合简报的使用前后对比或对口产品测评，只要契合当前维度与简报，同样可评 7~9 分。
4. 评分标尺（拉开区分度，避免机械偏见）：
   - 9~10：品牌/品类/产品线完全对口，体裁与时长高度契合当前维度与用户简报，且标题/简介信息具体可核实的代表作。
   - 7~8：品类与维度定位契合，对简报有明确的广告创意、卖点表达或种草测评参考价值。
   - 5~6：品类大体相关但元数据极度单薄（仅有笼统短标题且无有效简介支撑者，最高不超过 6 分），或与当前维度重点略有偏差。
   - 3~4：同品牌但非目标子产品线、视频形态与维度/简报明显错位（如短片结构维度出现超长闲聊横评）、或多支广告混剪合集。
   - 0~2：跨品类无关内容、低质营销搬运垃圾、维修/软件教程，或同批内标题信息高度雷同的冗余条目。
   - 反偏见原则：不得仅因发布时间较早（经典老片）、播放量低或未知（新片或案例库未返回播放量）、非官方转载收录身份就直接判低质量；应以品类准确度、维度契合度与元数据有效信息为准。
5. type 从下面选一个最贴切的 key：{types}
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


def _dim_rule(dim: dict, analysis: dict) -> str:
    p = analysis.get("product") or {}
    key = str(dim.get("key") or "").strip()
    comps = [str(c).strip() for c in (p.get("competitors") or []) if str(c).strip()]
    comp_note = f"（已知直接竞品：{'、'.join(comps[:5])}）" if comps else ""
    if key in ("brand", "product"):
        return (
            "维度边界（实体·本品/本品牌）：仅限目标品牌/产品自身的广告片、产品片或围绕该目标产品的种草/测评；"
            "若为无关他牌最高 3 分，若虽属同一品牌但系其他非目标子产品线（如搜吹风机命中电动牙刷）最高 4 分。"
        )
    if key == "competitor":
        return (
            f"维度边界（实体·竞品）：找同品类直接竞品或赛道代表性他牌{comp_note}的广告与优质营销视频；"
            "跨行业无关品类（如饮料茶饮混入啤酒/汽车/房产）最高 2 分。"
        )
    if key in ("category", "line2", "line3"):
        return (
            "维度边界（实体·同品类/细分产品线）：找除本品牌外的同品类产品参考视频；"
            "若与当前细分品类不符（如茶饮线混入啤酒、吹风机混入无关家电），最高 2~3 分。"
        )
    if key in ("emotion", "structure"):
        return (
            "维度边界（创意属性·情绪/结构）：重点考察视频在元数据中体现的叙事主题、节奏或短片结构是否契合目标品类与简报"
            "（本品或同赛道他牌的契合短片均可高分；但形态与简报背离如超长横评或杂乱合集最高 4 分）。"
        )
    if key in ("benchmark", "award"):
        return (
            "维度边界（行业标杆）：找该品类或相近消费品的高口碑代表性商业广告；"
            "除非标题或简介明确写出具体广告奖项名称，否则严禁在 reference 中无依据声称“获奖”。"
        )
    return "维度边界：严格围绕当前维度目标与目标品类打分，跨品类无关内容评 0~2 分。"


def _fmt(v: dict, i: int) -> str:
    dur = f"{v['duration']}s" if v.get("duration") else "未知"
    views = v.get("views") if v.get("views") is not None else "未知"
    pub = (v.get("published") or "").strip() or "未知"
    desc = (v.get("description") or "").replace("\n", " ").strip()[:120]
    return (f"[{i}] ({v['platform']}) {v['title']} | 频道:{v.get('channel','')} | "
            f"时长:{dur} | 播放:{views} | 发布:{pub} | 搜索词:{v.get('query','')} | 简介:{desc}")


def _rank_batch(product: str, dim: dict, batch: list[dict], hint: str, brief: str, dim_rule: str) -> None:
    items = "\n".join(_fmt(v, i) for i, v in enumerate(batch))
    brief_block = f"用户简报：{brief.strip()}\n" if (brief or "").strip() else ""
    hint_block = f"\n{hint.strip()}" if (hint or "").strip() else ""
    data = chat_json(
        SYSTEM,
        PROMPT.format(
            product=product, brief_block=brief_block,
            dim_name=dim.get("name", ""), what=dim.get("what_to_learn", ""),
            dim_rule=dim_rule, hint=hint_block, items=items, types=TYPES,
        ),
        pool="rank",
    )
    for r in data.get("items", []):
        try:
            v = batch[int(r["idx"])]
        except (KeyError, ValueError, IndexError, TypeError):
            continue
        v["score"] = max(0, min(10, int(r.get("score", 0))))
        v["rank_fallback"] = False
        v["is_ad"] = bool(r.get("is_ad"))
        v["reference"] = r.get("reference", "")
        v["reason"] = r.get("reason", "")
        t = str(r.get("type", "")).strip().lower()
        v["vtype"] = t if t in filters.TYPE_NAMES else filters.guess_type(v)


def _batch(product, dim, batch, idx, total, hint, brief, dim_rule, on_batch, errors, err_lock):
    try:
        _rank_batch(product, dim, batch, hint, brief, dim_rule)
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
                   brief: str = "", on_batch=None, errors: list[str] | None = None) -> list[dict]:
    p = analysis.get("product", {})
    comps = "、".join(p.get("competitors") or [])
    product = (
        f"{p.get('brand','')} {p.get('name','')}（{p.get('category','')}）"
        f"卖点：{'、'.join(p.get('selling_points', []))}；调性：{p.get('tone','')}"
        + (f"；对标品牌：{comps}" if comps else "")
    )
    dim_rule = _dim_rule(dim, analysis)
    batches = [videos[i:i + batch_size] for i in range(0, len(videos), batch_size)]
    err_lock = threading.Lock()
    total = len(batches)
    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(
            lambda args: _batch(product, dim, args[1], args[0], total, hint, brief, dim_rule, on_batch, errors, err_lock),
            enumerate(batches),
        ))
    for v in videos:
        if not v.get("rank_fallback"):
            v.setdefault("rank_fallback", False)
            v.setdefault("score", 0)
            v.setdefault("reference", "")
            v.setdefault("vtype", filters.guess_type(v))
    return sorted(videos, key=lambda v: (not v.get("rank_fallback"), score_of(v), v.get("views") or 0), reverse=True)
