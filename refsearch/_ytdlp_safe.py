"""yt-dlp 安全子进程入口：在套接口解析与连接层强制拦截内网/回环/云元数据地址，
防止目标站点通过 302 重定向、HLS M3U8 分片、DASH 清单或 DNS Rebinding 触发 SSRF，
同时仅放行服务端自身显式配置的本地代理端口（如 --proxy socks5h://127.0.0.1:1080）。"""
import errno
import ipaddress
import os
import socket
import sys
from urllib.parse import urlparse

from .security import is_public_ip


def _allowed_proxy_endpoint(argv: list[str]) -> tuple[str | None, int | None]:
    for i, arg in enumerate(argv):
        val = None
        if arg == "--proxy" and i + 1 < len(argv):
            val = argv[i + 1]
        elif arg.startswith("--proxy="):
            val = arg.split("=", 1)[1]
        if val:
            u = urlparse(val)
            if u.hostname and u.port:
                return u.hostname.lower().strip("[]"), u.port
    return None, None


def _install_network_guard(proxy_host: str | None, proxy_port: int | None) -> None:
    if os.environ.get("ALLOW_PRIVATE_URLS") == "1":
        return

    orig_getaddrinfo = socket.getaddrinfo
    orig_connect = socket.socket.connect
    orig_connect_ex = socket.socket.connect_ex

    allowed_proxy_ips: set[str] = set()
    if proxy_host and proxy_port:
        try:
            allowed_proxy_ips.add(str(ipaddress.ip_address(proxy_host)))
        except ValueError:
            pass
        try:
            for info in orig_getaddrinfo(proxy_host, proxy_port, 0, socket.SOCK_STREAM):
                allowed_proxy_ips.add(str(info[4][0]).split("%", 1)[0])
        except OSError:
            pass

    def guarded_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        h_str = (host.decode("ascii", "ignore") if isinstance(host, bytes) else str(host or "")).lower().strip("[]")
        p_int = int(port) if isinstance(port, (int, str)) and str(port).isdigit() else None
        infos = orig_getaddrinfo(host, port, family, type, proto, flags)
        if proxy_host and h_str == proxy_host and (p_int is None or p_int == proxy_port):
            return infos
        for info in infos:
            ip = str(info[4][0]).split("%", 1)[0]
            if not is_public_ip(ip):
                raise socket.gaierror(socket.EAI_FAIL, f"SSRF blocked non-public address: {ip}")
        return infos

    def _check_addr(sock: socket.socket, address) -> None:
        if sock.family not in (socket.AF_INET, socket.AF_INET6) or not isinstance(address, tuple) or len(address) < 2:
            return
        ip = str(address[0]).split("%", 1)[0]
        port = address[1]
        if proxy_port and port == proxy_port and ip in allowed_proxy_ips:
            return
        if not is_public_ip(ip):
            raise PermissionError(errno.EACCES, f"SSRF blocked connection to non-public IP: {ip}:{port}")

    def guarded_connect(self, address):
        _check_addr(self, address)
        return orig_connect(self, address)

    def guarded_connect_ex(self, address):
        try:
            _check_addr(self, address)
        except OSError as e:
            return e.errno or errno.EACCES
        return orig_connect_ex(self, address)

    socket.getaddrinfo = guarded_getaddrinfo
    socket.socket.connect = guarded_connect
    socket.socket.connect_ex = guarded_connect_ex


def main() -> None:
    argv = list(sys.argv[1:])
    proxy_host, proxy_port = _allowed_proxy_endpoint(argv)
    _install_network_guard(proxy_host, proxy_port)
    # 限制 ffmpeg 子进程只允许网络流协议，阻断通过恶意 m3u8 读取本地 file://
    if "-J" not in argv and "--dump-single-json" not in argv:
        argv = ["--downloader-args", "ffmpeg:-protocol_whitelist http,https,tcp,tls,crypto", *argv]
    import yt_dlp
    yt_dlp.main(argv)


if __name__ == "__main__":
    main()
