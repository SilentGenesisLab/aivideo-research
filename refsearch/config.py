"""配置：从 .env / 环境变量读取，不在代码里写死任何密钥。"""
import os
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _env_int(name: str, default: int, lo: int = 1, hi: int | None = None) -> int:
    """容错读取整数环境变量：空值、非法字符串或越界时打印告警并安全回退默认值，不拖崩启动。"""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = int(str(raw).strip())
    except ValueError:
        print(f"[config] 环境变量 {name}={raw!r} 不是有效整数，回退默认值 {default}", file=sys.stderr)
        return default
    if val < lo or (hi is not None and val > hi):
        clamped = max(lo, min(hi, val) if hi is not None else val)
        print(f"[config] 环境变量 {name}={val} 超出范围 [{lo}, {hi}]，已调整为 {clamped}", file=sys.stderr)
        return clamped
    return val


def _env_float(name: str, default: float, lo: float = 0.0, hi: float | None = None) -> float:
    """容错读取浮点环境变量：空值、非法字符串或越界时打印告警并安全回退默认值，不拖崩启动。"""
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    try:
        val = float(str(raw).strip())
    except ValueError:
        print(f"[config] 环境变量 {name}={raw!r} 不是有效浮点数，回退默认值 {default}", file=sys.stderr)
        return default
    if val < lo or (hi is not None and val > hi):
        clamped = max(lo, min(hi, val) if hi is not None else val)
        print(f"[config] 环境变量 {name}={val} 超出范围 [{lo}, {hi}]，已调整为 {clamped}", file=sys.stderr)
        return clamped
    return val


