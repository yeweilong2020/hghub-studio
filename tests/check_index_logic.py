"""离线验证 catalog_index 的筛选/排序/分页逻辑（不依赖 Flask / requests / 源站）。

用法：python tests/check_index_logic.py
"""

import os
import sys
import tempfile
import time
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="studio-index-check-"))
os.environ["DATA_DIR"] = str(_TMP / "data")
os.environ["MEDIA_ROOT"] = str(_TMP / "media")
(_TMP / "data").mkdir(parents=True, exist_ok=True)
(_TMP / "media").mkdir(parents=True, exist_ok=True)

# ---- stub requests：本机没装，且这里不真的联网 ----
if "requests" not in sys.modules:
    fake = types.ModuleType("requests")

    class _Session:
        def mount(self, *args, **kwargs):
            pass

        def get(self, *args, **kwargs):
            raise RuntimeError("offline")

        def request(self, *args, **kwargs):
            raise RuntimeError("offline")

    class _RequestException(Exception):
        pass

    fake.Session = _Session
    fake.RequestException = _RequestException
    adapters = types.ModuleType("requests.adapters")

    class HTTPAdapter:
        def __init__(self, *args, **kwargs):
            pass

    adapters.HTTPAdapter = HTTPAdapter
    fake.adapters = adapters
    sys.modules["requests"] = fake
    sys.modules["requests.adapters"] = adapters

import catalog_index  # noqa: E402
import library  # noqa: E402

FAILS = []


def check(label, condition, detail=""):
    print(("  OK   " if condition else "  FAIL ") + label + ("" if condition else "  <- " + str(detail)))
    if not condition:
        FAILS.append(label)


# ---- 造 1000 部作品：前 3 部已下载完，第 4 部下了 1/10，其余未下载 ----
TOTAL = 1000
items = {}
for index in range(1, TOTAL + 1):
    media_id = str(10000 + index)
    title = "剧集%04d" % index
    items[media_id] = {
        "id": media_id,
        "title": title,
        "cover": {
            "raw": "https://pic.qnlycc.cn/%s.jpg" % media_id,
            "url": "/api/cover?u=pic%%2F%s" % media_id,
        },
        "tags": ["AI 短剧"] if index % 2 else ["AI 漫剧"],
        "episode_count": 10,
        "total_episodes": 10,
        "score": None,
        "stats": {},
        "created_at": None,
        "rank": None,
        "category": "AI 短剧",
        "status": "finished",
        "finished": True,
        "seq": index,
    }

catalog_index._data = {
    "all": {
        "pages": 21,
        "total": TOTAL,
        "built_at": 1.0,
        "complete": True,
        "items": items,
    }
}

# 库索引：模拟「前 3 部全下完，第 4 部只下 1 集」
# 时间戳必须给当前时间：给 0 会被当成过期条目，触发后台重扫并覆盖成空集
_NOW = time.time()
with library._index_lock:
    library._index = {
        library.dir_name("10001", "剧集0001"): ({1, 2, 3, 4, 5, 6, 7, 8, 9, 10}, _NOW),
        library.dir_name("10002", "剧集0002"): ({1, 2, 3, 4, 5, 6, 7, 8, 9, 10}, _NOW),
        library.dir_name("10003", "剧集0003"): ({1, 2, 3, 4, 5, 6, 7, 8, 9, 10}, _NOW),
        library.dir_name("10004", "剧集0004"): ({1}, _NOW),
    }

settings = {"base_url": "https://huangguoai.com", "library_subdir": "library"}

print("1) 全站筛选不受扫描窗口限制")
result = catalog_index.query(settings, "all", set(), "all", False, 1, 24)
check("total 等于全站 1000 部（旧逻辑上限 960）", result["total"] == TOTAL, result["total"])
check("页数为 42", result["pages"] == 42, result["pages"])
check("首页返回 24 条", len(result["items"]) == 24, len(result["items"]))
check("标记为 indexed", result["indexed"] is True)

print("2) 翻到最后一页仍能取到数据（旧逻辑第 41 页之后是空的）")
last = catalog_index.query(settings, "all", set(), "all", False, 42, 24)
check("第 42 页有 16 条", len(last["items"]) == 16, len(last["items"]))
check("第 42 页首条 seq 正确", last["items"][0]["seq"] == 985, last["items"][0]["seq"])

print("3) 未下载优先：未下载 → 部分 → 已下载")
ordered = catalog_index.query(settings, "all", set(), "all", True, 1, 24)
head_ids = [item["id"] for item in ordered["items"][:5]]
check("第 1 部是未下载的作品（10005）", head_ids[0] == "10005", head_ids)
tail = catalog_index.query(settings, "all", set(), "all", True, 42, 24)
tail_ids = [item["id"] for item in tail["items"]]
check("末尾是已下载的 10001-10003",
      set(["10001", "10002", "10003"]).issubset(set(tail_ids)), tail_ids[-5:])
check("部分下载的 10004 排在已下载的 10001 之前",
      "10004" in tail_ids and tail_ids.index("10004") < tail_ids.index("10001"),
      tail_ids)

print("4) 标签筛选覆盖全站")
drama = catalog_index.query(settings, "all", {"AI 短剧"}, "all", False, 1, 24)
check("「AI 短剧」命中 500 部", drama["total"] == 500, drama["total"])
check("标签直方图给出两个标签", len(drama["tags"]) == 2, drama["tags"])

print("5) 下载状态筛选")
undl = catalog_index.query(settings, "all", set(), "undownloaded", False, 1, 24)
check("未下载 996 部", undl["total"] == 996, undl["total"])
done = catalog_index.query(settings, "all", set(), "downloaded", False, 1, 24)
check("已下载 3 部", done["total"] == 3, done["total"])
part = catalog_index.query(settings, "all", set(), "partial", False, 1, 24)
check("部分下载 1 部", part["total"] == 1, part["total"])

print("6) 索引不可用时回退")
check("未建索引的 namespace 返回 None",
      catalog_index.query(settings, "ai-duanju", set(), "all", False, 1, 24) is None)

print("7) 状态接口")
status = catalog_index.status("all")
check("status.ready", status["ready"] is True)
check("status.items 为 1000", status["items"] == TOTAL, status["items"])
check("status.upstream_total 保留源站总数", status["total"] == TOTAL, status["total"])

print("")
if FAILS:
    print("失败 %d 项：%s" % (len(FAILS), "; ".join(FAILS)))
    sys.exit(1)
print("全部通过")
