"""全站目录索引：把源站所有分页作品落到本地，筛选/排序不再受扫描窗口限制。

原先的筛选是「临时扫源站 N 页 → 在内存里筛 → 再分页」，扫描页数上限 20、
单页 48 条，所以最多只能看到 960 部；「未下载优先」也只是在这 960 部里排序，
源站后面几千部根本没参与，表现就是「筛选到 960 部就到底了」。

这里换成另一条路：后台把全站分页完整扫一遍，落成一份本地索引
（data/cache/catalog_index.json）。之后标签筛选、下载状态筛选、未下载优先
排序、分页全部在这份索引上做，覆盖范围 = 源站真实总数。

两条硬性约束：
- 查询阶段只读内存里的库索引（library.peek_index），绝不对上千部作品逐个
  stat 目录——媒体根目录常是云盘挂载，那样会把 FUSE 打满。
- 索引里没有的作品一律视为「未下载」。这既是 O(1) 的判断，也正好符合
  「未下载优先」的语义：从没下载过的作品不会出现在库索引里。
"""

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import enrich
import library
from logs import log
from settings import DATA_DIR

INDEX_FILE = DATA_DIR / "cache" / "catalog_index.json"
INDEX_TTL = 1800             # 索引 30 分钟后算过期，下次查询顺手在后台重建
BUILD_PAGE_SIZE = 48         # 源站单页上限
BUILD_CONCURRENCY = 3        # 并发取页数，别把源站打挂
BUILD_DELAY = 0.2            # 每批之间歇一下
BUILD_RETRY = 2              # 单页失败重试次数
BUILD_SAVE_EVERY = 20        # 每扫这么多页落一次盘，中途重启不至于全丢

_source_for = None
_settings_provider = None

_lock = threading.RLock()
_data = None                 # {namespace: {pages,total,built_at,complete,items}}
_building = set()            # 正在构建的 namespace
_progress = {}               # namespace -> {page,pages,items,started_at}


def init(source_for):
    global _source_for
    _source_for = source_for


def set_settings_provider(provider):
    """注入 settings 读取函数（build 时需要拿到当前源站配置）。"""
    global _settings_provider
    _settings_provider = provider


# ------------------------------------------------------------------ 存取
def _load():
    """返回 {namespace: block}。只在锁内调用或由 query 拷贝使用。"""
    global _data
    if _data is not None:
        return _data
    raw = {}
    try:
        raw = json.loads(INDEX_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}
    clean = {}
    for name, block in raw.items():
        if not isinstance(block, dict):
            continue
        items = block.get("items")
        if not isinstance(items, dict):
            continue
        clean[str(name)] = {
            "pages": int(block.get("pages") or 0),
            "total": int(block.get("total") or 0),
            "built_at": float(block.get("built_at") or 0),
            "complete": bool(block.get("complete")),
            "items": items,
        }
    _data = clean
    return _data


def _flush():
    with _lock:
        payload = dict(_load())
    try:
        INDEX_FILE.parent.mkdir(parents=True, exist_ok=True)
        temp = INDEX_FILE.with_suffix(".tmp")
        temp.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
        temp.replace(INDEX_FILE)
    except OSError as exc:
        log.warning("目录索引写入失败：%s", str(exc)[:200])


def clear():
    global _data
    with _lock:
        _data = {}
        _progress.clear()
    try:
        INDEX_FILE.unlink(missing_ok=True)
    except OSError:
        pass


# ------------------------------------------------------------------ 构建
def _slim(card, seq):
    """索引里只留列表和筛选用得到的字段，详情仍走 /api/media。"""
    return {
        "id": str(card.get("id") or ""),
        "title": card.get("title") or "",
        "cover": card.get("cover"),
        "tags": card.get("tags") or [],
        "episode_count": int(card.get("episode_count") or 0),
        "total_episodes": int(card.get("total_episodes") or 0),
        "score": card.get("score"),
        "stats": card.get("stats") or {},
        "created_at": card.get("created_at"),
        "rank": card.get("rank"),
        "category": card.get("category"),
        "status": card.get("status"),
        "finished": bool(card.get("finished")),
        "seq": seq,
    }


