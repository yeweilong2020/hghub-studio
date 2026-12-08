"""媒体库路径、封面解密、元数据落盘。"""

import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
from requests.adapters import HTTPAdapter

from aes import aes_cbc_decrypt
from settings import DATA_DIR, MEDIA_ROOT

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
COVER_CACHE = DATA_DIR / "cache" / "covers"
MAX_COVER_BYTES = 20 * 1024 * 1024
# 封面抓取超时（连接, 读取）。以前是单个 25s：24 张图并发时会把 worker 线程全占住，
# 页面点哪儿都要排队。改成快速失败，慢图直接让前端出占位块。
COVER_TIMEOUT = (3.05, 8)
# 一屏 24 张封面同时回源，源站图床对并发很敏感：放开打容易整片超时，
# 表现就是「封面一半刷不出来」。限制同时在抓的数量，排队的总会轮到。
COVER_FETCH_SEM = threading.BoundedSemaphore(6)

_SESSION = None
_SESSION_LOCK = threading.Lock()


class LibraryError(Exception):
    pass


def safe_name(value, width=70):
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", str(value or ""))
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:width] or "untitled"


def _under(root, path):
    root = Path(root).resolve()
    path = Path(path).resolve()
    try:
        if os.path.commonpath([str(root), str(path)]) != str(root):
            return None
    except ValueError:
        return None
    return path


def library_root(settings=None):
    subdir = (settings or {}).get("library_subdir", "library")
    root = _under(MEDIA_ROOT, MEDIA_ROOT / subdir)
    if root is None:
        raise LibraryError("下载目录越界")
    root.mkdir(parents=True, exist_ok=True)
    return root


def dir_name(media_id, title):
    """作品目录名。索引、扫描、下载三处必须用同一套规则对得上。"""
    raw = safe_name(title, 60)
    try:
        fallback = "work_%05d" % int(media_id)
    except (TypeError, ValueError):
        fallback = "work"
    return raw.strip(" ._-") or fallback


def work_path(settings, media_id, title):
    """作品目录的路径，只算不建目录（查已下载状态时不能顺手产生空目录）。"""
    root = library_root(settings)
    raw = safe_name(title, 60)
    name = dir_name(media_id, title)
    path = _under(root, root / name)
    if path is None:
        raise LibraryError("作品目录越界")
    return path, raw


def work_dir(settings, media_id, title):
    """作品目录：只用剧名，例如「网调我的冰山妈妈」，不再带 06221_ 这种编号前缀。

    老版本建的是 `06221_剧名`，这里在创建新目录前顺手把旧目录改名迁移过来，
    免得同一个作品在盘上留两份。剧名为空时回退成 work_编号。
    """
    path, raw = work_path(settings, media_id, title)

    legacy = _under(path.parent, path.parent / ("%05d_%s" % (int(media_id), raw)))
    if legacy is not None and legacy.is_dir() and not path.exists():
        try:
            legacy.rename(path)
        except OSError:
            pass  # 迁移失败不阻塞下载，落回新目录

    path.mkdir(parents=True, exist_ok=True)
    return path


_EPISODE_RE = re.compile(r"^S01E(\d+)\.mp4$")
_episode_cache = {}
MIN_VIDEO_BYTES = 1024 * 1024  # 小于 1MB 视为残缺文件，不算已下载
# 媒体根目录常常是云盘挂载（115 / CloudDrive 之类），一次 stat 或 glob 要走网盘，
# 每个作品几百毫秒，一页 24 个就是十几秒。所以这里改成纯时间 TTL，
# 过期后先返回旧值、后台重扫，任何情况下都不让页面等网盘。
EPISODE_CACHE_TTL = 45
_episode_lock = threading.Lock()
_index_refreshing = set()
# 云盘对并发很敏感，后台补索引最多同时扫 4 个作品
_scan_sem = threading.BoundedSemaphore(4)


def _scan_episodes(path):
    found = set()
    for item in path.glob("S01E*.mp4"):
        match = _EPISODE_RE.match(item.name)
        if not match:
            continue
        try:
            if item.stat().st_size >= MIN_VIDEO_BYTES:
                found.add(int(match.group(1)))
        except OSError:
            continue
    return found


