"""Phase 1 搜索基建加固专项离线单元测试（无需网络与外部 API Key）。

运行方式：
  RUNS_DIR=/tmp/aivideo-test-runs python3 tests/test_phase1_foundation.py -v
"""
import ast
import io
import json
import os
import py_compile
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

# 必须在导入 refsearch 之前确保 RUNS_DIR 指向可写目录
os.environ.setdefault("RUNS_DIR", str(Path(tempfile.gettempdir()) / "aivideo-phase1-tests"))

import requests  # noqa: E402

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

import cli  # noqa: E402
from refsearch import config, llm, pipeline, rank, report, resolve, searchers, stats  # noqa: E402
from tools import eval_search, probe_sources  # noqa: E402


def _fake_analysis(dims=None):
    return {
        "product": {
            "brand": "TestBrand", "name": "Sparkling Water", "category": "气泡水",
            "appearance": "透明瓶", "selling_points": ["零糖"], "target_audience": "年轻白领",
            "tone": "清爽", "competitors": ["Perrier"], "search_zh": "气泡水", "search_en": "sparkling water",
        },
        "dimensions": dims or [
            {"key": "category", "name": "同品类", "what_to_learn": "学镜头",
             "queries_zh": ["气泡水 广告"], "queries_en": ["sparkling water ad"]},
            {"key": "competitor", "name": "竞品", "what_to_learn": "学竞品",
             "queries_zh": ["巴黎水 广告"], "queries_en": ["perrier ad"]},
        ],
    }


def _vid(platform, vid, title, url=None, duration=30, views=1000, channel="Official"):
    return {
        "platform": platform, "id": vid,
        "url": url or f"https://www.youtube.com/watch?v={vid}",
        "title": title, "channel": channel, "duration": duration,
        "views": views, "thumbnail": "https://img.example/t.jpg",
        "description": "brand commercial", "published": "2026-01-01",
    }


class TestConfigAndLLM(unittest.TestCase):
    def test_env_int_fallback_and_clamping(self):
        with mock.patch.dict(os.environ, {"TEST_BAD_INT": "not-a-num", "TEST_LOW_INT": "0", "TEST_HI_INT": "999"}):
            self.assertEqual(config._env_int("TEST_BAD_INT", 8, lo=1, hi=64), 8)
            self.assertEqual(config._env_int("TEST_LOW_INT", 8, lo=1, hi=64), 1)
            self.assertEqual(config._env_int("TEST_HI_INT", 8, lo=1, hi=64), 64)

    def test_llm_two_tier_semaphore_and_sleep_outside_slot(self):
        orig_n = config.LLM_MAX_CONCURRENCY
        llm.configure_concurrency(4)  # total=4, rank=2, reserved_for_default=2
        active_total = 0
        max_total = 0
        active_rank = 0
        max_rank = 0
        lock = threading.Lock()
        rank_entered = threading.Event()
        release_rank = threading.Event()
        default_done_while_rank_held = threading.Event()

        class FakeResp:
            status_code = 200
            text = ""
            def json(self):
                return {"choices": [{"message": {"content": '{"ok": true}'}}]}

        def fake_post(url, headers=None, json=None, timeout=None):
            nonlocal active_total, max_total, active_rank, max_rank
            self.assertEqual(timeout, (10, 180))
            is_rank = json["messages"][1]["content"] == "rank"
            with lock:
                active_total += 1
                max_total = max(max_total, active_total)
                if is_rank:
                    active_rank += 1
                    max_rank = max(max_rank, active_rank)
                    if active_rank == 2:
                        rank_entered.set()
            if is_rank:
                release_rank.wait(timeout=3)
            else:
                time.sleep(0.03)
            with lock:
                active_total -= 1
                if is_rank:
                    active_rank -= 1
            return FakeResp()

        try:
            with mock.patch.object(config, "DEEPSEEK_API_KEY", "sk-test"), \
                 mock.patch.object(llm.requests, "post", side_effect=fake_post):
                rank_threads = [
                    threading.Thread(target=llm.chat_json, args=("sys", "rank"), kwargs={"pool": "rank"})
                    for _ in range(6)
                ]
                for t in rank_threads:
                    t.start()
                self.assertTrue(rank_entered.wait(timeout=2), "rank pool should saturate its 2 slots")
                # Even while all rank slots are saturated, default (analyze) MUST proceed immediately!
                t_def = threading.Thread(
                    target=lambda: (llm.chat_json("sys", "analyze", pool="default"), default_done_while_rank_held.set())
                )
                t_def.start()
                self.assertTrue(default_done_while_rank_held.wait(timeout=1.5),
                                "default/analyze slot must not be blocked by saturated rank batches")
                t_def.join(timeout=2)
                release_rank.set()
                for t in rank_threads:
                    t.join(timeout=3)
            self.assertLessEqual(max_total, 4)
            self.assertLessEqual(max_rank, 2)
        finally:
            llm.configure_concurrency(orig_n)

    def test_llm_retry_sleep_does_not_hold_slot(self):
        orig_n = config.LLM_MAX_CONCURRENCY
        llm.configure_concurrency(1)
        first_failed = threading.Event()
        second_succeeded_during_sleep = threading.Event()
        calls = {"n": 0}

        class Resp429:
            status_code = 429
            text = "rate limit"

        class Resp200:
            status_code = 200
            text = ""
            def json(self):
                return {"choices": [{"message": {"content": '{"v": 1}'}}]}

        def fake_post(url, headers=None, json=None, timeout=None):
            if json["messages"][1]["content"] == "retry_me":
                calls["n"] += 1
                return Resp429() if calls["n"] == 1 else Resp200()
            return Resp200()

        def fake_sleep(sec):
            first_failed.set()
            second_succeeded_during_sleep.wait(timeout=1.5)

        try:
            with mock.patch.object(config, "DEEPSEEK_API_KEY", "sk-test"), \
                 mock.patch.object(llm.requests, "post", side_effect=fake_post), \
                 mock.patch.object(llm.time, "sleep", side_effect=fake_sleep):
                t1 = threading.Thread(target=llm.chat_json, args=("s", "retry_me"))
                t1.start()
                self.assertTrue(first_failed.wait(timeout=1.5))
                res = llm.chat_json("s", "fast_other")
                self.assertEqual(res, {"v": 1})
                second_succeeded_during_sleep.set()
                t1.join(timeout=2)
        finally:
            llm.configure_concurrency(orig_n)


