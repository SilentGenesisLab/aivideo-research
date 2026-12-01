"""第 1 步：产品图或文字 → 产品画像 + 分维度检索计划（关键词 + 参考什么）。"""
import re

from .llm import chat_json

SYSTEM = """你是资深广告创意总监兼 TVC 导演，擅长为产品寻找参考视频。
只输出 JSON，不要任何解释。"""

PROMPT = """请仔细观察这张产品图{brief_part}，完成两件事：

一、产品画像：识别品牌、产品名、品类、外观（包装/颜色/材质）、推测的核心卖点、目标人群、适合的广告调性。看不清的字段写"未知"，不要编造品牌。

二、参考片检索计划：围绕"为这个产品制作广告或营销短片"，按品牌是否识别出拆出 5 个参考维度：
- 若已识别出明确品牌（brand 不为"未知"），5 个维度依次为：
  1. key="product"「本品」：该品牌/该产品的广告片、产品片或种草片（搜索词必须带该品牌名）
  2. key="category"「同品类」：除本品牌外，同类产品的广告怎么拍（用通用核心品类词，搜索词不要带本品牌名）
  3. key="competitor"「竞品」：直接竞品品牌的广告（名称固定写"竞品"，给出 {nc} 个不同竞品品牌的搜索词）
  4. key="emotion"「情绪主题」：契合产品卖点与简报的情绪或叙事主题（搜索词必须带上核心品类词，禁止只写泛情绪词）
  5. key="structure"「结构形式」：契合简报时长与目标的广告结构或镜头形式（搜索词必须带上核心品类词，如"气泡水 微距 广告"；除非简报明确要求测评，否则不要搜长视频对比测评）
- 若未识别出品牌（brand 为"未知"，白牌或无字样品），5 个维度依次为：
  1. key="category"「同品类」
  2. key="competitor"「代表品牌」（名称固定写"代表品牌"，给出 {nc} 个同赛道代表品牌的搜索词）
  3. key="emotion"「情绪主题」（搜索词必须带上核心品类词）
  4. key="structure"「结构形式」（搜索词必须带上核心品类词）
  5. key="benchmark"「行业标杆」：该品类或相近品类的高口碑经典商业广告（搜索词带上核心品类词，不要无依据宣称"获奖"）

每个维度给出：
  - what_to_learn：从这类参考片具体学什么（一两句话）
  - queries_zh：普通维度 {nq} 个、competitor 维度 {nc} 个中文搜索词（2~6 个词，含"广告""TVC""产品片""种草"等词之一，彼此角度/品牌不同）
  - queries_en：普通维度 {nq} 个、competitor 维度 {nc} 个英文搜索词（含 commercial / ad / TVC / brand film 等词，彼此角度/品牌不同）
搜索词要像真人在视频平台上搜的那样短而具体，不要写成句子。
{hint}

输出 JSON 格式：
{{
  "product": {{
    "brand": "", "name": "", "category": "", "appearance": "",
    "selling_points": [""], "target_audience": "", "tone": "", "competitors": [""],
    "search_zh": "2~6 字的中文核心品类词，如 电动牙刷", "search_en": "英文核心品类词，如 electric toothbrush"
  }},
  "dimensions": [
    {{"key": "product", "name": "本品", "what_to_learn": "", "queries_zh": ["",""], "queries_en": ["",""]}}
  ]
}}"""

# ---------------- 文字检索：输入品牌名或产品名（不传产品图） ----------------
TEXT_COMMON = """搜索词要求：
  - queries_zh：普通维度 {nq} 个、competitor 维度 {nc} 个中文搜索词（用于 B 站/抖音，2~8 个字，带上对应品牌名或通用核心品类词，并含"广告""TVC""产品片""种草"等贴合简报的词之一，彼此角度/品牌不同）
  - queries_en：普通维度 {nq} 个、competitor 维度 {nc} 个英文搜索词（用于 YouTube，含 commercial / ad / TVC 等词，彼此角度/品牌不同；国内品牌有英文名时优先带英文名，没有时用品类英文词）
  像真人在视频平台上搜的那样短而具体，不要写成句子。competitor 维度的每个搜索词必须分别针对不同的竞品品牌，且维度 name 固定写"竞品"，不要把具体品牌名写进维度标题。
不认识的品牌/产品：如实按名称字面推断品类，不要编造产品线或卖点，拿不准的字段写"未知"。{brief_part}
{hint}"""

