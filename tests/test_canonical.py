"""canonical() 完整测试集：覆盖多平台规范化、防误伤、极端输入、幂等性与下游联动。

运行方式：
  RUNS_DIR=/tmp/aivideo-test-runs python3 tests/test_canonical.py -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from refsearch.player import embed_url  # noqa: E402
from refsearch.resolve import douyin_id  # noqa: E402
from refsearch.searchers import canonical  # noqa: E402


class TestBilibili(unittest.TestCase):
    TARGET = "https://www.bilibili.com/video/BV1Bu4y1q7Yy"

    def test_variants_normalized(self):
        cases = [
            "https://www.bilibili.com/video/BV1Bu4y1q7Yy",
            "https://www.bilibili.com/video/BV1Bu4y1q7Yy/",
            "http://www.bilibili.com/video/BV1Bu4y1q7Yy/?spm_id_from=333.337.search-card.all.click",
            "https://m.bilibili.com/video/BV1Bu4y1q7Yy?p=1&from=bing#reply",
            "HTTPS://WWW.BILIBILI.COM/video/BV1Bu4y1q7Yy/",
            "https://www.bilibili.com:443/video/BV1Bu4y1q7Yy?vd_source=abc",
            "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&autoplay=1",
            "https://www.bilibili.com/video/bv1Bu4y1q7Yy",
            "https://www.bilibili.com/s/video/BV1Bu4y1q7Yy/",
            "//www.bilibili.com/video/BV1Bu4y1q7Yy?from=bing",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), self.TARGET)

    def test_non_video_and_spoofed_untouched(self):
        cases = [
            "https://space.bilibili.com/123456",
            "https://search.bilibili.com/all?keyword=BV1Bu4y1q7Yy",
            "https://b23.tv/abcDEF1",
            "https://www.bilibili.com/video/BV123",  # 长度不足 10 位
            "https://www.bilibili.com/video/BV1Bu4y1q7YyExtra",  # 超过 10 位
            "https://notbilibili.com/video/BV1Bu4y1q7Yy",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)


class TestYouTube(unittest.TestCase):
    TARGET = "https://www.youtube.com/watch?v=drZIKbUMEuY"

    def test_variants_normalized(self):
        cases = [
            "https://www.youtube.com/watch?v=drZIKbUMEuY",
            "http://www.youtube.com/watch?v=drZIKbUMEuY&t=15s&list=PL123&si=xyz",
            "https://m.youtube.com/watch?v=drZIKbUMEuY&feature=youtu.be",
            "https://music.youtube.com/watch?v=drZIKbUMEuY&si=abc",
            "https://www.youtube.com/shorts/drZIKbUMEuY?feature=share",
            "https://www.youtube.com/Shorts/drZIKbUMEuY",
            "https://www.youtube.com/shorts/drZIKbUMEuY/",
            "https://www.youtube.com/watch/?v=drZIKbUMEuY&t=10",
            "https://www.youtube.com/watch_popup?v=drZIKbUMEuY",
            "https://www.youtube.com/watch_popup?v=drZIKbUMEuY&autoplay=1",
            "https://www.youtube.com/embed/drZIKbUMEuY?autoplay=1&rel=0",
            "https://www.youtube-nocookie.com/embed/drZIKbUMEuY",
            "https://www.youtube.com/live/drZIKbUMEuY?si=123",
            "https://www.youtube.com/v/drZIKbUMEuY",
            "https://youtu.be/drZIKbUMEuY",
            "http://youtu.be/drZIKbUMEuY?si=abcd&t=42",
            "HTTPS://YOUTU.BE/drZIKbUMEuY/",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), self.TARGET)

    def test_id_with_dash_and_underscore(self):
        self.assertEqual(
            canonical("https://youtu.be/a_B-1234567?t=9"),
            "https://www.youtube.com/watch?v=a_B-1234567",
        )

    def test_non_video_and_spoofed_untouched(self):
        cases = [
            "https://www.youtube.com/@Schweppes",
            "https://www.youtube.com/channel/UC_x5XG1OV2P6uZZ5FSM9Ttw",
            "https://www.youtube.com/results?search_query=sparkling+water",
            "https://www.youtube.com/results?search_query=ad&v=drZIKbUMEuY",  # 非 /watch 路径不应误吃 ?v=
            "https://www.youtube.com/playlist?list=PL1234567890",
            "https://www.youtube.com/watch?v=short",  # 非 11 位 ID
            "https://www.youtube.com/watch?v=",
            "https://notyoutube.com/watch?v=drZIKbUMEuY",
            "https://fakeyoutu.be/drZIKbUMEuY",
            "https://www.youtube.com@evil.com/watch?v=drZIKbUMEuY",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)


class TestDouyin(unittest.TestCase):
    TARGET = "https://www.douyin.com/video/7151723653363797288"

    def test_variants_normalized(self):
        cases = [
            "https://www.douyin.com/video/7151723653363797288",
            "http://www.douyin.com/video/7151723653363797288?modeFrom=userPost",
            "https://www.douyin.com/video/7151723653363797288.html",
            "https://www.douyin.com/shipin/7151723653363797288",
            "https://www.douyin.com/shipin/7151723653363797288?from=bing",
            "https://jingxuan.douyin.com/m/video/7151723653363797288?foo=bar",
            "https://m.douyin.com/share/video/7151723653363797288/?region=CN",
            "https://www.iesdouyin.com/share/video/7151723653363797288/",
            "https://www.douyin.com/jingxuan?modal_id=7151723653363797288",
            "https://www.douyin.com/user/MS4wLjABAAAA?modal_id=7151723653363797288&vid=1",
            "https://open.douyin.com/player/video?vid=7151723653363797288&autoplay=1",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), self.TARGET)

    def test_non_video_and_spoofed_untouched(self):
        cases = [
            "https://www.douyin.com/zhuanti/7265746676437108770",
            "https://www.douyin.com/topic/7265746676437108770",
            "https://www.douyin.com/user/MS4wLjABAAAA",
            "https://www.douyin.com/jingxuan?modal_id=notdigits",
            "https://www.douyin.com/video/123",  # 假短 ID（真实作品 ID ≥ 15 位）
            "https://www.douyin.com/jingxuan?modal_id=123",
            "https://v.douyin.com/iRNBho6u/",
            "https://fakedouyin.com/video/7151723653363797288",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)


class TestYouku(unittest.TestCase):
    TARGET = "https://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html"

    def test_variants_normalized_and_padding_preserved(self):
        cases = [
            "https://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html",
            "http://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html?spm=a2h0c.8166622&s=abc",
            "https://m.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html?from=bing#top",
            "https://m.youku.com/video/id_XNDc0Nzg5Mzk0OA==.html?spm=1",
            "https://m.youku.com/alipay_video/id_XNDc0Nzg5Mzk0OA==.html",
            "https://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA%3D%3D.html?spm=123",
            "https://player.youku.com/embed/XNDc0Nzg5Mzk0OA==",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), self.TARGET)

    def test_without_padding(self):
        self.assertEqual(
            canonical("https://m.youku.com/v_show/id_XMTIzNDU2.html?spm=1"),
            "https://v.youku.com/v_show/id_XMTIzNDU2.html",
        )

    def test_non_video_and_spoofed_untouched(self):
        cases = [
            "https://www.youku.com/",
            "https://so.youku.com/search_video/q_coffee",
            "https://notyouku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)


class TestAcFun(unittest.TestCase):
    TARGET = "https://www.acfun.cn/v/ac41316767"

    def test_variants_normalized(self):
        cases = [
            "https://www.acfun.cn/v/ac41316767",
            "http://www.acfun.cn/v/ac41316767/?quickViewId=1#anchor",
            "https://m.acfun.cn/v/?ac=41316767&type=0",
            "https://www.acfun.cn/player/ac41316767",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), self.TARGET)

    def test_article_multipart_and_spoofed_untouched(self):
        cases = [
            "https://www.acfun.cn/a/ac41316767",  # 文章不是视频，绝不能改成 /v/
            "https://www.acfun.cn/v/ac41316767_2",  # 分 P 不丢分集号
            "https://www.acfun.cn/search?keyword=coffee",
            "https://notacfun.cn/v/ac41316767",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)


class TestDailymotion(unittest.TestCase):
    TARGET = "https://www.dailymotion.com/video/x28fved"

    def test_variants_normalized(self):
        cases = [
            "https://www.dailymotion.com/video/x28fved",
            "http://www.dailymotion.com/video/x28fved?playlist=x6abc",
            "https://www.dailymotion.com/video/x28fved_pepsi-tv-commercial/",
            "https://www.dailymotion.com/fr/video/x28fved",
            "https://www.dailymotion.com/en-US/video/x28fved_spot?playlist=x1",
            "https://www.dailymotion.com/embed/video/x28fved?autoplay=1",
            "https://geo.dailymotion.com/player.html?video=x28fved",
            "https://dai.ly/x28fved",
            "http://dai.ly/x28fved?utm_source=bing",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), self.TARGET)

    def test_non_video_and_spoofed_untouched(self):
        cases = [
            "https://www.dailymotion.com/us",
            "https://www.dailymotion.com/playlist/x6abc",
            "https://www.dailymotion.com/search/coffee",
            "https://notdailymotion.com/video/x28fved",
            "https://notdai.ly/x28fved",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)


class TestDigitaling(unittest.TestCase):
    TARGET = "https://www.digitaling.com/projects/189594.html"

    def test_variants_normalized(self):
        cases = [
            "https://www.digitaling.com/projects/189594.html",
            "http://www.digitaling.com/projects/189594.html?from=bing#comments",
            "https://m.digitaling.com/projects/189594.html",
            "https://www.digitaling.com/projects/189594",
            "https://digitaling.com/projects/189594.html/",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), self.TARGET)

    def test_non_project_and_spoofed_untouched(self):
        cases = [
            "https://www.digitaling.com/articles/189594.html",
            "https://www.digitaling.com/search/projects?kw=coffee",
            "https://notdigitaling.com/projects/189594.html",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)


class TestIqiyiTencentXinpianchangVimeo(unittest.TestCase):
    def test_iqiyi(self):
        target = "https://www.iqiyi.com/v_19rzkibqdo.html"
        for u in (
            "https://www.iqiyi.com/v_19rzkibqdo.html",
            "http://m.iqiyi.com/v_19rzkibqdo.html?vfrm=pcw_home#top",
            "https://www.iqiyi.com/v_19rzkibqdo.html/?from=bing",
        ):
            with self.subTest(url=u):
                self.assertEqual(canonical(u), target)
        self.assertEqual(
            canonical("https://m.iqiyi.com/w_19rzkibqdo.html?src=bing"),
            "https://www.iqiyi.com/w_19rzkibqdo.html",
        )
        # 专辑页不动
        album = "https://www.iqiyi.com/a_19rrk12345.html?vfm=1"
        self.assertEqual(canonical(album), album)

    def test_tencent(self):
        target_page = "https://v.qq.com/x/page/z0891zr71qn.html"
        for u in (
            "https://v.qq.com/x/page/z0891zr71qn.html",
            "http://m.v.qq.com/x/page/z0891zr71qn.html?ptag=123#top",
            "https://v.qq.com/txp/iframe/player.html?vid=z0891zr71qn&autoplay=1",
            "https://m.v.qq.com/play.html?vid=z0891zr71qn&ptag=bing",
            "https://m.v.qq.com/z/msite/play-short/index.html?vid=z0891zr71qn",
        ):
            with self.subTest(url=u):
                self.assertEqual(canonical(u), target_page)
        # cover 路径保留 cid，不强改路径，只去 m. 和参数
        for u in (
            "http://m.v.qq.com/x/cover/mzc00200abc1234/z0891zr71qn.html?ptag=1",
            "https://m.v.qq.com/x/m/play?cid=mzc00200abc1234&vid=z0891zr71qn&ptag=1",
        ):
            with self.subTest(url=u):
                self.assertEqual(canonical(u), "https://v.qq.com/x/cover/mzc00200abc1234/z0891zr71qn.html")
        # 无 vid 的专辑 cover 页原样返回
        album = "https://v.qq.com/x/cover/mzc00200abc1234.html"
        self.assertEqual(canonical(album), album)

    def test_xinpianchang(self):
        target = "https://www.xinpianchang.com/a12345678"
        for u in (
            "https://www.xinpianchang.com/a12345678",
            "http://m.xinpianchang.com/a12345678/?from=ArticleList#comment",
        ):
            with self.subTest(url=u):
                self.assertEqual(canonical(u), target)
        # 用户页和搜索页不动
        for u in ("https://www.xinpianchang.com/u100001", "https://www.xinpianchang.com/search?kw=ad"):
            self.assertEqual(canonical(u), u)

    def test_vimeo_public_and_unlisted_hash_protection(self):
        target = "https://vimeo.com/123456789"
        for u in (
            "https://vimeo.com/123456789",
            "http://www.vimeo.com/123456789/?share=copy#t=12s",
            "https://player.vimeo.com/video/123456789?autoplay=1&title=0",
            "https://vimeo.com/channels/staffpicks/123456789/",
            "https://vimeo.com/groups/shortfilms/videos/123456789",
            "https://vimeo.com/album/55555/video/123456789",
            "https://vimeo.com/showcase/55555/video/123456789",
        ):
            with self.subTest(url=u):
                self.assertEqual(canonical(u), target)

        # 私密/未公开视频带 hash 令牌：严禁丢弃 hash（大小写 h/H 均受保护）！
        unlisted_path = "https://vimeo.com/123456789/a1b2c3d4e5"
        unlisted_player = "https://player.vimeo.com/video/123456789?h=a1b2c3d4e5&autoplay=1"
        unlisted_player_upper = "https://player.vimeo.com/video/123456789?H=a1b2c3d4e5&autoplay=1"
        self.assertEqual(canonical(unlisted_path), unlisted_path)
        self.assertEqual(canonical(unlisted_player), unlisted_player)
        self.assertEqual(canonical(unlisted_player_upper), unlisted_player_upper)
        self.assertEqual(canonical("https://vimeo.com/search?q=coffee"), "https://vimeo.com/search?q=coffee")


class TestAdLibrariesTrackingCleanup(unittest.TestCase):
    def test_strip_tracking_keep_functional_params(self):
        self.assertEqual(
            canonical("http://www.ispot.tv/ad/121P/schweppes/?utm_source=bing&utm_medium=cpc#video"),
            "https://www.ispot.tv/ad/121P/schweppes",
        )
        # 裸域与 www. 统一，且清理必应自带的 msclkid
        self.assertEqual(
            canonical("https://ispot.tv/ad/121P/schweppes?msclkid=abc123"),
            "https://www.ispot.tv/ad/121P/schweppes",
        )
        self.assertEqual(
            canonical("https://adsoftheworld.com/campaigns/fresh-water/?fbclid=IwAR123&gclid=999"),
            "https://www.adsoftheworld.com/campaigns/fresh-water",
        )
        self.assertEqual(
            canonical("https://www.adweek.com/creativity/spot-1/?utm_campaign=x&page=2"),
            "https://www.adweek.com/creativity/spot-1?page=2",
        )
        self.assertEqual(
            canonical("http://www.culturepub.fr/videos/perrier-club/?ref=share"),
            "https://www.culturepub.fr/videos/perrier-club",
        )


class TestMustNotModifySensitiveUrls(unittest.TestCase):
    def test_signed_and_token_urls_preserved_verbatim(self):
        cases = [
            # Meta CDN 带过期签名，严禁裁剪参数
            "https://video.xx.fbcdn.net/v/t42.1790-2/123_n.mp4?efg=abc&oe=67890&oh=00_AfXYZ",
            # Meta 广告库快照页
            "https://www.facebook.com/ads/library/?id=123456789&active_status=active",
            # Google CDN 签名直链
            "https://rr1---sn-abc.googlevideo.com/videoplayback?expire=1799999999&sig=ABCDEF",
            # 小红书 xsec_token 凭证
            "https://www.xiaohongshu.com/explore/65a1b2c3?xsec_token=AB123456&xsec_source=pc_feed",
            # TikTok 原样保留
            "https://www.tiktok.com/@brand/video/7709518424203857173?is_from_webapp=1",
            # 未知站点含业务参数
            "https://example.com/watch?id=42&utm_source=keep_unknown_site",
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)


class TestExtremeAndMalformedInputs(unittest.TestCase):
    def test_empty_whitespace_and_non_http(self):
        cases = [
            "",
            "   ",
            "not a url at all",
            "file:///etc/passwd",
            "javascript:alert(1)",
            "ftp://www.youtube.com/watch?v=drZIKbUMEuY",
            "mailto:test@youtube.com",
            "http://[::1",  # 非法 IPv6，urlparse 会抛 ValueError
            "https://example.com:notaport/video",
            "///etc/passwd",
            None,
        ]
        for u in cases:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)

    def test_surrounding_whitespace_and_duplicate_params(self):
        self.assertEqual(
            canonical("  https://youtu.be/drZIKbUMEuY?t=5  "),
            "https://www.youtube.com/watch?v=drZIKbUMEuY",
        )
        self.assertEqual(
            canonical("https://www.youtube.com/watch?v=drZIKbUMEuY&v=other123456"),
            "https://www.youtube.com/watch?v=drZIKbUMEuY",
        )

    def test_unicode_and_huge_query(self):
        huge = "https://www.bilibili.com/video/BV1Bu4y1q7Yy?q=" + ("气泡水" * 2000)
        self.assertEqual(canonical(huge), "https://www.bilibili.com/video/BV1Bu4y1q7Yy")


class TestInvariantsAndDownstreamIntegration(unittest.TestCase):
    def test_cross_source_dedupe_pairs(self):
        """做法 A（直连自拼）与做法 B（必应脏链接）必须规范化为完全相同的 URL。"""
        pairs = [
            ("https://www.bilibili.com/video/BV1Bu4y1q7Yy",
             "https://m.bilibili.com/video/BV1Bu4y1q7Yy/?spm_id_from=333"),
            ("https://www.youtube.com/watch?v=drZIKbUMEuY",
             "https://youtu.be/drZIKbUMEuY?si=abc"),
            ("https://www.youtube.com/watch?v=drZIKbUMEuY",
             "https://www.youtube.com/shorts/drZIKbUMEuY?feature=share"),
            ("https://www.youtube.com/watch?v=drZIKbUMEuY",
             "https://www.youtube.com/watch_popup?v=drZIKbUMEuY"),
            ("https://www.douyin.com/video/7151723653363797288",
             "https://www.douyin.com/shipin/7151723653363797288?from=bing"),
            ("https://www.douyin.com/video/7151723653363797288",
             "https://www.douyin.com/jingxuan?modal_id=7151723653363797288"),
            ("https://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html",
             "https://m.youku.com/v_show/id_XNDc0Nzg5Mzk0OA%3D%3D.html?spm=a2h0c"),
            ("https://www.acfun.cn/v/ac41316767",
             "https://m.acfun.cn/v/?ac=41316767&from=bing"),
            ("https://www.dailymotion.com/video/x28fved",
             "https://dai.ly/x28fved?utm_source=bing"),
            ("https://www.digitaling.com/projects/189594.html",
             "http://m.digitaling.com/projects/189594.html?from=share"),
            ("https://www.iqiyi.com/v_19rzkibqdo.html",
             "http://m.iqiyi.com/v_19rzkibqdo.html?vfrm=1"),
            ("https://v.qq.com/x/page/z0891zr71qn.html",
             "http://m.v.qq.com/x/page/z0891zr71qn.html?ptag=1"),
            ("https://www.xinpianchang.com/a12345678",
             "http://m.xinpianchang.com/a12345678/?from=bing"),
            ("https://vimeo.com/123456789",
             "https://player.vimeo.com/video/123456789?autoplay=1"),
        ]
        for a, b in pairs:
            with self.subTest(a=a, b=b):
                ca, cb = canonical(a), canonical(b)
                self.assertEqual(ca, cb)
                # 幂等性
                self.assertEqual(canonical(ca), ca)
                self.assertEqual(canonical(cb), cb)

    def test_downstream_player_embed_and_douyin_id(self):
        """规范化后的 URL 必须能被 player.embed_url 和 resolve.douyin_id 正确识别。"""
        embed_cases = [
            ("https://youtu.be/drZIKbUMEuY?t=5", "youtube.com/embed/drZIKbUMEuY"),
            ("https://www.youtube.com/shorts/drZIKbUMEuY", "youtube.com/embed/drZIKbUMEuY"),
            ("https://www.youtube.com/watch_popup?v=drZIKbUMEuY", "youtube.com/embed/drZIKbUMEuY"),
            ("https://m.bilibili.com/video/BV1Bu4y1q7Yy/?p=1", "bvid=BV1Bu4y1q7Yy"),
            ("https://www.douyin.com/shipin/7151723653363797288", "vid=7151723653363797288"),
            ("https://www.douyin.com/jingxuan?modal_id=7151723653363797288", "vid=7151723653363797288"),
            ("https://m.youku.com/v_show/id_XNDc0Nzg5Mzk0OA%3D%3D.html?spm=1", "youku.com/embed/XNDc0Nzg5Mzk0OA"),
            ("https://m.acfun.cn/v/?ac=41316767", "player/ac41316767"),
            ("https://dai.ly/x28fved", "embed/video/x28fved"),
            ("http://m.v.qq.com/x/page/z0891zr71qn.html?ptag=1", "vid=z0891zr71qn"),
            ("http://m.v.qq.com/x/cover/mzc00200abc1234/z0891zr71qn.html?ptag=1", "vid=z0891zr71qn"),
            ("https://vimeo.com/channels/staffpicks/123456789?share=copy", "player.vimeo.com/video/123456789"),
        ]
        for raw, want in embed_cases:
            with self.subTest(url=raw):
                c = canonical(raw)
                emb = embed_url(c)
                self.assertIsNotNone(emb)
                self.assertIn(want, emb)

        for raw in (
            "https://www.douyin.com/shipin/7151723653363797288",
            "https://www.douyin.com/jingxuan?modal_id=7151723653363797288",
        ):
            self.assertEqual(douyin_id(canonical(raw)), "7151723653363797288")

    def test_bing_vid_extraction_clean(self):
        """验证 _bing_videos 的 vid = canonical(url).rstrip('/').rsplit('/', 1)[-1] 不含 ? 或 #。"""
        dirty = [
            "https://m.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html?spm=123#a",
            "https://m.acfun.cn/v/?ac=41316767&from=bing",
            "https://dai.ly/x28fved?utm_source=bing",
            "http://m.digitaling.com/projects/189594.html?from=bing#x",
            "http://m.iqiyi.com/v_19rzkibqdo.html?vfrm=1",
            "http://m.v.qq.com/x/page/z0891zr71qn.html?ptag=1",
            "http://m.xinpianchang.com/a12345678/?from=bing",
        ]
        for u in dirty:
            with self.subTest(url=u):
                vid = canonical(u).rstrip("/").rsplit("/", 1)[-1]
                self.assertNotIn("?", vid)
                self.assertNotIn("#", vid)
                self.assertTrue(vid)


