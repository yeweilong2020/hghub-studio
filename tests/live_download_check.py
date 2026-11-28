#!/usr/bin/env python3
"""对运行中的实例做一次真实下载冒烟测试。

用法：
    .venv/Scripts/python.exe tests/live_download_check.py http://<host>:8321 [MEDIA_ID]

BASE 也可用环境变量 HGHUB_BASE 给；默认 http://127.0.0.1:8321。
MEDIA_ID 省略时取目录第一项。只下第 1 集，避免拉全量。
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

BASE = (
    sys.argv[1] if len(sys.argv) > 1
    else os.environ.get("HGHUB_BASE", "http://127.0.0.1:8321")
).rstrip("/")
MEDIA_ID = sys.argv[2] if len(sys.argv) > 2 else None


def get(path: str):
    with urllib.request.urlopen(BASE + path, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def post(path: str, payload: dict):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read().decode("utf-8"))


def main() -> int:
    boot = get("/api/bootstrap")
    print("authorized =", boot["settings"].get("authorized"))

    media_id = MEDIA_ID
    if not media_id:
        items = get("/api/catalog").get("items") or []
        if not items:
            print("目录为空，无法测试")
            return 1
        media_id = items[0]["id"]
        print("选用作品", media_id, items[0].get("title") or items[0].get("name"))

    detail = get(f"/api/media/{media_id}")
    eps = detail.get("episodes") or []
    print("分集数 =", len(eps))
    if not eps:
        print("无分集，换一个作品再试")
        return 1
    ep = int(eps[0]["episode"])

    res = post("/api/download", {"media_id": media_id, "episodes": [ep]})
    print("入队 =", json.dumps(res, ensure_ascii=False)[:300])
    task_ids = res.get("task_ids") or res.get("tasks") or []
    if isinstance(task_ids, int):
        task_ids = [task_ids]

    deadline = time.time() + 420
    last = None
    while time.time() < deadline:
        tasks = get("/api/tasks?limit=20")
        items = tasks.get("items", tasks if isinstance(tasks, list) else [])
        mine = [t for t in items if not task_ids or t.get("id") in task_ids]
        if mine:
            t = mine[0]
            state = f'{t.get("status")} {t.get("progress")}%'
            if state != last:
                print("  任务", t.get("id"), state, (t.get("message") or "")[:120])
                last = state
            if t.get("status") in ("done", "failed", "canceled"):
                print("最终：", json.dumps(
                    {k: t.get(k) for k in ("id", "status", "message", "file", "size", "path")},
                    ensure_ascii=False))
                return 0 if t.get("status") == "done" else 2
        time.sleep(5)
    print("等待超时")
    return 1


if __name__ == "__main__":
    sys.exit(main())