BRAND_PROMPT = """用户想找品牌「{query}」的参考视频（文字输入，没有产品图）。请完成两件事：

一、品牌画像：识别这个品牌（中文名及英文名，如有英文名请一并写在 brand 中，如"三顿半（Saturnbird）"）、所属行业与主品类、主要产品线（最多 3 条，按知名度排序）、品牌调性、目标人群、主要竞品品牌。

二、检索计划，维度依次为：
  1. key=brand「本品牌」：该品牌自己的广告片、TVC、品牌短片与核心传播（搜索词必须带该品牌中/英文名）
  2. key=category「产品线：<第 1 条产品线>」：除本品牌外，该产品线的同品类参考视频怎么拍（用通用产品线品类词，不要带本品牌名）
  3. key=line2「产品线：<第 2 条产品线>」（没有第 2 条就省略；用通用细分品类词，不要带本品牌名）
  4. key=line3「产品线：<第 3 条产品线>」（没有第 3 条就省略；用通用细分品类词，不要带本品牌名）
  5. key=competitor「竞品」：主要竞品品牌的代表广告（分别搜不同竞品品牌）
每个维度给出 what_to_learn（从这类视频具体学什么，一两句话）和搜索词。
""" + TEXT_COMMON

PRODUCT_PROMPT = """用户想找产品「{query}」的参考视频（文字输入，没有产品图）。请完成两件事：

一、产品画像：识别品牌（名称里没有具体品牌就写"未知"；如有英文品牌名一并注明，如"徕芬（Laifen）"）、产品名、品类、推测的核心卖点、目标人群、适合的广告调性、直接竞品。

二、检索计划：
- 若输入包含明确品牌（brand 不为"未知"），5 个维度依次为：
  1. key=product「本品」：该品牌/该产品自己的广告片、产品实拍或优质种草（搜索词必须带该品牌/产品名）
  2. key=category「同品类」：除本品牌外，同类产品的优秀广告怎么拍（用通用核心品类词，搜索词不要带本品牌名）
  3. key=competitor「竞品」：直接竞品品牌的广告（分别搜不同竞品品牌）
  4. key=emotion「情绪主题」：契合产品与简报的情绪或叙事主题（搜索词必须带上核心品类词，如"吹风机 护发 广告"，禁止脱离目标品类搜泛洗护或泛情绪）
  5. key=structure「结构形式」：契合简报时长与目标的广告结构或形式（搜索词必须带上核心品类词，如"高速吹风机 实拍 广告"；除非简报明确要看测评，否则不要搜长视频"对比测评"）
- 若输入只是无品牌的通用产品品类词（brand 为"未知"），5 个维度依次为：
  1. key=category「同品类」
  2. key=competitor「代表品牌」（同赛道代表性品牌广告）
  3. key=emotion「情绪主题」（搜索词必须带上核心品类词）
  4. key=structure「结构形式」（搜索词必须带上核心品类词）
  5. key=benchmark「行业标杆」（搜索词必须带上核心品类词，高口碑经典商业广告，不无据宣称"获奖"）
每个维度给出 what_to_learn（从这类视频具体学什么，一两句话）和搜索词。
""" + TEXT_COMMON

TEXT_OUTPUT = """
输出 JSON 格式：
{{
  "product": {{
    "brand": "", "name": "", "category": "", "appearance": "未知（文字检索）",
    "product_lines": [""], "selling_points": [""], "target_audience": "", "tone": "", "competitors": [""],
    "search_zh": "2~6 字的中文核心品类词", "search_en": "英文核心品类词"
  }},
  "dimensions": [
    {{"key": "", "name": "", "what_to_learn": "", "queries_zh": ["",""], "queries_en": ["",""]}}
  ]
}}"""

QUERY_TYPES = ("brand", "product")


def is_known(val: str | None) -> bool:
    s = str(val or "").strip()
    return bool(s and not s.startswith("未知") and s.lower() not in ("unknown", "none", "n/a"))


def brand_aliases(product: dict) -> list[str]:
    """提取目标品牌的中英文别名（供本品维度补齐与实体维度归属使用，剔除泛品类词）。"""
    raw_brand = str(product.get("brand") or "").strip()
    if not is_known(raw_brand):
        return []
    cat_zh = str(product.get("search_zh") or product.get("category") or "").split("／")[0].split("/")[0].strip()
    cat_en_words = {w for w in re.findall(r"[a-z]+", str(product.get("search_en") or "").lower()) if len(w) >= 3}
    aliases: list[str] = []
    for zh in re.findall(r"[\u4e00-\u9fff]{2,}", raw_brand):
        if zh != "未知" and zh != cat_zh and zh not in aliases:
            aliases.append(zh)
    for en in re.findall(r"[A-Za-z][A-Za-z0-9&'.-]*(?:\s+[A-Za-z][A-Za-z0-9&'.-]*)*", raw_brand):
        en_clean = en.strip()
        low = en_clean.lower()
        if len(low) >= 3 and low not in ("unknown", "brand", "the", "and") and en_clean not in aliases:
            aliases.append(en_clean)
            toks = en_clean.split()
            if len(toks) >= 2 and toks[-1].lower() in cat_en_words and len(toks[0]) >= 4:
                head = " ".join(toks[:-1])
                if head not in aliases:
                    aliases.append(head)
    return aliases


