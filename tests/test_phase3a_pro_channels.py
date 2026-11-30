"""Phase 3A 专业广告与创意素材渠道正式接入单元测试。

覆盖范围：
1. SOURCES 19 个渠道向后兼容、DEFAULT_SOURCES 默认集合调整、/api/sources 与 /api/v1/sources 契约兼容；
2. 新片场 SSR(RSC) 列表解析、磁盘缓存与 fresh 绕过、720p/360p 免登直链解析（严格跳过 1080p/4K 空地址）、player.resolve 与 downloader.download 全链路；
3. 数英核心词拆分、https 封面归一化、SLOW_SOURCES 单线程限频去重（<=3 词）与 403 冷却熔断；
4. Stash & Motionographer 公开 WP REST + Vimeo oEmbed 富化（过滤私密/失效视频）及 Ads of the World 战役页视频提取（过滤平面海报）；
5. 参考平台列表（Stash & Motionographer 直连启用、失效花瓣直抓下调为搜索外链）。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests
from fastapi.testclient import TestClient

import server
from refsearch import auth, config, downloader, pipeline, platforms, player, searchers, security, stats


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

    def test_sources_backward_compatibility_and_defaults(self):
        legacy_keys = {
            "bilibili", "douyin", "youku", "tencent", "iqiyi", "acfun", "web_cn",
            "youtube", "dailymotion", "web_intl",
            "digitaling", "xinpianchang", "ispot", "adsoftheworld", "adweek", "culturepub",
            "gads", "meta_ads",
        }
        self.assertTrue(legacy_keys.issubset(set(searchers.SOURCES.keys())))
        self.assertIn("stash_motion", searchers.SOURCES)

        # 默认启用：新片场、stash_motion、数英均启用；历史 0 召回及高延迟按需渠道默认关闭
        for k in ("bilibili", "youtube", "xinpianchang", "stash_motion", "digitaling"):
            self.assertIn(k, pipeline.DEFAULT_SOURCES)
        for k in ("gads", "tencent", "iqiyi", "ispot", "adsoftheworld", "adweek", "culturepub"):
            self.assertNotIn(k, pipeline.DEFAULT_SOURCES)

        client = TestClient(server.app)
        web_srcs = {s["key"]: s for s in client.get("/api/sources").json()}
        self.assertTrue(web_srcs["xinpianchang"]["default"])
        self.assertFalse(web_srcs["xinpianchang"]["slow"])
        self.assertTrue(web_srcs["stash_motion"]["default"])
        self.assertFalse(web_srcs["stash_motion"]["slow"])
        self.assertTrue(web_srcs["digitaling"]["default"])
        self.assertTrue(web_srcs["digitaling"]["slow"])
        self.assertFalse(web_srcs["adsoftheworld"]["default"])
        self.assertFalse(web_srcs["tencent"]["default"])

        with mock.patch.dict(os.environ, {"API_KEYS": "siteA:k_pro_test"}):
            v1_srcs = {
                s["key"]: s
                for s in client.get("/api/v1/sources", headers={"X-API-Key": "k_pro_test"}).json()
            }
            self.assertIn("stash_motion", v1_srcs)
            self.assertIn("adsoftheworld", v1_srcs)
            self.assertIn("ispot", v1_srcs)
            self.assertTrue(v1_srcs["stash_motion"]["default"])
            self.assertFalse(v1_srcs["adsoftheworld"]["default"])

    def test_xinpianchang_ssr_cache_play_and_download(self):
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
            self.assertEqual(res1[0]["url"], "https://www.xinpianchang.com/a11635969")
            self.assertEqual(res1[0]["duration"], 45)
            self.assertEqual(res1[0]["views"], 18200)
            self.assertEqual(res1[0]["thumbnail"], "https://oss-xpc0.xpccdn.com/uploadfile/cover1.jpg")
            self.assertFalse(meta1["cache_hit"])
            self.assertEqual(meta1["backend"], "xpc_ssr")

            # 第二次命中缓存，不发网络请求
            searchers.reset_call_meta()
            res2 = searchers.search_xinpianchang("三顿半 咖啡", limit=5)
            meta2 = searchers.last_call_meta()
            self.assertEqual(len(res2), 1)
            self.assertTrue(meta2["cache_hit"])
            self.assertEqual(calls["n"], 1)

            # fresh=True 绕过缓存
            with searchers.bypass_cache(True):
                searchers.reset_call_meta()
                searchers.search_xinpianchang("三顿半 咖啡", limit=5)
                self.assertFalse(searchers.last_call_meta()["cache_hit"])
            self.assertEqual(calls["n"], 2)

        # 播放器解析：严格跳过空 url 的 1080p 登录门禁流，按 max_height 选 720p 或 360p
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

        def fake_resolve_get(url, params=None, timeout=10, max_bytes=0):
            return fake_media if "mod-api.xinpianchang.com" in url else fake_detail

        with mock.patch.object(searchers, "_stateless_get", side_effect=fake_resolve_get), \
             mock.patch.object(security, "check_public_url", return_value=["1.2.3.4"]):
            # 未缓存时新片场直接返回 relay（避免浏览器跨域无 Referer 触发 xpccdn 403 及无意义的 yt-dlp 探测耗时）
            p_init = player.resolve("https://m.xinpianchang.com/a11635969?from=search")
            self.assertEqual(p_init, {"kind": "relay", "src": None})
            r720 = searchers.resolve_xinpianchang_mp4("https://www.xinpianchang.com/a11635969", max_height=720)
            self.assertTrue(r720["ok"])
            self.assertEqual(r720["src"], "https://oss-xpc0.xpccdn.com/v720.mp4")
            r480 = searchers.resolve_xinpianchang_mp4("https://www.xinpianchang.com/a11635969", max_height=480)
            self.assertTrue(r480["ok"])
            self.assertEqual(r480["src"], "https://oss-xpc0.xpccdn.com/v360.mp4")

        # downloader.download：将解析出的直链交给安全下载子进程，但按作品页 canonical URL 写入 _downloads.json
        out_dir = self.run_root / "20261130-110000" / "videos"
        out_dir.mkdir(parents=True, exist_ok=True)
        fake_mp4 = out_dir / "新片场_a11635969_三顿半冷萃咖啡TVC.mp4"

        def fake_subproc(cmd, capture_output=True, text=True, timeout=180):
            self.assertEqual(cmd[-1], "https://oss-xpc0.xpccdn.com/v720.mp4")
            self.assertIn("Referer:https://www.xinpianchang.com/", cmd)
            fake_mp4.write_bytes(b"\x00\x00\x00\x18ftypmp42test")
            proc = mock.MagicMock()
            proc.returncode = 0
            proc.stdout = str(fake_mp4) + "\n"
            proc.stderr = ""
            return proc

        with mock.patch("subprocess.run", side_effect=fake_subproc):
            dl = downloader.download(res1, out_dir, max_height=720)
        self.assertTrue(dl[0]["ok"])
        self.assertIsNotNone(downloader.cached_path("https://www.xinpianchang.com/a11635969", 720))
        with mock.patch.object(security, "check_public_url", return_value=["1.2.3.4"]):
            p_local = player.resolve("https://www.xinpianchang.com/a11635969")
        self.assertTrue(p_local.get("local"))
        self.assertTrue(p_local["src"].startswith("/runs/_cache/"))

    def test_digitaling_slow_pool_cap_and_403_circuit_breaker(self):
        self.assertTrue(pipeline.is_slow_source("digitaling"))
        dims = [
            {"key": "brand", "queries_zh": ["三顿半 咖啡 广告", "三顿半 TVC"], "queries_en": []},
            {"key": "product", "queries_zh": ["三顿半 冷萃咖啡 短片"], "queries_en": []},
            {"key": "competitor", "queries_zh": ["永璞 咖啡 宣传片"], "queries_en": []},
            {"key": "category", "queries_zh": ["精品咖啡 商业广告"], "queries_en": []},
            {"key": "emotion", "queries_zh": ["清晨 咖啡 创意短片"], "queries_en": []},
        ]
        planned = pipeline._plan_tasks(dims, ["digitaling", "xinpianchang"])
        dig_tasks = [t for t in planned if t[1] == "digitaling"]
        xpc_tasks = [t for t in planned if t[1] == "xinpianchang"]
        # brand 的两个词核心 token 含重复，且总数严格不超过 DIGITALING_MAX_QUERIES=3
        self.assertEqual(len(dig_tasks), pipeline.DIGITALING_MAX_QUERIES)
        self.assertEqual([t[0] for t in dig_tasks], ["brand", "product", "competitor"])
        self.assertEqual(len(xpc_tasks), 6)

        # HTML 解析：修复 // 缩略图并把含视频排在图文前
        fake_html = '''
        <a href="https://www.digitaling.com/projects/10001.html" class="thumb">
          <img src="//file.digitaling.com/eImg/uimages/10001.jpg" alt="图文案例A">
        </a><div>普通描述</div>
        <a href="https://www.digitaling.com/projects/10002.html" class="thumb">
          <img src="//file.digitaling.com/eImg/uimages/10002.jpg" alt="<em>三顿半</em>×贾樟柯短片">
        </a><div class="gicon_video"></div>
        '''
        ok_resp = mock.MagicMock()
        ok_resp.status_code = 200
        ok_resp.text = fake_html
        ok_resp.raise_for_status.return_value = None
        with mock.patch.object(searchers._direct, "get", return_value=ok_resp), \
             mock.patch.object(searchers, "_polite_wait"):
            got = searchers.search_digitaling("三顿半广告片", limit=5)
        self.assertEqual([v["id"] for v in got], ["10002", "10001"])
        self.assertEqual(got[0]["description"], "含视频")
        self.assertEqual(got[0]["thumbnail"], "https://file.digitaling.com/eImg/uimages/10002.jpg")
        self.assertEqual(got[0]["title"], "三顿半×贾樟柯短片")

        # 403 触发 600s 冷却，后续新词立即抛冷却异常（供慢渠道单错熔断跳过剩余词）
        r403 = mock.MagicMock()
        r403.status_code = 403
        r403.raise_for_status.side_effect = requests.HTTPError("403 Forbidden")
        with mock.patch.object(searchers._direct, "get", return_value=r403), \
             mock.patch.object(searchers, "_polite_wait"):
            with self.assertRaises(requests.HTTPError):
                searchers.search_digitaling("瑞幸咖啡", limit=5)
        self.assertGreater(searchers._digitaling_blocked_until, time.time() + 500)
        with self.assertRaises(RuntimeError):
            searchers.search_digitaling("隅田川咖啡", limit=5)

    def test_stash_motion_oembed_and_aotw_video_extraction(self):
        fake_posts = [
            {
                "date": "2026-08-12T10:00:00",
                "title": {"rendered": "Dyson Supersonic CGI Film"},
                "excerpt": {"rendered": "<p>Fluid simulation by ManvsMachine.</p>"},
                "content": {"rendered": '<iframe src="https://player.vimeo.com/video/987654321"></iframe>'
                                        '<iframe src="https://player.vimeo.com/video/111111111"></iframe>'},
            },
            {
                "date": "2026-09-01T08:00:00",
                "title": {"rendered": " Braun Industrial Spot"},
                "excerpt": {"rendered": "<p>Precision product cinematography.</p>"},
                "content": {"rendered": '<iframe src="https://www.youtube.com/embed/dQw4w9WgXcQ"></iframe>'},
            },
        ]

        def fake_oembed(vid: str):
            if vid == "987654321":
                return {
                    "title": "Dyson Supersonic — Airflow",
                    "author_name": "ManvsMachine",
                    "duration": 42,
                    "thumbnail_url": "https://i.vimeocdn.com/video/987654321_640.jpg",
                }
            return None  # 111111111 模拟私密/已删除视频，必须被过滤

        with mock.patch.object(searchers, "_vimeo_oembed", side_effect=fake_oembed):
            vids = searchers.parse_wp_curated_posts(fake_posts, "Stash Media", enrich_vimeo=True)
        self.assertEqual(len(vids), 2)
        self.assertEqual(vids[0]["platform"], "Vimeo")
        self.assertEqual(vids[0]["url"], "https://vimeo.com/987654321")
        self.assertEqual(vids[0]["duration"], 42)
        self.assertEqual(player.embed_url(vids[0]["url"]), "https://player.vimeo.com/video/987654321?autoplay=1")
        self.assertEqual(vids[1]["platform"], "YouTube")
        self.assertEqual(vids[1]["url"], "https://www.youtube.com/watch?v=dQw4w9WgXcQ")

        # Ads of the World：纯平面案例返回 None，含 YouTube/Vimeo 正片提取成功
        poster_only = "<html><head><title>Print Poster • Ads of the World</title></head><body><img src='a.jpg'></body></html>"
        self.assertIsNone(searchers.parse_aotw_campaign_detail("https://www.adsoftheworld.com/campaigns/p1", poster_only))
        video_camp = (
            '<html><head><title>Nike Winning • Ads of the World</title>'
            '<meta property="og:description" content="Global anthem film."></head>'
            '<body><a href="/agencies/wieden-kennedy">Wieden+Kennedy</a>'
            '<iframe src="https://www.youtube.com/embed/AbCdEfGhIjK"></iframe></body></html>'
        )
        parsed = searchers.parse_aotw_campaign_detail("https://www.adsoftheworld.com/campaigns/nike-win", video_camp)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["url"], "https://www.youtube.com/watch?v=AbCdEfGhIjK")
        self.assertEqual(parsed["channel"], "Wieden+Kennedy")

    def test_reference_platforms_stash_direct_and_huaban_demoted(self):
        fake_analysis = {
            "product": {"brand": "戴森", "competitors": ["徕芬"]},
            "dimensions": [
                {"key": "category", "queries_zh": ["吹风机 广告"], "queries_en": ["hair dryer commercial"]},
                {"key": "structure", "queries_zh": ["微距 流体"], "queries_en": ["macro fluid"]},
            ],
        }
        links = {item["name"]: item for item in platforms.platform_links(fake_analysis)}
        self.assertIn("Stash & Motionographer", links)
        self.assertTrue(links["Stash & Motionographer"]["direct"])
        self.assertIn("花瓣", links)
        self.assertFalse(links["花瓣"]["direct"])


if __name__ == "__main__":
    unittest.main()
