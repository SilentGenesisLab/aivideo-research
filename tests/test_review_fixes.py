"""2026-12-01 合并审查补丁的回归测试：知名平台免本地 DNS 判定、并发首次生成签名密钥、空结果不缓存、时长上限放宽不算硬约束。"""
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from refsearch import config, filters, searchers, security  # noqa: E402


class ReviewFixes(unittest.TestCase):
    def test_well_known_hosts_skip_polluted_dns(self):
        # 模拟国内 DNS 污染：被墙域名解析成 2001::1
        polluted = [(10, 1, 6, "", ("2001::1", 443, 0, 0))]
        with mock.patch.object(security.socket, "getaddrinfo", return_value=polluted), \
                mock.patch.dict(os.environ, {"ALLOW_PRIVATE_URLS": ""}):
            for u in ("https://www.youtube.com/watch?v=x", "https://youtu.be/x", "https://www.tiktok.com/@a/video/1",
                      "https://vimeo.com/1", "https://video.xx.fbcdn.net/v.mp4"):
                security.check_public_url(u)  # 不抛
            for u in ("https://evil.example.com/x", "https://youtube.com.evil.example/x"):
                with self.assertRaises(security.UnsafeURL):
                    security.check_public_url(u)
        with self.assertRaises(security.UnsafeURL):  # 字面量内网 IP、本机域名照旧拦
            security.check_public_url("http://127.0.0.1:8770/")
        with self.assertRaises(security.UnsafeURL):
            security.check_public_url("http://localhost/")

    def test_secret_concurrent_first_generation_single_value(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(config, "RUNS_DIR", Path(d)), \
                mock.patch.dict(os.environ, {"SIGNING_SECRET": "", "SIGNING_SECRET_FILE": ""}):
            got, errs = [], []

            def run():
                try:
                    got.append(security._secret())
                except Exception as e:  # noqa: BLE001
                    errs.append(e)
            ts = [threading.Thread(target=run) for _ in range(16)]
            [t.start() for t in ts]
            [t.join() for t in ts]
            self.assertFalse(errs, errs)
            self.assertEqual(len(set(got)), 1)
            self.assertEqual(list((Path(d) / "_secrets").glob("*.tmp")), [])

    def test_empty_list_not_cached(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(searchers, "_pro_cache_dir", return_value=Path(d)):
            searchers._pro_cache_put("xpc", "kw", [])
            self.assertIsNone(searchers._pro_cache_get("xpc", "kw", 3600))
            searchers._pro_cache_put("xpc", "kw", [{"a": 1}])
            self.assertEqual(searchers._pro_cache_get("xpc", "kw", 3600), [{"a": 1}])
            searchers._pro_cache_put("voe", "id", {})  # Vimeo 负缓存仍然保留
            self.assertEqual(searchers._pro_cache_get("voe", "id", 3600), {})

    def test_raised_max_duration_not_hard(self):
        self.assertFalse(filters.has_hard_duration(filters.normalize({"max_duration": 600})))
        self.assertTrue(filters.has_hard_duration(filters.normalize({"max_duration": 90})))
        self.assertFalse(filters.has_hard_duration(filters.default_filters()))


if __name__ == "__main__":
    unittest.main()