def _split_comp_brand(raw: str, cat_zh: str) -> tuple[str, str]:
    main = re.split(r"[（(／/]", raw.strip())[0].strip()
    zh_parts = re.findall(r"[\u4e00-\u9fff]+(?:[A-Za-z0-9]+)?", main)
    zh = zh_parts[0] if zh_parts else ""
    if zh and cat_zh and len(zh) > len(cat_zh) + 1:
        zh = re.sub(rf"(?:苏打|无糖|精品|高速)?{re.escape(cat_zh)}$", "", zh).strip() or zh
    en_parts = [e for e in re.findall(r"[A-Za-z][A-Za-z0-9&'.-]*(?:\s+[A-Za-z][A-Za-z0-9&'.-]*)*", raw)
                if len(e.strip()) >= 3 and e.strip().lower() not in ("unknown", "brand")]
    en = en_parts[0].strip() if en_parts else ""
    return zh, en


def _fill_competitor_queries(dim: dict, product: dict, comp_limit: int) -> None:
    comps = [str(c).strip() for c in (product.get("competitors") or []) if is_known(c)]
    if not comps:
        return
    cat_zh = str(product.get("search_zh") or "").split("／")[0].split("/")[0].strip()
    cat_en = str(product.get("search_en") or "").strip()
    for raw_c in comps:
        zh_b, en_b = _split_comp_brand(raw_c, cat_zh)
        if zh_b and len(dim["queries_zh"]) < comp_limit:
            existing_zh = " ".join(dim["queries_zh"]).lower()
            if zh_b.lower() not in existing_zh:
                q_zh = f"{zh_b} {cat_zh} 广告".strip() if (cat_zh and cat_zh not in zh_b) else f"{zh_b} 广告"
                dim["queries_zh"].append(q_zh)
        if en_b and len(dim["queries_en"]) < comp_limit:
            existing_en = " ".join(dim["queries_en"]).lower()
            if en_b.lower() not in existing_en:
                q_en = (f"{en_b} {cat_en} commercial".strip()
                        if (cat_en and cat_en.lower() not in en_b.lower()) else f"{en_b} commercial")
                dim["queries_en"].append(q_en)


def _anchor_creative_queries(dims: list[dict], product: dict) -> None:
    """确保创意属性维度（emotion/structure/benchmark）的搜索词始终锚定核心品类词，防止 quick 模式下泛词脱靶导致空维度。"""
    raw_zh = str(product.get("search_zh") or product.get("category") or "").strip()
    core_zh = re.split(r"[／/（(：:]", raw_zh)[-1].strip() if "：" in raw_zh or ":" in raw_zh else re.split(r"[／/（(]", raw_zh)[0].strip()
    core_en = re.split(r"[／/（(]", str(product.get("search_en") or "").strip())[0].strip()

    zh_tokens: set[str] = set()
    if is_known(core_zh) and len(core_zh) >= 2:
        zh_tokens.add(core_zh.lower())
        if len(core_zh) >= 3:
            zh_tokens.add(core_zh[-3:].lower())
            zh_tokens.add(core_zh[-2:].lower())
    for a in brand_aliases(product):
        zh_tokens.add(a.lower())
    for raw_c in product.get("competitors") or []:
        zb, eb = _split_comp_brand(str(raw_c), core_zh)
        if zb:
            zh_tokens.add(zb.lower())
        if eb:
            zh_tokens.add(eb.lower())

    en_words = [w for w in re.findall(r"[a-z0-9]{3,}", core_en.lower())] if is_known(core_en) else []
    head_en = en_words[-1] if en_words else ""
    en_prefix = " ".join(en_words[-2:]) if len(en_words) >= 2 else core_en

    for d in dims:
        if d.get("key") not in ("emotion", "structure", "benchmark"):
            continue
        if is_known(core_zh) and zh_tokens and d.get("queries_zh"):
            anchored_zh = []
            for q in d["queries_zh"]:
                ql = q.lower()
                anchored_zh.append(q if any(t and t in ql for t in zh_tokens) else f"{core_zh} {q}".strip())
            d["queries_zh"] = list(dict.fromkeys(anchored_zh))
        if is_known(core_en) and head_en and d.get("queries_en"):
            anchored_en = []
            for q in d["queries_en"]:
                ql = q.lower()
                has_brand = any(t and len(t) >= 3 and t in ql for t in zh_tokens if t.isascii())
                anchored_en.append(q if (head_en in ql or has_brand) else f"{en_prefix} {q}".strip())
            d["queries_en"] = list(dict.fromkeys(anchored_en))