def _fetch_one(settings, namespace, page):
    """取一页，失败重试。返回 (data, error)。"""
    last = None
    for attempt in range(BUILD_RETRY):
        try:
            data = _source_for(settings).list_items(
                page=page, size=BUILD_PAGE_SIZE, category=namespace
            )
            return data, None
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt + 1 < BUILD_RETRY:
                time.sleep(0.6 * (attempt + 1))
    return None, last


def _build_worker(settings, namespace):
    started = time.time()
    collected, pages, total, seq = {}, 0, 0, 0
    page = 1
    error = None
    last_done = 0
    saved_page = 0
    try:
        while True:
            batch = [page + offset for offset in range(BUILD_CONCURRENCY)]
            if pages:
                batch = [item for item in batch if item <= pages]
            if not batch:
                break
            with ThreadPoolExecutor(max_workers=len(batch)) as pool:
                results = list(pool.map(
                    lambda index: (index, *_fetch_one(settings, namespace, index)),
                    batch,
                ))
            stop = False
            for index, data, exc in results:
                if exc is not None:
                    error = str(exc)[:200]
                    stop = True
                    break
                items = data.get("items") or []
                pages = int(data.get("pages") or pages or 0)
                total = int(data.get("total") or total or 0)
                for card in items:
                    cid = str(card.get("id") or "")
                    if not cid:
                        continue
                    collected[cid] = _slim(card, seq)
                    seq += 1
                last_done = index
                if not items or (pages and index >= pages):
                    stop = True
                    break
            _progress[namespace] = {
                "page": last_done, "pages": pages,
                "items": len(collected), "started_at": started,
            }
            if last_done - saved_page >= BUILD_SAVE_EVERY:
                saved_page = last_done
                _merge(namespace, collected, pages, total, complete=False, keep_old=True)
            if stop:
                break
            page = last_done + 1
            if pages and page > pages:
                break
            if BUILD_DELAY:
                time.sleep(BUILD_DELAY)
    except Exception as exc:  # noqa: BLE001 - 构建线程不能因单页异常整体崩
        error = str(exc)[:200]

    complete = error is None and (not pages or last_done >= pages)
    _merge(namespace, collected, pages, total, complete=complete, keep_old=not complete)
    if error:
        log.warning("目录索引构建中断（%s，已完成 %s/%s 页）：%s",
                    namespace, last_done, pages or "?", error)
    else:
        log.info("目录索引构建完成（%s）：%s 页 / %s 部，用时 %.1fs",
                 namespace, last_done, len(collected), time.time() - started)


def _merge(namespace, collected, pages, total, complete, keep_old):
    with _lock:
        store = _load()
        block = store.get(namespace) or {}
        items = dict(block.get("items") or {}) if keep_old else {}
        items.update(collected)
        store[namespace] = {
            "pages": pages or block.get("pages") or 0,
            "total": total or block.get("total") or len(items),
            "built_at": time.time() if complete else float(block.get("built_at") or 0),
            "complete": complete,
            "items": items,
        }
    _flush()


def build(namespace="all", force=False):
    """触发后台构建。同一 namespace 同时只允许一个构建线程。"""
    with _lock:
        if namespace in _building:
            return False
        block = _load().get(namespace) or {}
        fresh = block.get("built_at") and (time.time() - block["built_at"] < INDEX_TTL)
        if fresh and block.get("complete") and not force:
            return False
        _building.add(namespace)
    settings = _settings_provider() if _settings_provider else None
    if settings is None:
        with _lock:
            _building.discard(namespace)
        return False

    def work():
        try:
            _build_worker(settings, namespace)
        finally:
            with _lock:
                _building.discard(namespace)
                _progress.pop(namespace, None)

    threading.Thread(target=work, name="catalog-index-%s" % namespace, daemon=True).start()
    log.info("开始构建全站目录索引（%s）", namespace)
    return True


# ------------------------------------------------------------------ 查询
def _lib_brief(item):
    """(已下载集数, 总集数)，只读库索引，不扫盘。"""
    row = library.peek_index(item.get("id"), item.get("title") or "")
    done = len(row) if row else 0
    total = int(item.get("episode_count") or 0)
    return done, total


