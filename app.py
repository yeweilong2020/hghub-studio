"""内容站 + 下载中心：Flask 入口。"""

import copy
import importlib
import importlib.util
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, render_template, request, stream_with_context

import hls
import library
import progress as progress_store
from batch import BatchDownloader
from library import LibraryError
from logs import log, read_file as read_log_file, entries as log_entries, clear as clear_logs
from settings import DATA_DIR, MEDIA_ROOT, is_authorized, store
from tasks import DownloadManager

APP_VERSION = "2.5.0"
MAX_PLAYLIST_BYTES = 8 * 1024 * 1024

# 筛选模式的扫描参数：源站是远端分页，本地要先扫若干页才能筛。
FILTER_SCAN_PAGES = 5        # 默认扫描页数
FILTER_SCAN_MAX = 20         # 单次最多扫描页数
SCAN_CONCURRENCY = 4         # 筛选扫页的并发数
PAGE_CACHE_TTL = 180         # 源站分页缓存秒数，来回切筛选不重复请求
PAGE_CACHE_MAX = 240         # 缓存条目上限
DETAIL_CACHE_TTL = 300       # 作品详情缓存：点卡片不再实时打源站
DETAIL_CACHE_MAX = 200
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
    with _page_cache_lock:
        _page_cache.clear()
    with _detail_cache_lock:
        _detail_cache.clear()


manager = DownloadManager(store, source_for, threads=2)
# 全量下载：只负责「扫目录 + 入队」，下载仍走上面这条队列
batch_job = BatchDownloader(store, source_for, manager)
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


def _library_state(settings, media_id, title, full=False):
    """盘上已下载的分集 + 观看进度，用来在页面上打「已下载 / 已观看」标记。"""
    try:
        done = library.downloaded_episodes(settings, media_id, title)
    except Exception:  # noqa: BLE001
        done = set()
    watched = progress_store.store.latest(media_id)
    state = {
        "downloaded": len(done),
        "complete": bool(done),
        "watched": int(watched["episode"]) if watched else 0,
        "watched_position": round(float(watched["position"]), 1) if watched else 0,
    }
    if full:
        state["episodes"] = sorted(done)
    return state, done


def _enrich_safe(settings, item):
    try:
        _enrich(settings, item)
    except Exception:  # noqa: BLE001
        item["library"] = {"downloaded": 0, "watched": 0, "total": 0, "complete": False}
    return item


ENRICH_WORKERS = 8


def _enrich_many(settings, items):
    """并发补「已下载/已看」状态。

    媒体根目录是云盘挂载时单个作品的扫描要几百毫秒，24 个串行就是十几秒。
    并发后首屏大约一个扫描的时间；命中 TTL 缓存时这一步几乎不耗时。
    """
    items = list(items or [])
    if not items:
        return items
    if len(items) == 1:
        _enrich_safe(settings, items[0])
        return items
    with ThreadPoolExecutor(max_workers=min(ENRICH_WORKERS, len(items))) as pool:
        list(pool.map(lambda item: _enrich_safe(settings, item), items))
    return items


def _enrich(settings, item):
    if not isinstance(item, dict):
        return item
    media_id = str(item.get("id") or "")
    if not media_id:
        return item
    title = item.get("title") or ""
    total = int(item.get("episode_count") or 0)
    state, done = _library_state(settings, media_id, title)
    state["total"] = total or len(done)
    state["complete"] = bool(done) and (total > 0 and len(done) >= total)
    item["library"] = state
    return item


def _cover_allowed(url, settings):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    allowed = {str(item).lower() for item in settings.get("cover_hosts", [])}
    base_host = urlparse(settings.get("base_url", "")).hostname
    if base_host:
        allowed.add(base_host.lower())
    return host in allowed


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
    if auth and auth.username == user and auth.password == password:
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


_page_cache = {}
_page_cache_lock = threading.Lock()

_detail_cache = {}
_detail_cache_lock = threading.Lock()


def _cached_detail(settings, media_id):
    """作品详情的短时缓存。分集列表基本不变，但每次点卡片都打源站会明显卡手。"""
    key = (settings.get("base_url", ""), settings.get("source_module", ""), str(media_id))
    now = time.time()
    with _detail_cache_lock:
        hit = _detail_cache.get(key)
        if hit and now - hit[0] < DETAIL_CACHE_TTL:
            return hit[1]
    detail = source_for(settings).get_detail(media_id)
    with _detail_cache_lock:
        if len(_detail_cache) > DETAIL_CACHE_MAX:
            _detail_cache.clear()
        _detail_cache[key] = (now, detail)
    return detail


def _cached_page(settings, page, size, category, query, sort):
    """源站分页的短时缓存：来回切标签/下载状态时不必重复打源站。"""
    key = (
        settings.get("base_url", ""), settings.get("source_module", ""),
        page, size, category, query or "", sort or "",
    )
    now = time.time()
    with _page_cache_lock:
        hit = _page_cache.get(key)
        if hit and now - hit[0] < PAGE_CACHE_TTL:
            return hit[1]
    data = source_for(settings).list_items(
        page=page, size=size, category=category, query=query, sort=sort
    )
    with _page_cache_lock:
        if len(_page_cache) > PAGE_CACHE_MAX:
            _page_cache.clear()
        _page_cache[key] = (now, data)
    return data


