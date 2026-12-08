"""内容站 + 下载中心：Flask 入口。"""

import copy
import hmac
import importlib
import importlib.util
import ipaddress
import os
import re
import sys
import threading
import time
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, render_template, request, stream_with_context

import catalog_cache
import catalog_index
import enrich
import hls
import library
import progress as progress_store
from auto import AutoDownloader
from batch import BatchDownloader
from library import LibraryError
from logs import log, read_file as read_log_file, entries as log_entries, clear as clear_logs
from settings import DATA_DIR, MEDIA_ROOT, is_authorized, store
from tasks import DownloadManager

APP_VERSION = "2.7.0"
MAX_PLAYLIST_BYTES = 8 * 1024 * 1024

# 筛选模式的扫描参数：源站是远端分页，本地要先扫若干页才能筛。
FILTER_SCAN_PAGES = 5        # 默认扫描页数
FILTER_SCAN_MAX = 20         # 单次最多扫描页数
COVER_MAX_AGE = 604800       # 封面浏览器缓存 7 天（服务端缓存键已去签名，内容基本不变）
DOWNLOAD_STATES = ("all", "downloaded", "partial", "undownloaded")

app = Flask(__name__, static_folder="static", template_folder="templates")
app.json.ensure_ascii = False

_source_lock = threading.Lock()
_module_cache = {}

# 镜像里的源码副本。/app/sources 常被宿主机的 ./sources 挂载覆盖，
# 新机器建的是空目录，这时回退到这里，不至于整个站点打不开。
BUILTIN_SOURCES = os.environ.get("BUILTIN_SOURCES_DIR") or "/app/sources.builtin"


def _builtin_file(name):
    leaf = str(name).rsplit(".", 1)[-1]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", leaf):
        return None
    candidate = os.path.join(BUILTIN_SOURCES, leaf + ".py")
    return candidate if os.path.isfile(candidate) else None


def _load_module(name):
    """按文件 mtime 热加载，改 sources/custom_source.py 不用重启容器。"""
    with _source_lock:
        try:
            spec = importlib.util.find_spec(name)
            origin = spec.origin if spec and spec.origin else None
        except (ImportError, ValueError):
            # 父包都不存在（挂载的是空目录）时 find_spec 会直接抛异常
            origin = None
        fallback = origin is None
        if fallback:
            origin = _builtin_file(name)
        if not origin:
            raise ImportError("找不到源码模块：%s（/app/sources 是空的，镜像内置副本也没有）" % name)
        mtime = os.path.getmtime(origin)
        cached = _module_cache.get(name)
        if cached and cached[0] == mtime:
            return cached[1]
        if fallback:
            file_spec = importlib.util.spec_from_file_location(name, origin)
            module = importlib.util.module_from_spec(file_spec)
            sys.modules[name] = module
            file_spec.loader.exec_module(module)
        elif name in sys.modules:
            module = importlib.reload(sys.modules[name])
        else:
            module = importlib.import_module(name)
        _module_cache[name] = (mtime, module)
        return module


_source_thread = threading.local()
_source_generation = 0


def _source_fingerprint(settings):
    return (
        _source_generation,
        settings.get("source_module", ""),
        settings.get("base_url", ""),
        settings.get("referer", ""),
        settings.get("cover_key", ""),
    )


def source_for(settings):
    """按线程复用 Source 实例。

    源适配器内部持有 requests.Session：每次请求都新建实例意味着重新做 DNS 解析
    和 TLS 握手，在 NAS 这种 DNS 偏慢的环境里单请求能多出好几秒。按线程复用
    既避开跨线程共享，又保住连接池。
    """
    fingerprint = _source_fingerprint(settings)
    cached = getattr(_source_thread, "entry", None)
    if cached and cached[0] == fingerprint:
        return cached[1]
    module = _load_module(settings["source_module"])
    instance = module.Source(settings)
    _source_thread.entry = (fingerprint, instance)
    return instance


def clear_source_cache():
    global _source_generation
    _source_generation += 1
    with _source_lock:
        _module_cache.clear()
    catalog_cache.clear()
    catalog_index.clear()


manager = DownloadManager(store, source_for, threads=2)
# 全量下载：只负责「扫目录 + 入队」，下载仍走上面这条队列
batch_job = BatchDownloader(store, source_for, manager)
catalog_cache.init(source_for)
catalog_index.init(source_for)
catalog_index.set_settings_provider(store.get)
# 自动追更：定时扫源站前 N 页，新作品/新集自动入队（开关在页面 autoBar）
auto_job = AutoDownloader(store, source_for, manager, batch_job)
log.info("hghub-studio %s 启动：数据目录 %s，媒体根目录 %s，源码 %s",
         APP_VERSION, DATA_DIR, MEDIA_ROOT, store.get().get("source_module"))


