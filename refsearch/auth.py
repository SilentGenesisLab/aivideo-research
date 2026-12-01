"""网页登录：登录页 + 签名 Cookie 会话（保留 HTTP Basic Auth 供脚本/curl 使用）。

- 会话 Cookie 内容为 用户名|过期时间|签名，签名密钥含当前密码：改密码后所有旧会话自动失效。
- 拒绝空白密码及 .env_sample 占位弱口令（如“请设置强密码”），防止复制模板未改即当成已设密。
- 同一 IP 10 分钟内登录失败 10 次，暂停该 IP 登录 10 分钟。
"""
import base64
import hashlib
import hmac
import os
import secrets
import threading
import time

from . import config, security

COOKIE = "vd_session"
TRIAL_COOKIE = "vd_insight_trial"
SESSION_TTL = 12 * 3600            # 不勾选“记住我”：12 小时
REMEMBER_TTL = 30 * 86400          # 勾选“记住我”：30 天
TRIAL_TTL = 7 * 86400              # 内部受控试用授权 Cookie 有效期：7 天
_PLACEHOLDER_PASSWORDS = frozenset({
    "", "请设置强密码", "请设置试用口令", "changeme", "your_password", "your_token", "trial_token", "replace_me",
})
_fails: dict[str, list[float]] = {}
_lock = threading.Lock()


def user() -> str:
    return (os.environ.get("APP_USER") or "admin").strip() or "admin"


def normalize_password(raw: str | None) -> str:
    val = (raw or "").strip()
    return "" if val in _PLACEHOLDER_PASSWORDS else val


def password() -> str:
    return normalize_password(os.environ.get("APP_PASSWORD", ""))


def enabled(pwd: str | None = None) -> bool:
    return bool(password() if pwd is None else normalize_password(pwd))


def check(u: str, p: str, pwd: str | None = None) -> bool:
    eff = password() if pwd is None else normalize_password(pwd)
    if not eff:
        return False
    return secrets.compare_digest(u.encode(), user().encode()) & secrets.compare_digest(p.encode(), eff.encode())


def _key(pwd: str | None = None) -> bytes:
    eff = password() if pwd is None else normalize_password(pwd)
    return hashlib.sha256(security._secret() + b"|" + eff.encode()).digest()


def make_session(remember: bool, pwd: str | None = None) -> tuple[str, int]:
    ttl = REMEMBER_TTL if remember else SESSION_TTL
    exp = int(time.time()) + ttl
    body = f"{user()}|{exp}"
    sig = hmac.new(_key(pwd), body.encode(), hashlib.sha256).hexdigest()[:40]
    return base64.urlsafe_b64encode(f"{body}|{sig}".encode()).decode(), ttl


def read_session(token: str | None, pwd: str | None = None) -> str | None:
    eff = password() if pwd is None else normalize_password(pwd)
    if not token or not eff:
        return None
    try:
        u, exp, sig = base64.urlsafe_b64decode(token.encode()).decode().rsplit("|", 2)
    except Exception:
        return None
    want = hmac.new(_key(eff), f"{u}|{exp}".encode(), hashlib.sha256).hexdigest()[:40]
    if not hmac.compare_digest(want, sig) or int(exp) < time.time() or u != user():
        return None
    return u


def check_basic(header: str, pwd: str | None = None) -> bool:
    if not header.startswith("Basic "):
        return False
    try:
        u, _, p = base64.b64decode(header[6:]).decode().partition(":")
    except Exception:
        return False
    return check(u, p, pwd=pwd)


def blocked(ip: str) -> int:
    """返回还需等待的秒数，0 表示可以尝试。"""
    now = time.time()
    with _lock:
        recent = [t for t in _fails.get(ip, []) if t > now - 600]
        _fails[ip] = recent
        return int(recent[0] + 600 - now) if len(recent) >= 10 else 0


def record_fail(ip: str):
    with _lock:
        _fails.setdefault(ip, []).append(time.time())


def clear_fails(ip: str):
    with _lock:
        _fails.pop(ip, None)


def trial_token(tok: str | None = None) -> str:
    """读取当前有效的内部多模态试用口令（拒绝空白与模板占位符；未配置时默认拒绝解锁）。"""
    raw = config.VIDEO_INSIGHT_TRIAL_TOKEN if tok is None else tok
    return normalize_password(raw)


def _trial_key(eff: str) -> bytes:
    return hashlib.sha256(security._secret() + b"|insight_trial|" + eff.encode()).digest()


def make_trial_cookie(tok: str | None = None) -> tuple[str, int]:
    eff = trial_token(tok)
    if not eff:
        raise ValueError("未配置有效的 VIDEO_INSIGHT_TRIAL_TOKEN")
    exp = int(time.time()) + TRIAL_TTL
    body = f"insight_trial|{exp}"
    sig = hmac.new(_trial_key(eff), body.encode(), hashlib.sha256).hexdigest()[:40]
    return base64.urlsafe_b64encode(f"{body}|{sig}".encode()).decode(), TRIAL_TTL


def has_trial_access(cookie_val: str | None, header_val: str | None = None, tok: str | None = None) -> bool:
    """校验请求是否持有有效的服务端多模态试用授权（支持 X-Insight-Trial-Token 请求头或签名 Cookie）。"""
    eff = trial_token(tok)
    if not eff:
        return False
    if header_val and secrets.compare_digest(header_val.strip().encode(), eff.encode()):
        return True
    if not cookie_val:
        return False
    try:
        scope, exp, sig = base64.urlsafe_b64decode(cookie_val.encode()).decode().rsplit("|", 2)
    except Exception:
        return False
    want = hmac.new(_trial_key(eff), f"{scope}|{exp}".encode(), hashlib.sha256).hexdigest()[:40]
    return hmac.compare_digest(want, sig) and scope == "insight_trial" and int(exp) >= time.time()
