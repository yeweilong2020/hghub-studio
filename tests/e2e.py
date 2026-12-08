"""端到端自检：mock 上游 + 真实 Flask 服务 + 假 ffmpeg，验证目录/播放/下载链路。"""

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

TMP = Path(tempfile.mkdtemp(prefix="studio-e2e-"))
os.environ["DATA_DIR"] = str(TMP / "data")
os.environ["MEDIA_ROOT"] = str(TMP / "media")
os.environ["ALLOW_PRIVATE_HOSTS"] = "1"
os.environ["MOCK_PORT"] = "19091"

(TMP / "data").mkdir(parents=True, exist_ok=True)
(TMP / "media").mkdir(parents=True, exist_ok=True)
(TMP / "data" / "settings.json").write_text(json.dumps({
    "base_url": "http://127.0.0.1:19091",
    "referer": "http://127.0.0.1:19091/",
    "source_module": "sources.huangguo_source",
    "authorization_reference": "TEST-LICENSE-123456",
    "library_subdir": "library",
    "cover_hosts": ["127.0.0.1"],
    "workers": 1,
    "delay_seconds": 0,
    "codec_prefer": "h264",
    "categories": [{"id": "all", "label": "全部"}],
}, ensure_ascii=False), encoding="utf-8")

import requests  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

sys.path.insert(0, str(ROOT / "tests"))
import batch as batch_module  # noqa: E402
import mock_upstream  # noqa: E402
import app as studio  # noqa: E402
import tasks as tasks_module  # noqa: E402

BASE = "http://127.0.0.1:18092"
RESULTS = []


def check(name, condition, detail=""):
    RESULTS.append((name, bool(condition), detail))
    print(("PASS " if condition else "FAIL ") + name + ((" | " + detail) if detail else ""))


class FakePopen:
    def __init__(self, command, **kwargs):
        self.returncode = 0
        target = Path(command[command.index("-y") + 1])
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"\x00" * (2 * 1024 * 1024))
        self.stdout = iter([
            "out_time_ms=1000000\n",
            "speed=2.0x\n",
            "progress=continue\n",
        ])

    def wait(self, timeout=None):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass


class FakeSubprocess:
    Popen = FakePopen
    TimeoutExpired = subprocess.TimeoutExpired
    PIPE = subprocess.PIPE
    STDOUT = subprocess.STDOUT


tasks_module.subprocess = FakeSubprocess

mock_server = make_server("127.0.0.1", 19091, mock_upstream.app, threaded=True)
threading.Thread(target=mock_server.serve_forever, daemon=True).start()
studio_server = make_server("127.0.0.1", 18092, studio.app, threaded=True)
threading.Thread(target=studio_server.serve_forever, daemon=True).start()
time.sleep(0.6)


def get(path, **kwargs):
    return requests.get(BASE + path, timeout=30, **kwargs)


def post(path, payload=None):
    return requests.post(BASE + path, json=payload or {}, timeout=30)