def public_settings(settings):
    data = dict(settings)
    data.pop("cover_key", None)
    data.pop("cover_iv", None)
    data["authorized"] = is_authorized(settings)
    data["media_root"] = str(MEDIA_ROOT)
    data["version"] = APP_VERSION
    return data


def _json_error(message, status=400, code=None):
    return jsonify({"error": message, "code": code}), status


def _private_host(host):
    """判断主机名是否指向内网/环回/保留地址。"""
    name = str(host or "").strip().lower().rstrip(".")
    if not name:
        return True
    if name in ("localhost", "localhost.localdomain") or name.endswith(
        (".localhost", ".local", ".internal", ".lan", ".home")
    ):
        return True
    try:
        address = ipaddress.ip_address(name)
    except ValueError:
        # 不带点号的裸主机名（nas、router 之类）只可能在内网解析
        return "." not in name
    return (
        address.is_private or address.is_loopback or address.is_link_local
        or address.is_reserved or address.is_multicast or address.is_unspecified
    )


def _host_of(url):
    try:
        parsed = urlparse(str(url or ""))
        if parsed.scheme in ("http", "https") and parsed.hostname:
            return parsed.hostname.lower()
    except ValueError:
        pass
    return None


def _registered_domain(host):
    """粗略取注册域：pic.qnlycc.cn → qnlycc.cn，处理 com.cn / co.uk 这类二级后缀。"""
    parts = [part for part in str(host or "").lower().split(".") if part]
    if len(parts) <= 2:
        return ".".join(parts)
    if len(parts) >= 3 and parts[-2] in ("com", "net", "org", "gov", "edu", "co") \
            and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


# 源站亲口返回过的封面域名。图床会换 CDN 域名（pic./img./cdn. 轮着来），
# 写死在 cover_hosts 里迟早失效，表现就是整片封面 404 刷不出来。
# 这里登记列表接口实际给出的域名：既跟得上变化，又不会放开任意第三方地址
# ——从没在源站数据里出现过的域名（比如被诱导请求的 evil.example）仍然拒绝。
_seen_cover_hosts = set()
_seen_cover_lock = threading.Lock()


def remember_cover_hosts(items):
    """把一批作品里出现的封面/头像域名记进白名单。"""
    found = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        holders = [item.get("cover")]
        author = item.get("author")
        if isinstance(author, dict):
            holders.append(author.get("avatar"))
        for holder in holders:
            if isinstance(holder, dict):
                host = _host_of(holder.get("raw")) or _host_of(holder.get("url"))
                if host:
                    found.add(host)
    if found:
        with _seen_cover_lock:
            _seen_cover_hosts.update(found)


def _cover_allowed(url, settings):
    """封面代理白名单。

    放行条件（任一成立）：
      1. 精确命中 cover_hosts 或源站 base_url 的域名；
      2. 与白名单域名同注册域（源站把 pic. 换成 img. 不用改配置）；
      3. 源站列表/详情接口亲口返回过的封面域名；
      4. ALLOW_PRIVATE_HOSTS=1 且目标是内网地址（本地测试 / 内网图床）。

    其余一律 404，保持对任意第三方地址的拦截。
    """
    host = _host_of(url)
    if not host:
        return False
    allowed = {str(item).lower() for item in settings.get("cover_hosts", [])}
    base_host = urlparse(settings.get("base_url", "")).hostname
    if base_host:
        allowed.add(base_host.lower())
    if host in allowed:
        return True
    domain = _registered_domain(host)
    if domain and any(_registered_domain(item) == domain for item in allowed):
        return True
    with _seen_cover_lock:
        if host in _seen_cover_hosts:
            return True
    if os.environ.get("ALLOW_PRIVATE_HOSTS") == "1" and _private_host(host):
        return True
    return False


@app.before_request
def basic_auth():
    # 容器健康检查不带凭据，必须放行
    if request.path == "/healthz":
        return None
    user = os.environ.get("WEB_USER")
    password = os.environ.get("WEB_PASS")
    if not user or not password:
        return None
    auth = request.authorization
    # 恒时比较，避免按字符计时猜解凭据
    if auth and hmac.compare_digest((auth.username or "").encode("utf-8"), user.encode("utf-8")) \
            and hmac.compare_digest((auth.password or "").encode("utf-8"), password.encode("utf-8")):
        return None
    return Response(
        "需要登录", 401, {"WWW-Authenticate": 'Basic realm="hghub-studio"'}
    )


