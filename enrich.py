"""给目录/详情条目补「已下载 / 已观看」库状态。

从 app.py 拆出：只依赖 library 与 progress，不碰路由，方便单测。
"""

from concurrent.futures import ThreadPoolExecutor

import library
import progress as progress_store

ENRICH_WORKERS = 8


def library_state(settings, media_id, title, full=False):
    """盘上已下载的分集 + 观看进度，用来在页面上打「已下载 / 已观看」标记。"""
    try:
        done = library.downloaded_episodes(settings, media_id, title)
    except Exception:  # noqa: BLE001 - 云盘挂载抖动等不应拖垮整个列表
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


def enrich(settings, item):
    if not isinstance(item, dict):
        return item
    media_id = str(item.get("id") or "")
    if not media_id:
        return item
    title = item.get("title") or ""
    total = int(item.get("episode_count") or 0)
    state, done = library_state(settings, media_id, title)
    state["total"] = total or len(done)
    state["complete"] = bool(done) and (total > 0 and len(done) >= total)
    item["library"] = state
    return item


def enrich_safe(settings, item):
    try:
        enrich(settings, item)
    except Exception:  # noqa: BLE001
        item["library"] = {"downloaded": 0, "watched": 0, "total": 0, "complete": False}
    return item


def enrich_many(settings, items):
    """并发补「已下载/已看」状态。

    媒体根目录是云盘挂载时单个作品的扫描要几百毫秒，24 个串行就是十几秒。
    并发后首屏大约一个扫描的时间；命中 TTL 缓存时这一步几乎不耗时。
    """
    items = list(items or [])
    if not items:
        return items
    if len(items) == 1:
        enrich_safe(settings, items[0])
        return items
    with ThreadPoolExecutor(max_workers=min(ENRICH_WORKERS, len(items))) as pool:
        list(pool.map(lambda item: enrich_safe(settings, item), items))
    return items