class TestBrowserSlotAndSearchers(unittest.TestCase):
    def test_browser_slot_busy_and_douyin_resolve_error(self):
        # 默认槽位数改成了 2；这里固定成 1 个来测「占满后繁忙」
        sem_patch = mock.patch.object(config, "BROWSER_SEM", threading.BoundedSemaphore(1))
        sem_patch.start()
        self.addCleanup(sem_patch.stop)
        held = threading.Event()
        release = threading.Event()

        def holder():
            with config.browser_slot(timeout=1):
                held.set()
                release.wait(timeout=3)

        t = threading.Thread(target=holder)
        t.start()
        self.assertTrue(held.wait(timeout=1))
        try:
            with self.assertRaises(config.BrowserBusyError):
                with config.browser_slot(timeout=0.05):
                    pass
            # _douyin converts BrowserBusyError into ResolveError
            with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tf:
                tf.write(".douyin.com\tTRUE\t/\tFALSE\t0\tsid\tx\n")
                ck_path = tf.name
            try:
                fake_pw = mock.MagicMock()
                with mock.patch.object(config, "DOUYIN_COOKIES_FILE", ck_path), \
                     mock.patch.object(resolve, "_DOUYIN_WAIT_TIMEOUT", 0.05), \
                     mock.patch.dict(sys.modules, {"playwright.sync_api": fake_pw}):
                    with self.assertRaises(resolve.ResolveError) as cm:
                        resolve._douyin("https://www.douyin.com/video/7151723653363797288")
                    self.assertIn("繁忙", str(cm.exception))
            finally:
                os.unlink(ck_path)
        finally:
            release.set()
            t.join(timeout=2)

    def test_youtube_ytdlp_uses_dynamic_proxy_for_youtube(self):
        captured = {}

        class FakeYDL:
            def __init__(self, opts):
                captured.update(opts)
            def __enter__(self):
                return self
            def __exit__(self, *a):
                return False
            def extract_info(self, q, download=False):
                return {"entries": [{"id": "dQw4w9WgXcQ", "title": "Test Ad", "duration": 30, "view_count": 500}]}

        fake_mod = mock.MagicMock(YoutubeDL=FakeYDL)
        with mock.patch.object(config, "PROXY_URL", ""), \
             mock.patch.object(config, "proxy_for", return_value="socks5h://127.0.0.1:9999") as pf_mock, \
             mock.patch.dict(sys.modules, {"yt_dlp": fake_mod}):
            out = searchers._youtube_ytdlp("coffee ad", 3)
        pf_mock.assert_called_with("youtube")
        self.assertEqual(captured.get("proxy"), "socks5h://127.0.0.1:9999")
        self.assertEqual(len(out), 1)

    def test_meta_scrape_closes_browser_and_raises_on_error(self):
        browser = mock.MagicMock()
        page = mock.MagicMock()
        page.goto.side_effect = RuntimeError("nav timeout")
        browser.new_context.return_value.new_page.return_value = page
        pw = mock.MagicMock()
        pw.chromium.launch.return_value = browser

        class FakeSyncPW:
            def __enter__(self):
                return pw
            def __exit__(self, *a):
                return False

        fake_mod = mock.MagicMock(sync_playwright=lambda: FakeSyncPW())
        with mock.patch.dict(sys.modules, {"playwright.sync_api": fake_mod}):
            with self.assertRaises(RuntimeError) as cm:
                searchers._meta_scrape("nike", 5, wait_timeout=1)
        self.assertIn("Meta 广告库抓取失败", str(cm.exception))
        browser.close.assert_called_once()

    def test_gads_cooldown_and_http_errors_raise(self):
        with mock.patch.dict(searchers._GADS_BLOCK, {"until": time.time() + 60}), \
             searchers.bypass_cache(True):
            with self.assertRaises(RuntimeError):
                searchers.search_gads("nike", 3)

        bad_resp = mock.MagicMock()
        bad_resp.raise_for_status.side_effect = requests.HTTPError("429 Too Many Requests")
        with mock.patch.object(searchers._bing_session, "get", return_value=bad_resp):
            with self.assertRaises(requests.HTTPError):
                searchers._bing_videos("cn.bing.com", "咖啡", 3)
        with mock.patch.object(searchers._direct, "get", return_value=bad_resp):
            for fn in (searchers.search_youku, searchers.search_acfun, searchers.search_dailymotion):
                with self.assertRaises(requests.HTTPError):
                    fn("coffee", 3)
        with mock.patch("refsearch.security.safe_get", return_value=("https://www.digitaling.com/search/projects", 429, {}, b"")), \
             mock.patch.object(searchers, "_polite_wait"):
            with self.assertRaises(requests.HTTPError):
                searchers.search_digitaling("coffee", 3)
            searchers._digitaling_blocked_until = 0.0

    def test_bing_site_preserves_first_suffix_results_when_second_fails(self):
        v1 = _vid("抖音", "7151723653363797288", "三顿半咖啡广告",
                  url="https://www.douyin.com/video/7151723653363797288")
        calls = {"n": 0}

        def fake_bing(host, q, limit, only=None):
            calls["n"] += 1
            if calls["n"] == 1:
                return [v1]
            raise requests.HTTPError("429 Too Many Requests")

        with mock.patch.object(searchers, "_bing_videos", side_effect=fake_bing):
            out = searchers._bing_site("三顿半 咖啡", 5, "douyin.com", ("抖音", "douyin"))
        self.assertEqual([v["url"] for v in out], [v1["url"]])

        # When ALL suffixes fail with 0 results, must raise
        with mock.patch.object(searchers, "_bing_videos", side_effect=requests.HTTPError("429")):
            with self.assertRaises(requests.HTTPError):
                searchers._bing_site("三顿半 咖啡", 5, "douyin.com", ("抖音", "douyin"))