def _rank(item):
    done, total = _lib_brief(item)
    if done <= 0:
        return 0
    if total > 0 and done >= total:
        return 2
    return 1


def _match_state(item, state, cache):
    if state == "all":
        return True
    key = item.get("id")
    if key not in cache:
        cache[key] = _lib_brief(item)
    done, total = cache[key]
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


def _histogram(items, limit=24):
    counts = {}
    for item in items:
        for tag in item.get("tags") or []:
            tag = str(tag).strip()
            if tag:
                counts[tag] = counts.get(tag, 0) + 1
    ordered = sorted(counts.items(), key=lambda pair: (-pair[1], pair[0]))
    return [{"tag": tag, "count": count} for tag, count in ordered[:limit]]


def ready(namespace="all"):
    with _lock:
        block = _load().get(namespace) or {}
    return bool(block.get("items"))


def status(namespace="all"):
    with _lock:
        block = _load().get(namespace) or {}
        building = namespace in _building
        progress = dict(_progress.get(namespace) or {})
    return {
        "namespace": namespace,
        "ready": bool(block.get("items")),
        "building": building,
        "items": len(block.get("items") or {}),
        "pages": int(block.get("pages") or 0),
        "total": int(block.get("total") or 0),
        "complete": bool(block.get("complete")),
        "built_at": block.get("built_at") or 0,
        "progress": progress,
    }


def query(settings, namespace, tags, state, sort_undownloaded, page, size):
    """在索引上做筛选 + 排序 + 分页。索引还没建好时返回 None，调用方回退。"""
    with _lock:
        block = _load().get(namespace)
        if not block or not block.get("items"):
            return None
        # 索引条目是共享的，enrich 会写 library 字段，所以先浅拷贝每一条
        items = [dict(item) for item in block["items"].values()]
        meta = {
            "pages": int(block.get("pages") or 0),
            "total": int(block.get("total") or 0),
            "built_at": block.get("built_at") or 0,
            "complete": bool(block.get("complete")),
            "all_items": len(block["items"]),
            "building": namespace in _building,
        }

    # 先按下载状态过滤，标签过滤放在后面：直方图要统计「状态过滤后、标签过滤前」
    # 的全集，用户点了一个标签还能看到别的标签有多少
    state_cache = {}
    by_state = items
    if state != "all":
        by_state = [item for item in items if _match_state(item, state, state_cache)]

    # 索引过期：本次仍用旧数据出结果，同时后台重建，用户无感
    if not meta["complete"] or (meta["built_at"] and time.time() - meta["built_at"] > INDEX_TTL):
        build(namespace)

    matched = by_state
    if tags:
        matched = [item for item in by_state if _match_tags(item, tags)]

    if sort_undownloaded:
        # 预计算 rank，避免排序比较时反复查索引
        ranks = {}
        for item in matched:
            ranks[item.get("id")] = _rank(item)
        matched = sorted(matched, key=lambda item: (ranks.get(item.get("id"), 0), item.get("seq") or 0))
    else:
        matched = sorted(matched, key=lambda item: item.get("seq") or 0)

    total = len(matched)
    pages = max(1, -(-total // size)) if total else 0
    start = max(0, (page - 1) * size)
    window = matched[start:start + size]

    # 只对当前页补真实库状态（会扫盘确认），其余作品用索引判断即可
    enrich.enrich_many(settings, window)

    return {
        "items": window,
        "page": page,
        "pages": pages,
        "total": total,
        "filtered": True,
        "sorted": bool(sort_undownloaded),
        "indexed": True,
        "scanned": len(matched),
        # 标签分布按「下载状态过滤后、标签过滤前」统计，和旧逻辑口径一致：
        # 用户点了一个标签之后，仍然能看到其他标签的数量以便切换
        "tags": _histogram(by_state),
        "state": state,
        "index": {
            "ready": True,
            "building": meta["building"],
            "items": meta["all_items"],
            "matched": total,
            "upstream_pages": meta["pages"],
            "upstream_total": meta["total"],
            "built_at": meta["built_at"],
            "complete": meta["complete"],
        },
    }