try:
    boot = get("/api/bootstrap").json()
    check("bootstrap 返回源地址", boot["settings"]["base_url"] == "http://127.0.0.1:19091")
    check("bootstrap 授权状态", boot["settings"]["authorized"] is True)

    catalog = get("/api/catalog?page=1&size=10").json()
    check("目录返回 10 条", len(catalog["items"]) == 10, str(len(catalog["items"])))
    check("目录总数 30", catalog["total"] == 30, str(catalog["total"]))
    first = catalog["items"][0]
    check("卡片封面走代理", first["cover"]["url"].startswith("/api/cover?u="))

    detail = get("/api/media/12").json()
    check("详情 5 集", len(detail["episodes"]) == 5, str(len(detail["episodes"])))
    check("详情标题", detail["title"] == "测试作品 12", detail["title"])

    cover = get(first["cover"]["url"])
    check("封面可访问", cover.status_code == 200 and cover.content[:3] == b"\xff\xd8\xff", str(cover.status_code))
    check("封面类型", cover.headers.get("Content-Type") == "image/jpeg", cover.headers.get("Content-Type", ""))
    check("封面白名单拦截", get("/api/cover?u=http://evil.example/x.jpg").status_code == 404)

    play = get("/api/play/12/1").json()
    check("播放地址走代理", play["url"].startswith("/api/hls?u="), play["url"][:40])

    # 播放器依赖的 hls.js 必须能取到：曾经因为它没进构建上下文，线上播放全黑
    hls_js = get("/static/vendor/hls.min.js")
    check("hls.js 可访问", hls_js.status_code == 200 and len(hls_js.content) > 100000,
          "%s | %d B" % (hls_js.status_code, len(hls_js.content)))

    playlist = get(play["url"])
    check("m3u8 可访问", playlist.status_code == 200, str(playlist.status_code))
    raw_lines = [row.strip() for row in playlist.text.splitlines()]
    check("m3u8 已重写", "/api/hls?u=" in playlist.text and "seg0.ts" not in raw_lines)
    line = next((row for row in playlist.text.splitlines() if row.startswith("/api/hls?u=")), "")
    segment = get(line) if line else None
    check("分片可代理", segment is not None and segment.status_code == 200 and segment.content[:1] == b"\x47",
          str(segment.status_code if segment else "no-segment"))

    # 授权门禁已按要求移除：清空备注后仍应保持解锁
    cleared = post("/api/settings", {"authorization_reference": ""}).json()
    check("清空备注后仍解锁 authorized=true", cleared["authorized"] is True)
    allowed = post("/api/download", {"media_id": 12, "episodes": [5]})
    check("无备注也能下载 | 200", allowed.status_code == 200, str(allowed.status_code))

    post("/api/settings", {"authorization_reference": "TEST-LICENSE-123456"})
    queued = post("/api/download", {"media_id": 12, "episodes": [1, 2]})
    body = queued.json()
    check("下载入队成功", queued.status_code == 200 and body.get("requested") == 2
          and body.get("count") >= 2, str(body))
    check("作品目录不带数字编号 | %s" % Path(body["work_dir"]).name,
          not Path(body["work_dir"]).name[:1].isdigit(), Path(body["work_dir"]).name)

    deadline = time.time() + 30
    final = []
    while time.time() < deadline:
        data = get("/api/tasks?limit=50").json()
        final = data["items"]
        active = [row for row in final if row["status"] in ("queued", "running")]
        if not active:
            break
        time.sleep(0.4)

    statuses = {row["kind"] + ":" + str(row["episode"]): row["status"] for row in final}
    errors = {row["kind"] + ":" + str(row["episode"]): row["error"] for row in final if row["error"]}
    check("任务全部完成", all(row["status"] == "done" for row in final),
          str({key: value for key, value in statuses.items() if value != "done"}) + " | " + str(errors))
    # 第 5 集来自上面"无备注也能下载"的检查，因此是 3 个视频任务
    check("视频任务数", sum(1 for row in final if row["kind"] == "video") == 3,
          str([row["episode"] for row in final if row["kind"] == "video"]))

    work = Path(body["work_dir"])
    check("封面已落盘", (work / "cover.jpg").exists(), str(work))
    check("元数据已落盘", (work / "metadata.json").exists())
    check("第 1 集已落盘", (work / "S01E001.mp4").exists() and (work / "S01E001.mp4").stat().st_size > 1024 * 1024)
    check("第 2 集已落盘", (work / "S01E002.mp4").exists())
    metadata = json.loads((work / "metadata.json").read_text(encoding="utf-8"))
    check("元数据含 3 个视频", len(metadata["files"]["videos"]) == 3, str(metadata["files"]))
    check("元数据含授权号", metadata.get("authorization_reference") == "TEST-LICENSE-123456")

    # --- 已下载 / 已观看 标记 ---
    status = post("/api/library/status", {"items": [{"id": 12, "title": "测试作品 12", "total": 5}]}).json()
    entry = (status.get("items") or {}).get("12") or {}
    check("库状态记录已下载分集", sorted(entry.get("episodes") or []) == [1, 2, 5], str(entry))
    check("库状态未标全部完成", entry.get("complete") is False, str(entry))

    again = post("/api/download", {"media_id": 12, "episodes": [1, 2, 5]}).json()
    check("已下载分集不再重复入队", again.get("skipped") == 3 and not again.get("task_ids"), str(again))

    detail_done = get("/api/media/12").json()
    flags = {ep["episode"]: ep["downloaded"] for ep in detail_done.get("episodes", [])}
    check("详情标记已下载分集", flags.get(1) is True and flags.get(3) is False, str(flags))

    progress = post("/api/progress", {"media_id": 12, "episode": 3, "position": 40, "duration": 100})
    check("进度上报成功", progress.status_code == 200 and progress.json().get("ok"))
    latest = get("/api/progress?ids=12").json().get("items") or {}
    check("进度可读回", (latest.get("12") or {}).get("episode") == 3, str(latest))

    detail_watch = get("/api/media/12").json()
    check("详情标记看到第几集", detail_watch["library"]["watched"] == 3, str(detail_watch["library"]))

    # --- 标签筛选 / 下载状态筛选 ---
    tagged = get("/api/catalog?page=1&size=10&tag=古装").json()
    check("标签筛选只返回命中标签的作品",
          tagged.get("filtered") is True and tagged["items"]
          and all("古装" in (row.get("tags") or []) for row in tagged["items"]),
          str([row["id"] for row in tagged["items"]][:6]))
    check("标签筛选带回标签分布", bool(tagged.get("tags")), str((tagged.get("tags") or [])[:3]))

    missing_tag = get("/api/catalog?page=1&size=10&tag=根本没有这个标签").json()
    check("不存在的标签筛出空结果",
          missing_tag["items"] == [] and missing_tag.get("total") == 0,
          str(missing_tag.get("total")))

    partial_only = get("/api/catalog?page=1&size=50&state=partial&scan=10").json()
    partial_ids = [str(row["id"]) for row in partial_only["items"]]
    check("筛选「部分下载」包含作品 12", "12" in partial_ids, str(partial_ids[:8]))

    done_only = get("/api/catalog?page=1&size=50&state=downloaded&scan=10").json()
    check("筛选「已下载」不含未下完的作品 12",
          "12" not in [str(row["id"]) for row in done_only["items"]], str(len(done_only["items"])))

    undownloaded = get("/api/catalog?page=1&size=50&state=undownloaded&scan=10").json()
    undl_ids = [str(row["id"]) for row in undownloaded["items"]]
    check("筛选「未下载」排除作品 12 且带扫描范围",
          "12" not in undl_ids and undownloaded.get("scanned", 0) >= 10
          and undownloaded.get("exhausted") is True,
          "%s | scanned=%s" % (undl_ids[:6], undownloaded.get("scanned")))

    combo = get("/api/catalog?page=1&size=50&tag=都市&state=undownloaded&scan=10").json()
    check("标签 + 下载状态可组合筛选",
          all("都市" in (row.get("tags") or []) for row in combo["items"])
          and "12" not in [str(row["id"]) for row in combo["items"]],
          str([row["id"] for row in combo["items"]][:6]))

    paged = get("/api/catalog?page=2&size=4&tag=都市&scan=10").json()
    check("筛选结果也支持分页",
          len(paged["items"]) <= 4 and paged.get("pages", 0) >= 2,
          "page=%s pages=%s total=%s" % (paged.get("page"), paged.get("pages"), paged.get("total")))

    logs = get("/api/logs?limit=50").json()
    texts = " ".join(item["msg"] for item in logs.get("items", []))
    check("日志有下载记录", "下载完成" in texts, texts[-160:])
    check("日志有启动记录", "启动" in texts, texts[:80])

    # --- 队列暂停 / 继续 ---
    paused = post("/api/tasks/pause", {"paused": True})
    check("暂停队列返回 paused=true", paused.status_code == 200 and paused.json().get("paused") is True,
          str(paused.status_code))
    check("列表接口反映暂停状态", get("/api/tasks").json().get("paused") is True)

    # 暂停期间提交第 4 集，应一直停在 queued 不被领取
    post("/api/download", {"media_id": 12, "episodes": [4]})
    time.sleep(2.5)
    rows = get("/api/tasks?limit=50").json()["items"]
    ep4 = [row for row in rows if row["kind"] == "video" and row["episode"] == 4]
    check("暂停期间任务不被领取", bool(ep4) and ep4[0]["status"] == "queued", str(ep4)[:150])

    resumed = post("/api/tasks/pause", {"paused": False})
    check("继续队列返回 paused=false", resumed.json().get("paused") is False)
    check("列表接口反映继续状态", get("/api/tasks").json().get("paused") is False)

    deadline = time.time() + 20
    while time.time() < deadline:
        rows = get("/api/tasks?limit=50").json()["items"]
        ep4 = [row for row in rows if row["kind"] == "video" and row["episode"] == 4]
        if ep4 and ep4[0]["status"] == "done":
            break
        time.sleep(0.4)
    check("继续后暂停的任务跑完", bool(ep4) and ep4[0]["status"] == "done", str(ep4)[:150])

    # --- 全量下载：启动 / 暂停 / 继续 / 跑完 ---
    started = post("/api/batch/start")
    body = started.json()
    check("全量下载启动返回 running", started.status_code == 200 and body.get("status") == "running",
          str(body.get("status")))
    check("全量下载状态带进度字段", all(key in body for key in
          ("percent", "total", "done", "remaining", "speed", "eta_seconds")), str(sorted(body))[:160])

    deadline = time.time() + 25
    scanned = {}
    while time.time() < deadline:
        scanned = get("/api/batch").json()
        if scanned.get("works_seen", 0) >= 3:
            break
        time.sleep(0.3)
    check("全量下载扫到作品并入队", scanned.get("works_seen", 0) >= 3, str(scanned.get("works_seen")))
    check("全量下载累计入队集数", scanned.get("episodes_queued", 0) > 0, str(scanned.get("episodes_queued")))

    paused_batch = post("/api/batch/pause", {"paused": True}).json()
    check("全量下载可暂停", paused_batch.get("status") == "paused", str(paused_batch.get("status")))
    check("暂停时队列一起停", paused_batch.get("queue_paused") is True)
    page_at_pause = paused_batch.get("page", 0)
    time.sleep(2.0)
    still = get("/api/batch").json()
    check("暂停后不再继续扫页", still.get("page", 0) == page_at_pause,
          "%s -> %s" % (page_at_pause, still.get("page")))

    resumed_batch = post("/api/batch/start").json()
    check("全量下载可继续", resumed_batch.get("status") == "running", str(resumed_batch.get("status")))

    deadline = time.time() + 60
    final = {}
    while time.time() < deadline:
        final = get("/api/batch").json()
        if final.get("status") == "done":
            break
        time.sleep(0.5)
    check("全量下载最终跑完", final.get("status") == "done", str(final.get("status")))
    check("全量下载扫完全部页", final.get("page") == final.get("pages"), "%s/%s" % (final.get("page"), final.get("pages")))
    check("全量下载进度到 100%", float(final.get("percent") or 0) >= 99.0, str(final.get("percent")))
    check("全量下载完成数等于队列总数", final.get("done") == final.get("total"),
          "%s/%s" % (final.get("done"), final.get("total")))
    check("全量下载记录结束时间", bool(final.get("finished_at")), str(final.get("finished_at")))

    # 全量下载跑过后，多数作品应该已经落盘
    status = post("/api/library/status", {"items": [{"id": "1", "title": "测试作品 01"},
                                                   {"id": "2", "title": "测试作品 02"}]}).json()
    lib = status.get("items") or {}
    check("全量下载后作品已落盘",
          any((lib.get(key) or {}).get("downloaded", 0) > 0 for key in ("1", "2")), str(status)[:200])

    # --- 速度采样与格式化 ---
    check("速度格式化 MB/s", tasks_module.fmt_speed(3.5 * 1048576) == "3.5 MB/s",
          tasks_module.fmt_speed(3.5 * 1048576))
    check("速度格式化 KB/s", tasks_module.fmt_speed(2048) == "2 KB/s", tasks_module.fmt_speed(2048))
    studio.manager.rates[999999] = (time.monotonic(), 2 * 1048576)
    studio.manager.rates[999998] = (time.monotonic(), 1048576)
    agg = studio.manager.aggregate_speed()
    studio.manager.rates.clear()
    check("多路速度可汇总", abs(agg["bytes_per_second"] - 3 * 1048576) < 1024 and agg["active"] == 2,
          str(agg))

    # 实时采样断档时用近一分钟平均兜底：界面不该跳成「—」
    studio.manager.rates.clear()
    studio.manager.recent_bytes.clear()
    studio.manager.note_bytes(60 * 1048576)
    agg = studio.manager.aggregate_speed()
    text = batch_module.BatchDownloader._speed_text(agg)
    check("无实时采样时给平均速度", agg["bytes_per_second"] == 0 and agg["avg_bytes_per_second"] > 0,
          str(agg))
    check("平均速度带 ≈ 前缀", text.startswith("≈") and "MB/s" in text, text)
    empty = batch_module.BatchDownloader._speed_text(
        {"bytes_per_second": 0, "active": 0, "avg_bytes_per_second": 0})
    check("完全空闲时速度为空", empty == "", repr(empty))

    # 剩余时间按「剩余集数 × 平均体积 ÷ 速度」估，而不是按已用时间拍脑袋
    eta = studio.batch_job._eta({}, 10, 100, {"bytes_per_second": 4 * 1048576})
    avg = studio.manager.video_size_stats()["avg"] or 0
    check("剩余时间按字节估算", avg > 0 and eta == int(100 * avg / (4 * 1048576)),
          "eta=%s avg=%.0f" % (eta, avg))

    # --- 失败重试 ---
    def add_task(status="failed", attempt=0):
        with studio.manager.lock:
            cursor = studio.manager.conn.execute(
                "INSERT INTO tasks (media_id, episode, kind, title, work_dir, target, payload,"
                " status, attempt, retry_at, created_at, updated_at)"
                " VALUES ('retry-test', 1, 'video', '重试测试', '/tmp', '/tmp/x.mp4', NULL,"
                " ?, ?, 0, '2026-12-01 00:00:00', '2026-12-01 00:00:00')",
                (status, attempt),
            )
            studio.manager.conn.commit()
            return cursor.lastrowid

    def task_row(task_id):
        with studio.manager.lock:
            row = studio.manager.conn.execute(
                "SELECT status, attempt, retry_at, error FROM tasks WHERE id=?", (task_id,)
            ).fetchone()
        return dict(row) if row else {}

    tid = add_task()
    result = post("/api/tasks/retry", {}).json()
    row = task_row(tid)
    # 后台线程可能立刻把它领走（queued → running），两种都算重试成功
    check("失败任务可重新入队",
          result.get("count", 0) >= 1 and row.get("status") in ("queued", "running")
          and row.get("attempt") == 0 and not row.get("error"),
          "%s %s" % (result, row))

    tid = add_task()
    outcome = studio.manager._fail({"id": tid, "attempt": 0, "title": "重试测试"}, "连接超时")
    row = task_row(tid)
    check("可重试错误按退避排队", outcome == "retry" and row.get("status") == "queued"
          and row.get("attempt") == 1 and row.get("retry_at", 0) > time.time(),
          "%s %s" % (outcome, row))
    claimed = studio.manager._claim(("video",))
    check("退避中的任务不会被立刻领走", claimed is None or claimed["id"] != tid, str(claimed))

    tid = add_task()
    outcome = studio.manager._fail({"id": tid, "attempt": 0, "title": "重试测试"}, "没有可用的播放地址")
    check("确定性错误直接判失败", outcome == "failed" and task_row(tid).get("status") == "failed",
          str(task_row(tid)))

    tid = add_task(attempt=2)
    outcome = studio.manager._fail({"id": tid, "attempt": 2, "title": "重试测试"}, "连接超时")
    check("重试次数用尽后判失败", outcome == "failed" and task_row(tid).get("status") == "failed",
          str(task_row(tid)))

    with studio.manager.lock:
        studio.manager.conn.execute("DELETE FROM tasks WHERE media_id='retry-test'")
        studio.manager.conn.commit()

    # --- 2.6.0：未下载优先排序 ---
    sorted_catalog = get("/api/catalog?page=1&size=10").json()
    check("未下载优先默认开启", sorted_catalog.get("sorted") is True, str(sorted_catalog.get("sorted")))
    ranks = []
    for item in sorted_catalog["items"]:
        lib = item.get("library") or {}
        done = int(lib.get("downloaded") or 0)
        total = int(lib.get("total") or item.get("episode_count") or 0)
        ranks.append(0 if done <= 0 else (2 if total > 0 and done >= total else 1))
    check("目录按下载状态排序", ranks == sorted(ranks), str(ranks))

    off = post("/api/settings", {"undownloaded_first": False}).json()
    check("排序开关可关闭", off.get("undownloaded_first") is False)
    plain = get("/api/catalog?page=1&size=10").json()
    check("关闭后回到源站顺序", not plain.get("sorted") and "stale" in plain, str(plain.get("sorted")))
    post("/api/settings", {"undownloaded_first": True})

    # --- 2.6.0：自动追更 ---
    auto0 = get("/api/auto").json()
    check("自动追更默认关闭", auto0.get("enabled") is False, str(auto0.get("enabled")))
    auto1 = post("/api/auto/toggle", {"enabled": True}).json()
    check("自动追更可开启", auto1.get("enabled") is True)
    post("/api/auto/scan", {})
    deadline = time.time() + 30
    auto2 = {}
    while time.time() < deadline:
        auto2 = get("/api/auto").json()
        if auto2.get("scans", 0) >= 1 and not auto2.get("scanning"):
            break
        time.sleep(0.3)
    result = auto2.get("last_result") or {}
    # 开启开关后调度线程可能立即自扫一轮基线，手动扫描是第二轮；
    # 两轮都不该入队任何内容，这里断言累计事实而不是绑定某一轮
    check("首轮追更只建立基线", auto2.get("baseline_done") is True
          and result.get("episodes_queued", 0) == 0
          and result.get("new_media", 0) == 0 and result.get("updated_media", 0) == 0,
          str(result))
    check("基线记录作品数", auto2.get("known_count", 0) > 0, str(auto2.get("known_count")))
    auto3 = post("/api/auto/toggle", {"enabled": False}).json()
    check("自动追更可关闭", auto3.get("enabled") is False)
finally:
    studio_server.shutdown()
    mock_server.shutdown()

failed = [name for name, ok, _ in RESULTS if not ok]
print("\n%d checks, %d failed" % (len(RESULTS), len(failed)))
if failed:
    print("FAILED: " + ", ".join(failed))
    sys.exit(1)
print("ALL CHECKS PASSED | temp=%s" % TMP)