@app.get("/")
def index():
    return render_template("index.html", version=APP_VERSION)


@app.get("/healthz")
def healthz():
    return "ok"


@app.after_request
def no_cache_html(response):
    # 页面里的静态资源带 ?v=版本号，HTML 本身别缓存，免得改了前端看不到
    if response.mimetype == "text/html":
        response.headers["Cache-Control"] = "no-store, must-revalidate"
        response.headers["Pragma"] = "no-cache"
    return response


@app.get("/api/bootstrap")
def bootstrap():
    settings = store.get()
    return jsonify({
        "settings": public_settings(settings),
        "categories": settings["categories"],
    })


@app.get("/api/catalog")
def catalog():
    settings = store.get()
    page = max(1, request.args.get("page", 1, type=int))
    size = min(96, max(1, request.args.get("size", 24, type=int)))
    category = request.args.get("category", "all")
    query = (request.args.get("q") or "").strip() or None
    sort = (request.args.get("sort") or "").strip() or None

    tags = {
        tag.strip() for tag in (request.args.get("tag") or "").split(",")
        if tag.strip()
    }
    state = (request.args.get("state") or "all").strip().lower()
    if state not in DOWNLOAD_STATES:
        state = "all"
    scan_pages = request.args.get("scan", FILTER_SCAN_PAGES, type=int)
    scan_pages = min(FILTER_SCAN_MAX, max(1, scan_pages))

    # 「未下载优先」开启时，所有页统一走扫描视图再稳定排序，
    # 避免第 1 页按源站顺序、后面页按下载状态排序的分页语义不一致。
    sorted_first = bool(settings.get("undownloaded_first"))

    if not tags and state == "all" and not sorted_first:
        t0 = time.time()
        try:
            data, from_snapshot = catalog_cache.catalog_page(
                settings, page, size, category, query, sort
            )
        except Exception as exc:  # noqa: BLE001
            log.error("目录读取失败（第 %s 页 / 分类 %s）：%s", page, category, str(exc)[:300])
            return _json_error(str(exc), 502, "UPSTREAM")
        t1 = time.time()
        data = dict(data)
        data["stale"] = from_snapshot
        items = data.get("items") or []
        enrich.enrich_many(settings, items)
        remember_cover_hosts(items)
        response = jsonify(data)
        if request.args.get("debug") == "1":
            response.headers["X-Timing"] = "fetch=%.3f enrich=%.3f total=%.3f" % (
                t1 - t0, time.time() - t1, time.time() - t0
            )
        return response

    try:
        result = catalog_cache.filtered_catalog(
            settings, page, size, category, query, sort, tags, state, scan_pages,
            sort_undownloaded=sorted_first,
        )
    except Exception as exc:  # noqa: BLE001
        log.error("筛选目录失败（tag=%s state=%s）：%s", ",".join(sorted(tags)), state, str(exc)[:300])
        return _json_error(str(exc), 502, "UPSTREAM")
    remember_cover_hosts(result.get("items") or [])
    return jsonify(result)



@app.get("/api/catalog/index")
def catalog_index_status():
    """全站索引构建状态，前端用来显示进度并在完成后自动刷新。"""
    namespace = (request.args.get("category") or "all").strip() or "all"
    return jsonify(catalog_index.status(namespace))


@app.post("/api/catalog/index/build")
def catalog_index_build():
    """手动重建全站索引。force=True 时忽略 30 分钟新鲜度强制重扫。"""
    payload = request.get_json(silent=True) or {}
    namespace = str(payload.get("category") or "all").strip() or "all"
    started = catalog_index.build(namespace, force=bool(payload.get("force")))
    log.info("手动%s全站索引：%s", "重建" if payload.get("force") else "刷新", namespace)
    return jsonify({"ok": True, "started": started, **catalog_index.status(namespace)})


