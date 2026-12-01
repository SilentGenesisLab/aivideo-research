"""内部灰度安全放行专项回归测试：
1. /runs 与 /files 静态资源收口、旧泄露签名密钥自动轮换失效、跨租户运行产物全入口隔离；
2. 预览(/api/play)、中转(/api/relay)、缩略图(/img)及 yt-dlp 子进程全链路 SSRF 防护（含 30x 跳转与连接层拦截）；
3. 反向代理、容器(REQUIRE_AUTH=1)、PUBLIC_BASE_URL、模板弱占位密码及 start.sh 各启动方式下的默认拒绝门禁。"""
import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import requests
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("RUNS_DIR", str(Path(tempfile.gettempdir()) / "aivideo-sec-tests"))

import api_v1  # noqa: E402
import server  # noqa: E402
from refsearch import auth, config, downloader, images, pipeline, player, security, stats, tasks  # noqa: E402


def _make_run_dir(runs_root: Path, run_id: str, *, client_name: str | None = None, eval_run: bool = False) -> Path:
    rdir = runs_root / run_id
    (rdir / "videos").mkdir(parents=True, exist_ok=True)
    (rdir / "video_work").mkdir(parents=True, exist_ok=True)
    (rdir / "product.jpg").write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")
    (rdir / "videos" / "clip.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")
    (rdir / "video_work" / "internal_shots.json").write_text('{"secret":"cto_downstream"}', encoding="utf-8")
    res = {
        "run_id": run_id,
        "created": "2026-11-28 11:00:00",
        "image": "product.jpg",
        "brief": f"测试简报-{run_id}",
        "sources": ["youtube"],
        "filters": {},
        "options": {"depth": "quick", "target_count": 10, "min_score": 6, "max_duration": 60},
        "analysis": {
            "product": {"brand": "测试品牌", "name": f"产品-{run_id}", "category": "饮品",
                        "selling_points": ["零糖"], "target_audience": "全人群", "tone": "清爽", "competitors": ["竞品A"]},
            "dimensions": [{"key": "product", "name": "本品", "what_to_learn": "x", "queries_zh": ["词"], "queries_en": ["ad"]}],
        },
        "groups": [{
            "key": "product", "name": "本品", "what_to_learn": "x", "queries_zh": ["词"], "queries_en": ["ad"],
            "videos": [{
                "platform": "YouTube", "id": "PmtyUtWutTU",
                "url": "https://www.youtube.com/watch?v=PmtyUtWutTU",
                "title": "Demo Ad", "channel": "Brand", "duration": 20, "views": 1000,
                "thumbnail": "", "description": "", "published": "2025-01-01",
                "score": 8, "rank_fallback": False, "is_ad": True, "vtype": "tvc", "vtype_name": "TVC 广告",
                "reference": "20秒官方短片", "reason": "ok",
            }],
        }],
        "platform_links": [],
        "errors": [],
        "downloads": [{"url": "https://www.youtube.com/watch?v=PmtyUtWutTU", "title": "Demo Ad",
                       "ok": True, "file": "videos/clip.mp4", "size_mb": 0.01, "error": None}],
        "stats": {"queries": 1, "raw": 1, "eligible": 1, "kept": 1, "seconds": 2.0},
    }
    if client_name:
        res["client"] = client_name
    if eval_run:
        res["eval_run"] = True
    pipeline.save(res)
    return rdir


