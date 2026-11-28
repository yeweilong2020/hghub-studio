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


def work_path(settings, media_id, title):
    """作品目录的路径，只算不建目录（查已下载状态时不能顺手产生空目录）。"""
    root = library_root(settings)
    raw = safe_name(title, 60)
    name = raw.strip(" ._-") or ("work_%05d" % int(media_id))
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


def downloaded_episodes(settings, media_id, title):
    """盘上真实存在的分集集合。按目录 mtime 缓存，目录一变就重扫。"""
    try:
        path, _ = work_path(settings, media_id, title)
    except (LibraryError, ValueError):
        return set()
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        _episode_cache.pop(key, None)
        return set()
    cached = _episode_cache.get(key)
    if cached and cached[0] == mtime:
        return cached[1]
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
    _episode_cache[key] = (mtime, found)
    return found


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
    temp = path.with_suffix(path.suffix + ".tmp")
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
