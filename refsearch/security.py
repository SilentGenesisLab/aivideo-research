"""对外接口与全站共用的安全工具：API Key、文件签名链接（密钥隔离轮换）、外部地址与重定向校验（防 SSRF）、Webhook 签名。"""
import hashlib
import hmac
import ipaddress
import os
import secrets
import socket
import threading
import time
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import requests

from . import config


# ---------------- API Key ----------------
def api_keys() -> dict[str, str]:
    """API_KEYS=站点A:key1,站点B:key2 → {key: 站点名}。只写 key 时站点名为 default。"""
    out = {}
    for item in os.environ.get("API_KEYS", "").split(","):
        item = item.strip()
        if not item:
            continue
        name, _, key = item.rpartition(":")
        if key.strip():
            out[key.strip()] = name.strip() or "default"
    return out


def client_of(key: str) -> str | None:
    for k, name in api_keys().items():
        if secrets.compare_digest(k, key):
            return name
    return None


# ---------------- 文件签名链接（隔离存储 + 旧泄露密钥自动轮换失效） ----------------
def _secret_file() -> Path:
    if custom := os.environ.get("SIGNING_SECRET_FILE", "").strip():
        return Path(custom)
    return config.RUNS_DIR / "_secrets" / "signing_secret_v2"


def _secret() -> bytes:
    # 旧版密钥在 runs/.signing_secret：只有登录网页的人能经 /runs 读到（未登录 401），而这些人本来就能看全部文件，
    # 强制轮换会让已发给接入方的 7 天 /files 链接、/resolve/stream 链接和网页会话全部失效且回滚也救不回。
    # 所以迁移到 _secrets/ 下（/runs、/files 均拒绝访问）继续使用，不删内容。确需轮换：删掉 _secrets/signing_secret_v2 再重启。
    legacy = config.RUNS_DIR / ".signing_secret"
    if s := os.environ.get("SIGNING_SECRET", "").strip():
        return s.encode()
    sf = _secret_file()
    if not sf.exists():
        sf.parent.mkdir(parents=True, exist_ok=True)
        try:
            sf.parent.chmod(0o700)
        except OSError:
            pass
        value = ""
        if legacy.is_file():
            try:
                value = legacy.read_text(encoding="utf-8").strip()
            except OSError:
                value = ""
        # 每个线程用自己的临时文件，再用 link 原子地「不存在才创建」：并发首次生成时只有一份密钥生效
        tmp = sf.with_name(f"{sf.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        tmp.write_text(value if len(value) >= 32 else secrets.token_hex(32), encoding="utf-8")
        try:
            tmp.chmod(0o600)
        except OSError:
            pass
        try:
            os.link(tmp, sf)
        except FileExistsError:
            pass
        except OSError:  # 不支持硬链接的文件系统
            if not sf.exists():
                tmp.replace(sf)
        finally:
            tmp.unlink(missing_ok=True)
    if legacy.is_file() and sf.is_file():  # 已迁移：旧位置的文件删掉，避免再被静态目录暴露
        try:
            legacy.unlink()
        except OSError:
            pass
    return sf.read_text(encoding="utf-8").strip().encode()


def _sig(path: str, exp: int) -> str:
    return hmac.new(_secret(), f"{path}:{exp}".encode(), hashlib.sha256).hexdigest()[:32]


FILE_TTL = int(os.environ.get("FILE_URL_TTL", 7 * 86400))


def signed_path(path: str, ttl: int = FILE_TTL) -> str:
    """runs 目录下的相对路径 → /files/... 免登录限时链接（默认 7 天）。"""
    exp = int(time.time()) + ttl
    return f"/files/{quote(path)}?exp={exp}&sig={_sig(path, exp)}"


def verify_file(path: str, exp: int, sig: str) -> bool:
    return exp >= time.time() and hmac.compare_digest(_sig(path, exp), sig)


def sign_value(value: str, ttl: int = 3600) -> str:
    """给任意值签一个 exp/sig 查询串：<video src> 这类浏览器不带请求头的场景用。"""
    exp = int(time.time()) + ttl
    return f"exp={exp}&sig={_sig(value, exp)}"


def verify_value(value: str, exp: int, sig: str) -> bool:
    return exp >= time.time() and hmac.compare_digest(_sig(value, exp), sig)


def absolute(base_url: str, path: str) -> str:
    base = os.environ.get("PUBLIC_BASE_URL") or base_url
    return urljoin(base.rstrip("/") + "/", path.lstrip("/"))


# ---------------- 外部地址校验（全链路防 SSRF + 防重定向绕过 + 防 DNS 重绑定） ----------------
class UnsafeURL(ValueError):
    pass


_LOCAL_HOSTS = frozenset({"localhost", "localhost.localdomain", "ip6-localhost", "ip6-loopback"})
_LOCAL_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")


def is_public_ip(ip_str: str) -> bool:
    """严格判定单 IP 是否属于公网可路由地址（解包 IPv4-mapped / 6to4 / Teredo，拦截回环、私网、链路本地、云元数据及 CGNAT）。"""
    try:
        raw = str(ip_str).split("%", 1)[0].strip("[]")
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    candidates = [ip]
    if getattr(ip, "ipv4_mapped", None) is not None:
        candidates.append(ip.ipv4_mapped)
    if getattr(ip, "sixtofour", None) is not None:
        candidates.append(ip.sixtofour)
    if getattr(ip, "teredo", None):
        candidates.extend(ip.teredo)
    for c in candidates:
        if (not c.is_global or c.is_private or c.is_loopback or c.is_link_local
                or c.is_multicast or c.is_reserved or c.is_unspecified):
            return False
    return True


# 知名海外平台：域名不受攻击者控制，跳过本机 DNS 判定。国内机房的 DNS 对被墙域名返回污染地址
# （实测 121 上 youtube/tiktok/vimeo 解析出 2001::1，会被判成保留地址），而真实请求走出口代理、在代理端解析。
_WELL_KNOWN_SUFFIXES = tuple("." + d for d in (
    "youtube.com", "youtu.be", "ytimg.com", "googlevideo.com", "tiktok.com", "tiktokcdn.com", "tiktokcdn-us.com",
    "tiktokv.com", "vimeo.com", "vimeocdn.com", "facebook.com", "fbcdn.net", "instagram.com", "cdninstagram.com",
    "dailymotion.com", "dmcdn.net"))
_WELL_KNOWN_HOSTS = {s[1:] for s in _WELL_KNOWN_SUFFIXES}


def check_public_url(url: str, via_proxy: bool = False) -> None:
    """只允许 http(s) 且全部解析结果均为公网 IP，防止借服务器探测内网或云元数据（SSRF）。
    via_proxy=True：请求经出口代理发出、在代理端解析域名（socks5h / http 代理），本机 DNS 结果无意义
    （国内机房对被墙域名返回污染地址），只做协议 / 字面量 IP / 本机域名检查。"""
    u = urlparse((url or "").strip())
    if u.scheme not in ("http", "https") or not u.hostname:
        raise UnsafeURL("只支持 http/https 公网地址")
    if u.username is not None or u.password is not None:
        raise UnsafeURL("不允许带账号密码的 URL")
    try:
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        raise UnsafeURL("URL 端口无效")
    if os.environ.get("ALLOW_PRIVATE_URLS") == "1":
        return
    host = u.hostname.lower().rstrip(".")
    if host in _LOCAL_HOSTS or host.endswith(_LOCAL_SUFFIXES):
        raise UnsafeURL("不允许访问内网或本机域名")
    if host in _WELL_KNOWN_HOSTS or host.endswith(_WELL_KNOWN_SUFFIXES):
        return
    if via_proxy and not _is_ip_literal(host):
        return
    try:
        ipaddress.ip_address(host)
        is_literal_ip = True
    except ValueError:
        is_literal_ip = False
    if is_literal_ip:
        if not is_public_ip(host):
            raise UnsafeURL("不允许访问内网或保留地址")
        return
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        raise UnsafeURL(f"无法解析域名：{u.hostname}")
    if not infos:
        raise UnsafeURL(f"无法解析域名：{u.hostname}")
    for info in infos:
        if not is_public_ip(info[4][0]):
            raise UnsafeURL("不允许访问内网或保留地址")


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host.strip("[]"))
        return True
    except ValueError:
        return False


