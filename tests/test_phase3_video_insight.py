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

        # 第四轮验证极小单轮预算（budget_usd=0.001）首条即严格拦截，绝不绕过
        tiny_vids = [
            {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=TinyCap0001", "title": "极小预算测试", "channel": "C", "duration": 20, "score": 8.0},
        ]
        _make_run_fixture(self.runs, "20261130-100004", tiny_vids)
        with mock.patch.object(insight, "call_gemini_json", side_effect=AssertionError("极小预算不应触发首条调用")):
            out4 = insight.process_run_insights("20261130-100004", budget_usd=0.001)
        self.assertEqual(out4["verified_count"], 0)
        saved4 = pipeline.load_web("20261130-100004")
        self.assertEqual(saved4["video_insights"]["https://www.youtube.com/watch?v=TinyCap0001"]["fail_reason"], "run_budget_reached")

        # 验证真实遥测统计口径（实测缓存复用率 = 3 / (3 + 4) = 0.4286）
        tel = stats.video_insight_telemetry(7)
        self.assertEqual(tel["api_ok"], 4)
        self.assertEqual(tel["cache_hits"], 3)
        self.assertEqual(tel["unverified_skips"], 2)
        self.assertEqual(tel["budget_skips"], 2)
        self.assertAlmostEqual(tel["empirical_cache_hit_rate"], round(3 / 7, 4), places=4)
        self.assertEqual(tel["cached_fingerprints_alive"], 4)

    def test_cross_run_concurrent_daily_budget_lock_and_preprocess_error_telemetry(self):
        """验证独立验收问题 3 & 6：跨任务并发 SQLite 原子日预算锁不超支，且本地 ffmpeg 超时/异常计入 error 遥测并释放预留。"""
        from concurrent.futures import ThreadPoolExecutor

        for idx, rid in enumerate(("20261130-110001", "20261130-110002"), 1):
            _make_run_fixture(self.runs, rid, [
                {"platform": "YouTube", "url": f"https://www.youtube.com/watch?v=ConcDay000{idx}", "title": f"并发片{idx}", "channel": "C", "duration": 20, "score": 8.5},
            ])

        def slow_gemini(parts, **kwargs):
            time.sleep(0.08)
            return {
                "ok": True, "status": 200, "latency_ms": 80, "attempts": 1,
                "prompt_tokens": 1800, "output_tokens": 260, "thoughts_tokens": 60,
                "cost_usd": 0.0048, "data": _mock_gemini_raw(), "error": None,
            }

        # 日预算设为 $0.008（仅够容纳 1 次预留 $0.0055，两个并发任务同时启动时必有 1 个被原子拦截）
        with mock.patch.object(config, "VIDEO_INSIGHT_DAILY_BUDGET_USD", 0.008), \
             mock.patch.object(insight, "call_gemini_json", side_effect=slow_gemini):
            with ThreadPoolExecutor(max_workers=2) as ex:
                f1 = ex.submit(insight.process_run_insights, "20261130-110001")
                f2 = ex.submit(insight.process_run_insights, "20261130-110002")
                r1, r2 = f1.result(), f2.result()

        self.assertEqual(r1["verified_count"] + r2["verified_count"], 1)
        tel_after_conc = stats.video_insight_telemetry(7)
        self.assertEqual(tel_after_conc["api_ok"], 1)
        self.assertIn(["daily_budget_reached", 1], [list(x) for x in tel_after_conc["by_fail_reason"]])

        # 验证本地 ffmpeg 预处理超时写入 status='error' 遥测并完整释放预算槽位
        bad_mp4 = self.runs / "_corrupt.mp4"
        bad_mp4.write_bytes(b"not_an_mp4")
        _make_run_fixture(self.runs, "20261130-110003", [
            {"platform": "Bilibili", "url": "https://www.bilibili.com/video/BV1timeout99", "title": "超时片", "channel": "UP", "duration": 25, "score": 8.0},
        ])
        with mock.patch.object(config, "VIDEO_INSIGHT_DAILY_BUDGET_USD", 5.0), \
             mock.patch.object(insight, "_find_existing_local_mp4", return_value=bad_mp4), \
             mock.patch.object(insight, "_probe_and_measure_local_video", side_effect=subprocess.TimeoutExpired(cmd="ffmpeg", timeout=60)):
            out_err = insight.process_run_insights("20261130-110003")
        self.assertEqual(out_err["verified_count"], 0)
        tel_err = stats.video_insight_telemetry(7)
        self.assertEqual(tel_err["errors"], 1)
        self.assertIn(["local_preprocess_timeout", 1], [list(x) for x in tel_err["by_fail_reason"]])
        with stats._conn() as c:
            leftover = c.execute("SELECT COUNT(*) FROM video_insight_reservations").fetchone()[0]
        self.assertEqual(leftover, 0)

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
             "risk_level": ins_verified["risk_level"], "compact_card": insight.build_compact_card(ins_verified, "官方片", "Bilibili", duration_s=25.0)},
            {"id": "S_CROSS_INFLATED", "url": "https://www.youtube.com/watch?v=DysonHair99", "evidence_level": "full_multimodal",
             "risk_level": "clean", "compact_card": insight.build_compact_card(ins_verified, "跨品类吹风机", "YouTube", duration_s=45.0)},
            {"id": "S_UNWATCHED", "url": "https://v.youku.com/2", "evidence_level": "metadata_unwatched",
             "risk_level": ins_unwatched["risk_level"], "compact_card": insight.build_compact_card(ins_unwatched, "优酷片", "优酷", duration_s=30.0)},
            {"id": "S_BLOCK_WARN", "url": "https://b23.tv/3", "evidence_level": "full_multimodal",
             "risk_level": ins_risky["risk_level"], "compact_card": insight.build_compact_card(ins_risky, "错配片", "AcFun", duration_s=20.0)},
        ]

        mock_match_resp = {
            "ok": True, "status": 200, "latency_ms": 380, "prompt_tokens": 850, "output_tokens": 190,
            "thoughts_tokens": 110, "cost_usd": 0.0018, "error": None,
            "data": {
                "candidates": [
                    {"cand_idx": 0, "entity_relation": "own_product", "product_relevance": 9.2, "creative_match": 9.0,
                     "transferability": 8.8, "recommendation_tier": "direct_reference", "rank_score": 9.2,
                     "evidence_timestamps": ["00:03", "bad_ts"], "transfer_suggestion": "复用蓝白微距水珠布光"},
                    {"cand_idx": 0, "entity_relation": "own_product", "product_relevance": 9.5, "creative_match": 9.5,
                     "transferability": 9.5, "recommendation_tier": "direct_reference", "rank_score": 9.9,
                     "evidence_timestamps": [], "transfer_suggestion": "重复槽位应被忽略"},
                    {"cand_idx": 1, "entity_relation": "cross_industry", "product_relevance": 10.0, "creative_match": 8.4,
                     "transferability": 7.6, "recommendation_tier": "direct_reference", "rank_score": 10.0,
                     "evidence_timestamps": ["00:03"], "transfer_suggestion": "跨行业商品相关性虚高10分应被强制压至<=3.0并归入跨行业灵感"},
                    {"cand_idx": 99, "entity_relation": "cross_industry", "product_relevance": 1.0, "creative_match": 8.0,
                     "transferability": 7.0, "recommendation_tier": "cross_industry_inspiration", "rank_score": 8.0,
                     "evidence_timestamps": [], "transfer_suggestion": "越界槽位应被丢弃"},
                    {"cand_idx": 2, "entity_relation": "same_category", "product_relevance": 8.0, "creative_match": 9.5,
                     "transferability": 9.0, "recommendation_tier": "direct_reference", "rank_score": 9.8,
                     "evidence_timestamps": ["00:12"], "transfer_suggestion": "未看片样本虚高创意分、推荐层级与伪时间戳均应被压制"},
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
        self.assertEqual([x["id"] for x in res["items"]], ["S01 | 注入 S99; hack", "S_CROSS_INFLATED", "S_UNWATCHED"])
        self.assertEqual(res["items"][0]["evidence_timestamps"], ["00:03"])
        # 跨行业项：product_relevance 被硬限制 <= 3.0，层级修正为 cross_industry_inspiration，且分数低于同行业高匹配项
        self.assertLessEqual(res["items"][1]["product_relevance"], 3.0)
        self.assertEqual(res["items"][1]["recommendation_tier"], "cross_industry_inspiration")
        self.assertLess(res["items"][1]["rank_score"], res["items"][0]["rank_score"])
        # 未看片项：伪时间戳被清空，creative_match <= 5.0，自动降为 not_recommended 且 rank_score <= 5.4
        self.assertEqual(res["items"][2]["evidence_timestamps"], [])
        self.assertLessEqual(res["items"][2]["creative_match"], 5.0)
        self.assertEqual(res["items"][2]["recommendation_tier"], "not_recommended")
        self.assertLessEqual(res["items"][2]["rank_score"], 5.4)

    def test_web_and_api_shadow_vs_assist_gating_and_frontend_syntax(self):
        """验证独立验收问题 1, 2, 3, 4：无父目录.env越界、服务端独立试用口令/Cookie门禁、off紧急熔断、手动预算封顶、租户隔离及前端增量刷新。"""
        cfg_src = (ROOT / "refsearch" / "config.py").read_text(encoding="utf-8")
        self.assertNotIn("ROOT.parents", cfg_src)
        self.assertFalse(config.VIDEO_INSIGHT_API_V1)

        vids = [{"platform": "YouTube", "url": "https://www.youtube.com/watch?v=AbCdEfGh123",
                 "title": "测试片", "channel": "Ch", "duration": 25, "score": 8.5, "vtype": "tvc", "is_ad": True,
                 "reference": "参考", "reason": "匹配", "published": "2026-01-01", "views": 100, "thumbnail": ""}]
        _make_run_fixture(self.runs, "20261130-200001", copy.deepcopy(vids), client_name="")
        _make_run_fixture(self.runs, "20261130-200002", copy.deepcopy(vids), client_name="tenantA")

        ins_norm = insight.normalize_insight(_mock_gemini_raw(), modality="youtube_url", duration_s=25.0)
        insight._save_run_insights_atomic("20261130-200001", {"https://www.youtube.com/watch?v=AbCdEfGh123": ins_norm}, {"verified_count": 1})
        insight._save_run_insights_atomic("20261130-200002", {"https://www.youtube.com/watch?v=AbCdEfGh123": ins_norm}, {"verified_count": 1})

        with mock.patch.dict(os.environ, {"API_KEYS": "tenantA:key_tenant_a", "APP_PASSWORD": ""}), \
             mock.patch.object(config, "VIDEO_INSIGHT_TRIAL_TOKEN", "trial_secret_2026"):
            client = TestClient(server.app)
            # 1) 默认 shadow 未带试用 Cookie：剥离 video_insights，拒绝未授权 POST /insights（不可仅凭 ?insight=1 绕过）
            r_web = client.get("/api/runs/20261130-200001")
            self.assertEqual(r_web.status_code, 200)
            self.assertFalse(r_web.json()["insight_ui_enabled"])
            self.assertTrue(r_web.json()["insight_trial_available"])
            self.assertNotIn("video_insights", r_web.json())
            self.assertNotIn("insight_summary", r_web.json())
            self.assertEqual(client.post("/api/runs/20261130-200001/insights", json={}).status_code, 403)

            r_api = client.get("/api/v1/runs/20261130-200002", headers={"X-API-Key": "key_tenant_a"})
            self.assertEqual(r_api.status_code, 200)
            self.assertIsNone(r_api.json()["dimensions"][0]["videos"][0]["insight"])

            # 2) 错误试用口令被拒（403），正确试用口令签发 HttpOnly Cookie 后解锁读取与受控触发
            self.assertEqual(client.post("/api/insight-trial", json={"token": "wrong_tok"}).status_code, 403)
            r_unlock = client.post("/api/insight-trial", json={"token": "trial_secret_2026"})
            self.assertEqual(r_unlock.status_code, 200)
            r_web_authed = client.get("/api/runs/20261130-200001")
            self.assertTrue(r_web_authed.json()["insight_ui_enabled"])
            self.assertIn("video_insights", r_web_authed.json())

            # Web 端即便已获内部试用授权，仍严禁越权触发外部 API 租户检索的核验任务
            self.assertEqual(client.post("/api/runs/20261130-200002/insights", json={}).status_code, 404)

            # 手动触发请求传入超大 budget_usd=5.0 / max_items=50 时，被硬封顶在服务端单轮配置上限内
            captured = {}

            def fake_enqueue(rid, **kw):
                captured.update(kw)
                return "job_mock_1"

            with mock.patch.object(insight, "enqueue_run_insights", side_effect=fake_enqueue):
                r_trig = client.post("/api/runs/20261130-200001/insights", json={"budget_usd": 5.0, "max_items": 50})
                self.assertEqual(r_trig.status_code, 200)
            self.assertEqual(captured["budget_usd"], config.VIDEO_INSIGHT_RUN_BUDGET_USD)
            self.assertEqual(captured["max_items"], config.VIDEO_INSIGHT_MAX_PER_RUN)

            # 3) 轮换服务端试用口令后，旧 Cookie 立即失效；退出试用也可主动注销
            with mock.patch.object(config, "VIDEO_INSIGHT_TRIAL_TOKEN", "rotated_secret_999"):
                r_rotated = client.get("/api/runs/20261130-200001")
                self.assertFalse(r_rotated.json()["insight_ui_enabled"])
                self.assertNotIn("video_insights", r_rotated.json())

            # 4) VIDEO_INSIGHT_MODE='off' 紧急总开关锁死：即使持有有效试用 Cookie 也剥离报文并以 503 拒绝手动触发与后台入队
            with mock.patch.object(config, "VIDEO_INSIGHT_MODE", "off"):
                r_off_get = client.get("/api/runs/20261130-200001")
                self.assertFalse(r_off_get.json()["insight_ui_enabled"])
                self.assertNotIn("video_insights", r_off_get.json())
                self.assertEqual(client.post("/api/runs/20261130-200001/insights", json={}).status_code, 503)
                self.assertIsNone(insight.enqueue_run_insights("20261130-200001"))

            # 5) 切换 assist 模式：Web 与 API v1 受控返回辅助信息
            client.delete("/api/insight-trial")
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

        # 校验前端增量挂载函数存在且不再通过 URL 参数绕过服务端授权，并执行 node --check 语法校验
        idx_html = (ROOT / "web" / "index.html").read_text(encoding="utf-8")
        self.assertIn("syncCurrentInsights", idx_html)
        self.assertNotIn('|| new URLSearchParams(location.search).get("insight") === "1"', idx_html)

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

    def test_fallback_cover_only_accumulates_billed_primary_cost_and_respects_budget_cap(self):
        """验证主调用计费失败后降级至 cover_only 时的累计记账、双败保底记账、降级前预算护栏与后处理异常记账。"""
        from PIL import Image

        thumb_fp = self.runs / "_fake_thumb.webp"
        Image.new("RGB", (64, 36), (30, 90, 200)).save(thumb_fp, format="WEBP")

        # 1) 主调用(youtube_url)解析失败但已计费 $0.045 -> 降级 cover_only 成功计费 $0.0012：累计入账 $0.0462
        seq_ok = [
            {
                "ok": False, "status": 200, "latency_ms": 1100, "attempts": 1,
                "prompt_tokens": 52000, "output_tokens": 900, "thoughts_tokens": 128,
                "cost_usd": 0.045, "data": None, "error": "json_decode_error: truncated; finish=MAX_TOKENS",
            },
            {
                "ok": True, "status": 200, "latency_ms": 340, "attempts": 1,
                "prompt_tokens": 620, "output_tokens": 210, "thoughts_tokens": 64,
                "cost_usd": 0.0012, "data": _mock_gemini_raw(), "error": None,
            },
        ]
        with mock.patch.object(insight.images, "remote_thumb", return_value=thumb_fp), \
             mock.patch.object(insight, "call_gemini_json", side_effect=lambda *a, **k: seq_ok.pop(0)):
            ins1 = insight.analyze_video_candidate(
                {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=FbSuccess01",
                 "title": "降级成功片", "duration": 30, "thumbnail": "https://img.example.com/1.jpg"},
                run_id="run_fb_1", run_cap=0.12, day_cap=5.0,
            )
        self.assertEqual(ins1["evidence_level"], "cover_only")
        self.assertAlmostEqual(stats.insight_spent_for_run("run_fb_1"), 0.0462, places=6)
        with stats._conn() as c:
            ev1 = dict(c.execute("SELECT * FROM video_insight_events WHERE run_id = 'run_fb_1'").fetchone())
        self.assertEqual(ev1["status"], "api_ok")
        self.assertEqual(ev1["modality"], "cover_only")
        self.assertAlmostEqual(ev1["cost_usd"], 0.0462, places=6)
        self.assertEqual(ev1["prompt_tokens"], 52620)
        self.assertEqual(ev1["output_tokens"], 1110)
        self.assertEqual(ev1["thoughts_tokens"], 192)
        self.assertEqual(ev1["infer_ms"], 1440)

        # 2) 主调用已计费 $0.038 -> 降级 cover_only 网络失败($0.0)：不得被覆盖清零，error 事件仍入账 $0.038
        seq_fail = [
            {
                "ok": False, "status": 200, "latency_ms": 950, "attempts": 1,
                "prompt_tokens": 44000, "output_tokens": 700, "thoughts_tokens": 120,
                "cost_usd": 0.038, "data": None, "error": "json_decode_error: bad json",
            },
            {
                "ok": False, "status": 502, "latency_ms": 120, "attempts": 2,
                "prompt_tokens": 0, "output_tokens": 0, "thoughts_tokens": 0,
                "cost_usd": 0.0, "data": None, "error": "HTTP 502: bad gateway",
            },
        ]
        with mock.patch.object(insight.images, "remote_thumb", return_value=thumb_fp), \
             mock.patch.object(insight, "call_gemini_json", side_effect=lambda *a, **k: seq_fail.pop(0)):
            ins2 = insight.analyze_video_candidate(
                {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=FbBothFail2",
                 "title": "双败保底片", "duration": 30, "thumbnail": "https://img.example.com/2.jpg"},
                run_id="run_fb_2", run_cap=0.12, day_cap=5.0,
            )
        self.assertEqual(ins2["evidence_level"], "metadata_unwatched")
        self.assertAlmostEqual(stats.insight_spent_for_run("run_fb_2"), 0.038, places=6)
        with stats._conn() as c:
            ev2 = dict(c.execute("SELECT * FROM video_insight_events WHERE run_id = 'run_fb_2'").fetchone())
        self.assertEqual(ev2["status"], "error")
        self.assertAlmostEqual(ev2["cost_usd"], 0.038, places=6)
        self.assertEqual(ev2["prompt_tokens"], 44000)
        self.assertEqual(ev2["infer_ms"], 1070)

        # 3) 主调用已计费 $0.080 且 run_cap=$0.082（剩余不足降级预估 $0.0055）：阻断二次降级调用，并如实记账 $0.080
        fb_calls = []

        def primary_near_cap(*a, **k):
            fb_calls.append(1)
            return {
                "ok": False, "status": 200, "latency_ms": 1200, "attempts": 1,
                "prompt_tokens": 95000, "output_tokens": 1500, "thoughts_tokens": 128,
                "cost_usd": 0.08, "data": None, "error": "json_decode_error: max_tokens",
            }

        with mock.patch.object(insight.images, "remote_thumb", return_value=thumb_fp), \
             mock.patch.object(insight, "call_gemini_json", side_effect=primary_near_cap):
            ins3 = insight.analyze_video_candidate(
                {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=FbCapBlock3",
                 "title": "预算临界片", "duration": 20, "thumbnail": "https://img.example.com/3.jpg"},
                run_id="run_fb_3", run_cap=0.082, day_cap=5.0,
            )
        self.assertEqual(len(fb_calls), 1, "剩余预算不足以覆盖降级调用时不应再发第二次付费请求")
        self.assertEqual(ins3["evidence_level"], "metadata_unwatched")
        self.assertAlmostEqual(stats.insight_spent_for_run("run_fb_3"), 0.08, places=6)

        # 4) 调用成功并计费 $0.0115 后若归一化后处理抛异常，仍必须落账到 video_insight_events 并释放全部预留
        orig_norm = insight.normalize_insight

        def flaky_norm(raw, **kw):
            if raw is not None:
                raise RuntimeError("unexpected schema drift")
            return orig_norm(raw, **kw)

        with mock.patch.object(insight, "call_gemini_json", return_value={
            "ok": True, "status": 200, "latency_ms": 500, "attempts": 1,
            "prompt_tokens": 8000, "output_tokens": 400, "thoughts_tokens": 80,
            "cost_usd": 0.0115, "data": _mock_gemini_raw(), "error": None,
        }), mock.patch.object(insight, "normalize_insight", side_effect=flaky_norm):
            ins4 = insight.analyze_video_candidate(
                {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=PostErr0004",
                 "title": "后处理异常片", "duration": 20},
                run_id="run_fb_4", run_cap=0.12, day_cap=5.0,
            )
        self.assertEqual(ins4["fail_reason"], "postprocess_error:RuntimeError")
        self.assertAlmostEqual(stats.insight_spent_for_run("run_fb_4"), 0.0115, places=6)
        with stats._conn() as c:
            leftover = c.execute("SELECT COUNT(*) FROM video_insight_reservations").fetchone()[0]
        self.assertEqual(leftover, 0)

    def test_atomic_extra_reservation_settlement_and_usage_contract(self):
        """验证多张预留票据与落账事件同事务原子核销（消除并发双计误拒）、零金额空预留跳过及确定性计费契约。"""
        import inspect
        from PIL import Image

        thumb_fp = self.runs / "_fake_thumb_atomic.webp"
        Image.new("RGB", (64, 36), (40, 100, 180)).save(thumb_fp, format="WEBP")

        # 1) 复现并验证独立验收阻断项 2a：
        # run_cap=$0.095，候选 1(30s) 首笔预留 $0.009，主调用耗资 $0.045 -> 扩展预留 $0.0415 -> 降级耗资 $0.0012（总实耗 $0.0462，余 $0.0488）。
        # 在 log_insight_event 刚提交但 finally 尚未执行的窗口内，两个预留槽位必须已同事务清空，并发申请 $0.015 绝不被双计误拒。
        seq_atomic = [
            {
                "ok": False, "status": 200, "latency_ms": 900, "attempts": 1,
                "prompt_tokens": 52000, "output_tokens": 900, "thoughts_tokens": 128,
                "cost_usd": 0.045, "data": None, "error": "json_decode_error: truncated",
            },
            {
                "ok": True, "status": 200, "latency_ms": 300, "attempts": 1,
                "prompt_tokens": 620, "output_tokens": 210, "thoughts_tokens": 64,
                "cost_usd": 0.0012, "data": _mock_gemini_raw(), "error": None,
            },
        ]
        orig_log = stats.log_insight_event
        window_checks = []

        def probe_window_log(ev, **kw):
            orig_log(ev, **kw)
            with stats._conn() as c:
                rem_rows = c.execute(
                    "SELECT COUNT(*) FROM video_insight_reservations WHERE run_id = 'run_atomic_1'"
                ).fetchone()[0]
            ok_c, reason_c, tok_c = stats.reserve_insight_budget("run_atomic_1", 0.015, 0.095, 5.0)
            if tok_c:
                stats.release_insight_budget(tok_c)
            window_checks.append((rem_rows, ok_c, reason_c))

        with mock.patch.object(insight.images, "remote_thumb", return_value=thumb_fp), \
             mock.patch.object(insight, "call_gemini_json", side_effect=lambda *a, **k: seq_atomic.pop(0)), \
             mock.patch.object(stats, "log_insight_event", side_effect=probe_window_log):
            ins_a = insight.analyze_video_candidate(
                {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=AtomicWin01",
                 "title": "原子核销验证片", "duration": 30, "thumbnail": "https://img.example.com/a1.jpg"},
                run_id="run_atomic_1", run_cap=0.095, day_cap=5.0,
            )
        self.assertEqual(ins_a["evidence_level"], "cover_only")
        self.assertEqual(window_checks, [(0, True, "")], "log_insight_event 提交瞬间应已同事务核销全部预留票据，不得双计误拒")

        # 2) 复现并验证独立验收阻断项 2b：
        # 70s 短片首笔按秒预留 $0.021，主调用 HTTP 403 耗资 $0.0，降级仅需 $0.0055（extra_est <= 0）：不得发起 $0.0 冗余预留写锁。
        seq_no_extra = [
            {
                "ok": False, "status": 403, "latency_ms": 150, "attempts": 1,
                "prompt_tokens": 0, "output_tokens": 0, "thoughts_tokens": 0,
                "cost_usd": 0.0, "data": None, "error": "HTTP 403: forbidden",
            },
            {
                "ok": True, "status": 200, "latency_ms": 280, "attempts": 1,
                "prompt_tokens": 600, "output_tokens": 200, "thoughts_tokens": 50,
                "cost_usd": 0.0011, "data": _mock_gemini_raw(), "error": None,
            },
        ]
        orig_reserve = stats.reserve_insight_budget
        reserve_amounts = []

        def spy_reserve(rid, est_u, *a, **kw):
            reserve_amounts.append(round(float(est_u), 6))
            return orig_reserve(rid, est_u, *a, **kw)

        with mock.patch.object(insight.images, "remote_thumb", return_value=thumb_fp), \
             mock.patch.object(insight, "call_gemini_json", side_effect=lambda *a, **k: seq_no_extra.pop(0)), \
             mock.patch.object(stats, "reserve_insight_budget", side_effect=spy_reserve):
            ins_b = insight.analyze_video_candidate(
                {"platform": "YouTube", "url": "https://www.youtube.com/watch?v=NoZeroLock2",
                 "title": "零扩展免锁片", "duration": 70, "thumbnail": "https://img.example.com/a2.jpg"},
                run_id="run_atomic_2", run_cap=0.12, day_cap=5.0,
            )
        self.assertEqual(ins_b["evidence_level"], "cover_only")
        self.assertEqual(reserve_amounts, [0.021], "首笔预留已覆盖降级所需额度时不应再发起 $0.0 预算预留写库")
        self.assertAlmostEqual(stats.insight_spent_for_run("run_atomic_2"), 0.0011, places=6)

        # 3) 验证阻断项 1 已剥离猜测性汇率/积分参数，仅保留显式 cost_usd 优先 + Token 单价折算兜底 + 默认 off
        self.assertEqual(list(inspect.signature(insight.normalize_call_usage).parameters), ["resp"])
        u_direct = insight.normalize_call_usage({"ok": True, "latency_ms": 2100, "cost_usd": 0.0165})
        self.assertAlmostEqual(u_direct["cost_usd"], 0.0165, places=6)
        self.assertEqual(u_direct["prompt_tokens"], 0)

        u_tok = insight.normalize_call_usage(
            {"usageMetadata": {"promptTokenCount": 10000, "candidatesTokenCount": 400, "thoughtsTokenCount": 100}}
        )
        self.assertAlmostEqual(u_tok["cost_usd"], round(insight.compute_token_cost(10000, 400, 100), 6), places=6)

        with mock.patch.object(insight, "call_gemini_json", return_value={
            "ok": False, "latency_ms": 640, "prompt_tokens": 3200, "output_tokens": 500,
            "thoughts_tokens": 0, "cost_usd": 0.0043, "data": None, "error": "json_decode_error",
        }):
            m_err = insight.match_compact_fast(
                target_brand="B", target_product="P", target_category="C", competitors=[],
                fuzzy_brief="冷白微距", candidates=[{"id": "1", "url": "https://b23.tv/1", "compact_card": "c"}],
            )
        self.assertFalse(m_err["ok"])
        self.assertAlmostEqual(m_err["cost_usd"], 0.0043, places=6)
        self.assertEqual(m_err["prompt_tokens"], 3200)

        cfg_src = (ROOT / "refsearch" / "config.py").read_text(encoding="utf-8")
        self.assertIn('os.environ.get("VIDEO_INSIGHT_MODE") or "off"', cfg_src)


if __name__ == "__main__":
    unittest.main()
