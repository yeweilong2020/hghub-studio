"""目录三级缓存与筛选扫描：内存缓存 → 磁盘快照 → 源站请求。

从 app.py 拆出。源适配器工厂由 app 启动时通过 init() 注入，
本模块不 import app，避免循环依赖。
"""

import copy
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import catalog_index
import enrich
from logs import log
from settings import DATA_DIR

PAGE_CACHE_TTL = 180         # 源站分页缓存秒数，来回切筛选不重复请求
PAGE_CACHE_MAX = 240         # 缓存条目上限
DETAIL_CACHE_TTL = 300       # 作品详情缓存：点卡片不再实时打源站
DETAIL_CACHE_MAX = 200
SCAN_CONCURRENCY = 4         # 筛选扫页的并发数

# ---------------------------------------------------------------- 目录快照
# 源站在高峰期一次列表请求可能要几秒。干等着转圈是最难受的体验，
# 所以把「最近一次成功的列表结果」落盘，下次同参数请求先秒回快照，
# 同时在后台刷新。封面缓存键已去掉签名参数，旧快照里的封面地址照样能命中本地图。
SNAPSHOT_FILE = DATA_DIR / "cache" / "catalog_snapshot.json"
SNAPSHOT_TTL = 900        # 快照 15 分钟内可先给用户看
SNAPSHOT_MAX = 40         # 最多保留多少种查询组合
SNAPSHOT_FLUSH = 3.0      # 落盘节流

_source_for = None


def init(source_for):
    global _source_for
    _source_for = source_for


_page_cache = {}
_page_cache_lock = threading.Lock()

_detail_cache = {}
_detail_cache_lock = threading.Lock()

_snapshot = {}
_snapshot_lock = threading.Lock()
_snapshot_refreshing = set()
_snapshot_loaded = False
_snapshot_dirty_at = 0.0


def clear():
    with _page_cache_lock:
        _page_cache.clear()
    with _detail_cache_lock:
        _detail_cache.clear()


def _page_key(settings, page, size, category, query, sort):
    return (
        settings.get("base_url", ""), settings.get("source_module", ""),
        page, size, category, query or "", sort or "",
    )


def cached_detail(settings, media_id):
    """作品详情的短时缓存。分集列表基本不变，但每次点卡片都打源站会明显卡手。"""
    key = (settings.get("base_url", ""), settings.get("source_module", ""), str(media_id))
    now = time.time()
    with _detail_cache_lock:
        hit = _detail_cache.get(key)
        if hit and now - hit[0] < DETAIL_CACHE_TTL:
            return hit[1]
    detail = _source_for(settings).get_detail(media_id)
    with _detail_cache_lock:
        if len(_detail_cache) > DETAIL_CACHE_MAX:
            _detail_cache.clear()
        _detail_cache[key] = (now, detail)
    return detail


def cached_page(settings, page, size, category, query, sort):
    """源站分页的短时缓存：来回切标签/下载状态时不必重复打源站。"""
    key = _page_key(settings, page, size, category, query, sort)
    now = time.time()
    with _page_cache_lock:
        hit = _page_cache.get(key)
        if hit and now - hit[0] < PAGE_CACHE_TTL:
            return hit[1]
    data = _source_for(settings).list_items(
        page=page, size=size, category=category, query=query, sort=sort
    )
    with _page_cache_lock:
        if len(_page_cache) > PAGE_CACHE_MAX:
            _page_cache.clear()
        _page_cache[key] = (now, data)
    return data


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
            data = _source_for(settings).list_items(
                page=page, size=size, category=category, query=query, sort=sort
            )
            _store_snapshot(key, data)
            with _page_cache_lock:
                _page_cache[_page_key(settings, page, size, category, query, sort)] = (time.time(), data)
        except Exception as exc:  # noqa: BLE001
            log.warning("后台刷新目录失败 %s：%s", key, str(exc)[:200])
        finally:
            with _snapshot_lock:
                _snapshot_refreshing.discard(key)

    threading.Thread(target=work, name="catalog-refresh", daemon=True).start()