def _verify_connected_peer(resp: requests.Response) -> None:
    """连接建立后二次核验底层套接口真实对端 IP，防止 DNS Rebinding 在解析后切向内网。"""
    if os.environ.get("ALLOW_PRIVATE_URLS") == "1":
        return
    try:
        conn = getattr(resp.raw, "_connection", None)
        sock = getattr(conn, "sock", None)
        if sock is not None:
            peer_ip = sock.getpeername()[0]
            if not is_public_ip(peer_ip):
                resp.close()
                raise UnsafeURL("目标连接指向内网或保留地址")
    except UnsafeURL:
        raise
    except Exception:
        pass


def safe_get(url: str, *, headers: dict | None = None, timeout: float = 15.0,
             max_redirects: int = 4, max_bytes: int = 2 * 1024 * 1024,
             proxies: dict | None = None) -> tuple[str, int, dict[str, str], bytes]:
    """逐跳校验公网地址的安全 HTTP GET（禁用自动跳转，防 30x 跳内网与超大响应耗尽内存）。
    返回 (最终 URL, 状态码, 小写响应头字典, 响应字节体)。"""
    cur = (url or "").strip()
    hdrs = {"User-Agent": "aivideo-research/1.0", **(headers or {})}
    for _ in range(max_redirects + 1):
        check_public_url(cur, via_proxy=bool(proxies))
        r = requests.get(cur, headers=hdrs, timeout=timeout, stream=True,
                         allow_redirects=False, proxies=proxies)
        try:
            if not proxies:
                _verify_connected_peer(r)
            if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
                loc = r.headers.get("location")
                if not loc:
                    raise UnsafeURL("重定向缺少目标地址")
                cur = urljoin(cur, loc)
                continue
            resp_headers = {k.lower(): v for k, v in r.headers.items()}
            chunks: list[bytes] = []
            total = 0
            for chunk in r.iter_content(65536):
                total += len(chunk)
                if total > max_bytes:
                    raise UnsafeURL(f"远端内容超过大小上限（>{max_bytes // (1024 * 1024) or 1}MB）")
                chunks.append(chunk)
            return cur, r.status_code, resp_headers, b"".join(chunks)
        finally:
            r.close()
    raise UnsafeURL("重定向次数过多")


