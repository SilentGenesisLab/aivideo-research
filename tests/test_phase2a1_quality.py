"""Phase 2A.1 搜索推荐质量修正分批单元测试（不依赖外部网络，不修改 Eval 文件）。"""
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from refsearch import analyze, filters, pipeline, rank, searchers  # noqa: E402


class TestBatch1BilibiliRiskControl(unittest.TestCase):
    def test_bili_v_voucher_code_zero_rebuilds_session_and_keeps_600s_cooldown(self):
        """复现并验证：B 站触发 v_voucher 风控时 code==0 但无 result，必须重建匿名会话刷新凭证；
        全部重试仍失败时保持原有 600s 熔断冷却不变。"""
        bili = searchers._Bili()
        init_calls = []

        def fake_init():
            init_calls.append(len(init_calls) + 1)
            bili.session = object()
            bili.mixin_key = "0" * 32
            bili.created = time.time()

        # 场景 A：第 1 次 /search/type 返回 code=0 + v_voucher（无 result），重建会话后 /all/v2 恢复正常
        responses_recover = [
            {"code": 0, "message": "0", "data": {"v_voucher": "voucher_burned_1"}},
            {"code": 0, "data": {"result": [{"result_type": "video", "data": [
                {"bvid": "BV1tp4y167Zy", "title": "三顿半品牌短片", "author": "三顿半",
                 "duration": "0:30", "play": 12000, "pic": "//i0.hdslb.com/bfs/a.jpg",
                 "description": "冷萃超即溶", "pubdate": 1700000000}
            ]}]}},
        ]
        with mock.patch.object(bili, "_init", side_effect=fake_init), \
             mock.patch.object(bili, "_get", side_effect=responses_recover), \
             mock.patch.object(searchers.time, "sleep"):
            out = bili.search("三顿半 TVC", limit=5)

        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["id"], "BV1tp4y167Zy")
        # 初始建会话 1 次 + 遇到 v_voucher 重建会话 1 次 = 2 次
        self.assertGreaterEqual(len(init_calls), 2, "遇到 code=0 的 v_voucher 风控响应时未重建会话")

        # 场景 B：持续风控全部失败时，search_bilibili 触发熔断且冷却时长保持 600s 不缩短，后续降级必应
        always_voucher = {"code": 0, "message": "0", "data": {"v_voucher": "voucher_burned_all"}}
        orig_blocked = searchers._bili_blocked_until
        try:
            searchers._bili_blocked_until = 0.0
            t_now = 1_800_000_000.0
            with mock.patch.object(searchers, "_bili", bili), \
                 mock.patch.object(bili, "_init", side_effect=fake_init), \
                 mock.patch.object(bili, "_get", return_value=always_voucher), \
                 mock.patch.object(searchers.time, "sleep"), \
                 mock.patch.object(searchers.time, "time", return_value=t_now), \
                 mock.patch.object(searchers, "_bing_site", return_value=[]) as bing_mock:
                res = searchers.search_bilibili("三顿半 TVC", limit=5)
            self.assertEqual(res, [])
            self.assertEqual(searchers._bili_blocked_until, t_now + 600)
            bing_mock.assert_called_once()
        finally:
            searchers._bili_blocked_until = orig_blocked