# ---------------------------------------------------------------- 库索引
# 「已下载」需要 stat/glob 作品目录，而媒体根目录常是云盘挂载（115/CloudDrive）。
# 一次扫描几百毫秒，一页 24 个就是十几秒。这里按「目录名 → 集号 + 时间」逐条缓存：
#   · 查过的作品写进 data/cache/library_index.json，下次直接命中，冷启动也有效；
#   · 不做整库全量扫描 —— 全量 scandir 会长时间占住云盘 FUSE，把同进程的其它
#     请求一起拖死（这一版专门踩过）；
#   · 条目超过 INDEX_TTL 才重扫，过期是逐条触发，不会一次性雪崩。
INDEX_FILE = DATA_DIR / "cache" / "library_index.json"
INDEX_TTL = 300
INDEX_FLUSH = 3.0

_index_lock = threading.RLock()
_index = None
_index_dirty_at = 0.0


def _read_index():
    """返回 {目录名: (set(集号), 记录时间)}。只在锁内调用。"""
    global _index
    if _index is not None:
        return _index
    data = {}
    try:
        raw = json.loads(INDEX_FILE.read_text("utf-8"))
        for name, row in (raw.get("items") or {}).items():
            if not isinstance(row, (list, tuple)) or len(row) != 2:
                continue
            episodes, at = row
            if isinstance(episodes, list):
                data[str(name)] = (
                    {int(e) for e in episodes if isinstance(e, (int, float))},
                    float(at or 0),
                )
    except (OSError, ValueError):
        pass
    _index = data
    return _index


def _flush_index(force=False):
    global _index_dirty_at
    now = time.time()
    if not force and now - _index_dirty_at < INDEX_FLUSH:
        return
    _index_dirty_at = now
    with _index_lock:
        payload = {name: [sorted(eps), at] for name, (eps, at) in _read_index().items()}
    try:
        INDEX_FILE.parent.mkdir(parents=True, exist_ok=True)
        INDEX_FILE.write_text(
            json.dumps({"at": time.time(), "items": payload}, ensure_ascii=False), "utf-8"
        )
    except OSError:
        pass


def _remember(name, episodes):
    global _index_dirty_at
    with _index_lock:
        _read_index()[name] = (set(episodes), time.time())
    _index_dirty_at = 0.0
    _flush_index()


def note_downloaded_dir(folder_name, episode):
    """下载完一集就地更新索引，页面立刻能显示「已下载」。

    键用作品目录名：任务表里的 title 是「剧名 · 第 N 集」这种带集号的串，
    拿它当键会把索引写成一集一条，永远命中不了列表查询。
    """
    name = str(folder_name or "").strip()
    if not name:
        return
    try:
        number = int(episode)
    except (TypeError, ValueError):
        return
    with _index_lock:
        row = _read_index().get(name)
        episodes = set(row[0]) if row else set()
    episodes.add(number)
    _remember(name, episodes)
    invalidate_all()


def _refresh_index_later(name, path, key):
    """过期条目：先给旧值，后台重扫这一条并回写索引。"""
    with _index_lock:
        if name in _index_refreshing:
            return
        _index_refreshing.add(name)

    started = time.time()

    def work():
        try:
            with _scan_sem:
                found = _scan_episodes(path)
            # 扫描期间可能有下载完成并写了更新的结果，别用旧数据盖掉
            with _index_lock:
                row = _read_index().get(name)
            if row and row[1] > started:
                return
            _remember(name, found)
            with _episode_lock:
                _episode_cache[key] = (time.time(), found)
        except Exception:  # noqa: BLE001
            pass
        finally:
            with _index_lock:
                _index_refreshing.discard(name)

    threading.Thread(target=work, name="index-refresh", daemon=True).start()


def invalidate_all():
    """下载完成后一次性清掉内存里的分集缓存（索引已经更新过）。"""
    with _episode_lock:
        _episode_cache.clear()