def _load_dotenv(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv(ROOT / ".env")

# 时区：所有显示和记录的时间统一用东八区，不随服务器/容器时区变化。
# 默认用 POSIX 写法 CST-8（不依赖系统装 tzdata，精简镜像里也生效）；可用 APP_TZ 改成别的，如 Asia/Tokyo
import time as _time  # noqa: E402

os.environ["TZ"] = os.environ.get("APP_TZ") or "CST-8"
_time.tzset()

DEEPSEEK_API_KEY = os.environ.get("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.environ.get("DEEPSEEK_BASE_URL", "https://api.deepseek.com")
# deepseek-flash 支持图片输入；deepseek-v4-pro 只支持文本
VISION_MODEL = os.environ.get("VISION_MODEL", "deepseek-flash")
TEXT_MODEL = os.environ.get("TEXT_MODEL", "deepseek-flash")
# 单进程 DeepSeek 最大并发数（多进程部署时总并发为 进程数 × LLM_MAX_CONCURRENCY）
LLM_MAX_CONCURRENCY = _env_int("LLM_MAX_CONCURRENCY", 8, lo=1, hi=64)


class BrowserBusyError(TimeoutError):
    """全进程无头浏览器并发槽位繁忙（等待超时），区别于渠道本身故障。"""


# 一个无头 Chromium 约占 300~500MB。抖音解析（resolve）、TikTok 关键词发现（discover）、
# Meta 广告库抓取（searchers）与广告情报（adlib）共用此槽位。生产机 121 是 7GB/4 核，默认给 2 个，
# 避免一个一两分钟的发现/抓取任务把同步的抖音解析饿死；小内存机器可设 BROWSER_MAX_CONCURRENCY=1。
BROWSER_MAX_CONCURRENCY = _env_int("BROWSER_MAX_CONCURRENCY", 2, lo=1, hi=4)
BROWSER_SEM = threading.BoundedSemaphore(BROWSER_MAX_CONCURRENCY)


@contextmanager
def browser_slot(timeout: float | None = None):
    """获取全进程共享无头浏览器槽位；超时抛 BrowserBusyError。"""
    acquired = BROWSER_SEM.acquire(timeout=timeout) if timeout is not None else BROWSER_SEM.acquire()
    if not acquired:
        raise BrowserBusyError(f"无头浏览器并发槽位繁忙（等待超过 {timeout}s）")
    try:
        yield
    finally:
        BROWSER_SEM.release()


# 可选：已登录 B 站的 cookie 字符串（至少含 SESSDATA），可显著降低搜索风控
BILIBILI_COOKIE = os.environ.get("BILIBILI_COOKIE", "")

# 可选：抖音 / 小红书解析所需的登录态 cookies（Netscape 格式，浏览器插件 "Get cookies.txt" 导出）
SOCIAL_COOKIES_DIR = Path(os.environ.get("SOCIAL_COOKIES_DIR", ROOT / "data" / "cookies"))
DOUYIN_COOKIES_FILE = os.environ.get("DOUYIN_COOKIES_FILE") or str(SOCIAL_COOKIES_DIR / "douyin_cookies.txt")
XHS_COOKIES_FILE = os.environ.get("XHS_COOKIES_FILE") or str(SOCIAL_COOKIES_DIR / "xhs_cookies.txt")

# 出口代理（大陆机器连不上 YouTube / TikTok / Google / Facebook；机房 IP 访问 B 站网页会被 412 风控）。
# 留空表示直连；用 socks5h:// 让 DNS 也在代理侧解析
PROXY_URL = os.environ.get("PROXY_URL", "")
PROXY_PLATFORMS = ("youtube", "tiktok", "bilibili", "gads", "meta")

# 下载可以走单独出口：搜索要的是「IP 干净」，下载要的是「带宽稳定」，两者不一定是同一台机器
DOWNLOAD_PROXY_URL = os.environ.get("DOWNLOAD_PROXY_URL") or PROXY_URL

# 出口可以配多个（逗号分隔），按顺序探测，坏了自动换下一个
PROXY_URLS = [u.strip() for u in
              (os.environ.get("PROXY_URLS") or PROXY_URL).split(",") if u.strip()]
DOWNLOAD_PROXY_URLS = [u.strip() for u in
                       (os.environ.get("DOWNLOAD_PROXY_URLS") or DOWNLOAD_PROXY_URL).split(",")
                       if u.strip()]
_PROXY_CACHE = {"t": 0.0, "url": ""}


def _probe(proxy: str, timeout: float = 3.0) -> bool:
    import requests

    try:
        r = requests.get("https://www.youtube.com/generate_204", timeout=timeout,
                         proxies={"http": proxy, "https": proxy})
        return r.status_code < 400
    except Exception:
        return False


def active_proxy(download: bool = False) -> str:
    """挑第一个可用出口，60 秒内复用结果；全挂时返回第一个，让调用方拿到真实报错。"""
    urls = DOWNLOAD_PROXY_URLS if download else PROXY_URLS
    if len(urls) <= 1:
        return urls[0] if urls else ""
    now = _time.time()
    if now - _PROXY_CACHE["t"] < 60 and _PROXY_CACHE["url"] in urls:
        return _PROXY_CACHE["url"]
    for u in urls:
        if _probe(u):
            _PROXY_CACHE.update(t=now, url=u)
            return u
    return urls[0]


# 按平台指定出口：Google/Meta 建议用另一台 IP，避免和 YouTube 抢同一个出口的限流额度
# 格式：PLATFORM_PROXY=gads=socks5h://127.0.0.1:1083,meta=socks5h://127.0.0.1:1083
PLATFORM_PROXY = dict(
    kv.split("=", 1) for kv in os.environ.get("PLATFORM_PROXY", "").split(",") if "=" in kv
)


def proxy_for(platform: str, download: bool = False) -> str:
    return PLATFORM_PROXY.get(platform) or active_proxy(download)


# Google 广告透明度中心限流很紧，可以单独配几个出口轮换（逗号分隔）
GADS_PROXY_URLS = [u.strip() for u in os.environ.get("GADS_PROXY_URLS", "").split(",") if u.strip()]

# YouTube Data API：配了 key 就优先走官方接口（没有风控、字段全），失败或配额用完回退 yt-dlp
YOUTUBE_API_KEY = os.environ.get("YOUTUBE_API_KEY", "")
YOUTUBE_DAILY_QUOTA = int(os.environ.get("YOUTUBE_DAILY_QUOTA") or 10000)
YOUTUBE_CACHE_TTL = int(os.environ.get("YOUTUBE_CACHE_TTL") or 21600)  # 搜索结果缓存 6 小时

# Meta 广告资料库 Graph API：需要完成身份验证的 access token；不配时该来源只报错不检索
META_AD_LIBRARY_TOKEN = os.environ.get("META_AD_LIBRARY_TOKEN", "")
META_AD_LIBRARY_VERSION = os.environ.get("META_AD_LIBRARY_VERSION", "v23.0")
META_AD_LIBRARY_COUNTRIES = os.environ.get(
    "META_AD_LIBRARY_COUNTRIES", "US,GB,DE,FR,JP").split(",")


# 网页正文解析服务（WebGrab）：接入其它站点的文章正文
WEBGRAB_BASE = (os.environ.get("WEBGRAB_BASE") or "https://chorify3.sligenai.cn/grab").rstrip("/")
WEBGRAB_TOKEN = os.environ.get("WEBGRAB_TOKEN", "")
WEBGRAB_TIMEOUT = int(os.environ.get("WEBGRAB_TIMEOUT") or 180)
WEBGRAB_WORKERS = int(os.environ.get("WEBGRAB_WORKERS") or 4)
# 全域搜索：24 个站各一次请求。6 并发要跑 4 批，总时长是批次最大值之和（实测 3.1 倍）；
# 16 并发实测降到 1.0 倍。BUDGET 是整批的总时限，超过就返回已拿到的部分。
WEBGRAB_SEARCH_WORKERS = int(os.environ.get("WEBGRAB_SEARCH_WORKERS") or 16)
WEBGRAB_SEARCH_BUDGET = int(os.environ.get("WEBGRAB_SEARCH_BUDGET") or 120)
# "all" 展开的站点。每站一次计费调用，24 站 = 24 倍成本。留空用 webgrab.DEFAULT_CORE。
WEBGRAB_CORE_SITES = os.environ.get("WEBGRAB_CORE_SITES", "")

# 检索后端：bocha（博查，默认）/ tavily / hybrid（博查优先，空则该站回落 Tavily）
# 博查每次调用 1 次额度、5000 次；Tavily advanced 每次 2 credits。24 站一次全域搜索：
# 博查 24 次额度，Tavily 48 credits——这是换后端的主要动机。
SEARCH_PROVIDER = (os.environ.get("SEARCH_PROVIDER") or "bocha").strip().lower()
BOCHA_API_KEY = os.environ.get("BOCHA_API_KEY", "")
BOCHA_BASE = (os.environ.get("BOCHA_BASE") or "https://api.bocha.cn/v1/web-search").rstrip()
BOCHA_TIMEOUT = int(os.environ.get("BOCHA_TIMEOUT") or 30)
# 博查限并发：实测 2 并发 12/12 成功，4 并发就开始 429。别照搬 WEBGRAB_SEARCH_WORKERS。
BOCHA_WORKERS = int(os.environ.get("BOCHA_WORKERS") or 2)

# ---------------- 收件箱服务（4090）：微信视频号 ----------------
# 视频号没有公开网页，只能让 4090 上的下载器去抓。密钥只从环境变量读，不要写进仓库。
INBOX_KEY = os.environ.get("INBOX_KEY", "")
INBOX_SITE = (os.environ.get("INBOX_SITE") or "https://oss3.sligenai.cn/_share/inbox-7k3q").rstrip("/")
INBOX_TIMEOUT = int(os.environ.get("INBOX_TIMEOUT") or 1800)

RUNS_DIR = Path(os.environ.get("RUNS_DIR", ROOT / "runs"))
RUNS_DIR.mkdir(parents=True, exist_ok=True)
# 磁盘保护（小盘服务器必设）：中转播放缓存 / 解析落盘缓存的上限（MB），下载件保留天数（0 = 不自动清理）
PLAY_CACHE_LIMIT_MB = int(os.environ.get("PLAY_CACHE_LIMIT_MB") or 3072)
RESOLVE_CACHE_LIMIT_MB = int(os.environ.get("RESOLVE_CACHE_LIMIT_MB") or 1024)
DOWNLOAD_RETENTION_DAYS = float(os.environ.get("DOWNLOAD_RETENTION_DAYS") or 0)

# 视频本体存放方式：local = 本机下载并存盘（默认，原行为）；
# edge = 本机不存视频本体：下载与分析交给边缘端（如 4090，国内站点直连源站），本机只存检索结果与回传的笔记；
# 中转/解析缓存放内存盘 EPHEMERAL_DIR（重启即清，不占磁盘）。
VIDEO_STORAGE = (os.environ.get("VIDEO_STORAGE") or "local").strip().lower()
EDGE_MODE = VIDEO_STORAGE == "edge"
EPHEMERAL_DIR = Path(os.environ.get("EPHEMERAL_DIR") or "/dev/shm/videodata")


def _link_ephemeral_caches() -> None:
    """edge 模式：runs/_cache、runs/_resolve 指向内存盘。只在链接位置不存在时创建，
    已有真实目录（旧磁盘缓存）不动，由部署者先搬走。"""
    for name in ("_cache", "_resolve"):
        link, real = RUNS_DIR / name, EPHEMERAL_DIR / name
        try:
            real.mkdir(parents=True, exist_ok=True)
            if not link.exists() and not link.is_symlink():
                link.symlink_to(real, target_is_directory=True)
        except OSError:
            pass


if EDGE_MODE:
    _link_ephemeral_caches()


def ffmpeg_path() -> str | None:
    """优先用系统 ffmpeg，否则用 imageio-ffmpeg 自带的静态二进制。"""
    from shutil import which

    if which("ffmpeg"):
        return which("ffmpeg")
    try:
        import imageio_ffmpeg

        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


# ---------------- 区域出口（/discover 的 region 参数用） ----------------
# 格式：sea=http://127.0.0.1:8900,eu=http://127.0.0.1:8901,...
# 每条都是 tools/chain_proxy.py 起的本地链式代理（本机 → 韩国 SOCKS → 住宅代理）
REGION_PROXY = {}
for _item in (os.environ.get("REGION_PROXY") or "").split(","):
    _k, _, _v = _item.strip().partition("=")
    if _k.strip() and _v.strip():
        REGION_PROXY[_k.strip()] = _v.strip()


def region_proxy(region: str, platform: str = "tiktok", download: bool = False) -> str:
    """按区域选出口；该区域没配就回退到平台默认出口。"""
    return REGION_PROXY.get(region or "") or proxy_for(platform, download)


# ---------------- Gemini 异步多模态视频理解与创意指纹（第一阶段默认 shadow 影子运行） ----------------
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_BASE_URL = (os.environ.get("GEMINI_BASE_URL") or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
GEMINI_MODEL = (os.environ.get("GEMINI_MODEL") or "gemini-3.8-flash").strip()
GEMINI_PRICE_IN_PER_1M = _env_float("GEMINI_PRICE_IN_PER_1M", 0.75, lo=0.0, hi=100.0)
GEMINI_PRICE_OUT_PER_1M = _env_float("GEMINI_PRICE_OUT_PER_1M", 3.75, lo=0.0, hi=200.0)

# 默认 off：shadow 会在每次网页检索后自动调用付费模型。显式设 VIDEO_INSIGHT_MODE=shadow/assist 并配好 key 才启用。
_RAW_INSIGHT_MODE = (os.environ.get("VIDEO_INSIGHT_MODE") or "off").strip().lower()
VIDEO_INSIGHT_MODE = _RAW_INSIGHT_MODE if _RAW_INSIGHT_MODE in ("off", "shadow", "assist") else "off"
VIDEO_INSIGHT_MAX_OUTPUT_TOKENS = _env_int("VIDEO_INSIGHT_MAX_OUTPUT_TOKENS", 4096, lo=512, hi=32768)
VIDEO_INSIGHT_TRIAL_TOKEN = os.environ.get("VIDEO_INSIGHT_TRIAL_TOKEN", "")
VIDEO_INSIGHT_API_V1 = os.environ.get("VIDEO_INSIGHT_API_V1", "").strip() == "1"
VIDEO_INSIGHT_WORKERS = _env_int("VIDEO_INSIGHT_WORKERS", 2, lo=1, hi=8)
VIDEO_INSIGHT_CONCURRENCY = _env_int("VIDEO_INSIGHT_CONCURRENCY", 2, lo=1, hi=6)
VIDEO_INSIGHT_MAX_PER_RUN = _env_int("VIDEO_INSIGHT_MAX_PER_RUN", 15, lo=1, hi=50)
VIDEO_INSIGHT_RUN_BUDGET_USD = _env_float("VIDEO_INSIGHT_RUN_BUDGET_USD", 0.12, lo=0.0, hi=10.0)
VIDEO_INSIGHT_DAILY_BUDGET_USD = _env_float("VIDEO_INSIGHT_DAILY_BUDGET_USD", 5.0, lo=0.0, hi=500.0)
VIDEO_INSIGHT_STORYBOARD_SEC = _env_int("VIDEO_INSIGHT_STORYBOARD_SEC", 75, lo=30, hi=600)
VIDEO_INSIGHT_CACHE_TTL_DAYS = _env_int("VIDEO_INSIGHT_CACHE_TTL_DAYS", 30, lo=1, hi=365)
VIDEO_INSIGHT_THINKING_BUDGET = _env_int("VIDEO_INSIGHT_THINKING_BUDGET", 128, lo=0, hi=4096)