class TestBatch2AnalyzeDimensionsAndCompetitors(unittest.TestCase):
    def test_image_known_brand_gets_product_dim_and_unknown_brand_uses_benchmark(self):
        """复现并验证：图片模式识别出明确品牌时必须包含本品(product)维度且不含空洞获奖(award)断言；
        品牌未知时不包含冗余 product 维度，使用行业标杆(benchmark)。"""
        # 模拟模型对已识别品牌的商品图仍按旧习惯返回无 product、含 award 的 5 维度
        legacy_img_resp = {
            "product": {
                "brand": "元气森林", "name": "白桃味苏打气泡水", "category": "气泡水",
                "competitors": ["农夫山泉TOT", "喜茶气泡水", "百事bubly", "巴黎水Perrier"],
                "search_zh": "气泡水", "search_en": "sparkling water",
            },
            "dimensions": [
                {"key": "category", "name": "同品类", "what_to_learn": "x", "queries_zh": ["气泡水 广告"], "queries_en": ["sparkling water ad"]},
                {"key": "competitor", "name": "竞品：农夫山泉、喜茶", "what_to_learn": "x", "queries_zh": ["农夫山泉TOT 广告"], "queries_en": ["bubly commercial"]},
                {"key": "emotion", "name": "情绪", "what_to_learn": "x", "queries_zh": ["夏日 汽水 TVC"], "queries_en": ["summer soda ad"]},
                {"key": "structure", "name": "结构", "what_to_learn": "x", "queries_zh": ["15秒 饮料 广告"], "queries_en": ["15s drink ad"]},
                {"key": "award", "name": "获奖标杆", "what_to_learn": "x", "queries_zh": ["雪碧 获奖 广告"], "queries_en": ["Sprite award ad"]},
            ],
        }
        seen_prompts = []
        with mock.patch.object(analyze, "chat_json", side_effect=lambda s, u, **kw: (seen_prompts.append(u), legacy_img_resp)[1]):
            out_known = analyze.analyze_product("/tmp/fake.jpg", brief="30秒以内TVC", n_queries=2)

        keys_known = [d["key"] for d in out_known["dimensions"]]
        self.assertEqual(keys_known[0], "product", "已知品牌的图片检索应包含 product(本品) 维度")
        self.assertNotIn("award", keys_known, "已知品牌补入 product 后应替换无数据支撑的 award 维度以保持 5 维度规模")
        self.assertEqual(len(keys_known), 5)

        comp_dim = next(d for d in out_known["dimensions"] if d["key"] == "competitor")
        self.assertEqual(comp_dim["name"], "竞品", "竞品维度标题不应写死具体竞品名单以免结果未命中时失实")
        # standard (n_queries=2) 下竞品词上限放宽至 3，自动从 competitors 补齐未覆盖的竞品
        self.assertEqual(len(comp_dim["queries_zh"]), 3)
        self.assertGreaterEqual(len(comp_dim["queries_en"]), 2)

        # 检查图片提示词本身已区分品牌已知/未知，且文字产品提示词不再诱导“对比测评”进入短片结构维度
        self.assertIn("product", seen_prompts[0])
        self.assertNotIn("如 15 秒钩子、开箱、对比测评", analyze.PRODUCT_PROMPT)

    def test_text_quick_competitor_expands_to_two_distinct_brands(self):
        """复现并验证：quick 深度(n_queries=1)下，普通维度保持 1 个词，竞品维度补齐至 2 个不同竞品词。"""
        fake_laifen = {
            "product": {
                "brand": "徕芬（Laifen）", "name": "徕芬高速吹风机", "category": "吹风机",
                "competitors": ["戴森 Dyson", "素士 Soocas", "追觅 Dreame"],
                "search_zh": "高速吹风机", "search_en": "high speed hair dryer",
            },
            "dimensions": [
                {"key": "product", "name": "本品", "what_to_learn": "x", "queries_zh": ["徕芬吹风机广告", "多余词"], "queries_en": ["Laifen hair dryer commercial"]},
                {"key": "category", "name": "同品类", "what_to_learn": "x", "queries_zh": ["高速吹风机广告"], "queries_en": ["high speed hair dryer ad"]},
                {"key": "competitor", "name": "竞品：戴森、素士、追觅", "what_to_learn": "x", "queries_zh": ["戴森吹风机广告"], "queries_en": ["Dyson Supersonic commercial"]},
            ],
        }
        with mock.patch.object(analyze, "chat_json", return_value=fake_laifen):
            out = analyze.analyze_text("徕芬高速吹风机", "product", n_queries=1)

        prod_dim = next(d for d in out["dimensions"] if d["key"] == "product")
        comp_dim = next(d for d in out["dimensions"] if d["key"] == "competitor")
        self.assertEqual(len(prod_dim["queries_zh"]), 1, "普通维度仍严格受 n_queries=1 限制以控制请求量")
        self.assertEqual(len(comp_dim["queries_zh"]), 2, "quick 模式下竞品维度应补齐至 2 个不同竞品词")
        self.assertEqual(len(comp_dim["queries_en"]), 2)
        self.assertTrue(any("素士" in q for q in comp_dim["queries_zh"]))
        self.assertTrue(any("Soocas" in q for q in comp_dim["queries_en"]))
        self.assertEqual(comp_dim["name"], "竞品")