def invalidate_episodes(media_id=None, title=None):
    """下载完成 / 目录变动后主动失效，不必等 TTL。"""
    with _episode_lock:
        if media_id is None and title is None:
            _episode_cache.clear()
            return
        for key in list(_episode_cache):
            if media_id is not None and key[1] != str(media_id):
                continue
            if title is not None and key[2] != str(title):
                continue
            _episode_cache.pop(key, None)


def peek_index(media_id, title):
    """只读持久索引，绝不触发扫盘。

    全站排序（未下载优先）要一次判断上千部作品的下载状态，逐个 stat 会把
    云盘 FUSE 打满。这里只做一次内存字典查找：索引里没有 = 从没下载过，
    对「未下载优先」的语义来说恰好是正确的判断。
    """
    name = dir_name(media_id, title)
    with _index_lock:
        row = _read_index().get(name)
    if not row:
        return None
    return row[0]


def scan_episodes(settings, media_id, title):
    """强制扫盘。下载前的去重判断必须准确，不能吃索引的 5 分钟延迟。"""
    try:
        path, _ = work_path(settings, media_id, title)
    except (LibraryError, ValueError):
        return set()
    found = _scan_episodes(path)
    key = (str(settings.get("library_subdir") or ""), str(media_id), str(title))
    with _episode_lock:
        _episode_cache[key] = (time.time(), found)
    return found


def downloaded_episodes(settings, media_id, title):
    """盘上已下载的分集集合。

    三层：内存 TTL → 持久索引 → 真扫盘。索引逐条记录、不做全库扫描，
    所以浏览器翻页时最坏只慢当前这一页，且之后永久命中。
    """
    name = dir_name(media_id, title)
    key = (str(settings.get("library_subdir") or ""), str(media_id), str(title))
    now = time.time()

    with _episode_lock:
        hit = _episode_cache.get(key)
    if hit and now - hit[0] < EPISODE_CACHE_TTL:
        return hit[1]

    with _index_lock:
        row = _read_index().get(name)
    if row:
        with _episode_lock:
            _episode_cache[key] = (now, row[0])
        if now - row[1] >= INDEX_TTL:
            try:
                path, _ = work_path(settings, media_id, title)
            except (LibraryError, ValueError):
                return set(row[0])
            _refresh_index_later(name, path, key)
        return set(row[0])

    # 索引里没有这个作品：先不等，交给后台扫（云盘单个作品要几百毫秒，
    # 一页 24 个串/并行都够呛）。前端会在几秒后静默补一次标记。
    try:
        path, _ = work_path(settings, media_id, title)
    except (LibraryError, ValueError):
        return set()
    _refresh_index_later(name, path, key)
    return set()


def list_media_dirs(settings, rel=""):
    base = _under(MEDIA_ROOT, MEDIA_ROOT / (rel or ""))
    if base is None or not base.is_dir():
        return {"path": "", "dirs": []}
    dirs = sorted(
        item.name for item in base.iterdir()
        if item.is_dir() and not item.name.startswith(".")
    )
    return {"path": str(Path(rel).as_posix()).strip("/") if rel else "", "dirs": dirs}


def make_media_dir(rel):
    path = _under(MEDIA_ROOT, MEDIA_ROOT / (rel or ""))
    if path is None:
        raise LibraryError("目录越界")
    path.mkdir(parents=True, exist_ok=True)
    return path


def _image_ext(data):
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return None


def _unpad(data):
    if not data:
        return data
    pad = data[-1]
    if 1 <= pad <= 16 and data[-pad:] == bytes([pad]) * pad:
        return data[:-pad]
    return data


def decrypt_cover(raw, key, iv):
    return _unpad(aes_cbc_decrypt(raw, key.encode("utf-8"), iv.encode("utf-8")))


def _session() -> requests.Session:
    """全局复用连接池：封面是几十张并发的短请求，每次重新握手会成倍拖慢首屏。"""
    global _SESSION
    if _SESSION is None:
        with _SESSION_LOCK:
            if _SESSION is None:
                session = requests.Session()
                adapter = HTTPAdapter(pool_connections=32, pool_maxsize=64, max_retries=0)
                session.mount("http://", adapter)
                session.mount("https://", adapter)
                _SESSION = session
    return _SESSION


