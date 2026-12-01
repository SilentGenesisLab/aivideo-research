"""2026-12-01 审查遗留 9 项修复的回归测试（不联网）。"""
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

from refsearch import adlib, config, filters, insight, pipeline, resolve, searchers, security  # noqa: E402


class Followups(unittest.TestCase):
    # 1. 浏览器繁忙 → ResolveBusy（接口层 503），默认 2 个槽位
    def test_douyin_busy_is_resolve_busy(self):
        self.assertTrue(issubclass(resolve.ResolveBusy, resolve.ResolveError))
        sem = threading.BoundedSemaphore(1)
        sem.acquire()
        with mock.patch.object(config, "BROWSER_SEM", sem), mock.patch.object(resolve, "_DOUYIN_WAIT_TIMEOUT", 0.05):
            try:
                with config.browser_slot(timeout=0.05):
                    pass
            except config.BrowserBusyError:
                pass
            else:
                self.fail("应当繁忙")
        self.assertGreaterEqual(config.BROWSER_MAX_CONCURRENCY, 1)

    # 2. Meta 检索不再嵌套占两个槽位：槽位=1 时也能拿到
    def test_meta_scrape_no_nested_slot(self):
        sem = threading.BoundedSemaphore(1)
        got_slot = []

        def fake_meta_ads(q, country, active, page_id, limit, slot_wait=300, **kw):
            with adlib._slot(slot_wait):
                got_slot.append(True)
            return [{"ad_id": "1", "video_url": "https://video.fbcdn.net/v.mp4", "title": "t", "advertiser": "A",
                     "cover": "", "first_seen": "2026-11-01", "active_days": 30, "metrics": {"versions": 2}, "body": "b"}]
        with mock.patch.object(config, "BROWSER_SEM", sem), mock.patch.object(adlib, "meta_ads", fake_meta_ads):
            out = searchers._meta_scrape("coffee", 5, wait_timeout=0.2)
        self.assertEqual(got_slot, [True])
        self.assertEqual(len(out), 1)

    def test_meta_scrape_busy_propagates(self):
        def busy(*a, **k):
            raise config.BrowserBusyError("busy")
        with mock.patch.object(adlib, "meta_ads", busy):
            with self.assertRaises(config.BrowserBusyError):
                searchers._meta_scrape("coffee", 5, wait_timeout=0.1)

    # 3. 海外专业渠道走代理；走代理时不看本机 DNS
    def test_pro_proxies_and_via_proxy_check(self):
        with mock.patch.object(config, "proxy_for", return_value="socks5h://127.0.0.1:1080"), \
                mock.patch.dict(config.PLATFORM_PROXY, {}, clear=True):
            self.assertIsNone(searchers._pro_proxies("www.xinpianchang.com"))
            self.assertIsNone(searchers._pro_proxies("www.digitaling.com"))
            self.assertEqual(searchers._pro_proxies("www.stashmedia.tv")["https"], "socks5h://127.0.0.1:1080")
            self.assertTrue(searchers._pro_proxies("vimeo.com"))
        polluted = [(10, 1, 6, "", ("2001::1", 443, 0, 0))]
        with mock.patch.object(security.socket, "getaddrinfo", return_value=polluted), \
                mock.patch.dict(os.environ, {"ALLOW_PRIVATE_URLS": ""}):
            with self.assertRaises(security.UnsafeURL):
                security.check_public_url("https://www.stashmedia.tv/x")
            security.check_public_url("https://www.stashmedia.tv/x", via_proxy=True)
            with self.assertRaises(security.UnsafeURL):  # 字面量内网 IP 走代理也拦
                security.check_public_url("http://10.0.0.1/x", via_proxy=True)
            with self.assertRaises(security.UnsafeURL):
                security.check_public_url("http://localhost/x", via_proxy=True)

    # 4. 时长未知不再整批丢弃
    def test_unknown_duration_not_dropped(self):
        f = filters.apply_brief_duration(filters.default_filters(), "", max_duration=60)
        self.assertTrue(filters.has_hard_duration(f))
        self.assertIsNone(filters.pre_filter({"title": "数英案例", "duration": None, "source": "digitaling"}, f, 60))
        self.assertEqual(filters.pre_filter({"title": "长片", "duration": 131, "source": "xinpianchang"}, f, 60), "duration")
        capped = filters.cap_unknown_duration([{"duration": None, "score": 9, "reference": "x"}], f)[0]
        self.assertEqual(capped["score"], 7)
        self.assertIn("时长未知", capped["reference"])

    # 5. 视频理解：默认 off；解析失败照样计费且不重发；走代理
    def test_insight_default_off_in_config_source(self):
        src = (ROOT / "refsearch" / "config.py").read_text(encoding="utf-8")
        self.assertIn('os.environ.get("VIDEO_INSIGHT_MODE") or "off"', src)

    def test_gemini_parse_failure_billed_once(self):
        calls = []

        class R:
            status_code = 200
            text = ""

            def json(self):
                return {"usageMetadata": {"promptTokenCount": 100000, "candidatesTokenCount": 1000},
                        "candidates": [{"content": {"parts": [{"text": "not json {"}]}, "finishReason": "MAX_TOKENS"}]}

        def fake_post(url, **kw):
            calls.append(kw.get("proxies"))
            return R()
        with mock.patch.object(config, "GEMINI_API_KEY", "k"), \
                mock.patch.object(config, "proxy_for", return_value="socks5h://127.0.0.1:1080"), \
                mock.patch.object(insight.requests, "post", side_effect=fake_post):
            r = insight.call_gemini_json([{"text": "x"}], retries=2)
        self.assertFalse(r["ok"])
        self.assertEqual(len(calls), 1, "解析失败不应重发整段视频")
        self.assertEqual(calls[0]["https"], "socks5h://127.0.0.1:1080")
        self.assertGreater(r["cost_usd"], 0.07)  # 100k × $0.75/1M + 1k × $3.75/1M ≈ $0.079
        self.assertEqual(r["prompt_tokens"], 100000)

    def test_gemini_http_retry_then_ok_accumulates(self):
        seq = []

        class Err:
            status_code = 503
            text = "busy"

        class Ok:
            status_code = 200
            text = ""

            def json(self):
                return {"usageMetadata": {"promptTokenCount": 1000, "candidatesTokenCount": 100},
                        "candidates": [{"content": {"parts": [{"text": "{\"a\": 1}"}]}}]}
        resp = [Err(), Ok()]
        with mock.patch.object(config, "GEMINI_API_KEY", "k"), \
                mock.patch.object(insight.requests, "post", side_effect=lambda *a, **k: seq.append(1) or resp.pop(0)), \
                mock.patch.object(insight.time, "sleep", lambda s: None):
            r = insight.call_gemini_json([{"text": "x"}], retries=2)
        self.assertTrue(r["ok"])
        self.assertEqual(len(seq), 2)
        self.assertEqual(r["data"], {"a": 1})

    # 6. 普通用户看不到 shadow 的视频核验任务（逻辑在 server.task_list，用过滤条件直接验）
    def test_task_list_hides_insight_for_untrusted(self):
        src = (ROOT / "server.py").read_text(encoding="utf-8")
        self.assertIn('show_insight or t.get("kind") != "video-insight"', src)

    # 8. 进度只进不退，补召回阶段改名
    def test_progress_monotonic(self):
        with tempfile.TemporaryDirectory() as d:
            part = pipeline._Partial(Path(d), {"progress": {"pct": 0, "stage": "", "rev": 0}, "stats": {}}, None)
            part.set(98, "重排", force=True)
            part.sup_stage = "补召回：1 个空维度再检索一次"
            part.set(55, "多平台检索 3/10")
            self.assertEqual(part.data["progress"]["pct"], 98)
            self.assertEqual(part.data["progress"]["stage"], "补召回：1 个空维度再检索一次")


if __name__ == "__main__":
    unittest.main()