class TestPipelineResilienceAndTelemetry(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.run_root = Path(self.tmpdir.name)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.run_root)
        self.p_db = mock.patch.object(stats, "DB", self.run_root / "_stats.sqlite3")
        self.p_yt_cache = mock.patch.object(searchers, "_YT_CACHE_DIR", self.run_root / "_yt_cache")
        self.p_gads_cache = mock.patch.object(searchers, "_GADS_CACHE_DIR", self.run_root / "_gads_cache")
        for p in (self.p_runs, self.p_db, self.p_yt_cache, self.p_gads_cache):
            p.start()
        stats._inited_db = None

    def tearDown(self):
        for p in (self.p_gads_cache, self.p_yt_cache, self.p_db, self.p_runs):
            p.stop()
        stats._inited_db = None
        self.tmpdir.cleanup()

    def test_fresh_bypass_cache_works_inside_worker_threads(self):
        # Pre-seed YouTube & Gads disk caches
        cached_yt = [_vid("YouTube", "aaaaaaaaaaa", "Cached YT Ad")]
        cached_gads = [_vid("Google广告透明度", "g1", "Cached Gads Ad", url="https://www.youtube.com/watch?v=bbbbbbbbbbb")]
        live_yt = [_vid("YouTube", "ccccccccccc", "Fresh YT Ad")]
        live_gads = [_vid("Google广告透明度", "g2", "Fresh Gads Ad", url="https://www.youtube.com/watch?v=ddddddddddd")]
        searchers._yt_cache_put("sparkling water ad", 6, cached_yt)
        searchers._gads_cache_put("sparkling water ad", 6, cached_gads)

        analysis = _fake_analysis([
            {"key": "category", "name": "同品类", "what_to_learn": "x",
             "queries_zh": [], "queries_en": ["sparkling water ad"]},
        ])

        def fake_rank(system, user, **kw):
            return {"items": [{"idx": 0, "score": 8, "is_ad": True, "type": "tvc", "reference": "ok", "reason": "ok"},
                              {"idx": 1, "score": 7, "is_ad": True, "type": "tvc", "reference": "ok", "reason": "ok"}]}

        with mock.patch.object(pipeline, "analyze_text", return_value=analysis), \
             mock.patch.object(config, "YOUTUBE_API_KEY", ""), \
             mock.patch.object(searchers, "_youtube_ytdlp", return_value=live_yt) as yt_live, \
             mock.patch.object(searchers, "_gads_advertiser", return_value=("A1", "Brand")) as gads_live, \
             mock.patch.object(searchers, "_gads_rpc", return_value={"1": [{"1": "A1", "2": "g2", "4": 3, "3": {"1": {"4": "https://p"}}}]}), \
             mock.patch.object(searchers, "_gads_media", return_value=(live_gads[0]["url"], "")), \
             mock.patch.object(searchers, "_yt_meta", return_value={"title": "Fresh Gads Ad", "author_name": "Brand"}), \
             mock.patch.object(rank, "chat_json", side_effect=fake_rank):
            # 1) fresh=False -> hits both caches inside ThreadPoolExecutor workers
            r_cached = pipeline.run_search(
                None, query="Sparkling", query_type="product",
                platforms=("youtube", "gads"), depth="quick", fresh=False,
            )
            self.assertEqual(yt_live.call_count, 0)
            self.assertEqual(gads_live.call_count, 0)
            self.assertEqual(r_cached["stats"]["by_source"]["youtube"]["cache_hits"], 1)
            self.assertEqual(r_cached["stats"]["by_source"]["gads"]["cache_hits"], 1)
            urls_cached = {v["url"] for g in r_cached["groups"] for v in g["videos"]}
            self.assertIn(cached_yt[0]["url"], urls_cached)
            self.assertIn(cached_gads[0]["url"], urls_cached)

            # 2) fresh=True -> bypasses BOTH caches inside fast & slow worker threads
            r_fresh = pipeline.run_search(
                None, query="Sparkling", query_type="product",
                platforms=("youtube", "gads"), depth="quick", fresh=True,
            )
            self.assertEqual(yt_live.call_count, 1)
            self.assertEqual(gads_live.call_count, 1)
            self.assertEqual(r_fresh["stats"]["by_source"]["youtube"]["cache_hits"], 0)
            self.assertEqual(r_fresh["stats"]["by_source"]["gads"]["cache_hits"], 0)
            urls_fresh = {v["url"] for g in r_fresh["groups"] for v in g["videos"]}
            self.assertIn(live_yt[0]["url"], urls_fresh)
            self.assertIn(live_gads[0]["url"], urls_fresh)

    def test_slow_source_cap_sequential_circuit_breaker_and_busy_skip(self):
        dims = [
            {"key": k, "name": k, "what_to_learn": "x", "queries_zh": [], "queries_en": [f"{k} ad 1", f"{k} ad 2"]}
            for k in ("award", "emotion", "category", "competitor", "brand")
        ]
        with mock.patch.object(config, "META_AD_LIBRARY_TOKEN", ""):
            planned = pipeline._plan_tasks(dims, ["meta_ads", "youtube"])
        meta_tasks = [t for t in planned if t[1] == "meta_ads"]
        self.assertEqual(len(meta_tasks), 2)
        # Prioritizes brand / competitor before award / emotion
        self.assertEqual([t[0] for t in meta_tasks], ["brand", "brand"])

        # Case A: business error on first meta query -> trips circuit breaker, skips 2nd, records 1 error
        meta_calls = []
        def fail_meta(q, limit=8):
            meta_calls.append(q)
            raise RuntimeError("facebook blocked")

        # Case B: BrowserBusyError -> skipped_tasks += 1, NOT error_tasks, does NOT trip circuit breaker
        busy_calls = []
        def busy_meta(q, limit=8):
            busy_calls.append(q)
            if len(busy_calls) == 1:
                raise config.BrowserBusyError("busy")
            return [_vid("Meta 广告库", "m2", "Meta Ad 2", url="https://fb.example/m2.mp4")]

        fake_searchers_a = {**pipeline.SEARCHERS, "meta_ads": (fail_meta, ("en",))}
        fake_searchers_b = {**pipeline.SEARCHERS, "meta_ads": (busy_meta, ("en",))}
        analysis = _fake_analysis(dims[:2])
        # Use brand + competitor so 2 distinct meta queries are planned
        analysis_2 = _fake_analysis([
            {"key": "brand", "name": "品牌", "what_to_learn": "x", "queries_zh": [], "queries_en": ["q1"]},
            {"key": "competitor", "name": "竞品", "what_to_learn": "x", "queries_zh": [], "queries_en": ["q2"]},
        ])

        with mock.patch.object(config, "META_AD_LIBRARY_TOKEN", ""), \
             mock.patch.object(pipeline, "analyze_text", return_value=analysis_2), \
             mock.patch.object(pipeline, "SEARCHERS", fake_searchers_a), \
             mock.patch.object(rank, "chat_json", return_value={"items": []}):
            res_a = pipeline.run_search(None, query="Nike", query_type="brand", platforms=("meta_ads",), depth="quick")
        self.assertEqual(len(meta_calls), 1)
        st_a = res_a["stats"]["by_source"]["meta_ads"]
        self.assertEqual(st_a["error_tasks"], 1)
        self.assertEqual(st_a["skipped_tasks"], 1)
        self.assertEqual(len([e for e in res_a["errors"] if "Meta" in e]), 1)

        with mock.patch.object(config, "META_AD_LIBRARY_TOKEN", ""), \
             mock.patch.object(pipeline, "analyze_text", return_value=analysis_2), \
             mock.patch.object(pipeline, "SEARCHERS", fake_searchers_b), \
             mock.patch.object(rank, "chat_json", return_value={"items": [{"idx": 0, "score": 8, "is_ad": True, "type": "tvc", "reference": "ok", "reason": "ok"}]}):
            res_b = pipeline.run_search(None, query="Nike", query_type="brand", platforms=("meta_ads",), depth="quick")
        self.assertEqual(len(busy_calls), 2, "BrowserBusyError must NOT trip circuit breaker")
        st_b = res_b["stats"]["by_source"]["meta_ads"]
        self.assertEqual(st_b["error_tasks"], 0)
        self.assertEqual(st_b["skipped_tasks"], 1)
        self.assertEqual(st_b["ok_tasks"], 1)

    def test_rank_partial_batch_and_end_to_end_null_score_safety(self):
        # 1) rank_dimension single-batch failure survival
        vids = [_vid("YouTube", f"yt00000000{i}", f"Ad {i}") for i in range(4)]
        errs: list[str] = []
        call_n = {"n": 0}
        lock = threading.Lock()

        def partial_llm(system, user, **kw):
            with lock:
                call_n["n"] += 1
                is_fail = "Ad 2" in user
            if is_fail:
                raise llm.LLMError("timeout")
            return {"items": [
                {"idx": 0, "score": 9, "is_ad": True, "type": "tvc", "reference": "great", "reason": "ad"},
                {"idx": 1, "score": 7, "is_ad": True, "type": "brand", "reference": "good", "reason": "ad"},
            ]}

        with mock.patch.object(rank, "chat_json", side_effect=partial_llm):
            out = rank.rank_dimension(_fake_analysis(), {"key": "category", "name": "同品类"},
                                      vids, batch_size=2, errors=errs)
        self.assertEqual(len(errs), 1)
        scored = [v for v in out if not v.get("rank_fallback")]
        fb = [v for v in out if v.get("rank_fallback")]
        self.assertEqual([v["score"] for v in scored], [9, 7])
        self.assertEqual(len(fb), 2)
        self.assertTrue(all(v["score"] is None for v in fb))
        # Real scores strictly before fallback
        self.assertFalse(out[0]["rank_fallback"])
        self.assertTrue(out[-1]["rank_fallback"])

        # 2) Full pipeline with target_count=16 across 2 dims (per_dim=8, fb_cap=4):
        # dim1 succeeds with 10 real videos; dim2 completely fails ranking and has 8 fallback videos
        # + one shared URL scored low (2) in dim1 and fallback in dim2 (dim1 real score MUST win!)
        shared_url = "https://www.youtube.com/watch?v=shared00001"
        dim1_vids = [_vid("YouTube", f"d1v000000{i:02d}", f"D1 Ad {i}") for i in range(10)] + [
            _vid("YouTube", "shared00001", "Shared Low Score", url=shared_url)
        ]
        dim2_vids = [_vid("YouTube", f"d2v000000{i:02d}", f"D2 Ad {i}") for i in range(8)] + [
            _vid("YouTube", "shared00001", "Shared Low Score", url=shared_url)
        ]
        analysis = _fake_analysis([
            {"key": "category", "name": "同品类", "what_to_learn": "x", "queries_zh": [], "queries_en": ["q_ok"]},
            {"key": "competitor", "name": "竞品", "what_to_learn": "x", "queries_zh": [], "queries_en": ["q_fail"]},
        ])

        def fake_yt(q, limit=8):
            return [dict(v) for v in (dim1_vids if q == "q_ok" else dim2_vids)]

        def rank_by_dim(system, user, **kw):
            if "竞品" in user:
                raise llm.LLMError("dim2 down")
            items = []
            for idx, line in enumerate(user.split("下面是视频平台的搜索结果（只有元数据，你看不到画面）：\n")[1].split("\n\n请逐条评估")[0].splitlines()):
                sc = 2 if "Shared Low Score" in line else 8
                items.append({"idx": idx, "score": sc, "is_ad": sc >= 5, "type": "tvc", "reference": "ref", "reason": "ok"})
            return {"items": items}

        partial_snapshots = []
        orig_set = pipeline._Partial.set

        def spy_set(self_p, pct, stage, force=False, **fields):
            orig_set(self_p, pct, stage, force=force, **fields)
            if "groups" in fields:
                partial_snapshots.append(json.loads(json.dumps(self_p.data["groups"])))

        fake_searchers = {**pipeline.SEARCHERS, "youtube": (fake_yt, ("en",))}
        downloaded_urls = []
        with mock.patch.object(pipeline, "analyze_text", return_value=analysis), \
             mock.patch.object(pipeline, "SEARCHERS", fake_searchers), \
             mock.patch.object(rank, "chat_json", side_effect=rank_by_dim), \
             mock.patch.object(pipeline._Partial, "set", spy_set), \
             mock.patch.object(pipeline, "download_into", side_effect=lambda r, pick, *a: downloaded_urls.extend(v["url"] for v in pick)):
            res = pipeline.run_search(
                None, query="Sparkling", query_type="product", platforms=("youtube",),
                depth="quick", target_count=16, download_mode="top", download_top=15,
            )

        g_map = {g["key"]: g["videos"] for g in res["groups"]}
        # per_dim = ceil(16 / 2) = 8 -> fb_cap = 4 -> dim2 gets 4 fallback items!
        self.assertEqual(len(g_map["competitor"]), 4)
        self.assertTrue(all(v["rank_fallback"] and v["score"] is None for v in g_map["competitor"]))
        # shared_url was scored 2 in dim1 (real) -> MUST NOT be resurrected via dim2 fallback!
        all_urls = {v["url"] for g in res["groups"] for v in g["videos"]}
        self.assertNotIn(shared_url, all_urls)
        # show() intermediate snapshot for competitor ALSO had 4 fallback items (consistent!)
        comp_shown = [len(g["videos"]) for snap in partial_snapshots for g in snap if g["key"] == "competitor" and not g.get("pending")]
        self.assertIn(4, comp_shown)
        # Auto-download skipped all fallback videos!
        self.assertTrue(downloaded_urls)
        fb_urls = {v["url"] for v in g_map["competitor"]}
        self.assertFalse(set(downloaded_urls) & fb_urls)

        # End-to-end null-score consumers: report, cli, edge_fetch sort, api_v1.run_out, stats library
        md_path = self.run_root / res["run_id"] / "report.md"
        report.write_markdown(res, md_path)
        md_text = md_path.read_text(encoding="utf-8")
        self.assertIn("| 降级 |", md_text)
        self.assertNotIn("| None |", md_text)

        buf = io.StringIO()
        with redirect_stdout(buf):
            cli._print(res)
        self.assertIn("降级", buf.getvalue())

        # edge_fetch sort expression (standalone script)
        all_res_vids = [v for g in res["groups"] for v in g["videos"]]
        scored_edge = [v for v in all_res_vids if not v.get("rank_fallback")]
        edge_urls = [v["url"] for v in sorted(scored_edge, key=lambda v: v.get("score") if v.get("score") is not None else -1, reverse=True)[:5]]
        self.assertEqual(len(edge_urls), 5)
        self.assertFalse(set(edge_urls) & fb_urls)

        # api_v1.run_out: default hides fallback & adjusts stats.kept; include_fallback=True exposes score=None
        if HAS_FASTAPI:
            api_default = api_v1.run_out(res, "http://test/", include_fallback=False)
            api_default_vids = [v for d in api_default["dimensions"] for v in d["videos"]]
            self.assertEqual(api_default["stats"]["kept"], len(api_default_vids))
            self.assertTrue(all(v["score"] is not None and not v["rank_fallback"] for v in api_default_vids))

            api_with_fb = api_v1.run_out(res, "http://test/", include_fallback=True)
            api_fb_vids = [v for d in api_with_fb["dimensions"] for v in d["videos"] if v["rank_fallback"]]
            self.assertEqual(len(api_fb_vids), 4)
            self.assertTrue(all(v["score"] is None for v in api_fb_vids))

        # stats video library excludes fallback items
        stats._index["sig"] = None
        lib = stats.search_videos(min_score=0)
        lib_urls = {v["url"] for v in lib["items"]}
        self.assertFalse(lib_urls & fb_urls)

        # M-d: when target_count yields per_dim == 1 (e.g. target_count=5 across 5 dims), fb_cap == 0!
        five_dims = [{"key": f"d{i}", "name": f"D{i}", "what_to_learn": "x", "queries_zh": [], "queries_en": ["q_fail"]} for i in range(5)]
        with mock.patch.object(pipeline, "analyze_text", return_value=_fake_analysis(five_dims)), \
             mock.patch.object(pipeline, "SEARCHERS", fake_searchers), \
             mock.patch.object(rank, "chat_json", side_effect=llm.LLMError("all fail")):
            res_small = pipeline.run_search(None, query="X", query_type="product", platforms=("youtube",),
                                            depth="quick", target_count=5)
        self.assertEqual(res_small["stats"]["rank_fallback"], 0)

    def test_deterministic_multi_source_attribution_and_sqlite_health(self):
        shared = "https://www.bilibili.com/video/BV1Bu4y1q7Yy"
        only_bili = "https://www.bilibili.com/video/BV1xx411c7mD"
        analysis = _fake_analysis([
            {"key": "category", "name": "同品类", "what_to_learn": "x",
             "queries_zh": ["气泡水 广告"], "queries_en": []},
        ])

        def s_bili(q, limit=8):
            return [_vid("Bilibili", "BV1Bu4y1q7Yy", "Shared Bili", url=shared),
                    _vid("Bilibili", "BV1xx411c7mD", "Unique Bili", url=only_bili)]

        def s_web(q, limit=8):
            return [_vid("Bilibili", "BV1Bu4y1q7Yy", "Shared Bili", url=shared + "?from=search")]

        fake_searchers = {**pipeline.SEARCHERS, "bilibili": (s_bili, ("zh",)), "web_cn": (s_web, ("zh",))}
        with mock.patch.object(pipeline, "analyze_text", return_value=analysis), \
             mock.patch.object(pipeline, "SEARCHERS", fake_searchers), \
             mock.patch.object(rank, "chat_json", return_value={"items": [
                 {"idx": 0, "score": 9, "is_ad": True, "type": "tvc", "reference": "r", "reason": "ok"},
                 {"idx": 1, "score": 8, "is_ad": True, "type": "tvc", "reference": "r", "reason": "ok"},
             ]}):
            res = pipeline.run_search(None, query="气泡水", query_type="product",
                                      platforms=("bilibili", "web_cn"), depth="quick")
        bs = res["stats"]["by_source"]
        self.assertEqual(bs["bilibili"]["kept"], 2)
        self.assertEqual(bs["bilibili"]["unique_kept"], 1)
        self.assertEqual(bs["web_cn"]["kept"], 1)
        self.assertEqual(bs["web_cn"]["unique_kept"], 0)

        # SQLite telemetry written & queryable
        health = stats.video_search_health(days=7)
        self.assertEqual(health["summary"]["runs"], 1)
        by_s = {r["source"]: r for r in health["by_source"]}
        self.assertEqual(by_s["bilibili"]["kept_count"], 2)
        self.assertEqual(by_s["bilibili"]["unique_kept"], 1)
        self.assertEqual(by_s["web_cn"]["kept_count"], 1)

        # C1: log_video_search catches ANY Exception (e.g., OSError/TypeError) without crashing search
        with mock.patch.object(stats, "_ensure_init", side_effect=OSError("disk full")):
            stats.log_video_search(res)  # must not raise

        # L1: eval_run=True is excluded from production stats & library, while a real client named "eval" is NOT excluded
        eval_res = {**res, "run_id": "eval-run-1", "eval_run": True}
        stats.log_video_search(eval_res)
        self.assertEqual(stats.video_search_health(days=7)["summary"]["runs"], 1)
        customer_eval_res = {**res, "run_id": "cust-eval-1", "client": "eval"}
        stats.log_video_search(customer_eval_res)
        self.assertEqual(stats.video_search_health(days=7)["summary"]["runs"], 2)

        # C2: meta_ads with token is NOT treated as slow source
        with mock.patch.object(config, "META_AD_LIBRARY_TOKEN", "tok_live"):
            self.assertFalse(pipeline.is_slow_source("meta_ads"))
            self.assertTrue(pipeline.is_slow_source("gads"))
        with mock.patch.object(config, "META_AD_LIBRARY_TOKEN", ""):
            self.assertTrue(pipeline.is_slow_source("meta_ads"))

        # Periodic 90-day retention pruning removes expired rows on write
        old_ts = time.time() - (stats.KEEP_DAYS + 5) * 86400
        with stats._conn() as c:
            c.execute(f"INSERT INTO video_searches ({stats._VS_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (old_ts, "2025-01-01", "old-run", "网页", "product", "old", "quick", 0, 1,
                       1, 1, 1, 0, 0, 10, 10, 10, 30, "", "", "done", ""))
            c.execute("INSERT INTO video_search_sources VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      ("old-run", old_ts, "2025-01-01", "bilibili", 1, 1, 0, 0, 0, 0, 1, 1, 1, 10, 10))
        stats._last_prune = 0.0
        stats.log_video_search(res)
        with stats._conn() as c:
            old_vs = c.execute("SELECT COUNT(*) FROM video_searches WHERE run_id = 'old-run'").fetchone()[0]
            old_vss = c.execute("SELECT COUNT(*) FROM video_search_sources WHERE run_id = 'old-run'").fetchone()[0]
        self.assertEqual((old_vs, old_vss), (0, 0))


@unittest.skipUnless(HAS_FASTAPI, "fastapi 未安装（部署环境 .venv 可运行完整 HTTP TestClient 测试）")
class TestWebAndApiEndpoints(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.run_root = Path(self.tmpdir.name)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.run_root)
        self.p_uploads = mock.patch.object(server, "UPLOADS", self.run_root / "_uploads")
        self.p_db = mock.patch.object(stats, "DB", self.run_root / "_stats.sqlite3")
        self.p_auth = mock.patch.object(server.auth, "enabled", return_value=False)
        for p in (self.p_runs, self.p_uploads, self.p_db, self.p_auth):
            p.start()
        stats._inited_db = None

    def tearDown(self):
        for p in (self.p_auth, self.p_db, self.p_uploads, self.p_runs):
            p.stop()
        stats._inited_db = None
        self.tmpdir.cleanup()

    def test_web_sources_default_and_search_accepts_gads_meta(self):
        client = TestClient(server.app)
        srcs = client.get("/api/sources").json()
        by_k = {s["key"]: s for s in srcs}
        self.assertIn("default", by_k["bilibili"])
        self.assertTrue(by_k["bilibili"]["default"])
        self.assertFalse(by_k["gads"]["default"])
        self.assertTrue(by_k["gads"]["slow"])

        captured = {}
        with mock.patch.object(server, "_search_job", side_effect=lambda spec: (captured.update(spec), "job123")[1]):
            r = client.post("/api/search",
                            files={"image": ("p.jpg", b"\xff\xd8\xff\xe0test", "image/jpeg")},
                            data={"platforms": "bilibili,gads,meta_ads"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(captured["platforms"], ["bilibili", "gads", "meta_ads"])

        # Admin source-health endpoint works
        sh = client.get("/api/admin/source-health?days=7")
        self.assertEqual(sh.status_code, 200)
        self.assertIn("by_source", sh.json())

    def test_api_v1_sources_and_include_fallback(self):
        client = TestClient(server.app)
        with mock.patch.dict(os.environ, {"API_KEYS": "siteA:test_key_1"}):
            h = {"X-API-Key": "test_key_1"}
            srcs = client.get("/api/v1/sources", headers=h).json()
            by_k = {s["key"]: s for s in srcs}
            self.assertTrue(by_k["youtube"]["default"])
            self.assertFalse(by_k["gads"]["default"])

            # Write a synthetic run with 1 scored + 1 fallback video
            run_dir = self.run_root / "20261124-120000"
            run_dir.mkdir(parents=True)
            fake_run = {
                "run_id": "20261124-120000", "created": "2026-11-24 12:00:00",
                "client": "siteA", "image": None, "brief": "test", "sources": ["youtube"],
                "analysis": _fake_analysis([{"key": "category", "name": "同品类", "what_to_learn": "x", "queries_zh": [], "queries_en": ["a"]}]),
                "filters": {}, "options": {}, "platform_links": [], "errors": [], "downloads": [],
                "stats": {"queries": 1, "raw": 2, "kept": 2, "eligible": 1, "rank_fallback": 1, "seconds": 1.0},
                "groups": [{"key": "category", "name": "同品类", "what_to_learn": "x", "queries_zh": [], "queries_en": ["a"],
                            "videos": [
                                {**_vid("YouTube", "aaaaaaaaaaa", "Real Ad"), "score": 9, "rank_fallback": False, "is_ad": True, "vtype": "tvc", "reference": "r", "reason": "ok"},
                                {**_vid("YouTube", "bbbbbbbbbbb", "Fallback Ad"), "score": None, "rank_fallback": True, "is_ad": None, "vtype": "tvc", "reference": "fb", "reason": "fb"},
                            ]}],
            }
            (run_dir / "result.json").write_text(json.dumps(fake_run, ensure_ascii=False), encoding="utf-8")

            r_def = client.get("/api/v1/runs/20261124-120000", headers=h).json()
            self.assertEqual(len(r_def["dimensions"][0]["videos"]), 1)
            self.assertEqual(r_def["stats"]["kept"], 1)
            self.assertEqual(r_def["stats"]["rank_fallback"], 1)

            r_inc = client.get("/api/v1/runs/20261124-120000?include_fallback=true", headers=h).json()
            self.assertEqual(len(r_inc["dimensions"][0]["videos"]), 2)
            self.assertIsNone(r_inc["dimensions"][0]["videos"][1]["score"])
            self.assertTrue(r_inc["dimensions"][0]["videos"][1]["rank_fallback"])


class TestEvalAndProbeTools(unittest.TestCase):
    def test_lang_detection_and_eval_scoring_and_compare_and_review(self):
        # Japanese kanji title + kana channel -> ja; Chinese with ・/ー MUST stay zh; Korean compat jamo -> ko
        self.assertEqual(eval_search.detect_lang("資生堂 新CM 2026", channel="資生堂公式チャンネル"), "ja")
        self.assertEqual(eval_search.detect_lang("元气森林・气泡水・夏日广告"), "zh")
        self.assertEqual(eval_search.detect_lang("라네즈 워터뱅크 광고"), "ko")
        self.assertEqual(eval_search.detect_lang("ㅋㅋㅋ 광고 대박"), "ko")
        self.assertEqual(eval_search.detect_lang("三顿半咖啡品牌广告"), "zh")
        self.assertEqual(eval_search.detect_lang("Nike Just Do It Commercial 2026"), "en")
        # Expanded platform_region coverage
        self.assertEqual(eval_search.platform_region("快手"), "cn")
        self.assertEqual(eval_search.platform_region("kuaishou.com"), "cn")
        self.assertEqual(eval_search.platform_region("example.cn"), "cn")
        self.assertEqual(eval_search.platform_region("instagram.com"), "intl")

        fake_run = {
            "run_id": "r1",
            "stats": {"raw": 20, "kept": 3, "target": 4, "seconds": 12.5,
                      "stage_seconds": {"analyze": 2.0, "search": 5.5, "rank": 5.0},
                      "by_source": {"youtube": {"tasks": 2, "ok_tasks": 2, "error_tasks": 0, "zero_tasks": 0,
                                                "skipped_tasks": 0, "cache_hits": 1, "raw": 20, "kept": 3,
                                                "unique_kept": 3, "avg_ms": 400,
                                                "backends": {"api": 1, "ytdlp": 1}, "api_fallbacks": 1}}},
            "errors": [],
            "groups": [{"key": "brand", "name": "品牌", "videos": [
                {**_vid("YouTube", "11111111111", "資生堂 CM", channel="資生堂公式チャンネル"), "score": 9, "is_ad": True, "rank_fallback": False},
                {**_vid("YouTube", "22222222222", "Shiseido Skincare Commercial"), "score": 7, "is_ad": True, "rank_fallback": False},
                {**_vid("Bilibili", "BV1Bu4y1q7Yy", "资生堂精华测评", url="https://www.bilibili.com/video/BV1Bu4y1q7Yy"), "score": None, "is_ad": None, "rank_fallback": True},
            ]}],
        }
        case = {"id": "jp_skincare_brand", "target_market": "JP", "target_languages": ["ja", "en"]}
        s1 = eval_search.score_result(fake_run, case)
        # avg_score excludes fallback item: (9 + 7) / 2 = 8.0
        self.assertEqual(s1["avg_score"], 8.0)
        self.assertEqual(s1["rank_fallback_count"], 1)
        self.assertAlmostEqual(s1["lang_match_rate"], round(2 / 3, 4))
        self.assertAlmostEqual(s1["primary_lang_match_rate"], round(1 / 3, 4))
        self.assertAlmostEqual(s1["market_platform_fit"], round(2 / 3, 4))
        self.assertEqual(s1["embeddable_rate"], 1.0)
        self.assertTrue(s1["youtube_backends"]["mixed"])

        # E3: Dry-run quota math uses 101 units/search (search.list 100 + videos.list 1)
        cost = eval_search.estimate_live_cost([case] * 8, "quick", ["youtube", "bilibili"], repeats=1)
        self.assertEqual(cost["est_yt_quota_units"], 8 * 5 * 2 * 101)

        # E1: Within-case std (ddof=1) separates real degradation from between-case spread!
        # Case A consistently ~0.90, Case B consistently ~0.10 (huge between-case spread, tiny within-case noise 0.01)
        # Candidate drops BOTH cases by -0.05 -> MUST be marked ↓退化, NOT ~波动内!
        ba1 = {**s1, "case_id": "case_a", "primary_lang_match_rate": 0.90, "youtube_backends": {"api": 2, "ytdlp": 0, "cache": 0, "api_fallbacks": 0, "mixed": False}}
        ba2 = {**ba1, "primary_lang_match_rate": 0.91}
        bb1 = {**ba1, "case_id": "case_b", "primary_lang_match_rate": 0.10}
        bb2 = {**bb1, "primary_lang_match_rate": 0.11}
        ca1 = {**ba1, "primary_lang_match_rate": 0.85}
        ca2 = {**ba1, "primary_lang_match_rate": 0.86}
        cb1 = {**bb1, "primary_lang_match_rate": 0.05}
        cb2 = {**bb1, "primary_lang_match_rate": 0.06}

        base_sc = {"depth": "quick", "sources": ["youtube"], "repeats": 2,
                   "provenance": {"rank_prompt_sha": "aaa", "analyze_prompt_sha": "111", "text_model": "m1"},
                   "aggregate": eval_search.aggregate_scores([ba1, ba2, bb1, bb2]), "runs": [s1]}
        cand_sc = {"depth": "quick", "sources": ["youtube"], "repeats": 2,
                   "provenance": {"rank_prompt_sha": "bbb", "analyze_prompt_sha": "222", "text_model": "m1"},
                   "aggregate": eval_search.aggregate_scores([ca1, ca2, cb1, cb2]), "runs": [ca1]}
        comp = eval_search.compare_scorecards(base_sc, cand_sc)
        self.assertTrue(any("重排提示词已变更" in w for w in comp["warnings"]))
        self.assertTrue(any("拆词提示词已变更" in w for w in comp["warnings"]))
        pl_row = next(r for r in comp["rows"] if r["metric"] == "primary_lang_match_rate")
        self.assertEqual(pl_row["signal"], "↓退化")
        self.assertAlmostEqual(pl_row["delta"], -0.05, places=3)

        # M2: One side has 2 identical repeats (std=0) while the other has only 1 repeat (std=None)
        # MUST return "n/a(无波动估计)", NOT false "↑显著"/"↓退化"!
        base_zero_std = {"provenance": {}, "aggregate": eval_search.aggregate_scores([ba1, ba1]), "runs": [ba1, ba1]}
        cand_one_rep = {"provenance": {}, "aggregate": eval_search.aggregate_scores([ca1]), "runs": [ca1]}
        comp_asym = eval_search.compare_scorecards(base_zero_std, cand_one_rep)
        pl_asym = next(r for r in comp_asym["rows"] if r["metric"] == "primary_lang_match_rate")
        self.assertEqual(pl_asym["signal"], "n/a(无波动估计)")
        self.assertEqual(comp_asym["by_case_diff"]["case_a"]["primary_lang_match_rate"]["signal"], "n/a(无波动估计)")

        # M1: Sample-size aware threshold: 8 cases × 3 repeats with σ=0.10 -> 2*SE = 2*0.10*sqrt(2/24) ≈ 0.0577
        # A real +0.07 gain (< σ=0.10, > 2*SE=0.0577) MUST be detected as ↑显著!
        b_many, c_many = [], []
        for idx in range(8):
            for offset in (-0.10, 0.0, 0.10):
                b_many.append({**ba1, "case_id": f"c{idx}", "primary_lang_match_rate": 0.40 + offset})
                c_many.append({**ba1, "case_id": f"c{idx}", "primary_lang_match_rate": 0.47 + offset})
        comp_m1 = eval_search.compare_scorecards(
            {"provenance": {}, "aggregate": eval_search.aggregate_scores(b_many)},
            {"provenance": {}, "aggregate": eval_search.aggregate_scores(c_many)},
        )
        pl_m1 = next(r for r in comp_m1["rows"] if r["metric"] == "primary_lang_match_rate")
        self.assertEqual(pl_m1["signal"], "↑显著")
        self.assertAlmostEqual(pl_m1["threshold"], 0.0577, places=3)

        # L4: _match_case_for_run matches query_type (depth is tracked separately on score_result)
        ds_cases = [{"id": "cn_beverage_brand", "query": "三顿半", "query_type": "brand"}]
        self.assertIsNone(eval_search._match_case_for_run({"query": "三顿半", "query_type": "product"}, ds_cases))
        self.assertEqual(
            eval_search._match_case_for_run({"query": "三顿半", "query_type": "brand"}, ds_cases)["id"],
            "cn_beverage_brand",
        )

        # E1: 1-repeat runs have within_std=None -> signal MUST be "n/a(无波动估计)", NOT "↑显著"/"↓退化"
        base_1 = {"provenance": {}, "aggregate": eval_search.aggregate_scores([ba1]), "runs": [ba1]}
        cand_1 = {"provenance": {}, "aggregate": eval_search.aggregate_scores([ca1]), "runs": [ca1]}
        comp_1 = eval_search.compare_scorecards(base_1, cand_1)
        pl_1 = next(r for r in comp_1["rows"] if r["metric"] == "primary_lang_match_rate")
        self.assertEqual(pl_1["signal"], "n/a(无波动估计)")

        # Missing metric on one side -> signal MUST be "缺失" (not "=")
        cand_no_target = {**ca1, "target_fill_rate": None}
        comp_miss = eval_search.compare_scorecards(
            {"provenance": {}, "aggregate": eval_search.aggregate_scores([ba1, ba2])},
            {"provenance": {}, "aggregate": eval_search.aggregate_scores([cand_no_target, cand_no_target])},
        )
        tf_row = next(r for r in comp_miss["rows"] if r["metric"] == "target_fill_rate")
        self.assertEqual(tf_row["signal"], "缺失")

        # Export & score human review CSV works even from offline --from-runs (outside config.RUNS_DIR!)
        with tempfile.TemporaryDirectory() as td:
            res_file = Path(td) / "20261124-000000" / "result.json"
            res_file.parent.mkdir(parents=True)
            res_file.write_text(json.dumps(fake_run, ensure_ascii=False), encoding="utf-8")
            offline_scored = eval_search.score_result(fake_run, result_path=str(res_file))
            # Even if videos stripped, falls back to result_path
            offline_sc = {"runs": [{**offline_scored, "videos": None}]}
            csv_path = Path(td) / "review.csv"
            cnt = eval_search.export_review_csv(offline_sc, csv_path, sample=10)
            self.assertEqual(cnt, 3)
            text = csv_path.read_text(encoding="utf-8-sig").splitlines()
            labeled_lines = [text[0]]
            for idx, line in enumerate(text[1:]):
                parts = line.split(",")
                parts[-3] = "1" if idx < 2 else "0"
                parts[-2] = "1" if idx < 2 else "0"
                labeled_lines.append(",".join(parts))
            csv_path.write_text("\n".join(labeled_lines) + "\n", encoding="utf-8-sig")
            hr = eval_search.score_review_csv(csv_path)
            self.assertEqual(hr["labeled_count"], 3)
            self.assertAlmostEqual(hr["human_precision"], round(2 / 3, 4))
            self.assertAlmostEqual(hr["human_ad_precision"], round(2 / 3, 4))

    def test_eval_live_isolation_checkpoint_and_quota_guard(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            prod_runs = td_p / "prod_runs"
            eval_dir = td_p / "prod_runs" / "_eval"
            out_json = td_p / "out.json"
            quota_file = td_p / "_yt_quota.json"
            quota_file.write_text(json.dumps({time.strftime("%Y-%m-%d"): 9500}), encoding="utf-8")

            # M3: YouTube quota guard reserves 20% (2000 units) for production -> 7500 used + 1010 est = 8510 > 8000 aborts!
            quota_file.write_text(json.dumps({time.strftime("%Y-%m-%d"): 7500}), encoding="utf-8")
            with mock.patch.object(config, "RUNS_DIR", prod_runs), \
                 mock.patch.object(config, "YOUTUBE_API_KEY", "fake-key"), \
                 mock.patch.object(config, "YOUTUBE_DAILY_QUOTA", 10000), \
                 mock.patch.object(searchers, "_YT_QUOTA_FILE", quota_file), \
                 mock.patch.object(sys, "argv", ["eval_search.py", "--live", "--cases", "cn_beverage_brand",
                                                 "--sources", "youtube", "--out", str(out_json)]):
                rc = eval_search.main()
            self.assertEqual(rc, 2)

            # L2: Unwritable --out (directory path) fails fast BEFORE calling run_search!
            bad_out_dir = td_p / "out_is_dir"
            bad_out_dir.mkdir()
            with mock.patch.object(config, "RUNS_DIR", prod_runs), \
                 mock.patch.object(config, "YOUTUBE_API_KEY", ""), \
                 mock.patch.object(pipeline, "run_search") as rs_mock, \
                 mock.patch.object(sys, "argv", ["eval_search.py", "--live", "--cases", "cn_beverage_brand",
                                                 "--sources", "bilibili", "--out", str(bad_out_dir)]):
                rc_bad_out = eval_search.main()
            self.assertEqual(rc_bad_out, 2)
            self.assertEqual(rs_mock.call_count, 0)

            # E2, E4, L3: Incremental checkpoint survives failure of 2nd case, returns non-zero (1) on partial failure,
            # and NEVER pollutes prod_runs! (keep-days defaults to 0 so nothing is auto-deleted unless opted in)
            calls = {"n": 0}
            def fake_run_search(*args, **kwargs):
                calls["n"] += 1
                self.assertTrue((kwargs.get("extra") or {}).get("eval_run"))
                if calls["n"] == 2:
                    raise RuntimeError("transient LLM outage")
                run_id = f"eval-run-{calls['n']}"
                rdir = config.RUNS_DIR / run_id
                rdir.mkdir(parents=True, exist_ok=True)
                r = {
                    "run_id": run_id, "eval_run": True,
                    "stats": {"raw": 5, "kept": 1, "target": kwargs.get("target_count"), "seconds": 1.0, "by_source": {}},
                    "errors": [], "groups": [{"key": "brand", "name": "品牌", "videos": [
                        {**_vid("Bilibili", "BV1Bu4y1q7Yy", "三顿半广告", url="https://www.bilibili.com/video/BV1Bu4y1q7Yy"),
                         "score": 8, "is_ad": True, "rank_fallback": False}
                    ]}],
                }
                (rdir / "result.json").write_text(json.dumps(r, ensure_ascii=False), encoding="utf-8")
                return r

            with mock.patch.object(config, "RUNS_DIR", prod_runs), \
                 mock.patch.object(config, "YOUTUBE_API_KEY", ""), \
                 mock.patch.object(pipeline, "run_search", side_effect=fake_run_search), \
                 mock.patch.object(sys, "argv", ["eval_search.py", "--live",
                                                 "--cases", "cn_beverage_brand,us_coffee_brand",
                                                 "--sources", "bilibili", "--out", str(out_json)]):
                rc2 = eval_search.main()
            self.assertEqual(rc2, 1, "partial failure (failed_runs non-empty) must return non-zero")
            saved = json.loads(out_json.read_text(encoding="utf-8"))
            self.assertEqual(len(saved["runs"]), 1)
            self.assertEqual(len(saved["failed_runs"]), 1)
            self.assertEqual(saved["runs"][0]["target"], 50)
            # Prod runs dir has NO top-level result.json — strictly inside _eval/
            self.assertEqual(list(prod_runs.glob("*/result.json")), [])
            self.assertTrue((eval_dir / "eval-run-1" / "result.json").is_file())

    def test_keep_days_protects_production_data_and_non_eval_dirs(self):
        """H1 回归：禁止 --eval-dir 指向生产 RUNS_DIR 或上级目录；清理只删 result.json 带 eval_run=true 的旧目录。"""
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            prod_runs = td_p / "runs"
            prod_runs.mkdir()
            eval_dir = prod_runs / "_eval"
            eval_dir.mkdir()

            # 1) Reject --eval-dir pointing to prod_runs OR its parent directory!
            for bad_dir in (prod_runs, td_p):
                with mock.patch.object(config, "RUNS_DIR", prod_runs), \
                     mock.patch.object(config, "YOUTUBE_API_KEY", ""), \
                     mock.patch.object(pipeline, "run_search") as rs_mock, \
                     mock.patch.object(sys, "argv", ["eval_search.py", "--live", "--cases", "cn_beverage_brand",
                                                     "--sources", "bilibili", "--eval-dir", str(bad_dir),
                                                     "--keep-days", "1"]):
                    rc = eval_search.main()
                self.assertEqual(rc, 2)
                self.assertEqual(rs_mock.call_count, 0)

            # 2) Inside eval_dir: old eval_run=True dir deleted; old non-eval dir & dir without result.json preserved!
            old_ts = 1577836800
            old_eval = eval_dir / "20200101-000001"
            old_eval.mkdir()
            (old_eval / "result.json").write_text(json.dumps({"run_id": "20200101-000001", "eval_run": True}), encoding="utf-8")
            os.utime(old_eval, (old_ts, old_ts))

            old_prod_like = eval_dir / "20200101-000002"
            old_prod_like.mkdir()
            (old_prod_like / "result.json").write_text(json.dumps({"run_id": "20200101-000002", "client": "网页"}), encoding="utf-8")
            os.utime(old_prod_like, (old_ts, old_ts))

            old_no_json = eval_dir / "20200101-000003"
            old_no_json.mkdir()
            os.utime(old_no_json, (old_ts, old_ts))

            removed = eval_search._prune_eval_runs(eval_dir, keep_days=14, prod_runs_dir=prod_runs)
            self.assertEqual(removed, 1)
            self.assertFalse(old_eval.exists(), "expired eval_run=True dir should be deleted")
            self.assertTrue(old_prod_like.exists(), "non-eval dir must NEVER be deleted")
            self.assertTrue(old_no_json.exists(), "dir without result.json must NEVER be deleted")

    def test_compare_zero_variance_no_common_cases_and_depth_pairing(self):
        """M-a / M-b / M-c 回归：零方差不误判显著、无公共用例标 n/a、--from-runs 多深度与 --live 精确按 (case_id, depth) 配对。"""
        base_r = {"case_id": "c1", "depth": "quick", "kept": 20, "raw": 40, "total_seconds": 10.0,
                  "embeddable_rate": 1.0, "unique_platforms": 3, "top1_platform_share": 0.5,
                  "near_dup_title_rate": 0.0, "rank_fallback_rate": 0.0, "error_count": 0}
        cand_r = {**base_r, "kept": 21}

        # M-a: [20, 20] vs [21, 21] has zero variance on both sides -> MUST be "n/a(零方差)", NOT "↑显著"!
        comp_zv = eval_search.compare_scorecards(
            {"depth": "quick", "provenance": {}, "aggregate": eval_search.aggregate_scores([base_r, base_r])},
            {"depth": "quick", "provenance": {}, "aggregate": eval_search.aggregate_scores([cand_r, cand_r])},
        )
        kept_row = next(r for r in comp_zv["rows"] if r["metric"] == "kept")
        self.assertEqual(kept_row["signal"], "n/a(零方差)")
        self.assertEqual(comp_zv["by_case_diff"]["c1"]["kept"]["signal"], "n/a(零方差)")

        # M-b: No common cases -> MUST return "n/a(无公共用例)", NEVER "↑显著"/"↓退化"
        other_a = {**base_r, "case_id": "case_x", "kept": 10}
        other_b = {**base_r, "case_id": "case_x", "kept": 12}
        other_c = {**base_r, "case_id": "case_y", "kept": 30}
        other_d = {**base_r, "case_id": "case_y", "kept": 32}
        comp_nc = eval_search.compare_scorecards(
            {"depth": "quick", "provenance": {}, "aggregate": eval_search.aggregate_scores([other_a, other_b])},
            {"depth": "quick", "provenance": {}, "aggregate": eval_search.aggregate_scores([other_c, other_d])},
        )
        kept_nc = next(r for r in comp_nc["rows"] if r["metric"] == "kept")
        self.assertEqual(kept_nc["signal"], "n/a(无公共用例)")
        self.assertTrue(any("没有公共" in w for w in comp_nc["warnings"]))

        # M-c: --from-runs has mixed depths (quick + standard) for c1; --live has only quick for c1
        # Must pair (c1, quick) cleanly without losing common case match!
        fr_q1 = {**base_r, "case_id": "c1", "depth": "quick", "kept": 10}
        fr_q2 = {**base_r, "case_id": "c1", "depth": "quick", "kept": 12}
        fr_s1 = {**base_r, "case_id": "c1", "depth": "standard", "kept": 40}
        live_q1 = {**base_r, "case_id": "c1", "depth": "quick", "kept": 20}
        live_q2 = {**base_r, "case_id": "c1", "depth": "quick", "kept": 22}
        comp_mc = eval_search.compare_scorecards(
            {"mode": "from_runs", "provenance": {}, "aggregate": eval_search.aggregate_scores([fr_q1, fr_q2, fr_s1])},
            {"mode": "live", "depth": "quick", "provenance": {}, "aggregate": eval_search.aggregate_scores([live_q1, live_q2])},
        )
        self.assertEqual(comp_mc["common_cases"], ["c1"])
        kept_mc = next(r for r in comp_mc["rows"] if r["metric"] == "kept")
        self.assertAlmostEqual(kept_mc["base_mean"], 11.0, places=3)
        self.assertAlmostEqual(kept_mc["cand_mean"], 21.0, places=3)
        self.assertEqual(kept_mc["signal"], "↑显著")

    def test_probe_sources_offline(self):
        with mock.patch.dict(searchers.SOURCES, {
            "youku": (lambda q, l=5: [_vid("优酷", "X1", "优酷广告", url="https://v.youku.com/v_show/id_X1.html")],
                      ("zh",), "优酷", "国内视频"),
        }):
            rec = probe_sources.probe_one("youku", limit=3, fresh=True)
        self.assertTrue(rec["ok"])
        self.assertEqual(rec["count"], 1)
        self.assertEqual(rec["embed_ratio"], 1.0)
        # Malformed _yt_quota.json (list instead of dict) must not crash
        with tempfile.TemporaryDirectory() as td:
            qf = Path(td) / "_yt_quota.json"
            qf.write_text("[]", encoding="utf-8")
            with mock.patch.object(config, "YOUTUBE_API_KEY", "k"), \
                 mock.patch.object(searchers, "_YT_QUOTA_FILE", qf):
                st = probe_sources._yt_quota_status()
            self.assertEqual(st["used"], 0)


class TestStaticContracts(unittest.TestCase):
    """不依赖 fastapi 的静态语法与关键契约校验（确保 server.py / api_v1.py / web/index.html 零语法错误）。"""

    def test_all_modified_python_files_compile(self):
        targets = [
            "server.py", "api_v1.py", "cli.py",
            "refsearch/config.py", "refsearch/llm.py", "refsearch/rank.py",
            "refsearch/pipeline.py", "refsearch/searchers.py", "refsearch/stats.py",
            "refsearch/resolve.py", "refsearch/discover.py", "refsearch/platforms.py",
            "refsearch/report.py", "tools/edge_fetch.py", "tools/probe_sources.py",
            "tools/eval_search.py", "examples/python_client.py",
        ]
        for rel in targets:
            p = ROOT / rel
            ast.parse(p.read_text(encoding="utf-8"), filename=str(p))

    def test_server_api_and_web_contracts(self):
        srv_src = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertIn("if p in SOURCES) or pipeline.DEFAULT_SOURCES", srv_src)
        self.assertIn('"/api/admin/source-health"', srv_src)
        self.assertIn('"default": k in pipeline.DEFAULT_SOURCES', srv_src)

        api_src = (ROOT / "api_v1.py").read_text(encoding="utf-8")
        self.assertIn("include_fallback: bool = False", api_src)
        self.assertIn("rank_fallback: bool = Field(False", api_src)
        self.assertIn("key=pipeline.score_of", api_src)

        html_src = (ROOT / "web/index.html").read_text(encoding="utf-8")
        self.assertIn("sources_v: 2", html_src)
        self.assertIn('id="srcdef"', html_src)
        self.assertIn("未评分(降级)", html_src)
        self.assertIn("(min === 0 || +d.score >= min)", html_src)


if __name__ == "__main__":
    unittest.main()