def catalog_page(settings, page, size, category, query, sort):
    """无筛选时的列表：内存缓存 → 磁盘快照（同时后台刷新）→ 同步请求源站。

    返回值第二项表示是否来自快照（前端可据此决定是否静默更新）。
    """
    _load_snapshot()
    key = _snapshot_key(settings, page, size, category, query, sort)
    now = time.time()

    with _page_cache_lock:
        hit = _page_cache.get(_page_key(settings, page, size, category, query, sort))
    if hit and now - hit[0] < PAGE_CACHE_TTL:
        return hit[1], False

    with _snapshot_lock:
        snap = _snapshot.get(key)
    if snap and now - snap[0] < SNAPSHOT_TTL:
        _refresh_catalog_later(settings, key, page, size, category, query, sort)
        # 快照里的 items 会被 enrich 改写，复制一份免得把库状态写回快照
        return copy.deepcopy(snap[1]), True

    data = cached_page(settings, page, size, category, query, sort)
    _store_snapshot(key, data)
    return data, False


def match_state(item, state):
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


def match_tags(item, wanted):
    if not wanted:
        return True
    tags = {str(tag).strip() for tag in (item.get("tags") or [])}
    return wanted.issubset(tags)


def tag_histogram(items, limit=24):
    counts = {}
    for item in items:
        for tag in item.get("tags") or []:
            tag = str(tag).strip()
            if tag:
                counts[tag] = counts.get(tag, 0) + 1
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return [{"tag": tag, "count": count} for tag, count in ordered[:limit]]


def download_rank(item):
    """未下载 0 → 部分下载 1 → 已下载 2，用于「未下载优先」稳定排序。"""
    lib = item.get("library") or {}
    done = int(lib.get("downloaded") or 0)
    if done <= 0:
        return 0
    total = int(lib.get("total") or item.get("episode_count") or 0)
    if total > 0 and done >= total:
        return 2
    return 1


def fetch_batches(settings, indexes, size, category, query, sort):
    """并发取若干页源站数据。筛选要扫 5 页，串行请求是「点了没反应」的主因之一。"""
    def one(index):
        try:
            return index, cached_page(settings, index, size, category, query, sort), None
        except Exception as exc:  # noqa: BLE001
            return index, None, exc

    with ThreadPoolExecutor(max_workers=max(1, len(indexes))) as pool:
        return {index: (data, exc) for index, data, exc in pool.map(one, indexes)}


def filtered_catalog(settings, page, size, category, query, sort, tags, state, scan_pages,
                     sort_undownloaded=False):
    """筛选目录：优先用全站索引，索引没建好时回退到临时扫页并触发后台建索引。

    历史做法是「扫源站 N 页 → 内存筛选 → 分页」，受 scan_pages 上限（20 页 ×
    48 条 = 960 部）限制，源站更大的部分永远筛不到。现在改成查本地全站索引：
    覆盖范围等于源站真实总数，排序和分页语义也一致。

    回退路径只在两种情况走：索引首次还没建好（此时后台已在构建，前端轮询即可
    看到全量），以及带搜索词的查询（源站 search 接口本身分页，索引不参与）。
    """
    namespace = category or "all"

    # 搜索走源站 search 接口，索引里没有全文检索能力，保持原有扫页逻辑
    if not query:
        result = catalog_index.query(
            settings, namespace, tags, state, sort_undownloaded, page, size
        )
        if result is not None:
            return result
        # 索引还没建好：拉起后台构建，同时先用旧办法给一屏结果
        catalog_index.build(namespace)

    scanned, upstream_pages, upstream_total = [], 0, 0
    index = 1
    while index <= scan_pages:
        batch_indexes = list(range(index, min(scan_pages, index + SCAN_CONCURRENCY - 1) + 1))
        results = fetch_batches(settings, batch_indexes, size, category, query, sort)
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
            enrich.enrich_many(settings, batch)
            scanned.extend(batch)
            if not batch or position >= upstream_pages:
                stop = True
                break
        if stop:
            break
        index = batch_indexes[-1] + 1

    by_state = [item for item in scanned if match_state(item, state)]
    matched = [item for item in by_state if match_tags(item, tags)]
    if sort_undownloaded:
        matched.sort(key=download_rank)  # Python sort 稳定，同级保持源站顺序

    total = len(matched)
    pages = max(1, -(-total // size)) if total else 0
    start = max(0, (page - 1) * size)
    return {
        "items": matched[start:start + size],
        "page": page,
        "pages": pages,
        "total": total,
        "filtered": True,
        "sorted": bool(sort_undownloaded),
        "scanned": len(scanned),
        "scan_pages": scan_pages,
        "upstream_pages": upstream_pages,
        "upstream_total": upstream_total,
        "exhausted": upstream_pages > 0 and scan_pages >= upstream_pages,
        "tags": tag_histogram(by_state),
        "state": state,
        # 索引构建中：前端据此提示「正在建立全站索引」，并在完成后自动刷新
        "indexed": False,
        "index": catalog_index.status(namespace),
    }
