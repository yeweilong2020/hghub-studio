"""全量下载：按目录逐页扫出作品，把所有分集塞进下载队列。

这里刻意**不**另建一套下载器 —— 只负责「发现 + 入队」，真正的下载仍然走
`DownloadManager` 的那条队列（并发、暂停、去重、失败重试都在那里）。好处是：

- 全量下载和手动下载共用一条队列，不会两套抢带宽、也不会把同一集下两遍；
- 暂停只是「不再往队列里塞」，已经入队的照旧跑完，恢复时从断点那一页继续；
- 状态写在 `data/batch.json`，容器重启不丢扫描进度（重启后先停在暂停态，等人点继续）。
"""

import json
import threading
import time
from pathlib import Path

from logs import log
from settings import DATA_DIR

STATE_PATH = DATA_DIR / "batch.json"
SCAN_PAGE_SIZE = 24
SAVE_EVERY_WORKS = 12


class BatchDownloader:
    def __init__(self, store, source_factory, manager, state_path=None, page_size=SCAN_PAGE_SIZE):
        self.store = store
        self.source_factory = source_factory
        self.manager = manager
        self.page_size = max(1, int(page_size))
        self.path = Path(state_path) if state_path else STATE_PATH
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread = None
        self._dirty = 0
        self.state = self._blank()
        self._load()

    # ------------------------------------------------------------- state
    def _blank(self):
        return {
            "status": "idle",       # idle / running / paused / done / error
            "phase": "scan",        # scan / drain / done
            "page": 0,
            "pages": 0,
            "works_seen": 0,
            "works_failed": 0,
            "episodes_queued": 0,
            "episodes_skipped": 0,
            "percent_peak": 0.0,
            "started_at": None,
            "finished_at": None,
            "error": None,
        }

    def _load(self):
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if not isinstance(raw, dict):
            return
        state = self._blank()
        for key in state:
            if key in raw:
                state[key] = raw[key]
        if state["status"] == "running":
            # 线程随进程一起没了，降级成暂停，避免"显示在跑实际不动"
            state["status"] = "paused"
            state["error"] = "服务重启，已暂停（点继续接着扫）"
        self.state = state

    def _save(self):
        with self._lock:
            snapshot = dict(self.state)
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.path)
        except OSError as exc:
            log.warning("全量下载状态写入失败：%s", exc)

    # ------------------------------------------------------------ status
    def status(self):
        with self._lock:
            state = dict(self.state)
        queue = self.manager.stats()
        counts = queue["counts"]
        speed = self.manager.aggregate_speed()
        done = int(counts.get("done", 0))
        failed = int(counts.get("failed", 0))
        remaining = int(counts.get("queued", 0)) + int(counts.get("running", 0))
        total = done + failed + remaining
        percent = (100.0 * (done + failed) / total) if total else 0.0
        # 扫描阶段总任务数一直在涨，占比会来回跳；这里只让它往前走，别倒退
        with self._lock:
            peak = max(float(self.state.get("percent_peak") or 0.0), min(100.0, percent))
            if peak > float(self.state.get("percent_peak") or 0.0):
                self.state["percent_peak"] = round(peak, 1)
        percent = peak
        payload = dict(state)
        payload.update({
            "queue": counts,
            "done": done,
            "failed": failed,
            "remaining": remaining,
            "total": total,
            "percent": round(min(100.0, percent), 1),
            "speed": self._speed_text(speed),
            "speed_bps": round(float(speed.get("bytes_per_second") or 0), 1),
            "speed_avg_bps": round(float(speed.get("avg_bytes_per_second") or 0), 1),
            "active": speed["active"],
            "queue_paused": queue["paused"],
            "eta_seconds": self._eta(state, done + failed, remaining, speed),
        })
        return payload

    @staticmethod
    def _human(bps):
        bps = max(0.0, float(bps or 0))
        if bps >= 1048576:
            return "%.1f MB/s" % (bps / 1048576)
        if bps >= 1024:
            return "%.0f KB/s" % (bps / 1024)
        return "%.0f B/s" % bps

    @classmethod
    def _speed_text(cls, speed):
        live = float(speed.get("bytes_per_second") or 0)
        if live > 0:
            text = cls._human(live)
            if speed.get("active", 0) > 1:
                text += "（%d 路）" % speed["active"]
            return text
        # 实时采样断了（正好在下一集还没起来的空档）：退回近一分钟平均，别让界面跳成「—」
        avg = float(speed.get("avg_bytes_per_second") or 0)
        return ("≈" + cls._human(avg)) if avg > 0 else ""

    def _eta(self, state, finished, remaining, speed=None):
        if not remaining:
            return 0
        # 优先按字节算：剩下多少集 × 已下图平均体积 ÷ 实际速度。
        # 早期按「已用时间 / 已完成集数」推，一旦中间停过或者几集体积差很多，就会偏出去好几倍。
        if speed:
            # 优先用近一分钟平均：实时速度一秒一个样，直接拿它算剩余时间会 1.8 天↔6 天来回跳
            live = float(speed.get("bytes_per_second") or 0)
            avg_bps = float(speed.get("avg_bytes_per_second") or 0)
            bps = avg_bps if avg_bps > 0 else live
            sizes = self.manager.video_size_stats()
            avg = float(sizes.get("avg") or 0)
            if bps > 0 and avg > 0:
                return int(remaining * avg / bps)
        started = state.get("started_at")
        if not started or finished <= 0:
            return None
        try:
            started_ts = time.mktime(time.strptime(started, "%Y-%m-%d %H:%M:%S"))
        except (ValueError, OverflowError):
            return None
        elapsed = max(1.0, time.time() - started_ts)
        return int(remaining * elapsed / finished)

    # ----------------------------------------------------------- control
    def start(self):
        with self._lock:
            alive = bool(self._thread and self._thread.is_alive())
            if alive:
                if self.state["status"] == "paused":
                    self.state["status"] = "running"
                    self.state["error"] = None
                    self._save()
                    self.manager.set_paused(False)
                    self._wake.set()
                    log.info("全量下载继续（从第 %s 页）", self.state["page"])
                return self.status()

            self.state = self._blank()
            self.state.update({
                "status": "running",
                "phase": "scan",
                "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            })
            self._save()
            self._stop.clear()
            self._thread = threading.Thread(target=self._run, name="batch-dl", daemon=True)
            self._thread.start()
        self.manager.set_paused(False)
        log.info("全量下载开始：逐页扫描目录并全部入队")
        return self.status()

    def pause(self, paused=True):
        with self._lock:
            alive = bool(self._thread and self._thread.is_alive())
            if paused:
                if self.state["status"] == "running":
                    self.state["status"] = "paused"
                    self._save()
                    log.info("全量下载暂停（已扫到第 %s 页）", self.state["page"])
                # 队列一起停，否则暂停了还在往下下
                self.manager.set_paused(True)
            else:
                if alive and self.state["status"] == "paused":
                    self.state["status"] = "running"
                    self.state["error"] = None
                    self._save()
                    self.manager.set_paused(False)
                    self._wake.set()
                    log.info("全量下载继续")
        return self.status()

    def is_active(self):
        with self._lock:
            return self.state["status"] in ("running", "paused")

    # -------------------------------------------------------------- loop
    def _running(self):
        with self._lock:
            return self.state["status"] == "running"

    def _wait_if_paused(self):
        while not self._stop.is_set() and not self._running():
            self._wake.wait(0.8)
            self._wake.clear()

    def _run(self):
        try:
            pages = 0
            while not self._stop.is_set():
                self._wait_if_paused()
                if self._stop.is_set():
                    return
                with self._lock:
                    page = int(self.state["page"]) + 1
                settings = self.store.get()
                source = self.source_factory(settings)
                try:
                    data = source.list_items(page=page, size=self.page_size, category="all")
                except Exception as exc:  # noqa: BLE001
                    self._fail("第 %s 页读取失败：%s" % (page, str(exc)[:200]))
                    return

                items = data.get("items") or []
                pages = int(data.get("pages") or pages or 0)
                with self._lock:
                    self.state["pages"] = pages
                    self.state["page"] = page
                if not items:
                    break

                delay = float(settings.get("delay_seconds", 1.2) or 0)
                for item in items:
                    if self._stop.is_set():
                        return
                    self._wait_if_paused()
                    if self._stop.is_set():
                        return
                    self._enqueue_work(item, settings)
                    if delay > 0:
                        time.sleep(min(delay, 5.0))
                self._save()
                if pages and page >= pages:
                    break

            # 扫描结束：等队列消化完，再收尾
            with self._lock:
                if self.state["status"] != "running":
                    return
                self.state["phase"] = "drain"
                self._save()
            while not self._stop.is_set():
                self._wait_if_paused()
                if self._stop.is_set():
                    return
                counts = self.manager.stats()["counts"]
                if not (counts.get("queued") or counts.get("running")):
                    break
                self._wake.wait(2.0)
                self._wake.clear()

            with self._lock:
                if self.state["status"] == "running":
                    self.state["status"] = "done"
                    self.state["phase"] = "done"
                    self.state["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    self._save()
            log.info("全量下载结束：扫 %s 页 / %s 部作品，入队 %s 集，跳过已下载 %s 集，失败 %s 部",
                     self.state["page"], self.state["works_seen"], self.state["episodes_queued"],
                     self.state["episodes_skipped"], self.state["works_failed"])
        except Exception as exc:  # noqa: BLE001
            self._fail("扫描线程异常：%s" % str(exc)[:200])

    def _fail(self, message):
        with self._lock:
            self.state["status"] = "error"
            self.state["error"] = message
            self.state["finished_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            self._save()
        log.error("全量下载中止：%s", message)

    def _enqueue_work(self, item, settings):
        media_id = str(item.get("id") or "").strip()
        if not media_id:
            return
        try:
            detail = self.source_factory(settings).get_detail(media_id)
            episodes = sorted({
                int(entry["episode"]) for entry in (detail.get("episodes") or [])
                if str(entry.get("episode", "")).isdigit() and int(entry["episode"]) > 0
            })
            if not episodes:
                raise RuntimeError("没有可下载的分集")
            result = self.manager.enqueue(detail, episodes, settings)
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.state["works_seen"] += 1
                self.state["works_failed"] += 1
            log.warning("全量下载跳过「%s」：%s", item.get("title") or media_id, str(exc)[:200])
            return

        skipped = int(result.get("skipped") or 0)
        queued = max(0, len(episodes) - skipped)
        with self._lock:
            self.state["works_seen"] += 1
            self.state["episodes_queued"] += queued
            self.state["episodes_skipped"] += skipped
            self._dirty += 1
            if self._dirty >= SAVE_EVERY_WORKS:
                self._dirty = 0
                self._save()