def fetch_image(url: str, max_bytes: int = 15 * 1024 * 1024) -> tuple[bytes, str]:
    """下载图片（逐跳校验公网地址），返回 (内容, 扩展名)。"""
    try:
        _, status, hdrs, data = safe_get(url, timeout=20, max_redirects=4, max_bytes=max_bytes)
    except requests.RequestException as e:
        raise UnsafeURL(f"图片拉取失败：{e}")
    if status >= 400:
        raise UnsafeURL(f"图片拉取失败：HTTP {status}")
    ctype = hdrs.get("content-type", "").split(";")[0].strip().lower()
    ext = {"image/jpeg": ".jpg", "image/jpg": ".jpg", "image/png": ".png", "image/webp": ".webp"}.get(ctype)
    if not ext:
        raise UnsafeURL(f"图片格式不支持：{ctype or '未知'}（仅 jpg/png/webp）")
    return data, ext


# ---------------- Webhook ----------------
def webhook_secret() -> str:
    return os.environ.get("WEBHOOK_SECRET", "")


def sign_webhook(body: bytes, ts: str) -> str:
    """签名 = HMAC-SHA256(WEBHOOK_SECRET, "{时间戳}.{原始请求体}")。"""
    return "sha256=" + hmac.new(webhook_secret().encode(), ts.encode() + b"." + body,
                                hashlib.sha256).hexdigest()