@app.get("/api/media/<media_id>")
def media_detail(media_id):
    if not re.match(r"^\d+$", media_id):
        return _json_error("无效的作品 ID", 400, "INVALID")
    settings = store.get()
    try:
        detail = copy.deepcopy(catalog_cache.cached_detail(settings, media_id))
    except Exception as exc:  # noqa: BLE001
        log.error("详情读取失败 %s：%s", media_id, str(exc)[:300])
        return _json_error(str(exc), 502, "UPSTREAM")

    state, done = enrich.library_state(settings, media_id, detail.get("title") or "", full=True)
    episodes = detail.get("episodes") or []
    watched = progress_store.store.episodes(media_id)
    for episode in episodes:
        number = int(episode.get("episode") or 0)
        episode["downloaded"] = number in done
        entry = watched.get(number)
        episode["watched"] = bool(entry and entry.get("finished"))
        episode["position"] = round(float(entry["position"]), 1) if entry else 0
    state["total"] = len(episodes)
    state["complete"] = bool(episodes) and len(done) >= len(episodes)
    state["watching"] = state["watched"]
    detail["library"] = state
    remember_cover_hosts([detail])
    return jsonify(detail)


@app.get("/api/play/<media_id>/<int:episode>")
def play(media_id, episode):
    if not re.match(r"^\d+$", media_id) or episode <= 0:
        return _json_error("无效的作品或分集", 400, "INVALID")
    settings = store.get()
    try:
        info = source_for(settings).resolve_play(media_id, episode)
    except Exception as exc:  # noqa: BLE001
        log.error("播放地址解析失败 %s 第 %s 集：%s", media_id, episode, str(exc)[:300])
        return _json_error(str(exc), 502, "UPSTREAM")

    streams = info.get("streams") or []
    if not streams:
        return _json_error("没有可用的播放地址", 502, "UPSTREAM")
    preferred = settings.get("codec_prefer", "h264")
    streams.sort(key=lambda item: 0 if item.get("codec") == preferred else 1)
    chosen = streams[0]
    hls.remember(chosen["url"])
    lower = chosen["url"].split("?")[0].lower()
    return jsonify({
        "url": hls.proxy_url(chosen["url"]),
        "format": "hls" if lower.endswith((".m3u8", ".m3u")) else "mp4",
        "codec": chosen.get("codec"),
        "duration": info.get("duration"),
    })


@app.get("/api/cover")
def cover():
    url = request.args.get("u", "")
    settings = store.get()
    if not url or not _cover_allowed(url, settings):
        return Response("Not Found", 404)
    etag = 'W/"%s"' % library.cover_key(url)
    if request.headers.get("If-None-Match") == etag:
        return Response(status=304, headers={"ETag": etag, "Cache-Control": "public, max-age=%d" % COVER_MAX_AGE})
    try:
        data, ext = library.cover_cached(url, settings)
    except Exception as exc:  # noqa: BLE001
        # 源站慢或挂掉时不占着 worker 线程干等；给浏览器 60s 后再试
        log.warning("封面抓取失败：%s", str(exc)[:200])
        # mimetype 不给 text/plain 的话会被 after_request 当成 HTML 页面套上 no-store
        # 失败结果不能缓存：以前是 max-age=60，一次超时会让这张图整整一分钟都是空白，
        # 前端重试也拿不到新结果。改成 no-store，让下一次请求真的回源重抓。
        return Response("Cover Fetch Failed", 502, mimetype="text/plain",
                        headers={"Cache-Control": "no-store"})
    mime = {
        ".jpg": "image/jpeg", ".png": "image/png",
        ".webp": "image/webp", ".gif": "image/gif",
    }.get(ext, "application/octet-stream")
    return Response(data, mimetype=mime, headers={
        "Cache-Control": "public, max-age=%d" % COVER_MAX_AGE,
        "ETag": etag,
    })


@app.get("/api/hls")
def hls_proxy():
    url = request.args.get("u", "")
    settings = store.get()
    if not url:
        return Response("Bad Request", 400)
    try:
        upstream = hls.open_stream(url, settings, request.headers.get("Range"))
    except hls.HlsError as exc:
        return Response(str(exc), 403)
    except Exception:  # noqa: BLE001
        return Response("Upstream Error", 502)

    if hls.is_playlist(upstream, upstream.url):
        # 边下边截断：播放列表不该超过 8MB，不能先把整个响应读进内存再切
        chunks, received = [], 0
        try:
            for chunk in upstream.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                chunks.append(chunk)
                received += len(chunk)
                if received >= MAX_PLAYLIST_BYTES:
                    break
        finally:
            upstream.close()
        body = b"".join(chunks)[:MAX_PLAYLIST_BYTES]
        try:
            text = body.decode("utf-8")
            rewritten = hls.rewrite_playlist(text, upstream.url, settings)
        except Exception:  # noqa: BLE001
            return Response("Playlist Error", 502)
        return Response(rewritten, mimetype="application/vnd.apple.mpegurl", headers={
            "Cache-Control": "no-cache",
        })

    headers = {}
    for name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges"):
        value = upstream.headers.get(name)
        if value:
            headers[name] = value
    headers.setdefault("Content-Type", "video/mp2t")

    def generate():
        try:
            for chunk in upstream.iter_content(chunk_size=65536):
                if chunk:
                    yield chunk
        finally:
            upstream.close()

    return Response(
        stream_with_context(generate()),
        status=upstream.status_code,
        headers=headers,
        direct_passthrough=True,
    )