class TestBatch3DurationRoutingBalanceAndDedupe(unittest.TestCase):
    def test_brief_duration_hard_constraint_no_tolerance_and_conflict_priority(self):
        """复现并验证：
        1. Brief 中 '30秒以内' 严格按 <=30s 执行，'15~60秒' 严格按 15~60s 执行（不加 5s 容差，61s 必须被过滤）；
        2. '3秒即溶' / '前3秒钩子' 等卖点或结构描述不得误识别为视频时长限制；
        3. 调用方显式指定 filters 时长或非默认 max_duration 时，显式参数优先于 Brief；
        4. duration=None（如数英案例页）在 pre_filter 中保留并在 rank_hint 中明确提示需看片确认。"""
        self.assertEqual(filters.parse_brief_duration("夏季清爽解腻，30秒以内节奏明快的品牌TVC"), (0, 30))
        self.assertEqual(filters.parse_brief_duration("高速吹风机实拍，15~60秒产品卖点广告"), (15, 60))
        self.assertEqual(filters.parse_brief_duration("冷热水 3 秒即溶，前 3 秒抓人钩子"), (0, 0))

        # 默认未改时长参数时，自动应用 Brief 的 15~60s（无 5s 容差：61s 被过滤，60s 保留，硬时长约束下 duration=None 一并拦截）
        f_brief = filters.apply_brief_duration(filters.normalize({"min_duration": 5, "max_duration": 300}),
                                               "15~60秒产品卖点广告", max_duration=300)
        self.assertEqual((f_brief["min_duration"], f_brief["max_duration"]), (15, 60))
        self.assertEqual(filters.pre_filter({"title": "61s超限片", "duration": 61}, f_brief, 300), "duration")
        self.assertEqual(filters.pre_filter({"title": "14s超短片", "duration": 14}, f_brief, 300), "duration")
        self.assertIsNone(filters.pre_filter({"title": "60s压线片", "duration": 60}, f_brief, 300))
        self.assertEqual(filters.pre_filter({"title": "数英无时长案例", "duration": None}, f_brief, 300), "duration")
        self.assertIsNone(filters.pre_filter({"title": "无硬约束时保留无时长案例", "duration": None}, filters.default_filters(), 300))
        self.assertIn("时长未知", filters.rank_hint(f_brief))

        # 显式指定了非默认时长（如 max_duration=90 或 filters={'min_duration': 10, 'max_duration': 120}）时，显式优先
        f_exp = filters.apply_brief_duration(filters.normalize({"min_duration": 10, "max_duration": 120}),
                                             "30秒以内品牌TVC", max_duration=300)
        self.assertEqual((f_exp["min_duration"], f_exp["max_duration"]), (10, 120))
        f_arg = filters.apply_brief_duration(filters.normalize({}), "30秒以内品牌TVC", max_duration=90)
        self.assertEqual(f_arg["max_duration"], 90)

    def test_entity_dimension_routing_preserves_creative_dimensions(self):
        """复现并验证：
        - brand/product 剔除完全不含目标品牌的他牌视频（如 Daybreak 移往 category）；
        - category 中的本品视频（如 Laifentech / 元气森林）归口至 product/brand；
        - emotion / structure 等创意属性维度不被品牌名简单匹配强行搬走。"""
        analysis = {
            "product": {"brand": "徕芬（Laifen）", "name": "徕芬高速吹风机", "category": "吹风机", "search_zh": "高速吹风机"},
            "dimensions": [
                {"key": "product", "name": "本品"},
                {"key": "category", "name": "同品类"},
                {"key": "competitor", "name": "竞品"},
                {"key": "emotion", "name": "情绪主题"},
                {"key": "structure", "name": "结构形式"},
            ],
        }
        v_self_in_cat = {"url": "u_se2", "title": "Meet the Laifen SE 2 High-Speed Hair Dryer", "channel": "Laifentech", "description": "", "dim": "category"}
        v_other_in_prod = {"url": "u_daybreak", "title": "Daybreak Instant Dryer", "channel": "Ferris Co", "description": "Other brand", "dim": "product"}
        v_peer_in_cat = {"url": "u_philips", "title": "Philips High-speed Hair Dryer", "channel": "Philips", "description": "", "dim": "category"}
        v_comp_in_struct = {"url": "u_struct", "title": "15s Fast Hook Dryer Ad", "channel": "Laifentech", "description": "", "dim": "structure"}

        by_dim = {
            "product": {"u_daybreak": v_other_in_prod},
            "category": {"u_se2": v_self_in_cat, "u_philips": v_peer_in_cat},
            "structure": {"u_struct": v_comp_in_struct},
        }
        pipeline._reconcile_entity_dims(by_dim, analysis)
        self.assertIn("u_se2", by_dim["product"], "同品类召回的本品视频应归口至 product")
        self.assertNotIn("u_se2", by_dim["category"], "同品类维度不应保留本品视频")
        self.assertNotIn("u_daybreak", by_dim["product"], "完全不含目标品牌的他牌视频不应留在 product/brand")
        self.assertIn("u_daybreak", by_dim["category"], "被移出本品的同赛道他牌视频可转入 category 评估")
        self.assertIn("u_struct", by_dim["structure"], "创意属性维度(structure/emotion)不得被简单品牌匹配强行抽走")

    def test_quality_first_balanced_and_conservative_cross_platform_dedupe(self):
        """复现并验证：
        1. _balanced 在保证轻微跨平台多样性（分差<=1可轮入）的同时，绝不让 5~6 分低分片挤掉 8~9 分高分片；
        2. 跨平台近似去重仅合并同标题主干且时长差 <=2s 的重复上传，保留 15s vs 30s 不同剪辑版本。"""
        vids = [
            {"platform": "YouTube", "score": 9, "url": "yt1"},
            {"platform": "YouTube", "score": 9, "url": "yt2"},
            {"platform": "YouTube", "score": 8, "url": "yt3"},
            {"platform": "Bilibili", "score": 9, "url": "bl1"},
            {"platform": "Bilibili", "score": 8, "url": "bl2"},
            {"platform": "优酷", "score": 8, "url": "yk1"},
            {"platform": "Dailymotion", "score": 5, "url": "dm_low5", "views": 17},
            {"platform": "Dailymotion", "score": 6, "url": "dm_low6", "views": 2},
        ]
        picked = pipeline._balanced(vids, 6)
        picked_urls = {v["url"] for v in picked}
        self.assertNotIn("dm_low5", picked_urls, "5 分低质片不得通过平台轮询挤掉 8~9 分候选")
        self.assertNotIn("dm_low6", picked_urls, "6 分边缘片不得在满额 8~9 分时插队入选")
        self.assertTrue(all(v["score"] >= 8 for v in picked))

        # 保守跨平台去重：同片异站（17s vs 16s，去掉上传包装词后同主干）合并；15s vs 30s 不同剪辑保留
        dup_a = {"platform": "AcFun", "url": "ac1", "title": "[内地广告](2015)可比可速咖啡广告(16：9)", "duration": 17, "score": 6}
        dup_b = {"platform": "优酷", "url": "yk2", "title": "可比可速咖啡广告高清版", "duration": 16, "score": 7}
        cut_30 = {"platform": "Bilibili", "url": "bl3", "title": "可比可速咖啡广告", "duration": 30, "score": 7}
        deduped = pipeline._dedupe_near_identical([dup_a, dup_b, cut_30])
        self.assertEqual({v["url"] for v in deduped}, {"yk2", "bl3"})


