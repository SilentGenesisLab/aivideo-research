"""内部灰度准入修复与 Phase 2B 最小业务反馈闭环离线回归测试。"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RUNS_DIR", str(Path(tempfile.gettempdir()) / "aivideo-phase2b-tests"))

from fastapi.testclient import TestClient  # noqa: E402
import server  # noqa: E402
from refsearch import analyze, config, filters, pipeline, rank, report, stats  # noqa: E402


def _sample_run(run_id: str, vids_per_dim: int = 2, eval_run: bool = False) -> dict:
    groups = []
    for dk, dname in (("product", "本品"), ("category", "同品类")):
        vids = []
        for i in range(vids_per_dim):
            vid = f"{dk}_{i}_{run_id[-4:]}"
            vids.append({
                "platform": "YouTube" if i == 0 else "Bilibili",
                "id": vid,
                "url": f"https://www.youtube.com/watch?v={vid:11s}"[:43] if i == 0 else f"https://www.bilibili.com/video/BV1{i}411c7mD",
                "title": f"{dname} 测试视频 {i}",
                "channel": "Official",
                "duration": 30,
                "views": 1200,
                "thumbnail": "",
                "description": "测试简介",
                "published": "2025-05-01",
                "score": 8,
                "rank_fallback": False,
                "is_ad": True,
                "vtype": "tvc",
                "vtype_name": "TVC 广告",
                "reference": "30秒官方产品片，画面细节需看片确认",
                "reason": "对口正片",
            })
        groups.append({"key": dk, "name": dname, "what_to_learn": "学卖点", "queries_zh": ["词"], "queries_en": ["ad"], "videos": vids})
    kept = sum(len(g["videos"]) for g in groups)
    out = {
        "run_id": run_id,
        "created": "2026-11-28 09:30:00",
        "image": None,
        "query": "徕芬高速吹风机",
        "query_type": "product",
        "brief": "15~60秒产品卖点广告",
        "sources": ["youtube", "bilibili"],
        "filters": filters.default_filters(),
        "options": {"depth": "quick", "target_count": 20, "min_score": 6, "max_duration": 60},
        "analysis": {
            "product": {"brand": "徕芬", "name": "徕芬高速吹风机", "category": "高速吹风机",
                        "selling_points": ["快干"], "target_audience": "白领", "tone": "科技", "competitors": ["戴森"]},
            "dimensions": [{k: g[k] for k in ("key", "name", "what_to_learn", "queries_zh", "queries_en")} for g in groups],
        },
        "groups": groups,
        "platform_links": [],
        "errors": [],
        "downloads": [],
        "stats": {
            "queries": 4, "raw": 10, "eligible": kept, "kept": kept, "target": 20,
            "rank_fallback": 0, "filtered": {},
            "stage_seconds": {"analyze": 3.0, "search": 5.0, "rank": 6.0},
            "by_source": {
                "youtube": {"source": "youtube", "tasks": 2, "ok_tasks": 2, "error_tasks": 0, "zero_tasks": 0,
                            "skipped_tasks": 0, "cache_hits": 0, "raw": 5, "kept": 2, "unique_kept": 2, "avg_ms": 400, "max_ms": 500},
                "bilibili": {"source": "bilibili", "tasks": 2, "ok_tasks": 2, "error_tasks": 0, "zero_tasks": 0,
                             "skipped_tasks": 0, "cache_hits": 0, "raw": 5, "kept": 2, "unique_kept": 2, "avg_ms": 350, "max_ms": 450},
            },
            "seconds": 14.0,
        },
    }
    if eval_run:
        out["eval_run"] = True
    return out


class TestGrayscaleReadinessAndEmptyDimGuard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.runs)
        self.p_db = mock.patch.object(stats, "DB", self.runs / "_stats.sqlite3")
        self.p_runs.start()
        self.p_db.start()
        stats._inited_db = None
        stats._index["sig"] = None

    def tearDown(self):
        self.p_db.stop()
        self.p_runs.stop()
        self.tmp.cleanup()

    def test_default_exclude_unified_across_entrypoints_without_breaking_legacy_normalize(self):
        """验证：新检索默认带齐 7 个排除词（网页/命令行/run_search/评测一致），但旧结果 normalize(None) 仍为空且调用方显式清空排除词被尊重。"""
        self.assertEqual(filters.normalize(None)["exclude"], [])
        self.assertEqual(filters.describe(filters.normalize(None)), "")
        df = filters.default_filters()
        self.assertEqual(tuple(df["exclude"]), filters.DEFAULT_EXCLUDE)
        self.assertIsNone(server._filters(""))
        self.assertEqual(server._filters('{"exclude": []}')["exclude"], [])

    def test_creative_queries_anchored_to_category_and_empty_dim_rescued_without_lowering_bar(self):
        """验证：
        1. analyze._clean_dims 自动为脱离品类的 emotion/structure 泛词补齐核心品类词（防止 quick 模式 structure 为 0）；
        2. pipeline 在创意维度初轮无达标结果时，仅通过余量回拨或同约束补召回补充 >=min_score 且符合硬时长的视频，绝不放行低分或超时长片。"""
        raw_laifen = {
            "product": {
                "brand": "徕芬（Laifen）", "name": "徕芬高速吹风机", "category": "个护小家电：高速吹风机",
                "competitors": ["戴森 Dyson", "追觅 Dreame"],
                "search_zh": "高速吹风机", "search_en": "high speed hair dryer",
            },
            "dimensions": [
                {"key": "product", "name": "本品", "what_to_learn": "x", "queries_zh": ["徕芬吹风机广告"], "queries_en": ["Laifen hair dryer ad"]},
                {"key": "emotion", "name": "情绪主题", "what_to_learn": "x", "queries_zh": ["护发仪式感广告"], "queries_en": ["hair care ritual ad"]},
                {"key": "structure", "name": "结构形式", "what_to_learn": "x", "queries_zh": ["卖点实拍产品片"], "queries_en": ["product feature fast cut ad"]},
            ],
        }
        cleaned = analyze._clean_dims(raw_laifen, n_queries=1, mode="product")
        em = next(d for d in cleaned["dimensions"] if d["key"] == "emotion")
        st = next(d for d in cleaned["dimensions"] if d["key"] == "structure")
        self.assertIn("吹风机", em["queries_zh"][0])
        self.assertIn("dryer", em["queries_en"][0].lower())
        self.assertIn("吹风机", st["queries_zh"][0])
        self.assertIn("dryer", st["queries_en"][0].lower())

        # 验证补召回严守 min_score=6 与 Brief 15~60s 硬约束：61s 官方片与 5 分低质片均不得混入空维度
        analysis = {
            "product": {"brand": "徕芬（Laifen）", "name": "徕芬高速吹风机", "category": "高速吹风机",
                        "selling_points": ["快干"], "tone": "科技", "competitors": ["戴森"],
                        "search_zh": "高速吹风机", "search_en": "high speed hair dryer"},
            "dimensions": [
                {"key": "product", "name": "本品", "what_to_learn": "x", "queries_zh": [], "queries_en": ["laifen q"]},
                {"key": "structure", "name": "结构形式", "what_to_learn": "x", "queries_zh": [], "queries_en": ["narrow empty q"]},
            ],
        }

        def fake_yt(q, limit=6):
            if q == "laifen q":
                return [{"platform": "YouTube", "id": "p1", "url": "https://www.youtube.com/watch?v=prod0000001",
                         "title": "Laifen Swift 30s Commercial", "channel": "Laifentech", "duration": 30, "views": 5000,
                         "thumbnail": "", "description": "", "published": ""}]
            if q == "narrow empty q":
                return []
            # 补召回返回：1 条 61s 超限片、1 条 5 分低分片、1 条 25s 达标片
            return [
                {"platform": "YouTube", "id": "over61", "url": "https://www.youtube.com/watch?v=over0000061",
                 "title": "Hair Dryer 61s Ad", "channel": "BrandA", "duration": 61, "views": 9000, "thumbnail": "", "description": "", "published": ""},
                {"platform": "YouTube", "id": "low5", "url": "https://www.youtube.com/watch?v=low00000005",
                 "title": "Low Score Dryer Clip", "channel": "UserB", "duration": 20, "views": 50, "thumbnail": "", "description": "", "published": ""},
                {"platform": "YouTube", "id": "good25", "url": "https://www.youtube.com/watch?v=good0000025",
                 "title": "Fast Cut Hair Dryer 25s Ad", "channel": "BrandC", "duration": 25, "views": 8000, "thumbnail": "", "description": "", "published": ""},
            ]

        def fake_rank(system, user, **kw):
            lines = user.split("下面是视频平台的搜索结果（只有元数据，你看不到画面）：\n")[1].split("\n\n请逐条评估")[0].splitlines()
            items = []
            for idx, line in enumerate(lines):
                sc = 5 if "Low Score" in line else 8
                items.append({"idx": idx, "score": sc, "is_ad": True, "type": "tvc", "reference": "合规参考", "reason": "ok"})
            return {"items": items}

        with mock.patch.object(pipeline, "analyze_text", return_value=analysis), \
             mock.patch.object(pipeline, "SEARCHERS", {**pipeline.SEARCHERS, "youtube": (fake_yt, ("en",))}), \
             mock.patch.object(rank, "chat_json", side_effect=fake_rank):
            res = pipeline.run_search(None, query="徕芬高速吹风机", query_type="product",
                                      brief="15~60秒产品卖点广告", platforms=("youtube",), depth="quick", target_count=10)

        g_map = {g["key"]: g["videos"] for g in res["groups"]}
        self.assertEqual(len(g_map["structure"]), 1, "空创意维度应通过同约束补召回填入达标候选")
        self.assertEqual(g_map["structure"][0]["url"], "https://www.youtube.com/watch?v=good0000025")
        all_urls = {v["url"] for g in res["groups"] for v in g["videos"]}
        self.assertNotIn("https://www.youtube.com/watch?v=over0000061", all_urls, "61s 超限片不得因补填维度而放宽时长硬约束")
        self.assertNotIn("https://www.youtube.com/watch?v=low00000005", all_urls, "低于 min_score=6 的条目不得因补填维度而放水")


class TestFeedbackClosedLoopAndDashboard(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.runs)
        self.p_db = mock.patch.object(stats, "DB", self.runs / "_stats.sqlite3")
        self.p_pw = mock.patch.object(server, "APP_PASSWORD", "")
        self.p_runs.start()
        self.p_db.start()
        self.p_pw.start()
        stats._inited_db = None
        stats._index["sig"] = None
        self.client = TestClient(server.app)

    def tearDown(self):
        self.p_pw.stop()
        self.p_db.stop()
        self.p_runs.stop()
        self.tmp.cleanup()

    def test_deduplicated_funnel_dwell_vs_played_separation_and_dashboard_endpoints(self):
        """验证：
        1. 预览时长严格区分窗口可见停留时长(dwell_ms)与真实播放时长(played_ms)：iframe 伪传 played_ms 必须被置空忽略；
        2. 同一视频多次预览、全选后取消勾选、自动下载、评测运行(eval_run)均不污染漏斗分子；
        3. 检索页、数据看板与 Markdown 报告均包含灰度“候选池，需人工看片”显著提示。"""
        r1 = _sample_run("20261128-090001", vids_per_dim=2, eval_run=False)  # kept = 4
        r2 = _sample_run("20261128-090002", vids_per_dim=3, eval_run=False)  # kept = 6
        r_eval = _sample_run("20261128-090003", vids_per_dim=2, eval_run=True)

        for r in (r1, r2, r_eval):
            (self.runs / r["run_id"]).mkdir(parents=True, exist_ok=True)
            pipeline.save(r)
            stats.log_video_search(r)

        u1 = r1["groups"][0]["videos"][0]["url"]
        u2 = r1["groups"][0]["videos"][1]["url"]
        u3 = r1["groups"][1]["videos"][0]["url"]
        u_eval = r_eval["groups"][0]["videos"][0]["url"]

        # 1) eval_run 反馈必须被静默拒绝，不污染线上统计
        resp_ev = self.client.post("/api/feedback", json={"run_id": r_eval["run_id"], "url": u_eval, "event": "select"})
        self.assertEqual(resp_ev.status_code, 200)
        self.assertEqual(resp_ev.json()["recorded"], 0)

        # 2) u1 先以 iframe 预览（即使前端误传 played_ms=9000，后端也必须丢弃 played_ms），再以 local <video> 真实播放 14s
        self.client.post("/api/feedback", json={
            "run_id": r1["run_id"], "url": u1, "event": "preview",
            "play_mode": "iframe", "dwell_ms": 10000, "played_ms": 9000,
        })
        self.client.post("/api/feedback", json={
            "run_id": r1["run_id"], "url": u1, "event": "preview",
            "play_mode": "local", "dwell_ms": 20000, "played_ms": 14000,
        })

        # 3) 选片去重：勾选 u1 + u2，随后手动取消 u2（误触取消不应计入净选片）
        self.client.post("/api/feedback", json={"run_id": r1["run_id"], "urls": [u1, u2], "event": "select"})
        self.client.post("/api/feedback", json={"run_id": r1["run_id"], "url": u2, "event": "unselect"})

        # 4) 手动下载 u1（带非规范短链/追踪参数同样命中），并模拟落盘成功；同时模拟 u3 自动下载(auto=True)不计入手动选片/下载
        with mock.patch.object(server, "_download_job", return_value="job_dl_1"):
            dl_resp = self.client.post("/api/download", json={"run_id": r1["run_id"], "urls": [u1 + "&feature=share"]})
        self.assertEqual(dl_resp.status_code, 200)
        stats.log_download_results(r1["run_id"], [{"url": u1, "ok": True}])
        stats.log_download_results(r1["run_id"], [{"url": u3, "ok": True}])

        # 5) 人工正负向质量反馈（重复点击 u2 错配只算 1 条）
        self.client.post("/api/feedback", json={"run_id": r1["run_id"], "url": u1, "event": "rate", "rating": 1})
        self.client.post("/api/feedback", json={"run_id": r1["run_id"], "url": u2, "event": "rate", "rating": -1, "reason_tag": "mismatch"})
        self.client.post("/api/feedback", json={"run_id": r1["run_id"], "url": u2, "event": "rate", "rating": -1, "reason_tag": "watermark_lowq"})

        # 6) 核验 /api/admin/source-health 漏斗、时长双口径与反馈汇总
        health = self.client.get("/api/admin/source-health?days=7").json()
        self.assertEqual(health["summary"]["ok_runs"], 2)
        fb = health["feedback"]
        sf, itf, pb, rt = fb["session_funnel"], fb["item_funnel"], fb["playback"], fb["ratings"]

        # 分母：2 次有效检索，合计 4 + 6 = 10 条保留视频
        self.assertEqual(sf["ok_runs"], 2)
        self.assertEqual(sf["preview_runs"], 1)
        self.assertEqual(sf["select_runs"], 1)
        self.assertEqual(sf["download_runs"], 1)
        self.assertEqual(sf["download_ok_runs"], 1)
        self.assertEqual(sf["select_rate"], 0.5)

        self.assertEqual(itf["kept_items"], 10)
        self.assertEqual(itf["preview_items"], 1, "同一视频多次预览只计 1 条去重预览")
        self.assertEqual(itf["select_items"], 1, "取消勾选的 u2 与自动下载的 u3 均不得计入净选片")
        self.assertEqual(itf["download_items"], 1)
        self.assertEqual(itf["download_ok_items"], 1)

        # 窗口停留 vs 真实播放时长严格分离
        self.assertEqual(pb["preview_events"], 2)
        self.assertEqual(pb["dwell_events"], 2)
        self.assertEqual(pb["avg_dwell_ms"], 15000)
        self.assertEqual(pb["played_events"], 1, "iframe 预览不得计入真实播放时长样本")
        self.assertEqual(pb["unmeasured_play_events"], 1)
        self.assertEqual(pb["avg_played_ms"], 14000)

        # 人工打标恢复与去重计数
        self.assertEqual(rt["positive"], 1)
        self.assertEqual(rt["negative"], 1)
        self.assertEqual(rt["recent_negative"][0]["reason_tag"], "watermark_lowq")
        detail = self.client.get(f"/api/runs/{r1['run_id']}").json()
        self.assertEqual(detail["user_feedback"][u1]["rating"], 1)
        self.assertEqual(detail["user_feedback"][u2]["rating"], -1)

        # 7) 检查前端页面与 Markdown 报告的候选池人工核验提示
        idx_html = self.client.get("/").text
        dash_html = self.client.get("/dashboard").text
        md_text = (self.runs / r1["run_id"] / "report.md").read_text(encoding="utf-8")
        self.assertIn("候选池", idx_html)
        self.assertIn("看片", idx_html)
        self.assertIn("候选池", dash_html)
        self.assertIn("实际播放时长", dash_html)
        self.assertIn("候选池提示", md_text)


if __name__ == "__main__":
    unittest.main()