@app.post("/api/download")
def download():
    settings = store.get()
    payload = request.get_json(silent=True) or {}
    media_id = str(payload.get("media_id", "")).strip()
    if not re.match(r"^\d+$", media_id):
        return _json_error("无效的作品 ID", 400, "INVALID")
    try:
        detail = source_for(settings).get_detail(media_id)
    except Exception as exc:  # noqa: BLE001
        return _json_error(str(exc), 502, "UPSTREAM")

    all_episodes = [int(item["episode"]) for item in detail.get("episodes", [])]
    requested = payload.get("episodes", "all")
    if requested == "all":
        episodes = all_episodes
    else:
        if not isinstance(requested, list):
            return _json_error("episodes 必须是 all 或数组", 400, "INVALID")
        chosen = set()
        for value in requested:
            try:
                number = int(value)
            except (TypeError, ValueError):
                continue
            if number in all_episodes:
                chosen.add(number)
        episodes = sorted(chosen)
    if not episodes:
        return _json_error("没有可下载的分集", 400, "INVALID")

    limit = settings.get("fanout_limit", 100)
    trimmed = len(episodes) > limit
    episodes = episodes[:limit]
    force = bool(payload.get("force"))
    result = manager.enqueue(detail, episodes, settings, force=force)
    result.update({
        "count": len(result.get("task_ids") or []),
        "requested": len(episodes),
        "trimmed": trimmed,
        "skipped": result.get("skipped", 0),
    })
    return jsonify(result)


@app.get("/api/tasks")
def tasks():
    return jsonify(manager.list_tasks(request.args.get("limit", 80, type=int)))


@app.post("/api/tasks/<int:task_id>/cancel")
def cancel_task(task_id):
    return jsonify({"ok": manager.cancel(task_id)})


@app.post("/api/tasks/clear")
def clear_tasks():
    if batch_job.is_active():
        return _json_error("全量下载还在进行，跑完再清理已完成任务", 409, "BUSY")
    manager.clear_finished()
    return jsonify({"ok": True})


@app.post("/api/tasks/retry")
def retry_tasks():
    """重下失败的资源：可以不传 ids 表示全部失败任务。"""
    payload = request.get_json(silent=True) or {}
    ids = payload.get("ids")
    if ids is not None and not isinstance(ids, list):
        return _json_error("ids 必须是数组", 400, "BAD_REQUEST")
    count = manager.retry_failed(ids or None)
    return jsonify({"ok": True, "count": count})


@app.post("/api/tasks/pause")
def pause_tasks():
    payload = request.get_json(silent=True) or {}
    paused = manager.set_paused(payload.get("paused", True))
    return jsonify({"ok": True, "paused": paused})


# ------------------------------------------------------------- 全量下载
@app.get("/api/batch")
def batch_status():
    return jsonify(batch_job.status())


@app.post("/api/batch/start")
def batch_start():
    return jsonify(batch_job.start())


@app.post("/api/batch/pause")
def batch_pause():
    payload = request.get_json(silent=True) or {}
    return jsonify(batch_job.pause(payload.get("paused", True)))


# ------------------------------------------------------------- 自动追更
@app.get("/api/auto")
def auto_status():
    return jsonify(auto_job.status())


@app.post("/api/auto/toggle")
def auto_toggle():
    payload = request.get_json(silent=True) or {}
    return jsonify(auto_job.toggle(payload.get("enabled", False)))


@app.post("/api/auto/scan")
def auto_scan():
    payload = request.get_json(silent=True) or {}
    return jsonify(auto_job.request_scan(reset=bool(payload.get("reset"))))