class TestRegressions(unittest.TestCase):
    """专项回归测试类：防止已修复的高危边界问题再次回退。"""

    def test_youtube_embed_reserved_endpoints_preserved(self):
        """回归 1：/embed/videoseries 与 /embed/live_stream 恰好 11 位，绝不能误改成 watch?v=..."""
        pl1 = "https://www.youtube.com/embed/videoseries?list=PL111111"
        pl2 = "https://www.youtube.com/embed/videoseries?list=PL222222"
        pl_upper = "https://www.youtube.com/embed/VIDEOSERIES?list=PL111111"
        ch1 = "https://www.youtube.com/embed/live_stream?channel=UC111111"
        ch2 = "https://www.youtube.com/embed/live_stream?channel=UC222222"
        nc_pl = "https://www.youtube-nocookie.com/embed/videoseries?list=PL111111"
        nc_ch = "https://www.youtube-nocookie.com/embed/live_stream?channel=UC111111"
        for u in (pl1, pl2, pl_upper, ch1, ch2, nc_pl, nc_ch):
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)
        self.assertNotEqual(canonical(pl1), canonical(pl2))
        self.assertNotEqual(canonical(ch1), canonical(ch2))

    def test_bilibili_episode_p_preserved(self):
        """回归 2：B 站选集 p>=2（含 player.html 的 p/page）必须保留，p=1 与无参归并。"""
        base = "https://www.bilibili.com/video/BV1Bu4y1q7Yy"
        for u in (
            "https://www.bilibili.com/video/BV1Bu4y1q7Yy?p=1",
            "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&p=1",
            "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&page=1",
            "https://www.bilibili.com/video/BV1Bu4y1q7Yy?p=0",
            "https://www.bilibili.com/video/BV1Bu4y1q7Yy?p=abc",
        ):
            with self.subTest(url=u):
                self.assertEqual(canonical(u), base)

        p2 = "https://www.bilibili.com/video/BV1Bu4y1q7Yy?p=2"
        for u in (
            "https://www.bilibili.com/video/BV1Bu4y1q7Yy?p=2&spm_id_from=333",
            "https://m.bilibili.com/video/BV1Bu4y1q7Yy/?p=2",
            "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&p=2&autoplay=1",
            "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&page=2",
        ):
            with self.subTest(url=u):
                self.assertEqual(canonical(u), p2)
                self.assertEqual(canonical(canonical(u)), p2)

        p3 = canonical("https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&page=3")
        self.assertEqual(p3, "https://www.bilibili.com/video/BV1Bu4y1q7Yy?p=3")
        self.assertNotEqual(canonical(base), p2)

        # player.embed_url 联动：第 2 集应透传 &p=2，第 1 集不多余加 &p=
        emb1 = embed_url(base)
        emb2 = embed_url(p2)
        self.assertIsNotNone(emb1)
        self.assertNotIn("&p=", emb1)
        self.assertIsNotNone(emb2)
        self.assertIn("bvid=BV1Bu4y1q7Yy", emb2)
        self.assertIn("&p=2", emb2)

    def test_non_playback_pages_never_hijack_canonical_video_url(self):
        """回归 3：API 接口页、搜索页等非播放页带视频 ID 时绝不能改写成播放页，避免在去重里占位挤掉真视频。"""
        non_playback = [
            # B 站 API 与非播放页
            "https://api.bilibili.com/x/web-interface/view?bvid=BV1Bu4y1q7Yy",
            "https://api.bilibili.com/x/player/pagelist?bvid=BV1Bu4y1q7Yy",
            "https://api.bilibili.com/x/video/BV1Bu4y1q7Yy",
            "https://space.bilibili.com/123456/video/BV1Bu4y1q7Yy",
            "https://member.bilibili.com/platform/upload-manager/article?bvid=BV1Bu4y1q7Yy",
            "https://www.bilibili.com/read/cv12345?bvid=BV1Bu4y1q7Yy",
            # 腾讯移动端与 PC 搜索页/频道页
            "https://m.v.qq.com/search.html?act=0&vid=z0891zr71qn",
            "https://m.v.qq.com/channel/tv?vid=z0891zr71qn",
            "https://v.qq.com/x/search/?q=ad&vid=z0891zr71qn",
            # 其他平台的 API / 创作者后台 / 非播放子域
            "https://api.dailymotion.com/video/x28fved",
            "https://geo.dailymotion.com/status?video=x28fved",
            "https://studio.youtube.com/video/drZIKbUMEuY/edit",
            "https://api.douyin.com/aweme/v1/web/aweme/detail/?modal_id=7151723653363797288",
            "https://creator.douyin.com/video/7151723653363797288",
            "https://api.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html",
            "https://api.vimeo.com/123456789",
        ]
        for u in non_playback:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), u)

        # 模拟 pipeline.py 的先到先占位去重：非播放页先进入时，真实视频记录绝不能被覆盖跳过
        dedupe = {}
        for item in (
            {"url": "https://api.bilibili.com/x/web-interface/view?bvid=BV1Bu4y1q7Yy", "title": "JSON接口"},
            {"url": "https://www.bilibili.com/video/BV1Bu4y1q7Yy/?spm_id_from=333", "title": "正片广告"},
            {"url": "https://m.v.qq.com/search.html?act=0&vid=z0891zr71qn", "title": "搜索页"},
            {"url": "https://v.qq.com/x/page/z0891zr71qn.html?ptag=1", "title": "腾讯正片"},
        ):
            dedupe.setdefault(canonical(item["url"]), item)
        self.assertEqual(dedupe["https://www.bilibili.com/video/BV1Bu4y1q7Yy"]["title"], "正片广告")
        self.assertEqual(dedupe["https://v.qq.com/x/page/z0891zr71qn.html"]["title"], "腾讯正片")

    def test_fqdn_trailing_dot_normalized(self):
        """回归 4：合法 FQDN 域名末尾单根点（如 www.youtube.com.）必须与无点域名归并，双点非法域名保持原样。"""
        pairs = [
            ("https://www.youtube.com./watch?v=drZIKbUMEuY",
             "https://www.youtube.com/watch?v=drZIKbUMEuY"),
            ("https://youtu.be./drZIKbUMEuY?t=5",
             "https://www.youtube.com/watch?v=drZIKbUMEuY"),
            ("https://www.bilibili.com./video/BV1Bu4y1q7Yy/",
             "https://www.bilibili.com/video/BV1Bu4y1q7Yy"),
            ("https://www.douyin.com./shipin/7151723653363797288",
             "https://www.douyin.com/video/7151723653363797288"),
            ("https://v.youku.com./v_show/id_XNDc0Nzg5Mzk0OA==.html?spm=1",
             "https://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html"),
            ("https://www.ispot.tv./ad/121P/schweppes/?utm_source=bing",
             "https://www.ispot.tv/ad/121P/schweppes"),
        ]
        for raw, want in pairs:
            with self.subTest(url=raw):
                self.assertEqual(canonical(raw), want)
        # 非法双点域名不应强行匹配
        bad_fqdn = "https://www.youtube.com../watch?v=drZIKbUMEuY"
        self.assertEqual(canonical(bad_fqdn), bad_fqdn)

    def test_bilibili_cid_and_episode_id_preserved(self):
        """回归 5：同一 bvid 搭配不同 cid 或不同 episodeId 时绝不能合并成同一 BV 地址。"""
        cid1 = "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&cid=111111&autoplay=1"
        cid1_noisy = "http://player.bilibili.com./player.html?isOutside=true&bvid=BV1Bu4y1q7Yy&cid=111111&danmaku=0&p=1"
        cid2 = "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&cid=222222&autoplay=1"
        ep1 = "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&episodeId=1001"
        ep2 = "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&episodeId=1002"
        ep1_lower = "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&episodeid=1001&autoplay=1"
        cid_and_p2 = "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&cid=222222&p=2"

        c_cid1, c_cid1_n, c_cid2 = canonical(cid1), canonical(cid1_noisy), canonical(cid2)
        c_ep1, c_ep2, c_ep1_l = canonical(ep1), canonical(ep2), canonical(ep1_lower)
        c_cid_p2 = canonical(cid_and_p2)

        # 不同 cid / episodeId 必须保持区分，不能丢失参数归并到同一个 BV
        self.assertEqual(c_cid1, "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&cid=111111")
        self.assertEqual(c_cid1_n, c_cid1)  # 同一 bvid+cid 去掉噪音参数可正常去重
        self.assertEqual(c_cid2, "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&cid=222222")
        self.assertNotEqual(c_cid1, c_cid2)
        self.assertEqual(c_ep1, "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&episodeId=1001")
        self.assertEqual(c_ep1_l, c_ep1)
        self.assertEqual(c_ep2, "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&episodeId=1002")
        self.assertNotEqual(c_ep1, c_ep2)
        self.assertEqual(c_cid_p2, "https://player.bilibili.com/player.html?bvid=BV1Bu4y1q7Yy&cid=222222&p=2")

        # 主站 URL 若携带不同 cid / episodeId 也不应静默合并
        main_c1 = canonical("https://www.bilibili.com/video/BV1Bu4y1q7Yy?cid=111111&spm_id_from=333")
        main_c2 = canonical("https://www.bilibili.com/video/BV1Bu4y1q7Yy?cid=222222")
        main_e1 = canonical("https://www.bilibili.com/video/BV1Bu4y1q7Yy?episodeId=1001")
        main_e2 = canonical("https://www.bilibili.com/video/BV1Bu4y1q7Yy?episodeId=1002")
        self.assertNotEqual(main_c1, main_c2)
        self.assertNotEqual(main_e1, main_e2)

        # 幂等性
        for u in (c_cid1, c_cid2, c_ep1, c_ep2, c_cid_p2, main_c1, main_e1):
            self.assertEqual(canonical(u), u)

        # 下游 player.embed_url 联动：保留 cid / episodeId，确保站内播放不错集
        emb_cid = embed_url(c_cid2)
        emb_ep = embed_url(c_ep2)
        self.assertIsNotNone(emb_cid)
        self.assertIn("bvid=BV1Bu4y1q7Yy", emb_cid)
        self.assertIn("cid=222222", emb_cid)
        self.assertIsNotNone(emb_ep)
        self.assertIn("bvid=BV1Bu4y1q7Yy", emb_ep)
        self.assertIn("episodeId=1002", emb_ep)

    def test_dailymotion_player_with_player_id_normalized(self):
        """回归 6：Dailymotion 官方播放器链接 /player/<player_id>.html?video=... 必须与视频页归并。"""
        target = "https://www.dailymotion.com/video/x84sh87"
        cases = [
            "https://geo.dailymotion.com/player/x8lr5.html?video=x84sh87",
            "http://geo.dailymotion.com/player/x8lr5.html?video=x84sh87&mute=true",
            "https://geo.dailymotion.com./player/x8lr5.html?video=x84sh87",
            "https://www.dailymotion.com/player/x8lr5.html?video=x84sh87",
            "https://geo.dailymotion.com/player.html?video=x84sh87",
            "https://www.dailymotion.com/video/x84sh87",
        ]
        for u in cases:
            with self.subTest(url=u):
                c = canonical(u)
                self.assertEqual(c, target)
                self.assertEqual(canonical(c), target)
                emb = embed_url(c)
                self.assertIsNotNone(emb)
                self.assertIn("embed/video/x84sh87", emb)

        # 仅带 playlist（无 video）或非播放器路径不应误改
        for keep in (
            "https://geo.dailymotion.com/player/x8lr5.html?playlist=x6abc",
            "https://geo.dailymotion.com/status/x8lr5.html?video=x84sh87",
            "https://api.dailymotion.com/player/x8lr5.html?video=x84sh87",
        ):
            with self.subTest(url=keep):
                self.assertEqual(canonical(keep), keep)

    def test_bilibili_list_playback_pages(self):
        """回归 7（清单 #1 & #3）：B 站路径型与 ?bvid= 列表播放页应归并到标准 BV 页并支持内嵌。"""
        bv = "BV1GJ411x7h7"
        base = f"https://www.bilibili.com/video/{bv}"
        for u, want in (
            (f"https://www.bilibili.com/medialist/play/watchlater/{bv}", base),
            (f"https://www.bilibili.com/medialist/play/ml12345/{bv}?p=2", f"{base}?p=2"),
            (f"https://www.bilibili.com/list/watchlater/{bv}", base),
            (f"https://www.bilibili.com/list/ml12345/{bv}/", base),
            (f"https://www.bilibili.com/video/{bv}/index.html", base),
            (f"https://www.bilibili.com/list/watchlater?bvid={bv}&oid=1", base),
            (f"https://www.bilibili.com/list/ml12345?bvid={bv}&p=2", f"{base}?p=2"),
            (f"https://www.bilibili.com/list/123456?sid=7890&bvid={bv}", base),
            (f"https://www.bilibili.com/list/123456?sid=7890&bvid={bv}&p=2", f"{base}?p=2"),
            (f"https://www.bilibili.com/list/123456?bvid={bv}&desc=1", base),
        ):
            with self.subTest(url=u):
                c = canonical(u)
                self.assertEqual(c, want)
                self.assertEqual(canonical(c), want)
                emb = embed_url(c)
                self.assertIsNotNone(emb)
                self.assertIn(f"bvid={bv}", emb)

        # 非列表播放页、无 bvid 的合集列表页与非主站域名仍须保持原样
        for keep in (
            f"https://space.bilibili.com/123/{bv}",
            f"https://t.bilibili.com/video/{bv}",
            f"https://www.bilibili.com/festival/2026?bvid={bv}",
            "https://www.bilibili.com/list/123456?sid=7890",
        ):
            with self.subTest(url=keep):
                self.assertEqual(canonical(keep), keep)

    def test_youtube_rare_variants_and_attribution_link(self):
        """回归 8（清单 #5）：YouTube 少见播放写法与 /attribution_link 安全展开。"""
        yt = "dQw4w9WgXcQ"
        target = f"https://www.youtube.com/watch?v={yt}"
        for u in (
            f"https://www.youtube.com/?v={yt}",
            f"https://www.youtube.com?v={yt}",
            f"https://www.youtube.com/embed?v={yt}",
            f"https://www.youtube.com/watch.php?v={yt}&feature=related",
            f"https://www.youtube.com/attribution_link?u=%2Fwatch%3Fv%3D{yt}%26feature%3Dshare",
            f"https://www.youtube.com/attribution_link?a=abc&u=%2Fshorts%2F{yt}",
        ):
            with self.subTest(url=u):
                c = canonical(u)
                self.assertEqual(c, target)
                self.assertEqual(canonical(c), target)
                emb = embed_url(c)
                self.assertIsNotNone(emb)
                self.assertIn(f"youtube.com/embed/{yt}", emb)

        # 安全保护：外部跳转、协议相对跳转、嵌套 attribution_link、非播放页均不得误改或死循环
        for keep in (
            f"https://www.youtube.com/attribution_link?u=https%3A%2F%2Fevil.com%2Fwatch%3Fv%3D{yt}",
            f"https://www.youtube.com/attribution_link?u=%2F%2Fevil.com%2Fwatch%3Fv%3D{yt}",
            f"https://www.youtube.com/attribution_link?u=%2Fattribution_link%3Fu%3D%252Fwatch%253Fv%253D{yt}",
            "https://www.youtube.com/attribution_link?u=%2Fembed%2Fvideoseries%3Flist%3DPL1",
            "https://www.youtube.com/attribution_link?u=%2Fresults%3Fsearch_query%3Dad",
        ):
            with self.subTest(url=keep):
                self.assertEqual(canonical(keep), keep)

    def test_vid_of_clean_platform_ids(self):
        """回归 9（清单 #4）：_vid_of 抽出纯净 ID，B 站分集带后缀防下载撞名，Vimeo 不泄露私密 hash。"""
        from refsearch.searchers import _vid_of

        cases = [
            ("https://www.bilibili.com/video/BV1GJ411x7h7", "BV1GJ411x7h7"),
            ("https://www.bilibili.com/video/BV1GJ411x7h7?p=2", "BV1GJ411x7h7_p2"),
            ("https://player.bilibili.com/player.html?bvid=BV1GJ411x7h7&cid=111111", "BV1GJ411x7h7_c111111"),
            ("https://player.bilibili.com/player.html?bvid=BV1GJ411x7h7&episodeId=1001&p=2", "BV1GJ411x7h7_ep1001_p2"),
            ("https://player.bilibili.com/player.html?bvid=BV1GJ411x7h7&cid=111111&p=2", "BV1GJ411x7h7_c111111_p2"),
            ("https://www.youtube.com/watch?v=drZIKbUMEuY", "drZIKbUMEuY"),
            ("https://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html", "XNDc0Nzg5Mzk0OA=="),
            ("https://www.douyin.com/video/7151723653363797288", "7151723653363797288"),
            ("https://www.acfun.cn/v/ac41316767", "ac41316767"),
            ("https://www.dailymotion.com/video/x84sh87", "x84sh87"),
            ("https://www.digitaling.com/projects/189594.html", "189594"),
            ("https://www.iqiyi.com/v_19rzkibqdo.html", "v_19rzkibqdo"),
            ("https://v.qq.com/x/page/z0891zr71qn.html", "z0891zr71qn"),
            ("https://www.xinpianchang.com/a12345678", "a12345678"),
            ("https://vimeo.com/123456789", "123456789"),
            # Vimeo 未公开视频必须取数字 ID，严禁把私密 hash 写进下载文件名
            ("https://vimeo.com/123456789/abcdef1234", "123456789"),
            ("https://player.vimeo.com/video/123456789?h=abcdef1234&autoplay=1", "123456789"),
            ("https://www.adweek.com/creativity/spot-1?page=2", "spot-1"),
        ]
        for u, want in cases:
            with self.subTest(url=u):
                vid = _vid_of(u)
                self.assertEqual(vid, want)
                for bad_ch in ("?", "&", "#", "/"):
                    self.assertNotIn(bad_ch, vid)

        # 同 BV 不同分集必须产出不同 id，避免下载文件名互相覆盖或超时误删
        ids = {
            _vid_of("https://www.bilibili.com/video/BV1GJ411x7h7"),
            _vid_of("https://www.bilibili.com/video/BV1GJ411x7h7?p=2"),
            _vid_of("https://player.bilibili.com/player.html?bvid=BV1GJ411x7h7&cid=111111"),
            _vid_of("https://player.bilibili.com/player.html?bvid=BV1GJ411x7h7&episodeId=1001"),
        }
        self.assertEqual(len(ids), 4)

        # 根路径兜底也不返回空串
        fallback = _vid_of("https://example.com/")
        self.assertTrue(len(fallback) == 12)

    def test_downloads_index_migration_and_bili_relay_prune(self):
        """回归 10（清单 #2 & #6）：迁移脚本应精准清 B 站 _cache/ 条目、补新键且不覆盖已有新键并保留旧键。"""
        import json
        import tempfile
        from refsearch import config, downloader
        from tools.migrate_downloads_idx import migrate

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 准备真实落盘文件，供迁移后 cached_path() 端到端验证
            f_yt = root / "20261012" / "videos" / "yt.mp4"
            f_yk = root / "20261012" / "videos" / "yk.mp4"
            f_yk_new = root / "20261013" / "videos" / "yk_new.mp4"
            f_bili_run = root / "20261012" / "videos" / "bili.mp4"
            f_bili_cache = root / "_cache" / "Bilibili_abc_x.mp4"
            for f in (f_yt, f_yk, f_yk_new, f_bili_run, f_bili_cache):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_bytes(b"mp4")

            idx_path = root / "_downloads.json"
            initial = {
                # 旧键：应生成新规范化键并保留旧键
                "https://youtu.be/drZIKbUMEuY|720": "20261012/videos/yt.mp4",
                "https://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html?spm=1|480": "20261012/videos/yk.mp4",
                # 新键已存在：旧键不得覆盖新键
                "https://m.iqiyi.com/v_19rzkibqdo.html?vfrm=1|720": "20261012/videos/yk.mp4",
                "https://www.iqiyi.com/v_19rzkibqdo.html|720": "20261013/videos/yk_new.mp4",
                # 正常 B 站检索下载（runs/<run_id>/videos/）：必须原样保留
                "https://www.bilibili.com/video/BV1GJ411x7h7|720": "20261012/videos/bili.mp4",
                # 脏 B 站服务器中转缓存（_cache/）：必须精准清理
                "https://www.bilibili.com/video/BV1GJ411x7h7|480": "_cache/Bilibili_abc_x.mp4",
            }
            idx_path.write_text(json.dumps(initial, ensure_ascii=False), encoding="utf-8")

            # dry-run 不修改磁盘、不写备份
            dry = migrate(idx_path, dry_run=True)
            self.assertEqual(len(dry["pruned"]), 1)
            self.assertEqual(len(dry["added"]), 2)
            self.assertEqual(len(dry["skipped_existing"]), 1)
            self.assertIsNone(dry["backup"])
            self.assertEqual(json.loads(idx_path.read_text(encoding="utf-8")), initial)

            # 正式迁移：生成备份、精准删 B 站 _cache/、补新键、保留旧键、不覆盖已有新键
            res = migrate(idx_path, dry_run=False)
            self.assertIsNotNone(res["backup"])
            self.assertTrue(Path(res["backup"]).is_file())
            after = json.loads(idx_path.read_text(encoding="utf-8"))
            self.assertNotIn("https://www.bilibili.com/video/BV1GJ411x7h7|480", after)
            self.assertEqual(after["https://www.bilibili.com/video/BV1GJ411x7h7|720"], "20261012/videos/bili.mp4")
            self.assertEqual(after["https://www.youtube.com/watch?v=drZIKbUMEuY|720"], "20261012/videos/yt.mp4")
            self.assertEqual(after["https://youtu.be/drZIKbUMEuY|720"], "20261012/videos/yt.mp4")
            self.assertEqual(
                after["https://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html|480"],
                "20261012/videos/yk.mp4",
            )
            self.assertEqual(after["https://www.iqiyi.com/v_19rzkibqdo.html|720"], "20261013/videos/yk_new.mp4")

            # 端到端验证 cached_path() 能用原始脏链接命中旧文件
            old_runs, old_idx = config.RUNS_DIR, downloader._IDX
            try:
                config.RUNS_DIR, downloader._IDX = root, idx_path
                self.assertEqual(downloader.cached_path("https://youtu.be/drZIKbUMEuY?t=9", 720), f_yt)
                self.assertEqual(
                    downloader.cached_path("https://v.youku.com/v_show/id_XNDc0Nzg5Mzk0OA==.html?spm=999", 480),
                    f_yk,
                )
                self.assertEqual(
                    downloader.cached_path("https://www.bilibili.com/video/BV1GJ411x7h7", 720),
                    f_bili_run,
                )
                self.assertIsNone(downloader.cached_path("https://www.bilibili.com/video/BV1GJ411x7h7", 480))
            finally:
                config.RUNS_DIR, downloader._IDX = old_runs, old_idx

            # 重复执行迁移应幂等（0 新增、0 清理）
            again = migrate(idx_path, dry_run=False)
            self.assertEqual(len(again["pruned"]), 0)
            self.assertEqual(len(again["added"]), 0)
            self.assertIsNone(again["backup"])

    def test_head_compatibility_and_downloader_id_safety(self):
        """新旧行为对照回归：确认 HEAD 原有合理行为零退化，并验证下载文件名对脏 ID 的兜底清洗。"""
        from refsearch.downloader import _safe

        bv, yt, dy = "BV1GJ411x7h7", "dQw4w9WgXcQ", "7301234567890123456"
        # HEAD 原本支持的合法播放地址必须保持完全兼容
        compat = [
            (f"https://www.bilibili.com/video/{bv}/", f"https://www.bilibili.com/video/{bv}"),
            (f"http://www.bilibili.com/video/{bv}?spm_id_from=333&vd_source=x", f"https://www.bilibili.com/video/{bv}"),
            (f"https://www.bilibili.com/video/{bv}?p=1", f"https://www.bilibili.com/video/{bv}"),
            (f"https://www.bilibili.com/medialist/play/watchlater/{bv}", f"https://www.bilibili.com/video/{bv}"),
            (f"https://www.youtube.com/watch?feature=share&v={yt}", f"https://www.youtube.com/watch?v={yt}"),
            (f"https://www.youtube.com/watch?app=desktop&v={yt}#t=1", f"https://www.youtube.com/watch?v={yt}"),
            (f"https://www.youtube.com/?v={yt}", f"https://www.youtube.com/watch?v={yt}"),
            (f"https://www.youtube.com/embed?v={yt}", f"https://www.youtube.com/watch?v={yt}"),
            (f"https://www.youtube.com/watch.php?v={yt}", f"https://www.youtube.com/watch?v={yt}"),
            (f"https://www.douyin.com/video/{dy}?previous_page=x", f"https://www.douyin.com/video/{dy}"),
            (f"https://m.douyin.com/share/video/{dy}", f"https://www.douyin.com/video/{dy}"),
        ]
        for u, want in compat:
            with self.subTest(url=u):
                self.assertEqual(canonical(u), want)

        # 有意变更项：分集保留、已下线域名不动、防仿冒与防崩溃
        self.assertEqual(canonical(f"https://www.bilibili.com/video/{bv}?P=3"), f"https://www.bilibili.com/video/{bv}?p=3")
        self.assertEqual(canonical(f"https://gaming.youtube.com/watch?v={yt}"), f"https://gaming.youtube.com/watch?v={yt}")
        self.assertEqual(canonical(f"https://notyoutube.com/watch?v={yt}"), f"https://notyoutube.com/watch?v={yt}")
        self.assertEqual(canonical("https://[::1/x"), "https://[::1/x")

        # downloader._safe 对脏 ID 清洗不含 ? / & / #
        cleaned = _safe("player.html?bvid=BV1GJ411x7h7&cid=123#top", 40)
        for bad_ch in ("?", "&", "#", "/"):
            self.assertNotIn(bad_ch, cleaned)


if __name__ == "__main__":
    unittest.main()