def _clean_dims(data: dict, n_queries: int, mode: str) -> dict:
    p = data.setdefault("product", {})
    comp_limit = min(4, n_queries + 1)
    dims, seen = [], set()
    for d in data.get("dimensions") or []:
        key = str(d.get("key") or "").strip()
        if not key or key in seen:
            continue
        limit = comp_limit if key == "competitor" else n_queries
        d = dict(d)
        d["key"] = key
        if key == "competitor" and str(d.get("name") or "").startswith(("竞品：", "竞品:", "代表品牌：", "代表品牌:")):
            d["name"] = re.split(r"[：:]", d["name"], maxsplit=1)[0]
        d["queries_zh"] = list(dict.fromkeys(q.strip() for q in d.get("queries_zh", []) if q and str(q).strip()))[:limit]
        d["queries_en"] = list(dict.fromkeys(q.strip() for q in d.get("queries_en", []) if q and str(q).strip()))[:limit]
        if key == "competitor":
            _fill_competitor_queries(d, p, comp_limit)
        if d["queries_zh"] or d["queries_en"]:
            seen.add(key)
            dims.append(d)
    if not dims:
        raise ValueError(f"模型未返回检索维度：{data}")

    # 图片模式若已识别出明确品牌，确保包含 product(本品) 维度，并替换无奖项库支撑的旧 award 维度保持 5 维度规模
    aliases = brand_aliases(p)
    if mode == "image" and aliases and "product" not in seen:
        zh_brand = next((a for a in aliases if re.search(r"[\u4e00-\u9fff]", a)), aliases[0])
        en_brand = next((a for a in aliases if re.fullmatch(r"[A-Za-z0-9&'. -]+", a)), "")
        prod_name = str(p.get("name") or p.get("search_zh") or "").strip()
        cat_en = str(p.get("search_en") or "").strip()
        q_zh = [f"{zh_brand} {prod_name} 广告".strip() if prod_name and zh_brand not in prod_name else f"{zh_brand} {prod_name or '广告'}".strip(),
                f"{zh_brand} TVC"][:n_queries]
        if en_brand:
            q_en = [f"{en_brand} {cat_en} commercial".strip(), f"{en_brand} ad"][:n_queries]
        else:
            q_en = [f"{zh_brand} {cat_en} commercial".strip()][:n_queries] if cat_en else []
        prod_dim = {
            "key": "product",
            "name": "本品",
            "what_to_learn": f"看{zh_brand}该产品或同系列自己的广告片、产品片与种草视频如何呈现包装、核心卖点与品牌调性。",
            "queries_zh": list(dict.fromkeys(q_zh))[:n_queries],
            "queries_en": list(dict.fromkeys(q_en))[:n_queries],
        }
        dims.insert(0, prod_dim)
        if len(dims) > 5:
            dims = [d for d in dims if d["key"] not in ("award", "benchmark")][:5] or dims[:5]

    _anchor_creative_queries(dims, p)
    data["dimensions"] = dims
    return data


def analyze_product(image_path: str, brief: str = "", hint: str = "", n_queries: int = 2) -> dict:
    brief_part = f"，并参考用户补充的简报：「{brief.strip()}」" if brief.strip() else ""
    hint = f"\n三、检索偏好（必须遵守）：\n{hint}\n" if hint else ""
    nc = min(4, n_queries + 1)
    data = chat_json(SYSTEM, PROMPT.format(brief_part=brief_part, hint=hint, nq=n_queries, nc=nc), image_path=image_path)
    return _clean_dims(data, n_queries=n_queries, mode="image")


def analyze_text(query: str, query_type: str, brief: str = "", hint: str = "", n_queries: int = 2) -> dict:
    """品牌名 / 产品名 → 与 analyze_product 相同结构的画像与检索计划。"""
    if query_type not in QUERY_TYPES:
        raise ValueError(f"query_type 只能是 {QUERY_TYPES}")
    tpl = BRAND_PROMPT if query_type == "brand" else PRODUCT_PROMPT
    brief_part = f"\n用户补充的简报（检索时参考）：「{brief.strip()}」" if brief.strip() else ""
    hint = f"\n检索偏好（必须遵守）：\n{hint}\n" if hint else ""
    nc = min(4, n_queries + 1)
    prompt = (tpl + TEXT_OUTPUT).format(query=query.strip(), nq=n_queries, nc=nc, brief_part=brief_part, hint=hint)
    data = chat_json(SYSTEM, prompt)
    p = data.setdefault("product", {})
    if query_type == "brand" and not is_known(p.get("brand")):
        p["brand"] = query.strip()
    if query_type == "product" and not is_known(p.get("name")):
        p["name"] = query.strip()
    return _clean_dims(data, n_queries=n_queries, mode=query_type)
