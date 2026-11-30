"""Phase 3.1 异步多模态视频理解、统一创意指纹缓存、软邻域召回与 compact_fast 契约单元测试。"""
import copy
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RUNS_DIR", str(Path(tempfile.gettempdir()) / "aivideo-phase3-insight-tests"))

from fastapi.testclient import TestClient  # noqa: E402
import api_v1  # noqa: E402
import server  # noqa: E402
from refsearch import config, filters, insight, pipeline, security, stats, tasks  # noqa: E402


def _mock_gemini_raw(
    *,
    quality_gate: str = "pass",
    block_triggers: list[str] | None = None,
    warn_flags: list[str] | None = None,
    title_content_match: str = "match",
    color_temp: str = "cool",
    lighting_key: str = "high",
    pace: str = "medium",
    cuts: float = 3.2,
    audio_summary: str = "轻快电子节拍配清脆冰块声",
    style_tags: list[str] | None = None,
) -> dict:
    return {
        "quality_gate": quality_gate,
        "block_triggers": block_triggers or [],
        "warn_flags": warn_flags or [],
        "title_content_match": title_content_match,
        "content_forms": ["official_tvc", "product_film"],
        "brands_seen": ["元气森林"],
        "category_actual": "气泡水饮料",
        "palette": [{"color_family": "blue", "share": 0.45}, {"color_family": "white", "share": 0.40}],
        "color_temperature": color_temp,
        "lighting_key": lighting_key,
        "camera_shots": [
            {"move": "push_in", "t": "00:03", "subject": "冰镇瓶身水珠微距"},
            {"move": "slow_motion", "t": "00:11", "subject": "气泡升腾高光特写"},
            {"move": "static", "t": "09:59", "subject": "越界无效时间点应被剔除"},
        ],
        "pace": pace,
        "est_cuts_per_10s": cuts,
        "product_display": [
            {"type": "hero_packshot", "t": "00:16", "detail": "蓝白瓶身居中定格"},
        ],
        "audio_summary": audio_summary,
        "style_tags": style_tags or ["tech", "clean_high_key", "minimal"],
        "composition": ["centered", "negative_space"],
        "lighting": ["studio_clean", "backlit_rim"],
        "emotion": ["清爽", "通透"],
        "narrative_structure": "sensory_montage",
        "summary_for_matching": "蓝白高调棚拍微距水珠与慢动作气泡升腾，居中极简构图。",
    }


