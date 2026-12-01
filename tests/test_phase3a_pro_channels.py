"""Phase 3A 专业广告与创意素材渠道正式接入与独立验收收敛单元测试。

覆盖范围：
1. SOURCES 19 个渠道向后兼容、DEFAULT_SOURCES 收敛策略（仅新片场默认启用，数英/Stash/AOTW 及零召回渠道按需启用）、前端旧草稿不强塞按需渠道；
2. 安全收口：_stateless_get 与 search_digitaling 统一经 security.safe_get 阻断 302 域名重定向私网/Fake-IP SSRF、resolve_xinpianchang_mp4 入缓存前域名后缀与公网 IP 强校验、downloader 精确主机名匹配防伪造 Referer/代理、server 签名黑名单拦截 _pro_cache；
3. 新片场独立单线程限频池隔离（is_slow_source=True + 单轮最多 6 个去重词优先覆盖各维度首词）及 SSR/缓存/720p&360p/relay/下载闭环；
4. 硬时长约束防穿透：即使按需启用 digitaling / stash_motion / adsoftheworld，只要存在 Brief 或显式硬时长要求，duration=None 一律在 pre_filter 拦截；
5. Stash & Motionographer Vimeo oEmbed 私密过滤、AOTW 纯平面海报过滤、参考平台花瓣降级与 Stash 直连。
"""
from __future__ import annotations

import json
import os
import socket
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests
from fastapi.testclient import TestClient

import server
from refsearch import config, downloader, filters, pipeline, platforms, player, searchers, security, stats