# ------------------------------------------------------------- 观看进度
@app.post("/api/progress")
def save_progress():
    payload = request.get_json(silent=True) or {}
    media_id = str(payload.get("media_id", "")).strip()
    if not re.match(r"^\d+$", media_id):
        return _json_error("无效的作品 ID", 400, "INVALID")
    try:
        episode = int(payload.get("episode") or 0)
        position = float(payload.get("position") or 0)
        duration = float(payload.get("duration") or 0)
    except (TypeError, ValueError):
        return _json_error("进度参数不合法", 400, "INVALID")
    if episode <= 0:
        return _json_error("无效的分集", 400, "INVALID")
    saved = progress_store.store.report(media_id, episode, position, duration)
    return jsonify({"ok": True, **(saved or {})})


@app.get("/api/progress")
def list_progress():
    ids = (request.args.get("ids") or "").strip()
    media_ids = [item for item in ids.split(",") if item] if ids else None
    return jsonify({"items": progress_store.store.latest_map(media_ids)})


@app.post("/api/library/status")
def library_status():
    """批量查「已下载 / 已看到第几集」，下载完成后前端刷新标记用。"""
    payload = request.get_json(silent=True) or {}
    items = payload.get("items") or []
    if not isinstance(items, list):
        return _json_error("items 必须是数组", 400, "INVALID")
    settings = store.get()
    result = {}
    for item in items[:60]:
        if not isinstance(item, dict):
            continue
        media_id = str(item.get("id") or "").strip()
        title = str(item.get("title") or "")
        if not media_id:
            continue
        try:
            state, done = enrich.library_state(settings, media_id, title, full=True)
        except Exception:  # noqa: BLE001
            state, done = {"downloaded": 0, "watched": 0, "complete": False}, set()
        total = int(item.get("total") or 0) or len(done)
        state["total"] = total
        state["complete"] = bool(done) and total > 0 and len(done) >= total
        result[media_id] = state
    return jsonify({"items": result})


# ----------------------------------------------------------------- 日志
@app.get("/api/logs")
def api_logs():
    limit = request.args.get("limit", 300, type=int)
    level = request.args.get("level")
    return jsonify({"items": log_entries(limit, level), "version": APP_VERSION})


@app.get("/api/logs/file")
def api_log_file():
    text = read_log_file()
    if not text:
        return Response("暂无日志文件", 404, mimetype="text/plain")
    return Response(text, mimetype="text/plain", headers={
        "Content-Disposition": 'attachment; filename="hghub-studio.log"',
        "Cache-Control": "no-store",
    })


@app.post("/api/logs/clear")
def api_logs_clear():
    clear_logs()
    log.info("页面清空了日志视图（文件日志保留）")
    return jsonify({"ok": True})


@app.get("/api/settings")
def get_settings():
    return jsonify(public_settings(store.get()))


@app.post("/api/settings")
def save_settings():
    payload = request.get_json(silent=True) or {}
    allowed = {
        "base_url", "referer", "source_module", "authorization_reference",
        "terms_accepted", "terms_accepted_at",
        "library_subdir", "workers", "delay_seconds", "codec_prefer",
        "categories", "fanout_limit",
        "auto_download", "auto_interval_minutes", "auto_scan_pages", "auto_max_per_scan",
        "undownloaded_first",
    }
    patch = {key: value for key, value in payload.items() if key in allowed}
    try:
        saved = store.save(patch)
    except (ValueError, OSError) as exc:
        return _json_error(str(exc), 400, "INVALID")
    clear_source_cache()
    log.info("设置已更新：%s", ", ".join(sorted(patch.keys())) or "无改动")
    return jsonify(public_settings(saved))


@app.get("/api/dirs")
def dirs():
    settings = store.get()
    path = request.args.get("path", "")
    try:
        return jsonify(library.list_media_dirs(settings, path))
    except LibraryError as exc:
        return _json_error(str(exc), 400, "INVALID")


@app.post("/api/dirs")
def make_dir():
    payload = request.get_json(silent=True) or {}
    path = str(payload.get("path", "")).strip()
    name = str(payload.get("name", "")).strip()
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        return _json_error("目录名不合法", 400, "INVALID")
    try:
        target = library.make_media_dir(os.path.join(path, name) if path else name)
    except LibraryError as exc:
        return _json_error(str(exc), 400, "INVALID")
    return jsonify({"ok": True, "path": str(target)})


@app.errorhandler(404)
def not_found(_):
    if request.path.startswith("/api/"):
        return _json_error("接口不存在", 404, "NOT_FOUND")
    return render_template("index.html", version=APP_VERSION), 404


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "8080")), threaded=True)