def cover_key(url: str) -> str:
    """封面缓存键：只取 host + path，丢掉 query。

    源站封面地址常带签名/时间戳（`?auth_key=...&expire=...`），按完整 URL 做键
    会导致每次刷新都是新键 —— 缓存永远不命中，还要重抓一遍全部封面。
    """
    try:
        parsed = urlparse(str(url))
        basis = (parsed.netloc + parsed.path) or str(url)
    except Exception:  # noqa: BLE001
        basis = str(url)
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()


def _cached_cover(digest: str):
    for ext in (".jpg", ".png", ".webp", ".gif", ".bin"):
        cached = COVER_CACHE / (digest + ext)
        try:
            if cached.stat().st_size > 0:
                return cached.read_bytes(), ext
        except OSError:
            continue
    return None


def fetch_cover(url, settings):
    """返回 (bytes, ext)。先判断是否明文，否则按 AES-128-CBC 解密。"""
    COVER_CACHE.mkdir(parents=True, exist_ok=True)
    digest = cover_key(url)

    hit = _cached_cover(digest)
    if hit:
        return hit

    # 兼容旧版本按完整 URL 建键的缓存，命中就顺手迁移到新键，免得再抓一次
    legacy = hashlib.sha1(url.encode("utf-8")).hexdigest()
    if legacy != digest:
        old = _cached_cover(legacy)
        if old:
            data, ext = old
            try:
                (COVER_CACHE / (digest + ext)).write_bytes(data)
                (COVER_CACHE / (legacy + ext)).unlink(missing_ok=True)
            except OSError:
                pass
            return old

    with COVER_FETCH_SEM:
        response = _session().get(
            url,
            headers={"User-Agent": USER_AGENT, "Referer": settings.get("referer", "")},
            timeout=COVER_TIMEOUT,
        )
        response.raise_for_status()
        if len(response.content) > MAX_COVER_BYTES:
            raise LibraryError("封面文件超过 20MB")
        raw = response.content

    ext = _image_ext(raw)
    if not ext:
        try:
            plain = decrypt_cover(raw, settings["cover_key"], settings["cover_iv"])
        except Exception:
            plain = b""
        ext = _image_ext(plain) if plain else None
        if ext:
            raw = plain
    if not ext:
        ext = ".bin"

    (COVER_CACHE / (digest + ext)).write_bytes(raw)
    return raw, ext


def cover_cached(url, settings):
    COVER_CACHE.mkdir(parents=True, exist_ok=True)
    hit = _cached_cover(cover_key(url))
    if hit:
        return hit
    return fetch_cover(url, settings)


def write_json(path, data):
    path = Path(path)
    # 临时名带上线程号：封面/元数据和视频收尾可能同时写 metadata.json，
    # 共用一个 .tmp 会互相踩，最后写进一个被截断的中间状态
    temp = path.with_suffix(path.suffix + ".%d.tmp" % threading.get_ident())
    with open(temp, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
    os.replace(temp, path)


def scan_work(folder):
    folder = Path(folder)
    videos = sorted(
        item.name for item in folder.glob("*.mp4")
        if item.is_file() and item.stat().st_size > 0
    ) if folder.exists() else []
    cover = next(
        (item.name for item in folder.glob("cover.*") if item.is_file()),
        None,
    ) if folder.exists() else None
    return {"videos": videos, "cover": cover}


def metadata_payload(detail, settings, media_id):
    return {
        "schema": "hghub-studio/1",
        "source": {
            "base_url": settings["base_url"],
            "module": settings["source_module"],
            "media_id": str(media_id),
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        },
        "authorization_reference": settings.get("authorization_reference", ""),
        "item": detail,
        "files": {"cover": None, "videos": []},
    }


def refresh_metadata(folder, detail=None, settings=None, media_id=None):
    folder = Path(folder)
    path = folder / "metadata.json"
    payload = None
    if path.exists():
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = None
    if payload is None:
        if detail is None or settings is None:
            return
        payload = metadata_payload(detail, settings, media_id)
    payload["files"] = scan_work(folder)
    payload["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_json(path, payload)
    return payload