# ---------------------------------------------------------------- 目录快照
# 源站在高峰期一次列表请求可能要几秒。干等着转圈是最难受的体验，
# 所以把「最近一次成功的列表结果」落盘，下次同参数请求先秒回快照，
# 同时在后台刷新。封面缓存键已去掉签名参数，旧快照里的封面地址照样能命中本地图。
SNAPSHOT_FILE = DATA_DIR / "cache" / "catalog_snapshot.json"
SNAPSHOT_TTL = 900        # 快照 15 分钟内可先给用户看
SNAPSHOT_MAX = 40         # 最多保留多少种查询组合
SNAPSHOT_FLUSH = 3.0      # 落盘节流

_snapshot = {}
_snapshot_lock = threading.Lock()
_snapshot_refreshing = set()
_snapshot_loaded = False
_snapshot_dirty_at = 0.0


def _snapshot_key(settings, page, size, category, query, sort):
    return "|".join([
        str(settings.get("base_url", "")), str(settings.get("source_module", "")),
        str(page), str(size), str(category), str(query or ""), str(sort or ""),
    ])


def _load_snapshot():
    global _snapshot_loaded
    if _snapshot_loaded:
        return
    with _snapshot_lock:
        if _snapshot_loaded:
            return
        try:
            raw = json.loads(SNAPSHOT_FILE.read_text("utf-8"))
            if isinstance(raw, dict):
                for key, value in raw.items():
                    if isinstance(value, (list, tuple)) and len(value) == 2:
                        _snapshot[key] = (float(value[0]), value[1])
        except (OSError, ValueError):
            pass
        _snapshot_loaded = True


def _flush_snapshot(force=False):
    global _snapshot_dirty_at
    now = time.time()
    if not force and now - _snapshot_dirty_at < SNAPSHOT_FLUSH:
        return
    _snapshot_dirty_at = now
    with _snapshot_lock:
        payload = dict(_snapshot)
    try:
        SNAPSHOT_FILE.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT_FILE.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
    except OSError:
        pass


def _store_snapshot(key, data):
    global _snapshot_dirty_at
    with _snapshot_lock:
        if len(_snapshot) >= SNAPSHOT_MAX and key not in _snapshot:
            oldest = min(_snapshot.items(), key=lambda kv: kv[1][0])[0]
            _snapshot.pop(oldest, None)
        _snapshot[key] = (time.time(), data)
    _snapshot_dirty_at = 0.0  # 下一轮允许立刻落盘
    _flush_snapshot()


def _refresh_catalog_later(settings, key, page, size, category, query, sort):
    """后台刷新快照。同一个查询只允许一个刷新线程，避免用户狂点时打爆源站。"""
    with _snapshot_lock:
        if key in _snapshot_refreshing:
            return
        _snapshot_refreshing.add(key)

    def work():
        try:
            data = source_for(settings).list_items(
                page=page, size=size, category=category, query=query, sort=sort
            )
            _store_snapshot(key, data)
            with _page_cache_lock:
                _page_cache[(settings.get("base_url", ""), settings.get("source_module", ""),
                             page, size, category, query or "", sort or "")] = (time.time(), data)
        except Exception as exc:  # noqa: BLE001
            log.warning("后台刷新目录失败 %s：%s", key, str(exc)[:200])
        finally:
            with _snapshot_lock:
                _snapshot_refreshing.discard(key)

    threading.Thread(target=work, name="catalog-refresh", daemon=True).start()


def _catalog_page(settings, page, size, category, query, sort):
    """无筛选时的列表：内存缓存 → 磁盘快照（同时后台刷新）→ 同步请求源站。

    返回值第二项表示是否来自快照（前端可据此决定是否静默更新）。
    """
    _load_snapshot()
    key = _snapshot_key(settings, page, size, category, query, sort)
    now = time.time()

    hit = _page_cache.get(
        (settings.get("base_url", ""), settings.get("source_module", ""),
         page, size, category, query or "", sort or "")
    )
    if hit and now - hit[0] < PAGE_CACHE_TTL:
        return hit[1], False

    with _snapshot_lock:
        snap = _snapshot.get(key)
    if snap and now - snap[0] < SNAPSHOT_TTL:
        _refresh_catalog_later(settings, key, page, size, category, query, sort)
        # 快照里的 items 会被 _enrich 改写，复制一份免得把库状态写回快照
        return copy.deepcopy(snap[1]), True

    data = _cached_page(settings, page, size, category, query, sort)
    _store_snapshot(key, data)
    return data, False


def _match_state(item, state):
    """已下载 = 全部集数都在盘上；部分 = 下了一部分；未下载 = 一集都没有。"""
    if state == "all":
        return True
    lib = item.get("library") or {}
    done = int(lib.get("downloaded") or 0)
    total = int(lib.get("total") or item.get("episode_count") or 0)
    if state == "undownloaded":
        return done == 0
    if state == "partial":
        return done > 0 and (total <= 0 or done < total)
    if state == "downloaded":
        return done > 0 and (total <= 0 or done >= total)
    return True