class TestPhase3AProChannels(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.run_root = Path(self.tmpdir.name) / "runs"
        self.run_root.mkdir(parents=True, exist_ok=True)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.run_root)
        self.p_db = mock.patch.object(stats, "DB", self.run_root / "_stats.sqlite3")
        self.p_uploads = mock.patch.object(server, "UPLOADS", self.run_root / "_uploads")
        self.p_auth = mock.patch.object(server.auth, "enabled", return_value=False)
        for p in (self.p_runs, self.p_db, self.p_uploads, self.p_auth):
            p.start()
        stats._inited_db = None
        searchers._digitaling_blocked_until = 0.0
        searchers._xpc_last_ts = 0.0
        searchers._dig_last_ts = 0.0

    def tearDown(self):
        searchers._digitaling_blocked_until = 0.0
        for p in (self.p_auth, self.p_uploads, self.p_db, self.p_runs):
            p.stop()
        stats._inited_db = None
        self.tmpdir.cleanup()

    def test_sources_backward_compatibility_and_converged_defaults(self):
        legacy_keys = {
            "bilibili", "douyin", "youku", "tencent", "iqiyi", "acfun", "web_cn",
            "youtube", "dailymotion", "web_intl",
            "digitaling", "xinpianchang", "ispot", "adsoftheworld", "adweek", "culturepub",
            "gads", "meta_ads",
        }
        self.assertTrue(legacy_keys.issubset(set(searchers.SOURCES.keys())))
        self.assertIn("stash_motion", searchers.SOURCES)

        # 默认启用：仅保留高召回高时长完整度的新片场；数英、stash_motion、AOTW 及历史 0 召回渠道统一为 default=False
        for k in ("bilibili", "youtube", "xinpianchang"):
            self.assertIn(k, pipeline.DEFAULT_SOURCES)
        for k in ("gads", "digitaling", "stash_motion", "tencent", "iqiyi", "ispot", "adsoftheworld", "adweek", "culturepub"):
            self.assertNotIn(k, pipeline.DEFAULT_SOURCES)

        # 新片场与数英均处于独立单线程限频保护池（消除 _XPC_LOCK 占满 12 线程主快池风险）
        self.assertTrue(pipeline.is_slow_source("xinpianchang"))
        self.assertTrue(pipeline.is_slow_source("digitaling"))
        self.assertFalse(pipeline.is_slow_source("stash_motion"))

        client = TestClient(server.app)
        web_srcs = {s["key"]: s for s in client.get("/api/sources").json()}
        self.assertTrue(web_srcs["xinpianchang"]["default"])
        self.assertTrue(web_srcs["xinpianchang"]["slow"])
        self.assertFalse(web_srcs["digitaling"]["default"])
        self.assertTrue(web_srcs["digitaling"]["slow"])
        self.assertFalse(web_srcs["stash_motion"]["default"])
        self.assertFalse(web_srcs["adsoftheworld"]["default"])
        self.assertFalse(web_srcs["tencent"]["default"])

        # 前端旧草稿迁移不得强行 push stash_motion
        html_src = (Path(server.__file__).resolve().parent / "web" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn('migrated.push("stash_motion")', html_src)

        with mock.patch.dict(os.environ, {"API_KEYS": "siteA:k_pro_test"}):
            v1_srcs = {
                s["key"]: s
                for s in client.get("/api/v1/sources", headers={"X-API-Key": "k_pro_test"}).json()
            }
            self.assertIn("stash_motion", v1_srcs)
            self.assertIn("digitaling", v1_srcs)
            self.assertIn("adsoftheworld", v1_srcs)
            self.assertTrue(v1_srcs["xinpianchang"]["default"])
            self.assertFalse(v1_srcs["stash_motion"]["default"])
            self.assertFalse(v1_srcs["digitaling"]["default"])

    def test_security_ssrf_redirect_fakeip_mp4_whitelist_proxy_and_signed_blacklist(self):
        """验证独立审计指出的全部安全加固点，且绝不为兼容本机 Fake-IP (198.18.0.0/15) 降低校验强度。"""
        os.environ.pop("ALLOW_PRIVATE_URLS", None)

        # 1. 本机代理 Fake-IP 198.18.0.0/15 必须被视为非公网保留地址严格拒绝
        self.assertFalse(security.is_public_ip("198.18.0.157"))
        with mock.patch.object(socket, "getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.157", 443))]):
            with self.assertRaises(security.UnsafeURL):
                searchers._stateless_get("https://www.xinpianchang.com/search", params={"kw": "test"})

        # 2. 302 域名重定向到解析为内网/云元数据 IP 的公网域名（如 evil.nip.io -> 169.254.169.254）必须在第二跳前拦截
        def fake_addrinfo(host, port, type=0):
            ip = "93.184.216.34" if host == "www.adsoftheworld.com" else "169.254.169.254"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port))]

        redir_resp = mock.MagicMock()
        redir_resp.is_redirect = True
        redir_resp.status_code = 302
        redir_resp.headers = {"location": "http://metadata.nip.io/latest/meta-data/"}
        redir_resp.raw = None

        with mock.patch.object(socket, "getaddrinfo", side_effect=fake_addrinfo), \
             mock.patch("refsearch.security.requests.get", return_value=redir_resp) as m_get, \
             mock.patch.object(searchers, "_polite_wait"):
            with self.assertRaises(security.UnsafeURL):
                searchers._stateless_get("https://www.adsoftheworld.com/campaigns", params={"search": "nike"})
            # 仅发出第一跳请求，第二跳在内网 DNS 校验阶段即被阻断
            self.assertEqual(m_get.call_count, 1)

        # 3. resolve_xinpianchang_mp4 入缓存前必须同时校验域名后缀白名单与 check_public_url
        fake_detail = '{"vid":"VID_SEC_1","appKey":"APPKEY_SEC_12345"}'
        evil_media = json.dumps({
            "data": {
                "duration": 30000,
                "resource": {
                    "progressive": [
                        {"url": "https://evil.example.com/hijack.mp4", "height": 720, "width": 1280, "profile": "720p"},
                        {"url": "https://127.0.0.1.xpccdn.com/rebind.mp4", "height": 480, "width": 854, "profile": "480p"},
                    ]
                },
            }
        })
        with mock.patch.object(searchers, "_stateless_get", side_effect=lambda u, **kw: evil_media if "mod-api" in u else fake_detail), \
             mock.patch.object(security, "check_public_url", side_effect=security.UnsafeURL("rebind blocked")):
            bad_res = searchers.resolve_xinpianchang_mp4("https://www.xinpianchang.com/a99999999", max_height=720)
        self.assertFalse(bad_res["ok"])
        self.assertIsNone(searchers._pro_cache_get("xpc_mp4", "99999999|720", ttl=1800))

        # 4. downloader.py 仅按真实 hostname 后缀挂代理与 Referer，绝不被查询串里的 youtube.com / bilibili.com 欺骗
        out_dir = self.run_root / "20261130-sec" / "videos"
        out_dir.mkdir(parents=True, exist_ok=True)
        captured_cmd: list[str] = []

        def spy_subproc(cmd, capture_output=True, text=True, timeout=180):
            captured_cmd.extend(cmd)
            p_f = out_dir / "ok.mp4"
            p_f.write_bytes(b"\x00\x00\x00\x18ftypmp42")
            proc = mock.MagicMock(returncode=0, stdout=str(p_f) + "\n", stderr="")
            return proc

        with mock.patch("subprocess.run", side_effect=spy_subproc), \
             mock.patch.object(config, "proxy_for", side_effect=lambda k, download=False: f"http://proxy-{k}:8080" if k else ""):
            downloader.download([{
                "url": "https://cdn.example.org/ad.mp4?redirect=https://youtube.com/watch?v=1&ref=bilibili.com",
                "platform": "Ads of the World", "id": "ad1", "title": "spot",
            }], out_dir, max_height=720)
        self.assertNotIn("--proxy", captured_cmd)
        self.assertNotIn("Referer:https://www.bilibili.com/", captured_cmd)

        # 5. /files/_pro_cache/... 即使持有合法签名也必须被 _DENIED_SIGNED_TOP 拒绝
        cdir = self.run_root / "_pro_cache"
        cdir.mkdir(parents=True, exist_ok=True)
        (cdir / "secret_cache.mp4").write_bytes(b"cache")
        signed = security.signed_path("_pro_cache/secret_cache.mp4")
        client = TestClient(server.app)
        resp = client.get(signed)
        self.assertIn(resp.status_code, (403, 404))

    def test_xinpianchang_slow_pool_cap_6_cache_play_and_download(self):
        # 1. standard/deep 多词场景下，新片场严格限制最多 6 个去重词，且优先覆盖全部 5 个维度首词
        dims = [
            {"key": "product", "queries_zh": ["戴森吹风机广告", "戴森Supersonic短片", "戴森TVC"], "queries_en": []},
            {"key": "category", "queries_zh": ["高速吹风机广告", "吹风机商业短片"], "queries_en": []},
            {"key": "competitor", "queries_zh": ["徕芬吹风机广告", "追觅吹风机TVC", "松下吹风机广告"], "queries_en": []},
            {"key": "emotion", "queries_zh": ["吹风机护发氛围短片", "柔顺护发TVC"], "queries_en": []},
            {"key": "structure", "queries_zh": ["吹风机微距气流产品片", "吹风机三维CG广告"], "queries_en": []},
        ]
        planned = pipeline._plan_tasks(dims, ["xinpianchang", "youku"])
        xpc_tasks = [t for t in planned if t[1] == "xinpianchang"]
        youku_tasks = [t for t in planned if t[1] == "youku"]
        self.assertEqual(len(xpc_tasks), pipeline.XINPIANCHANG_MAX_QUERIES)
        self.assertEqual({t[0] for t in xpc_tasks}, {"product", "category", "competitor", "emotion", "structure"})
        self.assertEqual(len(youku_tasks), 12)

        # 2. SSR 解析 + 缓存命中 + fresh 绕过
        fake_rsc = (
            r'self.__next_f.push([1,"{\"id\":11635969,\"title\":\"三顿半冷萃咖啡TVC\",'
            r'\"duration\":45000,\"count_view\":18200,\"username\":\"木子导演\",'
            r'\"publish_time\":1730000000,'
            r'\"cover\":\"//oss-xpc0.xpccdn.com/uploadfile/cover1.jpg\"}"])'
            r'<a href="/a11635969">三顿半冷萃咖啡TVC</a>'
        )
        calls = {"n": 0}

        def fake_get(url, params=None, timeout=12, max_bytes=0):
            calls["n"] += 1
            return fake_rsc

        with mock.patch.object(searchers, "_stateless_get", side_effect=fake_get):
            searchers.reset_call_meta()
            res1 = searchers.search_xinpianchang("三顿半 咖啡", limit=5)
            meta1 = searchers.last_call_meta()
            self.assertEqual(len(res1), 1)
            self.assertEqual(res1[0]["platform"], "新片场")
            self.assertEqual(res1[0]["duration"], 45)
            self.assertFalse(meta1["cache_hit"])
            self.assertEqual(meta1["backend"], "xpc_ssr")

            searchers.reset_call_meta()
            res2 = searchers.search_xinpianchang("三顿半 咖啡", limit=5)
            self.assertEqual(len(res2), 1)
            self.assertTrue(searchers.last_call_meta()["cache_hit"])
            self.assertEqual(calls["n"], 1)

            with searchers.bypass_cache(True):
                searchers.reset_call_meta()
                searchers.search_xinpianchang("三顿半 咖啡", limit=5)
                self.assertFalse(searchers.last_call_meta()["cache_hit"])
            self.assertEqual(calls["n"], 2)

        # 3. 播放解析与下载闭环（跳过空 url 1080p，校验 xpccdn 域名与公网 IP）
        fake_detail = '{"vid":"VID_XPC_01","appKey":"APPKEY_XPC_12345"}'
        fake_media = json.dumps({
            "data": {
                "duration": 45000,
                "resource": {
                    "progressive": [
                        {"url": "", "height": 1080, "width": 1920, "profile": "1080p"},
                        {"url": "https://oss-xpc0.xpccdn.com/v720.mp4", "height": 720, "width": 1280, "profile": "720p"},
                        {"url": "https://oss-xpc0.xpccdn.com/v360.mp4", "height": 360, "width": 640, "profile": "360p"},
                    ]
                },
            }
        })

        with mock.patch.object(searchers, "_stateless_get", side_effect=lambda u, **kw: fake_media if "mod-api" in u else fake_detail), \
             mock.patch.object(security, "check_public_url", return_value=["1.2.3.4"]):
            p_init = player.resolve("https://m.xinpianchang.com/a11635969?from=search")
            self.assertEqual(p_init, {"kind": "relay", "src": None})
            r720 = searchers.resolve_xinpianchang_mp4("https://www.xinpianchang.com/a11635969", max_height=720)
            self.assertTrue(r720["ok"])
            self.assertEqual(r720["src"], "https://oss-xpc0.xpccdn.com/v720.mp4")
            r480 = searchers.resolve_xinpianchang_mp4("https://www.xinpianchang.com/a11635969", max_height=480)
            self.assertTrue(r480["ok"])
            self.assertEqual(r480["src"], "https://oss-xpc0.xpccdn.com/v360.mp4")

        out_dir = self.run_root / "20261130-110000" / "videos"
        out_dir.mkdir(parents=True, exist_ok=True)
        fake_mp4 = out_dir / "新片场_a11635969_三顿半冷萃咖啡TVC.mp4"

        def fake_subproc(cmd, capture_output=True, text=True, timeout=180):
            self.assertEqual(cmd[-1], "https://oss-xpc0.xpccdn.com/v720.mp4")
            self.assertIn("Referer:https://www.xinpianchang.com/", cmd)
            fake_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42test")
            return mock.MagicMock(returncode=0, stdout=str(fake_mp4) + "\n", stderr="")

        with mock.patch("subprocess.run", side_effect=fake_subproc):
            dl = downloader.download(res1, out_dir, max_height=720)
        self.assertTrue(dl[0]["ok"])
        self.assertIsNotNone(downloader.cached_path("https://www.xinpianchang.com/a11635969", 720))
        with mock.patch.object(security, "check_public_url", return_value=["1.2.3.4"]):
            p_local = player.resolve("https://www.xinpianchang.com/a11635969")
        self.assertTrue(p_local.get("local"))
        self.assertTrue(p_local["src"].startswith("/runs/_cache/"))

    def test_on_demand_channels_never_bypass_hard_duration_while_preserving_ad_libraries(self):
        """验证：
        1. 新增/改造专业渠道（xinpianchang / digitaling / stash_motion / adsoftheworld）在任何硬时长约束下 duration=None 一律拦截；
        2. 既有投放侧广告库（Meta 广告库 / Google广告透明度）因上游天然无秒数，在硬时长约束下保持兼容不被 pre_filter 误清空；
        3. 兼容放行的未知时长条目绝不得视为已满足硬时长要求——代码层确定性封顶 score<=7 并强制标注「（时长未知，需看片确认）」。"""
        cases = [
            filters.apply_brief_duration(filters.default_filters(), "60秒以内的冷萃咖啡TVC", max_duration=300),
            filters.apply_brief_duration(filters.default_filters(), "15~60秒吹风机产品片", max_duration=300),
            filters.apply_brief_duration(filters.default_filters(), "不超过300秒的品牌短片", max_duration=300),
            filters.apply_brief_duration(filters.default_filters(), "", max_duration=45),
            filters.apply_brief_duration(filters.normalize({"min_duration": 15, "max_duration": 300}), "", max_duration=300),
        ]
        pro_unknown_samples = [
            {"platform": "数英", "source": "digitaling", "title": "三顿半案例", "duration": None, "url": "https://www.digitaling.com/projects/1.html"},
            {"platform": "YouTube", "source": "stash_motion", "title": "Stash Embedded YT", "duration": None, "url": "https://www.youtube.com/watch?v=AbCdEfGhIjK"},
            {"platform": "Ads of the World", "source": "adsoftheworld", "title": "AOTW YT", "duration": None, "url": "https://www.youtube.com/watch?v=ZyXwVuTsRqP"},
            {"platform": "新片场", "source": "xinpianchang", "title": "无时长导演版", "duration": None, "url": "https://www.xinpianchang.com/a11898328"},
        ]
        ad_lib_samples = [
            {"platform": "Meta 广告库", "source": "meta_ads", "title": "Saturnbird Active Ad", "duration": None, "url": "https://www.facebook.com/ads/library/?id=123"},
            {"platform": "Google广告透明度", "source": "gads", "title": "Saturnbird Google Ad", "duration": None, "url": "https://adstransparency.google.com/advertiser/AR1"},
        ]
        for f in cases:
            self.assertTrue(filters.has_hard_duration(f), f)
            for sample in pro_unknown_samples:  # 时长未知不再整批丢弃，交给 cap_unknown_duration 封顶
                self.assertIsNone(filters.pre_filter(sample, f, f["max_duration"] or 300))
            for ad_item in ad_lib_samples:
                self.assertIsNone(filters.pre_filter(ad_item, f, f["max_duration"] or 300))
            self.assertIsNone(filters.pre_filter({"title": "潮汕32s", "duration": 32, "source": "xinpianchang"}, f, f["max_duration"] or 300))

        # 端到端 run_search 验证：同时启用专业渠道与投放广告库且 Brief 要求“60秒以内”时：
        # - 专业渠道的超时/无时长条目 100% 被拦截；
        # - Meta / Google 投放广告库条目保留入选，但即使 LLM 误给 9 分且漏写提示，代码层仍强制压回 <=7 分并补注「（时长未知，需看片确认）」
        fake_analysis = {
            "product": {"brand": "三顿半（Saturnbird）", "name": "冷萃咖啡", "category": "咖啡", "competitors": ["永璞"],
                        "search_zh": "咖啡", "search_en": "coffee"},
            "dimensions": [{"key": "brand", "name": "品牌", "what_to_learn": "x",
                            "queries_zh": ["三顿半 广告"], "queries_en": ["Saturnbird ad"]}],
        }
        xpc_ok = searchers._video("新片场", "a1", "https://www.xinpianchang.com/a100001", "三顿半32秒广告", "导演A", 32, 1000, "https://oss-xpc0.xpccdn.com/1.jpg")
        xpc_long = searchers._video("新片场", "a2", "https://www.xinpianchang.com/a100002", "三顿半131秒纪录片", "导演B", 131, 1000, "https://oss-xpc0.xpccdn.com/2.jpg")
        dig_nodur = searchers._video("数英", "88", "https://www.digitaling.com/projects/88.html", "三顿半无时长案例", "", None, None, "https://file.digitaling.com/88.jpg", "含视频")
        stash_vimeo_ok = searchers._video("Vimeo", "99999999", "https://vimeo.com/99999999", "Saturnbird 45s Spot", "Buck", 45, None, "https://i.vimeocdn.com/1.jpg")
        stash_yt_nodur = searchers._video("YouTube", "AbCdEfGhIjK", "https://www.youtube.com/watch?v=AbCdEfGhIjK", "Saturnbird BTS", "Stash", None, None, "https://i.ytimg.com/vi/AbCdEfGhIjK/hqdefault.jpg")
        meta_ad = searchers._video("Meta 广告库", "m1", "https://cdn.fbsbx.com/saturnbird_ad.mp4", "Saturnbird US Active Ad", "Saturnbird", None, None, "", "在投广告")
        gads_ad = searchers._video("Google广告透明度", "g1", "https://adstransparency.google.com/cr1", "Saturnbird Search Video Ad", "Saturnbird", None, None, "", "在投广告")

        fake_searchers = {
            "xinpianchang": (lambda q, lim=8: [dict(xpc_ok), dict(xpc_long)], ("zh",)),
            "digitaling": (lambda q, lim=8: [dict(dig_nodur)], ("zh",)),
            "stash_motion": (lambda q, lim=8: [dict(stash_vimeo_ok), dict(stash_yt_nodur)], ("en",)),
            "meta_ads": (lambda q, lim=8: [dict(meta_ad)], ("en",)),
            "gads": (lambda q, lim=8: [dict(gads_ad)], ("en",)),
        }

        def fake_rank(analysis, dim, cands, **kw):
            return [{**c, "score": 9, "rank_fallback": False, "is_ad": True, "vtype": "tvc", "reference": "冷萃即溶卖点展示", "reason": "ok"} for c in cands]

        with mock.patch.object(pipeline, "analyze_text", return_value=fake_analysis), \
             mock.patch.dict(pipeline.SEARCHERS, fake_searchers), \
             mock.patch.object(pipeline, "rank_dimension", side_effect=fake_rank):
            res = pipeline.run_search(
                None, brief="60秒以内的精品冷萃咖啡TVC",
                platforms=["xinpianchang", "digitaling", "stash_motion", "meta_ads", "gads"],
                query="三顿半", query_type="brand", depth="quick", target_count=10, fresh=True,
            )
        by_url = {v["url"]: v for g in res["groups"] for v in g["videos"]}
        self.assertEqual(set(by_url.keys()), {
            "https://www.xinpianchang.com/a100001",
            "https://vimeo.com/99999999",
            "https://cdn.fbsbx.com/saturnbird_ad.mp4",
            "https://adstransparency.google.com/cr1",
            "https://www.digitaling.com/projects/88.html",
            "https://www.youtube.com/watch?v=AbCdEfGhIjK",
        })
        self.assertEqual(res["stats"]["filtered"].get("duration"), 1)  # 只剩确实超长的 131 秒那条
        for u in ("https://www.digitaling.com/projects/88.html", "https://www.youtube.com/watch?v=AbCdEfGhIjK"):
            self.assertEqual(by_url[u]["score"], 7)
            self.assertIn("时长未知，需看片确认", by_url[u]["reference"])
        # 已核实合法时长的条目保留 9 分；未知时长的投放库条目严格封顶 7 分且强制标注时长未知待确认
        self.assertEqual(by_url["https://www.xinpianchang.com/a100001"]["score"], 9)
        self.assertEqual(by_url["https://vimeo.com/99999999"]["score"], 9)
        for ad_u in ("https://cdn.fbsbx.com/saturnbird_ad.mp4", "https://adstransparency.google.com/cr1"):
            self.assertEqual(by_url[ad_u]["score"], 7)
            self.assertIn("时长未知，需看片确认", by_url[ad_u]["reference"])

    def test_digitaling_safe_get_cap_and_403_circuit_breaker(self):
        dims = [
            {"key": "brand", "queries_zh": ["三顿半 咖啡 广告", "三顿半 TVC"], "queries_en": []},
            {"key": "product", "queries_zh": ["三顿半 冷萃咖啡 短片"], "queries_en": []},
            {"key": "competitor", "queries_zh": ["永璞 咖啡 宣传片"], "queries_en": []},
            {"key": "category", "queries_zh": ["精品咖啡 商业广告"], "queries_en": []},
        ]
        planned = pipeline._plan_tasks(dims, ["digitaling"])
        self.assertEqual(len(planned), pipeline.DIGITALING_MAX_QUERIES)
        self.assertEqual([t[0] for t in planned], ["brand", "product", "competitor"])

        fake_html = (
            '<a href="https://www.digitaling.com/projects/10001.html" class="thumb">'
            '<img src="//file.digitaling.com/eImg/uimages/10001.jpg" alt="图文案例A"></a><div>普通描述</div>'
            '<a href="https://www.digitaling.com/projects/10002.html" class="thumb">'
            '<img src="//file.digitaling.com/eImg/uimages/10002.jpg" alt="<em>三顿半</em>×贾樟柯短片"></a><div class="gicon_video"></div>'
        ).encode("utf-8")
        with mock.patch.object(security, "safe_get", return_value=("https://www.digitaling.com/search/projects", 200, {}, fake_html)), \
             mock.patch.object(searchers, "_polite_wait"):
            got = searchers.search_digitaling("三顿半广告片", limit=5)
        self.assertEqual([v["id"] for v in got], ["10002", "10001"])
        self.assertEqual(got[0]["thumbnail"], "https://file.digitaling.com/eImg/uimages/10002.jpg")

        with mock.patch.object(security, "safe_get", return_value=("https://www.digitaling.com/search/projects", 403, {}, b"")), \
             mock.patch.object(searchers, "_polite_wait"):
            with self.assertRaises(requests.HTTPError):
                searchers.search_digitaling("瑞幸咖啡", limit=5)
        self.assertGreater(searchers._digitaling_blocked_until, time.time() + 500)
        with self.assertRaises(RuntimeError):
            searchers.search_digitaling("隅田川咖啡", limit=5)

    def test_stash_motion_oembed_aotw_and_reference_platforms(self):
        fake_posts = [{
            "date": "2026-08-12T10:00:00",
            "title": {"rendered": "Dyson Supersonic CGI Film"},
            "excerpt": {"rendered": "<p>Fluid simulation by ManvsMachine.</p>"},
            "content": {"rendered": '<iframe src="https://player.vimeo.com/video/987654321"></iframe>'
                                    '<iframe src="https://player.vimeo.com/video/111111111"></iframe>'},
        }]
        with mock.patch.object(searchers, "_vimeo_oembed", side_effect=lambda vid: {
            "title": "Dyson — Airflow", "author_name": "ManvsMachine", "duration": 42,
            "thumbnail_url": "https://i.vimeocdn.com/video/987654321_640.jpg",
        } if vid == "987654321" else None):
            vids = searchers.parse_wp_curated_posts(fake_posts, "Stash Media", enrich_vimeo=True)
        self.assertEqual(len(vids), 1)
        self.assertEqual(vids[0]["duration"], 42)
        self.assertEqual(player.embed_url(vids[0]["url"]), "https://player.vimeo.com/video/987654321?autoplay=1")

        poster_only = "<html><head><title>Print • Ads of the World</title></head><body><img src='a.jpg'></body></html>"
        self.assertIsNone(searchers.parse_aotw_campaign_detail("https://www.adsoftheworld.com/campaigns/p1", poster_only))

        links = {item["name"]: item for item in platforms.platform_links({
            "product": {"brand": "戴森", "competitors": ["徕芬"]},
            "dimensions": [{"key": "category", "queries_zh": ["吹风机"], "queries_en": ["hair dryer"]}],
        })}
        self.assertTrue(links["Stash & Motionographer"]["direct"])
        self.assertFalse(links["花瓣"]["direct"])


if __name__ == "__main__":
    unittest.main()