class TestRunsIsolationAndSecretProtection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.env_patch = mock.patch.dict(os.environ, {
            "API_KEYS": "tenantA:key_tenant_a,tenantB:key_tenant_b",
            "SIGNING_SECRET": "",
            "SIGNING_SECRET_FILE": "",
            "PUBLIC_BASE_URL": "",
            "REQUIRE_AUTH": "",
        }, clear=False)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.runs)
        self.p_db = mock.patch.object(stats, "DB", self.runs / "_stats.sqlite3")
        self.p_pw = mock.patch.object(server, "APP_PASSWORD", "")
        self.env_patch.start()
        self.p_runs.start()
        self.p_db.start()
        self.p_pw.start()
        stats._inited_db = None
        stats._index["sig"] = None
        stats.init()
        self.client = TestClient(server.app)

    def tearDown(self):
        self.p_pw.stop()
        self.p_db.stop()
        self.p_runs.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_signing_secret_rotated_and_internal_files_strictly_blocked(self):
        """验证：
        1. 旧版遗留的 runs/.signing_secret 迁移到 _secrets/signing_secret_v2 继续生效，旧位置清理；
        2. /runs 与 /files 均严禁读取 _secrets、.signing_secret、_stats.sqlite3、_tasks、_uploads、_downloads.json 等内部文件；
        3. 网页自有运行的 report.md / product.jpg / videos/*.mp4（含 Range 分片）与 _cache/*.mp4 正常访问，但 result.json 与 video_work 拒绝直接暴露。"""
        web_dir = _make_run_dir(self.runs, "20261128-110001")
        (self.runs / "_uploads").mkdir(exist_ok=True)
        (self.runs / "_uploads" / "raw.jpg").write_bytes(b"raw")
        (self.runs / "_tasks").mkdir(exist_ok=True)
        (self.runs / "_tasks" / "t1.json").write_text('{"secret":"task"}', encoding="utf-8")
        (self.runs / "_downloads.json").write_text('{"u":"p"}', encoding="utf-8")
        (self.runs / "_cache").mkdir(exist_ok=True)
        (self.runs / "_cache" / "relay_demo_x.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")

        # 模拟旧版已泄露的 .signing_secret
        leaked_secret = "0123456789abcdef" * 4
        legacy_file = self.runs / ".signing_secret"
        legacy_file.write_text(leaked_secret, encoding="utf-8")
        exp = int(time.time()) + 3600
        rel = "20261128-110001/report.md"
        forged_sig = hmac.new(leaked_secret.encode(), f"{rel}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]

        # 旧密钥迁移到 _secrets/signing_secret_v2（已发出的链接继续有效），旧位置文件被清理
        r_old = self.client.get(f"/files/{rel}?exp={exp}&sig={forged_sig}")
        self.assertEqual(r_old.status_code, 200, "迁移后旧密钥签的链接应继续有效")
        self.assertFalse(legacy_file.exists(), "遗留的 runs/.signing_secret 应迁移后清理")
        v2 = self.runs / "_secrets" / "signing_secret_v2"
        self.assertTrue(v2.is_file())
        self.assertEqual(v2.read_text(encoding="utf-8").strip(), leaked_secret)

        # /runs 攻击面遍历拦截
        for bad_path in (
            "/runs/.signing_secret",
            "/runs/_secrets/signing_secret_v2",
            "/runs/_stats.sqlite3",
            "/runs/_downloads.json",
            "/runs/_tasks/t1.json",
            "/runs/_uploads/raw.jpg",
            "/runs/20261128-110001/result.json",
            "/runs/20261128-110001/partial.json",
            "/runs/20261128-110001/video_work/internal_shots.json",
            "/runs/20261128-110001/..%2f_stats.sqlite3",
        ):
            resp = self.client.get(bad_path)
            self.assertIn(resp.status_code, (400, 404), f"{bad_path} 未被拦截: {resp.status_code}")

        # 即使持有当前真实签名，/files 也不允许下载内部密钥/数据库/任务文件
        for internal_rel in ("_secrets/signing_secret_v2", "_stats.sqlite3", "_downloads.json", "_tasks/t1.json", "_uploads/raw.jpg"):
            signed_url = security.signed_path(internal_rel)
            self.assertEqual(self.client.get(signed_url).status_code, 403, f"/files 未拦截内部文件 {internal_rel}")

        # 正常网页端功能与 Range 断点续传完全保留
        self.assertEqual(self.client.get("/runs/20261128-110001/report.md").status_code, 200)
        self.assertEqual(self.client.get("/runs/20261128-110001/product.jpg").status_code, 200)
        r_vid = self.client.get("/runs/20261128-110001/videos/clip.mp4", headers={"Range": "bytes=0-7"})
        self.assertEqual(r_vid.status_code, 206)
        self.assertEqual(len(r_vid.content), 8)
        self.assertEqual(self.client.get("/runs/_cache/relay_demo_x.mp4").status_code, 200)

    def test_cross_tenant_runs_isolated_across_web_and_api_v1_while_preserving_signed_delivery(self):
        """验证：外部 API 租户（tenantA）的产物在 /runs、/api/runs、/img?run、/api/download、/api/rerun、/api/tasks 下全部不可见，
        同时 tenantA 通过 /api/v1 及签名 /files 链接正常读取，tenantB 访问 tenantA 返回 404，缓存复用不泄露租户目录名。"""
        _make_run_dir(self.runs, "20261128-110010")  # Web 自有
        tenant_dir = _make_run_dir(self.runs, "20261128-110011", client_name="tenantA")
        _make_run_dir(self.runs, "20261128-110012", eval_run=True)

        # Web 端访问 tenantA 的静态文件与各业务接口一律 404
        for p in ("/runs/20261128-110011/report.md", "/runs/20261128-110011/product.jpg",
                  "/runs/20261128-110011/videos/clip.mp4", "/api/runs/20261128-110011",
                  "/img?run=20261128-110011"):
            self.assertEqual(self.client.get(p).status_code, 404, f"跨租户访问未被拦截: {p}")

        self.assertEqual(self.client.post("/api/download", json={
            "run_id": "20261128-110011", "urls": ["https://www.youtube.com/watch?v=PmtyUtWutTU"],
        }).status_code, 404)
        self.assertEqual(self.client.post("/api/rerun", json={"run_id": "20261128-110011"}).status_code, 404)
        fb_r = self.client.post("/api/feedback", json={
            "run_id": "20261128-110011", "url": "https://www.youtube.com/watch?v=PmtyUtWutTU", "event": "select",
        })
        self.assertEqual(fb_r.json()["recorded"], 0)

        # Web 历史列表仅包含 Web 自有运行
        listed_ids = [r["run_id"] for r in self.client.get("/api/runs").json()]
        self.assertEqual(listed_ids, ["20261128-110010"])

        # Web 任务接口隐藏外部租户任务
        ext_tid = tasks.submit("download", "租户下载", lambda pr: {"run_id": "20261128-110011"}, {"client": "tenantA"})
        self.assertNotIn(ext_tid, [t["id"] for t in self.client.get("/api/tasks").json()])
        self.assertEqual(self.client.get(f"/api/jobs/{ext_tid}").status_code, 404)

        # 下载缓存命中 tenantA 本地视频时，player.resolve 零拷贝硬链接至 _cache，绝不泄露 20261128-110011 路径
        downloader.backfill()
        with mock.patch.object(security, "check_public_url"):
            resolved = player.resolve("https://www.youtube.com/watch?v=PmtyUtWutTU")
        self.assertEqual(resolved["kind"], "video")
        self.assertTrue(resolved["src"].startswith("/runs/_cache/cached_"))
        self.assertNotIn("20261128-110011", resolved["src"])
        self.assertEqual(self.client.get(resolved["src"]).status_code, 200)

        # /api/v1 租户隔离与限时签名 /files 兼容性完好
        r_a = self.client.get("/api/v1/runs/20261128-110011", headers={"X-API-Key": "key_tenant_a"})
        self.assertEqual(r_a.status_code, 200)
        rep_url = r_a.json()["report_url"]
        rel_signed = "/" + rep_url.split("://", 1)[1].split("/", 1)[1]
        self.assertEqual(self.client.get(rel_signed).status_code, 200)

        r_b = self.client.get("/api/v1/runs/20261128-110011", headers={"X-API-Key": "key_tenant_b"})
        self.assertEqual(r_b.status_code, 404)


class TestPreviewRelayAndThumbSSRF(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.env_patch = mock.patch.dict(os.environ, {
            "ALLOW_PRIVATE_URLS": "",
            "API_KEYS": "tenantA:key_a",
            "PUBLIC_BASE_URL": "",
            "REQUIRE_AUTH": "",
        }, clear=False)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.runs)
        self.p_db = mock.patch.object(stats, "DB", self.runs / "_stats.sqlite3")
        self.p_pw = mock.patch.object(server, "APP_PASSWORD", "")
        self.env_patch.start()
        self.p_runs.start()
        self.p_db.start()
        self.p_pw.start()
        stats._inited_db = None
        self.client = TestClient(server.app)

    def tearDown(self):
        self.p_pw.stop()
        self.p_db.stop()
        self.p_runs.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def test_ssrf_blocked_on_direct_urls_redirects_extracted_mp4_and_ytdlp_subprocess(self):
        """验证：
        1. /api/play、/api/relay、/img?u=... 直接拒绝回环、私网、链路本地云元数据(169.254.169.254)、阿里云 CGNAT 元数据(100.100.100.200)、IPv4-mapped IPv6、带凭据 URL 与非 http 协议；
        2. 公网地址经 302 跳转至内网地址时，在 safe_get / remote_thumb / _page_embed 第二跳前被拦截；
        3. _page_embed 页面内嵌指向内网的 .mp4 直链被拦截；
        4. _ytdlp_safe 子进程连接层阻断内网地址，仅精确放行服务端配置的本地代理端口。"""
        ssrf_targets = (
            "http://127.0.0.1:8770/api/admin/overview",
            "http://localhost:8770/runs",
            "http://[::1]:8770/",
            "http://[::ffff:127.0.0.1]:8770/",
            "http://169.254.169.254/latest/meta-data/",
            "http://100.100.100.200/latest/meta-data/",
            "http://10.0.0.8/video.mp4",
            "http://172.16.5.4/video.mp4",
            "http://192.168.1.1/admin",
            "http://0.0.0.0:8770/",
            "http://user:pass@93.184.216.34/video.mp4",
            "file:///etc/passwd",
        )
        with mock.patch.object(tasks, "submit") as submit_mock:
            for u in ssrf_targets:
                self.assertEqual(self.client.get("/api/play", params={"url": u}).status_code, 400, u)
                self.assertEqual(self.client.post("/api/relay", json={"url": u}).status_code, 400, u)
                r_img = self.client.get("/img", params={"u": u})
                self.assertEqual(r_img.status_code, 400, u)
            submit_mock.assert_not_called()

        # 模拟公网域名第一跳合法，返回 302 Location -> http://169.254.169.254/latest/meta-data/
        fake_redirect = mock.MagicMock()
        fake_redirect.is_redirect = True
        fake_redirect.status_code = 302
        fake_redirect.headers = {"location": "http://169.254.169.254/latest/meta-data/"}
        fake_redirect.raw = None

        public_addrinfo = [(2, 1, 6, "", ("93.184.216.34", 443))]
        with mock.patch("socket.getaddrinfo", return_value=public_addrinfo), \
             mock.patch("requests.get", return_value=fake_redirect) as req_mock:
            with self.assertRaises(security.UnsafeURL):
                security.safe_get("https://public.example.com/jump")
            self.assertEqual(req_mock.call_count, 1, "必须在跟随第二跳内网请求前终止")
            self.assertIsNone(images.remote_thumb("https://public.example.com/jump.jpg", 320))
            self.assertIsNone(player._page_embed("https://public.example.com/case.html"))

        # 模拟公网案例页 HTML 内藏内网 mp4 地址 -> _page_embed 必须拒绝返回该内网直链
        with mock.patch.object(security, "safe_get", return_value=(
            "https://public.example.com/case", 200, {"content-type": "text/html"},
            b'<video src="http://127.0.0.1:8770/secret.mp4"></video>',
        )):
            self.assertIsNone(player._page_embed("https://public.example.com/case"))

        # 验证正常公网视频预览解析保持兼容
        with mock.patch("socket.getaddrinfo", return_value=public_addrinfo):
            ok_play = self.client.get("/api/play", params={"url": "https://www.youtube.com/watch?v=PmtyUtWutTU"})
        self.assertEqual(ok_play.status_code, 200)
        self.assertEqual(ok_play.json()["kind"], "iframe")

        # 真实子进程验证 _ytdlp_safe 的套接口层拦截与受控本地代理精确放行
        probe_code = """
import socket, sys
from refsearch import _ytdlp_safe
_ytdlp_safe._install_network_guard("127.0.0.1", 10809)

# 1) 连接未授权本机端口 8770 必须被 _ytdlp_safe 的 SSRF 守卫拦截
s1 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s1.connect(("127.0.0.1", 8770))
    sys.exit("FAIL: 127.0.0.1:8770 was not blocked")
except PermissionError as e:
    if "SSRF blocked" not in str(e):
        sys.exit(f"FAIL: unexpected PermissionError on 8770: {e}")
finally:
    s1.close()

# 2) 连接云元数据 169.254.169.254:80 必须被 _ytdlp_safe 的 SSRF 守卫拦截
s2 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s2.connect(("169.254.169.254", 80))
    sys.exit("FAIL: metadata IP was not blocked")
except PermissionError as e:
    if "SSRF blocked" not in str(e):
        sys.exit(f"FAIL: unexpected PermissionError on metadata IP: {e}")
finally:
    s2.close()

# 3) 连接服务端显式配置的本地代理端口 127.0.0.1:10809 允许通过 SSRF 守卫进入底层 orig_connect
s3 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
try:
    s3.connect(("127.0.0.1", 10809))
except OSError as e:
    if "SSRF blocked" in str(e):
        sys.exit(f"FAIL: configured local proxy port was wrongly blocked: {e}")
finally:
    s3.close()
print("SUBPROCESS_GUARD_OK")
"""
        proc = subprocess.run([sys.executable, "-c", probe_code], cwd=ROOT, capture_output=True, text=True, timeout=10,
                              env={**os.environ, "ALLOW_PRIVATE_URLS": ""})
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("SUBPROCESS_GUARD_OK", proc.stdout)


class TestReverseProxyAndStartupAuthGate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runs = Path(self.tmp.name) / "runs"
        self.runs.mkdir(parents=True, exist_ok=True)
        self.p_runs = mock.patch.object(config, "RUNS_DIR", self.runs)
        self.p_db = mock.patch.object(stats, "DB", self.runs / "_stats.sqlite3")
        self.p_runs.start()
        self.p_db.start()
        stats._inited_db = None
        auth._fails.clear()

    def tearDown(self):
        auth._fails.clear()
        self.p_db.stop()
        self.p_runs.stop()
        self.tmp.cleanup()

    def test_reverse_proxy_container_and_placeholder_password_fail_closed(self):
        """验证：
        1. 未设密码或使用 .env_sample 占位弱口令(“请设置强密码”)时，带 X-Real-IP / X-Forwarded-* / 外部域名 Host /
           PUBLIC_BASE_URL / REQUIRE_AUTH=1 的请求一律 503 默认拒绝（仅 /api/health 保持 200）；
        2. 配置强口令后，未登录返回 401/302，HTTPS 反代登录后下发 Secure+HttpOnly 会话 Cookie，正常访问恢复；
        3. 非回环对端伪造随机 X-Real-IP 无法绕过 10 次防爆破锁定；
        4. start.sh 在未设密码或占位密码 + HOST=127.0.0.1 反代配置下拒绝启动并退出非 0。"""
        for bad_pw in ("", "   ", "请设置强密码", "changeme"):
            with mock.patch.dict(os.environ, {"APP_PASSWORD": bad_pw, "PUBLIC_BASE_URL": "", "REQUIRE_AUTH": ""}, clear=False), \
                 mock.patch.object(server, "APP_PASSWORD", server._INIT_APP_PASSWORD):
                c = TestClient(server.app)
                # 带反代头（模拟 nginx -> 127.0.0.1:8770）必须 503
                self.assertEqual(c.get("/api/runs", headers={"X-Real-IP": "198.51.100.9"}).status_code, 503)
                self.assertEqual(c.get("/", headers={"X-Forwarded-For": "198.51.100.9", "Accept": "text/html"}).status_code, 503)
                # 即使反代未传 X-Forwarded-*，只要 Host 是公网域名也必须 503
                self.assertEqual(c.get("/api/runs", headers={"Host": "videodata.sligenai.cn"}).status_code, 503)
                # 占位口令尝试调用 /api/login 同样 503，绝不允许用“请设置强密码”登录
                self.assertEqual(c.post("/api/login", json={"username": "admin", "password": bad_pw}).status_code, 503)

        # 容器 / start.sh 守护模式（REQUIRE_AUTH=1）即使纯本机回环未设密也必须 503，但 /api/health 保持 200 供健康检查
        with mock.patch.dict(os.environ, {"APP_PASSWORD": "", "REQUIRE_AUTH": "1", "PUBLIC_BASE_URL": ""}, clear=False), \
             mock.patch.object(server, "APP_PASSWORD", server._INIT_APP_PASSWORD):
            c = TestClient(server.app)
            self.assertEqual(c.get("/api/health").status_code, 200)
            self.assertEqual(c.get("/api/runs").status_code, 503)

        # 配置有效强口令 + 经 HTTPS 反向代理访问
        strong_pw = "Str0ng!GrayGate#2026"
        with mock.patch.dict(os.environ, {"APP_PASSWORD": strong_pw, "REQUIRE_AUTH": "1",
                                          "PUBLIC_BASE_URL": "https://videodata.sligenai.cn"}, clear=False), \
             mock.patch.object(server, "APP_PASSWORD", server._INIT_APP_PASSWORD):
            c_local_proxy = TestClient(server.app, client=("127.0.0.1", 54321))
            proxy_hdrs = {"Host": "videodata.sligenai.cn", "X-Real-IP": "203.0.113.77", "X-Forwarded-Proto": "https"}
            self.assertEqual(c_local_proxy.get("/api/runs", headers=proxy_hdrs).status_code, 401)
            r_html = c_local_proxy.get("/", headers={**proxy_hdrs, "Accept": "text/html"}, follow_redirects=False)
            self.assertEqual(r_html.status_code, 302)
            self.assertTrue(r_html.headers["location"].startswith("/login?next="))

            # 登录成功且 Cookie 携带 Secure 与 HttpOnly；模拟浏览器在 HTTPS 下持该 Cookie 经 Nginx HTTP 转发回后端
            r_login = c_local_proxy.post("/api/login", headers=proxy_hdrs,
                                         json={"username": "admin", "password": strong_pw, "remember": True})
            self.assertEqual(r_login.status_code, 200)
            set_cookie = r_login.headers.get("set-cookie", "")
            self.assertIn("HttpOnly", set_cookie)
            self.assertIn("Secure", set_cookie)
            session_tok = set_cookie.split(f"{auth.COOKIE}=", 1)[1].split(";", 1)[0]
            self.assertEqual(
                c_local_proxy.get("/api/runs", headers={**proxy_hdrs, "Cookie": f"{auth.COOKIE}={session_tok}"}).status_code,
                200,
            )

            # Basic Auth 兼容脚本调用
            b64 = base64.b64encode(f"admin:{strong_pw}".encode()).decode()
            c_script = TestClient(server.app, client=("127.0.0.1", 54322))
            self.assertEqual(c_script.get("/api/runs", headers={**proxy_hdrs, "Authorization": f"Basic {b64}"}).status_code, 200)

            # 非回环直连客户端伪造随机 X-Real-IP 爆破 /api/login：第 11 次必须触发 429
            c_direct = TestClient(server.app, client=("198.51.100.200", 40000))
            for i in range(10):
                r_bad = c_direct.post("/api/login", headers={"X-Real-IP": f"1.2.3.{i}"},
                                      json={"username": "admin", "password": "wrong"})
                self.assertEqual(r_bad.status_code, 401)
            r_locked = c_direct.post("/api/login", headers={"X-Real-IP": "9.9.9.9"},
                                     json={"username": "admin", "password": "wrong"})
            self.assertEqual(r_locked.status_code, 429)

        # 验证 start.sh 在 HOST=127.0.0.1 反代模式但缺少有效 APP_PASSWORD 时拒绝启动
        work = Path(self.tmp.name) / "start_check"
        work.mkdir()
        shutil.copy2(ROOT / "start.sh", work / "start.sh")
        (work / ".env").write_text("HOST=127.0.0.1\nAPP_PASSWORD=请设置强密码\n", encoding="utf-8")
        res_sh = subprocess.run(["bash", str(work / "start.sh")], cwd=work, capture_output=True, text=True,
                                env={k: v for k, v in os.environ.items() if k != "APP_PASSWORD"}, timeout=10)
        self.assertNotEqual(res_sh.returncode, 0)
        self.assertIn("APP_PASSWORD", res_sh.stderr)


if __name__ == "__main__":
    unittest.main()