class TestBatch4RankPromptAndContext(unittest.TestCase):
    def test_rank_formats_published_unknown_duration_and_enforces_anti_hallucination_rules(self):
        """复现并验证：
        1. _fmt 传入发布时间(published)、明确标注时长:未知，保留最多 120 字简介；
        2. rank_dimension 注入用户 Brief 与维度边界说明；
        3. Prompt 严禁编造看不见的画面/镜头/音效、严禁复读 what_to_learn，要求未核实内容标注“需看片确认”；
        4. Prompt 解耦 is_ad 与参考价值评分（不排斥优质种草/UGC/对口测评），不将老片/低播/转载直接等同低质，且提醒品牌名出现不等于官方发布。"""
        v_unknown_dur = {
            "platform": "数英", "title": "元气森林夏日营销案例", "channel": "数英网",
            "duration": None, "views": None, "published": "2024-06-18",
            "query": "元气森林 广告", "description": "A" * 115,
        }
        line = rank._fmt(v_unknown_dur, 0)
        self.assertIn("发布:2024-06-18", line)
        self.assertIn("时长:未知", line)
        self.assertIn("A" * 115, line)

        captured_prompts = []

        def fake_chat(system, user, **kw):
            captured_prompts.append(user)
            return {"items": [{"idx": 0, "score": 7, "is_ad": False, "type": "case",
                               "reference": "数英案例拆解页，非视频直链，具体成片与时长未知，需看片确认", "reason": "案例参考"}]}

        analysis = {
            "product": {"brand": "徕芬（Laifen）", "name": "徕芬高速吹风机", "category": "高速吹风机",
                        "selling_points": ["高风速", "温控护发"], "tone": "科技实用", "competitors": ["戴森 Dyson"]},
        }
        dim = {"key": "product", "name": "本品", "what_to_learn": "看本品如何呈现高风速卖点"}
        with mock.patch.object(rank, "chat_json", side_effect=fake_chat):
            rank.rank_dimension(analysis, dim, [dict(v_unknown_dur)],
                                brief="15~60秒产品卖点与使用前后对比广告", hint="硬性时长要求：15~60 秒。")

        self.assertEqual(len(captured_prompts), 1)
        p = captured_prompts[0]
        # 兼容既有正则切分锚点
        self.assertIn("下面是视频平台的搜索结果（只有元数据，你看不到画面）：\n", p)
        self.assertIn("\n\n请逐条评估", p)
        # Brief 与维度边界上下文已注入
        self.assertIn("15~60秒产品卖点与使用前后对比广告", p)
        self.assertIn("戴森", p)
        # 反幻觉 + 需看片确认 + 属性解耦 + 反偏见护栏 + 非官方识别
        self.assertNotIn("具体到钩子/情绪/产品露出/镜头/结构", p)
        self.assertIn("需看片确认", p)
        self.assertIn("what_to_learn", p)
        self.assertIn("is_ad", p)
        self.assertIn("种草", p)
        self.assertIn("官方", p)
        self.assertIn("播放量", p)


if __name__ == "__main__":
    unittest.main()
