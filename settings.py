"""运行时配置：持久化到 data/settings.json，路径由环境变量控制。"""

import json
import os
import re
import threading
from pathlib import Path
from urllib.parse import urlparse

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR", BASE_DIR / "data")).resolve()
MEDIA_ROOT = Path(os.environ.get("MEDIA_ROOT", BASE_DIR / "media")).resolve()

SETTINGS_FILE = DATA_DIR / "settings.json"

PLACEHOLDERS = {
    "", "none", "null", "n/a", "xxx", "xxxx", "test", "changeme",
    "replace_me", "your_license_id", "your_license_or_contract_id",
    "replace_with_your_license_id", "授权编号", "你的授权编号", "请填写",
}

DEFAULT_SETTINGS = {
    "base_url": "https://huangguoai.com",
    "referer": "https://huangguoai.com/",
    "source_module": "sources.huangguo_source",
    "authorization_reference": "",
    "terms_accepted": False,
    "terms_accepted_at": "",
    "library_subdir": "library",
    "workers": 1,
    "delay_seconds": 1.5,
    "codec_prefer": "h264",
    "cover_key": "f5d965df75336270",
    "cover_iv": "97b60394abc2fbe1",
    "cover_hosts": ["pic.qnlycc.cn"],
    "categories": [
        {"id": "all", "label": "全部"},
        {"id": "ai-duanju", "label": "AI 短剧"},
        {"id": "ai-manju", "label": "AI 漫剧"},
    ],
    "fanout_limit": 100,
    "auto_download": False,
    "auto_interval_minutes": 30,
    "auto_scan_pages": 3,
    "auto_max_per_scan": 50,
    "undownloaded_first": True,
}

MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


def is_authorized(settings):
    """下载始终可用。

    早期版本这里要求填写版权方授权编号才解锁下载，现已按要求彻底移除门禁。
    保留该函数是为了让 app.py / 前端继续拿到一个恒为 True 的 authorized 字段，
    避免页面出现"下载已锁定"的横幅。authorization_reference 仅作自用备注。
    """
    return True


def _safe_subdir(value):
    raw = str(value or "").strip().replace("\\", "/").strip("/")
    if not raw:
        return "library"
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise ValueError("下载子目录不能包含 ..")
    return "/".join(parts)


def validate(raw):
    if not isinstance(raw, dict):
        raise ValueError("配置必须是 JSON 对象")

    base_url = str(raw.get("base_url", DEFAULT_SETTINGS["base_url"])).strip().rstrip("/")
    parsed = urlparse(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("base_url 必须是合法的 http(s) 地址")

    module = str(raw.get("source_module", DEFAULT_SETTINGS["source_module"])).strip()
    if not MODULE_RE.match(module):
        raise ValueError("source_module 只能包含字母、数字、下划线和点")

    try:
        workers = int(raw.get("workers", DEFAULT_SETTINGS["workers"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("workers 必须是整数") from exc
    if workers < 1 or workers > 2:
        raise ValueError("workers 只能是 1 或 2")

    try:
        delay = float(raw.get("delay_seconds", DEFAULT_SETTINGS["delay_seconds"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("delay_seconds 必须是数字") from exc
    if delay < 0 or delay > 30:
        raise ValueError("delay_seconds 必须在 0..30 之间")

    codec = str(raw.get("codec_prefer", "h264")).strip().lower()
    if codec not in ("h264", "hevc"):
        raise ValueError("codec_prefer 只能是 h264 或 hevc")

    key = str(raw.get("cover_key", DEFAULT_SETTINGS["cover_key"]))
    iv = str(raw.get("cover_iv", DEFAULT_SETTINGS["cover_iv"]))
    if len(key.encode("utf-8")) not in (16, 24, 32):
        raise ValueError("cover_key 长度必须是 16/24/32 字节")
    if len(iv.encode("utf-8")) != 16:
        raise ValueError("cover_iv 长度必须是 16 字节")

    hosts = raw.get("cover_hosts", DEFAULT_SETTINGS["cover_hosts"])
    if not isinstance(hosts, list):
        raise ValueError("cover_hosts 必须是数组")
    cover_hosts = []
    for host in hosts:
        value = str(host).strip().lower()
        if value and re.match(r"^[a-z0-9.-]+$", value) and value not in cover_hosts:
            cover_hosts.append(value)

    categories = raw.get("categories", DEFAULT_SETTINGS["categories"])
    if not isinstance(categories, list) or not categories:
        raise ValueError("categories 必须是非空数组")
    clean_categories = []
    for item in categories:
        if not isinstance(item, dict):
            continue
        cid = str(item.get("id", "")).strip()
        label = str(item.get("label", "")).strip()
        if cid and label:
            clean_categories.append({"id": cid, "label": label})
    if not clean_categories:
        raise ValueError("categories 格式不正确")

    try:
        fanout = int(raw.get("fanout_limit", DEFAULT_SETTINGS["fanout_limit"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("fanout_limit 必须是整数") from exc
    fanout = max(1, min(fanout, 100))

    try:
        auto_interval = int(raw.get("auto_interval_minutes", DEFAULT_SETTINGS["auto_interval_minutes"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("auto_interval_minutes 必须是整数") from exc
    auto_interval = max(5, min(auto_interval, 1440))

    try:
        auto_pages = int(raw.get("auto_scan_pages", DEFAULT_SETTINGS["auto_scan_pages"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("auto_scan_pages 必须是整数") from exc
    auto_pages = max(1, min(auto_pages, 20))

    try:
        auto_max = int(raw.get("auto_max_per_scan", DEFAULT_SETTINGS["auto_max_per_scan"]))
    except (TypeError, ValueError) as exc:
        raise ValueError("auto_max_per_scan 必须是整数") from exc
    auto_max = max(1, min(auto_max, 500))

    return {
        "base_url": base_url,
        "referer": str(raw.get("referer") or (base_url + "/")),
        "source_module": module,
        "authorization_reference": str(raw.get("authorization_reference", "")).strip()[:200],
        "terms_accepted": bool(raw.get("terms_accepted", False)),
        "terms_accepted_at": str(raw.get("terms_accepted_at", "") or "").strip()[:40],
        "library_subdir": _safe_subdir(raw.get("library_subdir", "library")),
        "workers": workers,
        "delay_seconds": delay,
        "codec_prefer": codec,
        "cover_key": key,
        "cover_iv": iv,
        "cover_hosts": cover_hosts,
        "categories": clean_categories,
        "fanout_limit": fanout,
        "auto_download": bool(raw.get("auto_download", False)),
        "auto_interval_minutes": auto_interval,
        "auto_scan_pages": auto_pages,
        "auto_max_per_scan": auto_max,
        "undownloaded_first": bool(raw.get("undownloaded_first", True)),
    }


class SettingsStore:
    def __init__(self, path=SETTINGS_FILE):
        self.path = Path(path)
        self.lock = threading.RLock()
        self._cache = None

    def get(self):
        with self.lock:
            if self._cache is None:
                self._cache = self._load()
            return dict(self._cache)

    def _load(self):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            data = validate(DEFAULT_SETTINGS)
            self._write(data)
            return data
        try:
            with open(self.path, encoding="utf-8") as handle:
                return validate(json.load(handle))
        except (OSError, ValueError, json.JSONDecodeError):
            data = validate(DEFAULT_SETTINGS)
            self._write(data)
            return data

    def save(self, patch):
        with self.lock:
            current = self.get()
            current.update(patch or {})
            data = validate(current)
            self._write(data)
            self._cache = data
            return data

    def _write(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        with open(temp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
        os.replace(temp, self.path)


store = SettingsStore()