def _match_tags(item, wanted):
    if not wanted:
        return True
    tags = {str(tag).strip() for tag in (item.get("tags") or [])}
    return wanted.issubset(tags)


def _tag_histogram(items, limit=24):
    counts = {}
    for item in items:
        for tag in item.get("tags") or []:
            tag = str(tag).strip()
            if tag:
                counts[tag] = counts.get(tag, 0) + 1
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return [{"tag": tag, "count": count} for tag, count in ordered[:limit]]


def _fetch_batches(settings, indexes, size, category, query, sort):
    """并发取若干页源站数据。筛选要扫 5 页，串行请求是「点了没反应」的主因之一。"""
    def one(index):
        try:
            return index, _cached_page(settings, index, size, category, query, sort), None
        except Exception as exc:  # noqa: BLE001
            return index, None, exc

    with ThreadPoolExecutor(max_workers=max(1, len(indexes))) as pool:
        return {index: (data, exc) for index, data, exc in pool.map(one, indexes)}


def _filtered_catalog(settings, page, size, category, query, sort, tags, state, scan_pages):
    """先扫源站 N 页 → 补库状态 → 按标签/下载状态过滤 → 再按页切片。

    扫页按 SCAN_CONCURRENCY 一批并发，源站慢时也能把筛选压到一两秒内；
    途中某一页失败就停在那里，用已扫到的数据出结果，不整体报错。
    """
    scanned, upstream_pages, upstream_total = [], 0, 0
    index = 1
    while index <= scan_pages:
        batch_indexes = list(range(index, min(scan_pages, index + SCAN_CONCURRENCY - 1) + 1))
        results = _fetch_batches(settings, batch_indexes, size, category, query, sort)
        stop = False
        for position in batch_indexes:
            data, error = results.get(position, (None, None))
            if error is not None:
                log.warning("筛选扫描第 %s 页失败，用已扫到的结果：%s", position, str(error)[:200])
                stop = True
                break
            batch = data.get("items") or []
            upstream_pages = int(data.get("pages") or upstream_pages or 0)
            upstream_total = int(data.get("total") or upstream_total or 0)
            _enrich_many(settings, batch)
            scanned.extend(batch)
            if not batch or position >= upstream_pages:
                stop = True
                break
        if stop:
            break
        index = batch_indexes[-1] + 1

    by_state = [item for item in scanned if _match_state(item, state)]
    matched = [item for item in by_state if _match_tags(item, tags)]

    total = len(matched)
    pages = max(1, -(-total // size)) if total else 0
    start = max(0, (page - 1) * size)
    return {
        "items": matched[start:start + size],
        "page": page,
        "pages": pages,
        "total": total,
        "filtered": True,
        "scanned": len(scanned),
        "scan_pages": scan_pages,
        "upstream_pages": upstream_pages,
        "upstream_total": upstream_total,
        "exhausted": upstream_pages > 0 and scan_pages >= upstream_pages,
        "tags": _tag_histogram(by_state),
        "state": state,
    }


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

    if not tags and state == "all":
        t0 = time.time()
        try:
            data, from_snapshot = _catalog_page(
                settings, page, size, category, query, sort
            )
        except Exception as exc:  # noqa: BLE001
            log.error("目录读取失败（第 %s 页 / 分类 %s）：%s", page, category, str(exc)[:300])
            return _json_error(str(exc), 502, "UPSTREAM")
        t1 = time.time()
        data = dict(data)
        data["stale"] = from_snapshot
        _enrich_many(settings, data.get("items") or [])
        response = jsonify(data)
        if request.args.get("debug") == "1":
            response.headers["X-Timing"] = "fetch=%.3f enrich=%.3f total=%.3f" % (
                t1 - t0, time.time() - t1, time.time() - t0
            )
        return response

    try:
        return jsonify(_filtered_catalog(
            settings, page, size, category, query, sort, tags, state, scan_pages
        ))
    except Exception as exc:  # noqa: BLE001
        log.error("筛选目录失败（tag=%s state=%s）：%s", ",".join(sorted(tags)), state, str(exc)[:300])
        return _json_error(str(exc), 502, "UPSTREAM")



@app.get("/api/media/<media_id>")
def media_detail(media_id):
    if not re.match(r"^\d+$", media_id):
        return _json_error("无效的作品 ID", 400, "INVALID")
    settings = store.get()
    try:
        detail = copy.deepcopy(_cached_detail(settings, media_id))
    except Exception as exc:  # noqa: BLE001
        log.error("详情读取失败 %s：%s", media_id, str(exc)[:300])
        return _json_error(str(exc), 502, "UPSTREAM")

    state, done = _library_state(settings, media_id, detail.get("title") or "", full=True)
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
        return Response("Cover Fetch Failed", 502, mimetype="text/plain",
                        headers={"Cache-Control": "public, max-age=60"})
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
        body = upstream.content[:MAX_PLAYLIST_BYTES]
        upstream.close()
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
            state, done = _library_state(settings, media_id, title, full=True)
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
