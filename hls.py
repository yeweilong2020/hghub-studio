"""HLS 代理：把远端 m3u8 / 分片转成同源地址，浏览器才能直接播。"""

import ipaddress
import os
import re
import socket
import threading
import time
from urllib.parse import quote, urljoin, urlparse

import requests
from requests.adapters import HTTPAdapter

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
ALLOW_PRIVATE = os.environ.get("ALLOW_PRIVATE_HOSTS") == "1"

_lock = threading.Lock()
# 动态白名单：host -> 最近一次放行时间。带 TTL 和容量上限，
# 避免长期运行后无限膨胀、旧 CDN 域名永久留在白名单里。
_dynamic_hosts = {}
DYNAMIC_HOST_TTL = 6 * 3600   # 6 小时没再出现就过期
DYNAMIC_HOST_MAX = 512        # 最多保留多少个动态域名

# 复用到 CDN 的连接：一个 3 分钟剧集要拉几十个 ts 分片，
# 每次重新 TLS 握手会让起播和拖动都明显变慢。
_stream_session = None
_session_lock = threading.Lock()


def _session() -> requests.Session:
    global _stream_session
    if _stream_session is None:
        with _session_lock:
            if _stream_session is None:
                session = requests.Session()
                adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32, max_retries=0)
                session.mount("http://", adapter)
                session.mount("https://", adapter)
                _stream_session = session
    return _stream_session


class HlsError(Exception):
    pass


def _is_blocked(host):
    """只拦回环 / 链路本地 / 未指定地址，避免代理被当成探测内网的工具。

    不能再按「必须是公网 IP」过滤：部分运营商 CDN 会把播放域名解析到
    共享地址段（如 100.64/10），用 is_private 判断会误杀，导致播放 403。
    """
    if ALLOW_PRIVATE:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            continue
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
            return True
    return False


def _hosts(settings):
    hosts = set()
    base_host = urlparse(settings.get("base_url", "")).hostname
    if base_host:
        hosts.add(base_host.lower())
    return hosts


def _dynamic_allowed(host):
    """调用方需持有 _lock。过期条目顺手清理。"""
    stamp = _dynamic_hosts.get(host)
    if stamp is None:
        return False
    if time.time() - stamp > DYNAMIC_HOST_TTL:
        _dynamic_hosts.pop(host, None)
        return False
    return True


def _touch_dynamic(host):
    """调用方需持有 _lock。记录/续期，超容量时淘汰最旧的。"""
    _dynamic_hosts[host] = time.time()
    if len(_dynamic_hosts) > DYNAMIC_HOST_MAX:
        oldest = min(_dynamic_hosts, key=_dynamic_hosts.get)
        _dynamic_hosts.pop(oldest, None)


def allow_url(url, settings, add=False):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    with _lock:
        if _dynamic_allowed(host) or host in _hosts(settings):
            return True
        if add and not _is_blocked(host):
            _touch_dynamic(host)
            return True
    return False


def remember(url):
    host = urlparse(url).hostname
    if host and not _is_blocked(host.lower()):
        with _lock:
            _touch_dynamic(host.lower())


def proxy_url(url):
    return "/api/hls?u=" + quote(url, safe="")


def is_playlist(response, url):
    ctype = (response.headers.get("Content-Type") or "").lower()
    if "mpegurl" in ctype:
        return True
    return urlparse(url).path.lower().endswith(".m3u8")


def _rewrite(line, base, settings):
    def replace_uri(match):
        target = urljoin(base, match.group(1))
        if not allow_url(target, settings, add=True):
            raise HlsError("播放列表包含不允许的地址")
        return 'URI="%s"' % proxy_url(target)

    line = re.sub(r'URI="([^"]+)"', replace_uri, line)
    stripped = line.strip()
    if stripped and not stripped.startswith("#"):
        target = urljoin(base, stripped)
        if not allow_url(target, settings, add=True):
            raise HlsError("播放列表包含不允许的分片地址")
        return proxy_url(target)
    return line


def rewrite_playlist(text, base, settings):
    return "\n".join(_rewrite(line, base, settings) for line in text.splitlines())


def open_stream(url, settings, range_header=None):
    if not allow_url(url, settings, add=False):
        raise HlsError("不允许的地址")
    headers = {"User-Agent": USER_AGENT, "Referer": settings.get("referer", "")}
    if range_header:
        headers["Range"] = range_header
    response = _session().get(
        url, headers=headers, timeout=30, stream=True, allow_redirects=True
    )
    if not allow_url(response.url, settings, add=True):
        response.close()
        raise HlsError("重定向到了不允许的地址")
    return response
