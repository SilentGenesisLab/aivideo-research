"""Phase 2A 现有业务链路加固专项测试（先复现后修复）。

覆盖范围：
1. URL 匹配：find_videos 异构/短链/带追踪参数/历史非规范化 URL 匹配与去重，downloads 归并去重
2. 下载文件失效：过期清理或磁盘文件缺失后，load / list_runs / stats / downloader 缓存索引同步失效，不返回死链
3. result.json 并发与原子更新：并发 download_into 不丢记录，高频并发读写不出现半截 JSONDecodeError
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

os.environ.setdefault("RUNS_DIR", str(Path(tempfile.gettempdir()) / "aivideo-phase2a-tests"))

try:
    from fastapi.testclient import TestClient  # noqa: E402
    import api_v1  # noqa: E402
    import server  # noqa: E402
    HAS_FASTAPI = True
except ImportError:
    TestClient = None
    api_v1 = None
    server = None
    HAS_FASTAPI = False

from refsearch import config, downloader, pipeline, stats  # noqa: E402


def _make_run(run_id: str, videos: list[dict], downloads: list[dict] | None = None, client: str = "siteA") -> dict:
    return {
        "run_id": run_id,
        "created": "2026-11-25 12:00:00",
        "client": client,
        "image": None,
        "query": "气泡水",
        "query_type": "product",
        "brief": "夏日清爽气泡水TVC",
        "sources": ["youtube", "bilibili"],
        "analysis": {
            "product": {"brand": "元气森林", "name": "气泡水", "category": "饮料"},
            "dimensions": [{"key": "category", "name": "同品类", "what_to_learn": "镜头节奏",
                            "queries_zh": ["气泡水 广告"], "queries_en": ["sparkling water ad"]}],
        },
        "filters": {},
        "options": {"depth": "quick", "target_count": 10},
        "groups": [{
            "key": "category", "name": "同品类", "what_to_learn": "镜头节奏",
            "queries_zh": ["气泡水 广告"], "queries_en": ["sparkling water ad"],
            "videos": videos,
        }],
        "platform_links": [],
        "errors": [],
        "downloads": downloads or [],
        "stats": {"queries": 2, "raw": len(videos), "kept": len(videos), "seconds": 3.2},
    }


class TestStep1UrlMatchDownloadsAndConcurrency(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.run_root = Path(self.tmpdir.name)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.run_root)
        self.p_db = mock.patch.object(stats, "DB", self.run_root / "_stats.sqlite3")
        for p in (self.p_runs, self.p_db):
            p.start()
        stats._inited_db = None
        stats._index["sig"] = None

    def tearDown(self):
        for p in (self.p_db, self.p_runs):
            p.stop()
        stats._inited_db = None
        stats._index["sig"] = None
        self.tmpdir.cleanup()

    def test_find_videos_matches_canonical_variants_and_deduplicates(self):
        v_yt = {
            "platform": "YouTube", "id": "dQw4w9WgXcQ",
            "url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "title": "YT Ad", "channel": "Brand", "duration": 30, "views": 100,
            "thumbnail": "", "published": "", "score": 9, "is_ad": True, "vtype": "tvc",
            "reference": "开场", "reason": "ok",
        }
        # 模拟历史遗留未完全规范化的 URL
        v_bili_legacy = {
            "platform": "Bilibili", "id": "BV1Bu4y1q7Yy",
            "url": "https://www.bilibili.com/video/BV1Bu4y1q7Yy/?spm_id_from=333.337",
            "title": "Bili Ad", "channel": "UP", "duration": 45, "views": 200,
            "thumbnail": "", "published": "", "score": 8, "is_ad": True, "vtype": "tvc",
            "reference": "转场", "reason": "ok",
        }
        run = _make_run("20261125-120001", [v_yt, v_bili_legacy])

        # 传入短链、移动端链接、带参数链接及重复等价链接
        matched = pipeline.find_videos(run, [
            "https://youtu.be/dQw4w9WgXcQ?si=abc123",
            "https://www.youtube.com/watch?v=dQw4w9WgXcQ&utm_source=share",
            "https://m.bilibili.com/video/BV1Bu4y1q7Yy",
        ])
        self.assertEqual([v["id"] for v in matched], ["dQw4w9WgXcQ", "BV1Bu4y1q7Yy"])

    def test_stale_downloaded_file_invalidated_across_load_list_stats_and_prune(self):
        run_id = "20261125-120002"
        run_dir = self.run_root / run_id
        vid_dir = run_dir / "videos"
        vid_dir.mkdir(parents=True)
        mp4 = vid_dir / "YouTube_dQw4w9WgXcQ_YT_Ad.mp4"
        mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42fakevideo")

        url = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
        v_yt = {
            "platform": "YouTube", "id": "dQw4w9WgXcQ", "url": url,
            "title": "YT Ad", "channel": "Brand", "duration": 30, "views": 100,
            "thumbnail": "", "published": "", "score": 9, "is_ad": True, "vtype": "tvc",
            "reference": "开场", "reason": "ok",
        }
        dl_entry = {"url": url, "title": "YT Ad", "ok": True,
                    "file": f"videos/{mp4.name}", "size_mb": 0.01, "error": None}
        run = _make_run(run_id, [v_yt], downloads=[dl_entry])
        pipeline.save(run)
        downloader._remember(url, 720, mp4)

        # 1) 文件存在时：各消费方均识别为已下载
        self.assertIsNotNone(downloader.cached_path(url, 720))
        self.assertTrue(pipeline.load(run_id)["downloads"][0]["ok"])
        self.assertEqual(pipeline.list_runs()[0]["downloads"], 1)
        self.assertEqual(stats.search_videos(downloaded=True)["total"], 1)

        # 2) 模拟过期清理（将文件 mtime 拨回 10 天前并执行 prune_old_downloads(days=3)）
        old_time = time.time() - 10 * 86400
        os.utime(mp4, (old_time, old_time))
        removed = downloader.prune_old_downloads(days=3)
        self.assertEqual(removed, 1)
        self.assertFalse(mp4.exists())

        # 清理后：result.json 磁盘内容、pipeline.load、list_runs、stats 视频库、_downloads.json 索引均不得再报告 ok=True 或残留死链
        loaded = pipeline.load(run_id)
        self.assertFalse(loaded["downloads"][0]["ok"])
        self.assertIsNone(loaded["downloads"][0]["file"])
        self.assertIn("过期", loaded["downloads"][0]["error"] or "")

        raw_disk = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
        self.assertFalse(raw_disk["downloads"][0]["ok"])

        self.assertEqual(pipeline.list_runs()[0]["downloads"], 0)
        self.assertEqual(stats.search_videos(downloaded=True)["total"], 0)
        self.assertEqual(stats.overview()["kpi"]["videos_downloaded"], 0)

        idx_file = self.run_root / "_downloads.json"
        if idx_file.exists():
            self.assertEqual(json.loads(idx_file.read_text(encoding="utf-8")), {})

        # 3) 即使文件被外部直接删除（未走 prune_old_downloads），读取侧也必须即时识别失效
        mp4.write_bytes(b"restored")
        run2 = _make_run(run_id, [v_yt], downloads=[dl_entry])
        pipeline.save(run2)
        self.assertTrue(pipeline.load(run_id)["downloads"][0]["ok"])
        self.assertEqual(stats.search_videos(downloaded=True)["total"], 1)

        mp4.unlink()  # 直接外部删除，不改 result.json
        loaded_after_rm = pipeline.load(run_id)
        self.assertFalse(loaded_after_rm["downloads"][0]["ok"])
        self.assertIsNone(loaded_after_rm["downloads"][0]["file"])
        self.assertEqual(pipeline.list_runs()[0]["downloads"], 0)
        self.assertEqual(stats.search_videos(downloaded=True)["total"], 0)

        if HAS_FASTAPI:
            out = api_v1.run_out(run2, "http://test/")
            dl_out = out["dimensions"][0]["videos"][0]["download"]
            self.assertFalse(dl_out["ok"])
            self.assertIsNone(dl_out["file_url"])

    def test_concurrent_download_into_merges_without_lost_updates_or_partial_json(self):
        run_id = "20261125-120003"
        run_dir = self.run_root / run_id
        run_dir.mkdir(parents=True)
        v1 = {"platform": "YouTube", "id": "aaaaaaaaaaa", "url": "https://www.youtube.com/watch?v=aaaaaaaaaaa",
              "title": "Ad A", "channel": "C", "duration": 15, "views": 10, "thumbnail": "", "published": "",
              "score": 9, "is_ad": True, "vtype": "tvc", "reference": "r", "reason": "ok"}
        v2 = {"platform": "Bilibili", "id": "BV1Bu4y1q7Yy", "url": "https://www.bilibili.com/video/BV1Bu4y1q7Yy",
              "title": "Ad B", "channel": "C", "duration": 20, "views": 20, "thumbnail": "", "published": "",
              "score": 8, "is_ad": True, "vtype": "tvc", "reference": "r", "reason": "ok"}
        base_run = _make_run(run_id, [v1, v2])
        pipeline.save(base_run)

        # 两个工作线程同时拿到下载前的旧快照（downloads=[]），并发进入 download_into
        snap_a = pipeline.load(run_id)
        snap_b = pipeline.load(run_id)
        both_started = threading.Barrier(2)
        read_errors: list[Exception] = []
        stop_reader = threading.Event()

        def fake_download(videos, out_dir, max_height=720, on_progress=None):
            out_dir.mkdir(parents=True, exist_ok=True)
            both_started.wait(timeout=3)
            out = []
            for v in videos:
                f = out_dir / f"{v['id']}.mp4"
                f.write_bytes(b"mp4data")
                time.sleep(0.03)
                out.append({"url": v["url"], "title": v["title"], "ok": True,
                            "file": str(f), "size_mb": 0.01, "error": None})
            return out

        def reader_loop():
            p = run_dir / "result.json"
            while not stop_reader.is_set():
                try:
                    data = json.loads(p.read_text(encoding="utf-8"))
                    assert "run_id" in data
                except Exception as e:
                    read_errors.append(e)
                    break

        reader = threading.Thread(target=reader_loop, daemon=True)
        reader.start()
        try:
            with mock.patch.object(pipeline, "download", side_effect=fake_download):
                t1 = threading.Thread(target=pipeline.download_into, args=(snap_a, [v1], 720))
                t2 = threading.Thread(target=pipeline.download_into, args=(snap_b, [v2], 720))
                t1.start()
                t2.start()
                t1.join(timeout=5)
                t2.join(timeout=5)
        finally:
            stop_reader.set()
            reader.join(timeout=2)

        self.assertEqual(read_errors, [], f"并发读取遇到了半截/损坏 JSON: {read_errors}")
        final = pipeline.load(run_id)
        dl_urls = {d["url"] for d in final["downloads"] if d["ok"]}
        self.assertEqual(dl_urls, {v1["url"], v2["url"]}, f"并发 download_into 发生写覆盖丢数据: {final['downloads']}")


class TestStep2WebTextSearchEntry(unittest.TestCase):
    def test_web_search_supports_text_mode_and_ui_entry(self):
        srv_src = (ROOT / "server.py").read_text(encoding="utf-8")
        html_src = (ROOT / "web/index.html").read_text(encoding="utf-8")
        # 后端 /api/search 支持可选 image + query + query_type
        self.assertIn("query: str = Form(", srv_src)
        self.assertIn("query_type: str = Form(", srv_src)
        # 前端提供图文切换、检索词输入框与 query_type 选择器
        self.assertIn('id="qtext"', html_src)
        self.assertIn('name="qtype"', html_src)
        self.assertIn('fd.append("query"', html_src)
        self.assertIn('fd.append("query_type"', html_src)

        # 验证文字检索（brand 与 product 双模式）落盘后 list_runs 与 run_query 行为一致
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            with mock.patch.object(config, "RUNS_DIR", td_p), \
                 mock.patch.object(stats, "DB", td_p / "_stats.sqlite3"):
                stats._inited_db = None
                r_brand = {**_make_run("20261125-130001", []), "query": "三顿半", "query_type": "brand", "image": None}
                r_prod = {**_make_run("20261125-130002", []), "query": "元气森林气泡水", "query_type": "product", "image": None}
                for r in (r_brand, r_prod):
                    (td_p / r["run_id"]).mkdir(parents=True)
                    pipeline.save(r)
                runs = pipeline.list_runs()
                self.assertEqual(len(runs), 2)
                self.assertEqual(runs[0]["query"], "元气森林气泡水")
                self.assertEqual(runs[0]["query_type"], "product")
                self.assertEqual(runs[0]["thumb"], "")
                self.assertEqual(pipeline.run_query("20261125-130001"), ("三顿半", "brand"))
                self.assertEqual(pipeline.run_query("20261125-130002"), ("元气森林气泡水", "product"))
                with self.assertRaises(FileNotFoundError):
                    pipeline.run_image("20261125-130001")

        if HAS_FASTAPI:
            with tempfile.TemporaryDirectory() as td:
                td_p = Path(td)
                with mock.patch.object(config, "RUNS_DIR", td_p), \
                     mock.patch.object(server, "UPLOADS", td_p / "_uploads"), \
                     mock.patch.object(server.auth, "enabled", return_value=False):
                    client = TestClient(server.app)
                    captured = []
                    with mock.patch.object(server, "_search_job", side_effect=lambda s: (captured.append(s), "j1")[1]):
                        # 1) 纯文字检索（品牌模式）
                        r_txt = client.post("/api/search", data={
                            "query": "  三顿半  ", "query_type": "brand", "brief": "冷萃咖啡TVC",
                            "platforms": "bilibili,youtube", "depth": "quick",
                        })
                        self.assertEqual(r_txt.status_code, 200)
                        self.assertIsNone(captured[-1]["image"])
                        self.assertEqual(captured[-1]["query"], ["三顿半", "brand"])
                        self.assertFalse(captured[-1]["cleanup"])

                        # 2) 纯图片检索仍然正常
                        r_img = client.post("/api/search",
                                            files={"image": ("p.jpg", b"\xff\xd8\xff\xe0img", "image/jpeg")},
                                            data={"brief": "气泡水"})
                        self.assertEqual(r_img.status_code, 200)
                        self.assertIsNotNone(captured[-1]["image"])
                        self.assertIsNone(captured[-1].get("query"))

                        # 3) 图文都不传 -> 400；图文同传 -> 400；非法 query_type -> 400
                        self.assertEqual(client.post("/api/search", data={"brief": "空"}).status_code, 400)
                        self.assertEqual(client.post(
                            "/api/search",
                            files={"image": ("p.jpg", b"\xff\xd8\xff\xe0img", "image/jpeg")},
                            data={"query": "三顿半"},
                        ).status_code, 400)
                        self.assertEqual(client.post(
                            "/api/search",
                            data={"query": "三顿半", "query_type": "invalid"},
                        ).status_code, 400)


class TestStep3SearchFailureLogging(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.run_root = Path(self.tmpdir.name)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.run_root)
        self.p_db = mock.patch.object(stats, "DB", self.run_root / "_stats.sqlite3")
        for p in (self.p_runs, self.p_db):
            p.start()
        stats._inited_db = None

    def tearDown(self):
        for p in (self.p_db, self.p_runs):
            p.stop()
        stats._inited_db = None
        self.tmpdir.cleanup()

    def test_failed_run_search_logs_error_row_and_health_metrics(self):
        from refsearch.llm import LLMError

        # 0) 图文均为空的参数校验在创建目录前拦截，不留空目录也不写统计库
        with self.assertRaises(ValueError):
            pipeline.run_search(None, query="   ")
        self.assertEqual(list(self.run_root.iterdir()), [])

        # 1) 拆词阶段失败（如 LLM Key 缺失或上游 502）：必须抛回原异常，同时落库 status='error' 与错误信息
        with mock.patch.object(pipeline, "analyze_text", side_effect=LLMError("DeepSeek 502 Bad Gateway")):
            with self.assertRaises(LLMError):
                pipeline.run_search(
                    None, query="三顿半", query_type="brand",
                    platforms=("bilibili", "youtube"), depth="quick", target_count=20,
                    extra={"client": "siteA"},
                )

        # 中间态 partial.json 必须被清理，不留僵尸文件
        self.assertEqual(list(self.run_root.glob("*/partial.json")), [])

        health = stats.video_search_health(days=7)
        self.assertEqual(health["summary"]["runs"], 1)
        self.assertEqual(health["summary"]["ok_runs"], 0)
        self.assertEqual(health["summary"]["failed_runs"], 1)
        self.assertEqual(health["summary"]["success_rate"], 0.0)
        self.assertEqual(len(health["recent_errors"]), 1)
        err_rec = health["recent_errors"][0]
        self.assertEqual(err_rec["client"], "siteA")
        self.assertEqual(err_rec["mode"], "brand")
        self.assertEqual(err_rec["query"], "三顿半")
        self.assertIn("502 Bad Gateway", err_rec["error"])

        # 2) eval_run=True 的评测失败仍然严格隔离，不污染线上统计库
        with mock.patch.object(pipeline, "analyze_text", side_effect=LLMError("eval fail")):
            with self.assertRaises(LLMError):
                pipeline.run_search(None, query="Nike", query_type="brand", extra={"eval_run": True})
        self.assertEqual(stats.video_search_health(days=7)["summary"]["runs"], 1)

        # 3) 再跑一次成功检索，验证成功率与阶段耗时均值只按成功任务统计、不被失败 0ms 稀释
        fake_analysis = {
            "product": {"brand": "三顿半", "name": "冷萃咖啡", "category": "咖啡"},
            "dimensions": [{"key": "brand", "name": "品牌", "what_to_learn": "x",
                            "queries_zh": ["三顿半 广告"], "queries_en": []}],
        }
        fake_searchers = {**pipeline.SEARCHERS, "bilibili": (lambda q, l=6: [], ("zh",))}
        with mock.patch.object(pipeline, "analyze_text", return_value=fake_analysis), \
             mock.patch.object(pipeline, "SEARCHERS", fake_searchers):
            pipeline.run_search(None, query="三顿半", query_type="brand", platforms=("bilibili",), depth="quick")

        health2 = stats.video_search_health(days=7)
        self.assertEqual(health2["summary"]["runs"], 2)
        self.assertEqual(health2["summary"]["ok_runs"], 1)
        self.assertEqual(health2["summary"]["failed_runs"], 1)
        self.assertEqual(health2["summary"]["success_rate"], 0.5)

        # 4) 旧版 20 列 video_searches 表（无 status / error 列，历史行 status IS NULL）平滑迁移兼容
        legacy_db = self.run_root / "_legacy.sqlite3"
        import sqlite3
        with sqlite3.connect(legacy_db) as c:
            c.execute("""CREATE TABLE video_searches (
                ts REAL, day TEXT, run_id TEXT, client TEXT, mode TEXT, query TEXT,
                depth TEXT, target_count INTEGER, sources_count INTEGER,
                raw_count INTEGER, eligible_count INTEGER, kept_count INTEGER,
                error_count INTEGER, rank_fallback INTEGER,
                analyze_ms INTEGER, search_ms INTEGER, rank_ms INTEGER, total_ms INTEGER,
                region TEXT, languages TEXT)""")
            c.execute("INSERT INTO video_searches VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (time.time(), "2026-11-24", "legacy-1", "网页", "image", "旧记录", "standard", 50, 5,
                       30, 12, 10, 0, 0, 1200, 3400, 5600, 10200, "", ""))
        with mock.patch.object(stats, "DB", legacy_db):
            stats._inited_db = None
            mig_health = stats.video_search_health(days=7)
            self.assertEqual(mig_health["summary"]["runs"], 1)
            self.assertEqual(mig_health["summary"]["ok_runs"], 1)
            self.assertEqual(mig_health["summary"]["failed_runs"], 0)
            self.assertEqual(mig_health["summary"]["success_rate"], 1.0)


if __name__ == "__main__":
    unittest.main()