def _make_run_fixture(runs_dir: Path, run_id: str, videos: list[dict], *, client_name: str = "") -> dict:
    run_dir = runs_dir / run_id
    (run_dir / "videos").mkdir(parents=True, exist_ok=True)
    (run_dir / "report.md").write_text("# report\n", encoding="utf-8")
    groups = [
        {"key": "product", "name": "本品", "what_to_learn": "产品表达", "queries_zh": ["词1"], "queries_en": ["q1"], "videos": videos[:2]},
        {"key": "emotion", "name": "情绪主题", "what_to_learn": "氛围美学", "queries_zh": ["词2"], "queries_en": ["q2"], "videos": videos[2:]},
    ]
    data = {
        "run_id": run_id,
        "created": "2026-11-30 10:00:00",
        "client": client_name,
        "image": None,
        "query": "元气森林气泡水",
        "query_type": "product",
        "brief": "蓝白清爽高调微距气泡感",
        "sources": ["youtube", "bilibili", "youku"],
        "filters": filters.default_filters(),
        "options": {"depth": "quick", "target_count": 10, "min_score": 6, "max_duration": 180},
        "analysis": {
            "product": {"brand": "元气森林", "name": "元气森林气泡水", "category": "无糖气泡水",
                        "selling_points": ["0糖0脂"], "target_audience": "年轻白领", "tone": "清爽", "competitors": ["巴黎水"]},
            "dimensions": [{k: g[k] for k in ("key", "name", "what_to_learn", "queries_zh", "queries_en")} for g in groups],
        },
        "groups": groups,
        "platform_links": [],
        "errors": [],
        "downloads": [],
        "stats": {"queries": 4, "raw": len(videos), "eligible": len(videos), "kept": len(videos), "seconds": 8.5},
    }
    (run_dir / "result.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return data


def _generate_tiny_mp4(dest: Path, duration_s: int = 2, fps: int = 12) -> bool:
    ff = config.ffmpeg_path()
    if not ff:
        return False
    r = subprocess.run([
        ff, "-v", "error", "-y",
        "-f", "lavfi", "-i", f"testsrc=s=160x90:r={fps}:d={duration_s}",
        "-f", "lavfi", "-i", f"anullsrc=r=8000:cl=mono:d={duration_s}",
        "-shortest", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p", "-c:a", "aac", str(dest),
    ], capture_output=True, timeout=45)
    return r.returncode == 0 and dest.is_file()


class TestPhase3VideoInsight(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.patches = [
            mock.patch.object(config, "RUNS_DIR", self.runs),
            mock.patch.object(stats, "DB", self.runs / "_stats.sqlite3"),
            mock.patch.object(config, "GEMINI_API_KEY", "test_dummy_secret_key_999"),
            mock.patch.object(config, "VIDEO_INSIGHT_MODE", "shadow"),
            mock.patch.object(config, "VIDEO_INSIGHT_CONCURRENCY", 1),
            mock.patch.object(config, "VIDEO_INSIGHT_RUN_BUDGET_USD", 0.12),
            mock.patch.object(config, "VIDEO_INSIGHT_DAILY_BUDGET_USD", 5.0),
        ]
        for p in self.patches:
            p.start()
        stats._inited_db = None
        stats._index["sig"] = None
        stats.init()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_youtube_whitelist_and_secret_scrub(self):
        """验证公开 YouTube 链接白名单解析、SSRF 阻断以及 API Key 脱敏。"""
        with mock.patch.object(security, "check_public_url", return_value=None):
            self.assertEqual(
                insight.extract_public_youtube_url("https://youtu.be/dQw4w9WgXcQ?t=5"),
                "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            )
            self.assertEqual(
                insight.extract_public_youtube_url("https://m.youtube.com/shorts/AbCdEfGh123?feature=share"),
                "https://www.youtube.com/watch?v=AbCdEfGh123",
            )
        self.assertIsNone(insight.extract_public_youtube_url("http://127.0.0.1:8080/watch?v=dQw4w9WgXcQ"))
        self.assertIsNone(insight.extract_public_youtube_url("https://www.bilibili.com/video/BV1ff4y137kq"))
        leaked = f"Error calling URL?key={config.GEMINI_API_KEY}"
        self.assertNotIn(config.GEMINI_API_KEY, insight.scrub(leaked))
        self.assertIn("***", insight.scrub(leaked))

    def test_evidence_gating_and_soft_risk_mapping(self):
        """验证不同输入形态的时间戳/运镜/音频门禁，且 block/mismatch 仅转软提示不产生硬剔除标记。"""
        raw_block = _mock_gemini_raw(
            quality_gate="block",
            block_triggers=["promo_contact_watermark"],
            warn_flags=["spec_or_portfolio"],
            title_content_match="mismatch",
        )
        # 1) 完整多模态视频：保留有效时间点（剔除越界的 09:59）与待核实 AI 音频摘要，风险转为 high_risk_warn 软提示
        full_ins = insight.normalize_insight(raw_block, modality="compressed_video", duration_s=25.0)
        self.assertEqual(full_ins["evidence_level"], "full_multimodal")
        self.assertEqual(full_ins["risk_level"], "high_risk_warn")
        self.assertIn("疑似标题与画面不符", full_ins["risk_badges"])
        self.assertIn("疑似含引流联系方式水印", full_ins["risk_badges"])
        self.assertEqual([m["t"] for m in full_ins["verified_moments"]], ["00:03", "00:11", "00:16"])
        self.assertTrue(bool(full_ins["ai_audio_note"]))

        # 2) 长片故事板拼图：强制采用本地 ffmpeg 客观切频、清空音频推断、镜头标注“（拼图估计）”
        grid_ins = insight.normalize_insight(
            _mock_gemini_raw(pace="fast", cuts=9.9, audio_summary="模型幻觉出的背景音乐"),
            modality="storyboard_grid",
            duration_s=180.0,
            offline_metrics={"duration_s": 180.0, "eff_cuts_per_10s": 1.4, "pace": "slow"},
        )
        self.assertEqual(grid_ins["evidence_level"], "stills_storyboard")
        self.assertEqual(grid_ins["pace"], "slow")
        self.assertEqual(grid_ins["est_cuts_per_10s"], 1.4)
        self.assertEqual(grid_ins["ai_audio_note"], "")
        self.assertTrue(any("（拼图估计）" in m["label"] for m in grid_ins["verified_moments"]))

        # 3) 仅封面与未看片：强制抹除一切时间点、运镜、节奏与音频推断
        cov_ins = insight.normalize_insight(_mock_gemini_raw(), modality="cover_only", duration_s=30.0)
        self.assertEqual(cov_ins["verified_moments"], [])
        self.assertEqual(cov_ins["pace"], "unverified")
        self.assertEqual(cov_ins["narrative_structure"], "unverified")
        self.assertEqual(cov_ins["ai_audio_note"], "")

        unw_ins = insight.normalize_insight(None, modality="metadata_unwatched", fail_reason="platform_unfetchable:优酷")
        self.assertEqual(unw_ins["evidence_level"], "metadata_unwatched")
        self.assertEqual(unw_ins["verified_moments"], [])
        self.assertEqual(unw_ins["fail_reason"], "platform_unfetchable:优酷")

    def test_adaptive_routing_cache_reuse_budget_guard_and_zero_ranking_mutation(self):
        """验证多路径路由（YouTube直传 / 本地短片压缩 / >75s长片故事板 / 优酷快跳）、跨轮缓存命中、预算熔断及零排序改动。"""
        short_mp4 = self.runs / "_test_short.mp4"
        long_mp4 = self.runs / "_test_long.mp4"
        self.assertTrue(_generate_tiny_mp4(short_mp4, duration_s=3, fps=12))
        self.assertTrue(_generate_tiny_mp4(long_mp4, duration_s=80, fps=2))

        vids = [
            {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=AbCdEfGh123", "title": "YT 官方广告", "channel": "Brand", "duration": 30, "score": 9.0},
            {"platform": "Bilibili", "url": "https://www.bilibili.com/video/BV1short0001", "title": "B站短片广告", "channel": "UP1", "duration": 25, "score": 8.5},
            {"platform": "Bilibili", "url": "https://www.bilibili.com/video/BV1long00002", "title": "B站微电影长片", "channel": "UP2", "duration": 80, "score": 8.0},
            {"platform": "优酷", "url": "https://v.youku.com/v_show/id_XNjAwMDAw.html", "title": "优酷受限广告", "channel": "YK", "duration": 30, "score": 7.5},
        ]
        orig_run = _make_run_fixture(self.runs, "20261130-100001", copy.deepcopy(vids))
        orig_snapshot = [(g["key"], [(v["url"], v["score"]) for v in g["videos"]]) for g in orig_run["groups"]]

        local_map = {
            "https://www.bilibili.com/video/BV1short0001": short_mp4,
            "https://www.bilibili.com/video/BV1long00002": long_mp4,
        }

        seen_modalities = []

        def fake_gemini(parts, **kwargs):
            if "fileData" in parts[0]:
                seen_modalities.append("youtube_url")
            elif parts[0].get("inlineData", {}).get("mimeType") == "video/mp4":
                seen_modalities.append("compressed_video")
            else:
                seen_modalities.append("storyboard_grid")
            self.assertIs(kwargs.get("response_schema"), insight.FINGERPRINT_RESPONSE_SCHEMA)
            self.assertEqual(kwargs.get("thinking_budget"), 128)
            return {
                "ok": True, "status": 200, "latency_ms": 420, "attempts": 1,
                "prompt_tokens": 2200, "output_tokens": 310, "thoughts_tokens": 90,
                "cost_usd": 0.0048, "data": _mock_gemini_raw(), "error": None,
            }

        with mock.patch.object(security, "check_public_url", return_value=None), \
             mock.patch.object(insight, "_find_existing_local_mp4", side_effect=lambda u, rd=None: local_map.get(u)), \
             mock.patch.object(insight, "call_gemini_json", side_effect=fake_gemini):
            out1 = insight.process_run_insights("20261130-100001")

        self.assertEqual(out1["verified_count"], 3)
        self.assertAlmostEqual(out1["spent_usd"], 0.0144, places=4)
        self.assertCountEqual(seen_modalities, ["youtube_url", "compressed_video", "storyboard_grid"])

        # 验证落盘后 groups 顺序、候选数量与原分数 100% 未改动
        saved1 = pipeline.load_web("20261130-100001")
        after_snapshot = [(g["key"], [(v["url"], v["score"]) for v in g["videos"]]) for g in saved1["groups"]]
        self.assertEqual(orig_snapshot, after_snapshot)
        vi_map = saved1["video_insights"]
        self.assertEqual(vi_map["https://www.youtube.com/watch?v=AbCdEfGh123"]["modality"], "youtube_url")
        self.assertEqual(vi_map["https://www.bilibili.com/video/BV1short0001"]["modality"], "compressed_video")
        self.assertEqual(vi_map["https://www.bilibili.com/video/BV1long00002"]["modality"], "storyboard_grid")
        self.assertEqual(vi_map["https://v.youku.com/v_show/id_XNjAwMDAw.html"]["modality"], "metadata_unwatched")

        # 第二轮检索复用同一批 URL：验证 100% 命中 SQLite 创意指纹缓存，API 调用次数为 0，费用为 $0
        _make_run_fixture(self.runs, "20261130-100002", copy.deepcopy(vids))
        with mock.patch.object(insight, "call_gemini_json", side_effect=AssertionError("缓存命中不应触发 API")):
            out2 = insight.process_run_insights("20261130-100002")
        self.assertEqual(out2["verified_count"], 3)
        self.assertEqual(out2["spent_usd"], 0.0)

        # 第三轮验证单次检索预算熔断保护（budget_usd=0.006 仅够跑完第 1 条新视频，第 2 条自动 budget_skip）
        new_vids = [
            {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=NewVideo001", "title": "新片1", "channel": "C", "duration": 20, "score": 8.0},
            {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=NewVideo002", "title": "新片2", "channel": "C", "duration": 20, "score": 7.8},
        ]
        _make_run_fixture(self.runs, "20261130-100003", new_vids)
        with mock.patch.object(security, "check_public_url", return_value=None), \
             mock.patch.object(insight, "call_gemini_json", side_effect=fake_gemini):
            out3 = insight.process_run_insights("20261130-100003", budget_usd=0.006)
        self.assertEqual(out3["verified_count"], 1)
        saved3 = pipeline.load_web("20261130-100003")
        reasons = {v["fail_reason"] for v in saved3["video_insights"].values()}
        self.assertIn("run_budget_reached", reasons)

        # 验证真实遥测统计口径（实测缓存复用率 = 3 / (3 + 4) = 0.4286）
        tel = stats.video_insight_telemetry(7)
        self.assertEqual(tel["api_ok"], 4)
        self.assertEqual(tel["cache_hits"], 3)
        self.assertEqual(tel["unverified_skips"], 2)
        self.assertEqual(tel["budget_skips"], 1)
        self.assertAlmostEqual(tel["empirical_cache_hit_rate"], round(3 / 7, 4), places=4)
        self.assertEqual(tel["cached_fingerprints_alive"], 4)

    def test_soft_neighborhood_recall_preserves_neutral_boundary_samples(self):
        """验证修复独立验收问题 1 & 7：软邻域预召回不会因色温标为 neutral 而误杀临界蓝白冷感素材。"""
        samples = [
            ("https://example.com/v_cool", "cool", "high", "slow", "blue,white", "tech,minimal", "clean"),
            ("https://example.com/v_neutral_boundary", "neutral", "mid", "medium", "blue,white", "tech,clean_high_key", "mild_warn"),
            ("https://example.com/v_warm_dark", "warm", "low", "fast", "orange,brown", "retro", "clean"),
            ("https://example.com/v_high_risk", "cool", "high", "slow", "blue,white", "tech", "high_risk_warn"),
        ]
        for url, ct, lk, pc, cols, tags, risk in samples:
            stats.save_cached_insight({
                "canonical_url": url, "model": config.GEMINI_MODEL, "schema_ver": insight.SCHEMA_VER,
                "platform": "Bilibili", "modality": "compressed_video", "evidence_level": "full_multimodal",
                "risk_level": risk, "color_temp": ct, "lighting_key": lk, "pace": pc,
                "primary_colors": cols, "style_tags": tags, "content_forms": "official_tvc",
                "category_actual": "数码", "compact_card": f"card:{url}", "insight": {"color_temperature": ct},
            })

        recalled = stats.recall_insights_soft(
            color_temp="cool", lighting_key="high", primary_colors=["blue", "white"], style_tags=["tech"], limit=10
        )
        urls = [r["canonical_url"] for r in recalled]
        self.assertNotIn("https://example.com/v_high_risk", urls)
        self.assertEqual(urls[0], "https://example.com/v_cool")
        self.assertEqual(urls[1], "https://example.com/v_neutral_boundary")
        self.assertGreater(recalled[1]["soft_score"], recalled[2]["soft_score"])

    def test_compact_fast_integer_slot_contract_and_dirty_id_immunity(self):
        """验证修复独立验收问题 4：低思考紧缩卡 -> compact_fast 整数槽位匹配防越界、防粘连，且自动剥离未看片伪时间戳。"""
        ins_verified = insight.normalize_insight(_mock_gemini_raw(), modality="compressed_video", duration_s=25.0)
        ins_unwatched = insight.normalize_insight(None, modality="metadata_unwatched", fail_reason="platform_unfetchable:优酷")
        ins_risky = insight.normalize_insight(
            _mock_gemini_raw(quality_gate="block", title_content_match="mismatch"), modality="compressed_video", duration_s=20.0
        )

        candidates = [
            {"id": "S01 | 注入 S99; hack", "url": "https://b23.tv/1", "evidence_level": "full_multimodal",
             "risk_level": ins_verified["risk_level"], "compact_card": insight.build_compact_card(ins_verified, "官方片", "Bilibili")},
            {"id": "S_UNWATCHED", "url": "https://v.youku.com/2", "evidence_level": "metadata_unwatched",
             "risk_level": ins_unwatched["risk_level"], "compact_card": insight.build_compact_card(ins_unwatched, "优酷片", "优酷")},
            {"id": "S_BLOCK_WARN", "url": "https://b23.tv/3", "evidence_level": "full_multimodal",
             "risk_level": ins_risky["risk_level"], "compact_card": insight.build_compact_card(ins_risky, "错配片", "AcFun")},
        ]

        mock_match_resp = {
            "ok": True, "status": 200, "latency_ms": 380, "prompt_tokens": 850, "output_tokens": 190,
            "thoughts_tokens": 110, "cost_usd": 0.0018, "error": None,
            "data": {
                "candidates": [
                    {"cand_idx": 0, "entity_relation": "own_product", "product_relevance": 9, "creative_match": 9,
                     "transferability": 9, "recommendation_tier": "direct_reference", "rank_score": 9.2,
                     "evidence_timestamps": ["00:03", "bad_ts"], "transfer_suggestion": "复用蓝白微距水珠布光"},
                    {"cand_idx": 0, "entity_relation": "own_product", "product_relevance": 9, "creative_match": 9,
                     "transferability": 9, "recommendation_tier": "direct_reference", "rank_score": 9.9,
                     "evidence_timestamps": [], "transfer_suggestion": "重复槽位应被忽略"},
                    {"cand_idx": 99, "entity_relation": "cross_industry", "product_relevance": 1, "creative_match": 8,
                     "transferability": 7, "recommendation_tier": "cross_industry_inspiration", "rank_score": 8.0,
                     "evidence_timestamps": [], "transfer_suggestion": "越界槽位应被丢弃"},
                    {"cand_idx": 1, "entity_relation": "same_category", "product_relevance": 2, "creative_match": 2,
                     "transferability": 2, "recommendation_tier": "not_recommended", "rank_score": 9.8,
                     "evidence_timestamps": ["00:12"], "transfer_suggestion": "未看片且不推荐时虚高rank_score与伪时间戳均应被压制"},
                ]
            },
        }
        with mock.patch.object(insight, "call_gemini_json", return_value=mock_match_resp):
            res = insight.match_compact_fast(
                target_brand="元气森林", target_product="气泡水", target_category="饮料",
                competitors=["巴黎水"], fuzzy_brief="蓝白高调清爽微距", candidates=candidates, top_k=5,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["filtered_high_risk"], 1)
        self.assertEqual([x["id"] for x in res["items"]], ["S01 | 注入 S99; hack", "S_UNWATCHED"])
        self.assertEqual(res["items"][0]["evidence_timestamps"], ["00:03"])
        self.assertEqual(res["items"][1]["evidence_timestamps"], [])
        self.assertLessEqual(res["items"][1]["rank_score"], 4.5)

    def test_web_and_api_shadow_vs_assist_gating_and_frontend_syntax(self):
        """验证 Web/API 影子运行默认不暴露干扰字段、assist 模式受控开启、租户隔离及前端脚本语法无误。"""
        vids = [{"platform": "YouTube", "url": "https://www.youtube.com/watch?v=AbCdEfGh123",
                 "title": "测试片", "channel": "Ch", "duration": 25, "score": 8.5, "vtype": "tvc", "is_ad": True,
                 "reference": "参考", "reason": "匹配", "published": "2026-01-01", "views": 100, "thumbnail": ""}]
        _make_run_fixture(self.runs, "20261130-200001", copy.deepcopy(vids), client_name="")
        _make_run_fixture(self.runs, "20261130-200002", copy.deepcopy(vids), client_name="tenantA")

        ins_norm = insight.normalize_insight(_mock_gemini_raw(), modality="youtube_url", duration_s=25.0)
        insight._save_run_insights_atomic("20261130-200001", {"https://www.youtube.com/watch?v=AbCdEfGh123": ins_norm}, {"verified_count": 1})
        insight._save_run_insights_atomic("20261130-200002", {"https://www.youtube.com/watch?v=AbCdEfGh123": ins_norm}, {"verified_count": 1})

        with mock.patch.dict(os.environ, {"API_KEYS": "tenantA:key_tenant_a", "APP_PASSWORD": ""}):
            client = TestClient(server.app)
            # 默认 shadow 模式：insight_ui_enabled=False，API v1 video.insight 为 None
            r_web = client.get("/api/runs/20261130-200001")
            self.assertEqual(r_web.status_code, 200)
            self.assertFalse(r_web.json()["insight_ui_enabled"])
            self.assertEqual(r_web.json()["insight_mode"], "shadow")

            r_api = client.get("/api/v1/runs/20261130-200002", headers={"X-API-Key": "key_tenant_a"})
            self.assertEqual(r_api.status_code, 200)
            self.assertIsNone(r_api.json()["dimensions"][0]["videos"][0]["insight"])

            # Web 端严禁越权触发外部 API 租户检索的核验任务
            r_cross = client.post("/api/runs/20261130-200002/insights", json={})
            self.assertEqual(r_cross.status_code, 404)

            # 切换 assist 模式：Web insight_ui_enabled=True，API v1 返回受控辅助信息
            with mock.patch.object(config, "VIDEO_INSIGHT_MODE", "assist"):
                r_web_assist = client.get("/api/runs/20261130-200001")
                self.assertTrue(r_web_assist.json()["insight_ui_enabled"])
                r_api_assist = client.get("/api/v1/runs/20261130-200002", headers={"X-API-Key": "key_tenant_a"})
                self.assertEqual(
                    r_api_assist.json()["dimensions"][0]["videos"][0]["insight"]["evidence_level"],
                    "full_multimodal",
                )

            # 管理端遥测接口正常返回
            r_tel = client.get("/api/admin/video-insights?days=7")
            self.assertEqual(r_tel.status_code, 200)
            self.assertIn("empirical_cache_hit_rate", r_tel.json())
            r_sh = client.get("/api/admin/source-health?days=7")
            self.assertEqual(r_sh.status_code, 200)
            self.assertIn("video_insight", r_sh.json())

        # 若环境安装了 node，校验 index.html 与 dashboard.html 内联 JS 语法零错误
        node_bin = subprocess.run(["which", "node"], capture_output=True, text=True).stdout.strip()
        if node_bin:
            for html_name in ("index.html", "dashboard.html"):
                raw_html = (ROOT / "web" / html_name).read_text(encoding="utf-8")
                blocks = re.findall(r"<script(?![^>]*src=)[^>]*>([\s\S]*?)</script>", raw_html, re.I)
                self.assertTrue(blocks, f"{html_name} 未找到内联脚本")
                for idx, code in enumerate(blocks):
                    js_file = self.runs / f"_{html_name}_{idx}.js"
                    js_file.write_text(code, encoding="utf-8")
                    chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True)
                    self.assertEqual(chk.returncode, 0, f"{html_name} JS 语法错误: {chk.stderr}")


if __name__ == "__main__":
    unittest.main()
