"""自动追更：定时扫源站前 N 页，发现新作品 / 新分集就自动入队。

与 batch.py 同一取向——只负责「发现 + 入队」，下载仍走 DownloadManager
那条队列（并发、暂停、去重、失败重试都在那里）。要点：

- 首次开启只建立基线（记下当前每部作品的集数），不下载存量内容；
  之后的每轮扫描才把「新作品 / 新增集」入队，避免一开开关就全量下载。
- 基线与运行状态写在 data/auto.json，重启不丢；重启后按间隔继续。
- 与全量下载互斥：batch 在跑时本轮跳过，不两套同时打源站。
- 每轮入队作品数受 auto_max_per_scan 限制；超出部分不更新基线，
  下一轮接着补，不会漏。
"""

import json
import threading
import time
from pathlib import Path

from logs import log
from settings import DATA_DIR

STATE_PATH = DATA_DIR / "auto.json"
SCAN_PAGE_SIZE = 24
TICK_SECONDS = 5.0


class AutoDownloader:
    def __init__(self, store, source_factory, manager, batch_job=None, state_path=None):
        self.store = store
        self.source_factory = source_factory
        self.manager = manager
        self.batch_job = batch_job
        self.path = Path(state_path) if state_path else STATE_PATH
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._scanning = False
        self._scan_requested = False
        self._reset_requested = False
        self.state = self._blank()
        self._load()
        self._thread = threading.Thread(target=self._loop, name="auto-dl", daemon=True)
        self._thread.start()

    # ------------------------------------------------------------- state
    def _blank(self):
        return {
            "known": {},            # media_id -> {"title": str, "episodes": int}
            "baseline_done": False,
            "scans": 0,
            "last_scan_at": None,
            "last_scan_ts": None,
            "last_result": None,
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
        if not isinstance(state["known"], dict):
            state["known"] = {}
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
            log.warning("自动追更状态写入失败：%s", exc)

    # ------------------------------------------------------------ status
    def status(self):
        settings = self.store.get()
        enabled = bool(settings.get("auto_download"))
        interval = int(settings.get("auto_interval_minutes", 30))
        with self._lock:
            last_ts = self.state.get("last_scan_ts")
            payload = {
                "enabled": enabled,
                "scanning": self._scanning,
                "baseline_done": bool(self.state.get("baseline_done")),
                "known_count": len(self.state.get("known") or {}),
                "scans": int(self.state.get("scans") or 0),
                "last_scan_at": self.state.get("last_scan_at"),
                "last_result": self.state.get("last_result"),
                "error": self.state.get("error"),
                "interval_minutes": interval,
                "scan_pages": int(settings.get("auto_scan_pages", 3)),
                "max_per_scan": int(settings.get("auto_max_per_scan", 50)),
            }
        if enabled and last_ts:
            payload["next_scan_at"] = time.strftime(
                "%Y-%m-%d %H:%M:%S", time.localtime(float(last_ts) + interval * 60)
            )
        else:
            payload["next_scan_at"] = None
        return payload

    # ----------------------------------------------------------- control
    def toggle(self, enabled):
        enabled = bool(enabled)
        self.store.save({"auto_download": enabled})
        if enabled:
            with self._lock:
                first = not self.state.get("baseline_done")
            if first:
                log.info("自动追更开启：首轮只建立基线（记录现有集数），不下载存量内容")
            else:
                log.info("自动追更开启")
            self._wake.set()
        else:
            log.info("自动追更关闭")
        return self.status()

    def request_scan(self, reset=False):
        with self._lock:
            self._scan_requested = True
            if reset:
                self._reset_requested = True
        self._wake.set()
        return self.status()

    def _reset(self):
        with self._lock:
            self.state["known"] = {}
            self.state["baseline_done"] = False
            self.state["last_result"] = None
            self.state["error"] = None
        self._save()
        log.info("自动追更基线已重置：下一轮重新建立基线，不下载存量内容")

    # -------------------------------------------------------------- loop
    def _loop(self):
        while not self._stop.is_set():
            self._wake.wait(TICK_SECONDS)
            self._wake.clear()
            if self._stop.is_set():
                return
            try:
                settings = self.store.get()
                with self._lock:
                    manual = self._scan_requested
                    self._scan_requested = False
                    reset = self._reset_requested
                    self._reset_requested = False
                    last_ts = self.state.get("last_scan_ts")
                if reset:
                    self._reset()
                enabled = bool(settings.get("auto_download"))
                interval = max(5, int(settings.get("auto_interval_minutes", 30))) * 60
                due = enabled and (last_ts is None or time.time() - float(last_ts) >= interval)
                if manual or due:
                    self._scan(settings)
            except Exception as exc:  # noqa: BLE001 - 调度线程不能因单轮异常退出
                log.warning("自动追更调度异常：%s", str(exc)[:200])

    def _scan(self, settings):
        with self._lock:
            if self._scanning:
                return
            self._scanning = True
        try:
            if self.batch_job is not None and self.batch_job.is_active():
                with self._lock:
                    self.state["last_result"] = {"skipped": "全量下载进行中，本轮跳过"}
                self._save()
                log.info("自动追更：全量下载进行中，本轮跳过")
                return

            source = self.source_factory(settings)
            scan_pages = max(1, int(settings.get("auto_scan_pages", 3)))
            delay = min(float(settings.get("delay_seconds", 1.5) or 0), 5.0)
            seen = {}
            pages = 0
            for page in range(1, scan_pages + 1):
                data = source.list_items(page=page, size=SCAN_PAGE_SIZE, category="all")
                items = data.get("items") or []
                pages = int(data.get("pages") or pages or 0)
                for item in items:
                    media_id = str(item.get("id") or "").strip()
                    if media_id:
                        seen[media_id] = item
                if not items or (pages and page >= pages):
                    break
                if delay > 0:
                    time.sleep(delay)

            with self._lock:
                baseline = not self.state.get("baseline_done")
                known = self.state["known"]
            budget = max(1, int(settings.get("auto_max_per_scan", 50)))
            result = {
                "baseline": baseline,
                "seen": len(seen),
                "new_media": 0,
                "updated_media": 0,
                "episodes_queued": 0,
                "episodes_skipped": 0,
                "works_failed": 0,
                "deferred": 0,
            }

            for media_id, item in seen.items():
                title = str(item.get("title") or "")
                count = int(item.get("episode_count") or 0)
                entry = known.get(media_id)
                if baseline:
                    known[media_id] = {"title": title, "episodes": count}
                    continue
                if entry is None:
                    min_episode, is_new = 0, True
                elif count > int(entry.get("episodes") or 0):
                    min_episode, is_new = int(entry.get("episodes") or 0), False
                else:
                    if title:
                        entry["title"] = title
                    continue
                if budget <= 0:
                    result["deferred"] += 1
                    continue  # 不更新基线，下一轮接着补
                budget -= 1
                try:
                    max_ep, queued, skipped = self._enqueue(settings, media_id, min_episode)
                except Exception as exc:  # noqa: BLE001
                    result["works_failed"] += 1
                    log.warning("自动追更跳过「%s」：%s", title or media_id, str(exc)[:200])
                    continue
                known[media_id] = {"title": title, "episodes": max(max_ep, count)}
                result["episodes_queued"] += queued
                result["episodes_skipped"] += skipped
                if is_new:
                    result["new_media"] += 1
                else:
                    result["updated_media"] += 1
                if delay > 0:
                    time.sleep(delay)

            with self._lock:
                self.state["baseline_done"] = True
                self.state["scans"] = int(self.state.get("scans") or 0) + 1
                self.state["last_scan_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self.state["last_scan_ts"] = time.time()
                self.state["last_result"] = result
                self.state["error"] = None
            self._save()
            if baseline:
                log.info("自动追更基线建立：记录 %s 部作品的当前集数，未下载存量内容", len(seen))
            else:
                log.info("自动追更扫描完成：新作品 %s 部 / 更新 %s 部，入队 %s 集，跳过 %s 集，失败 %s 部，顺延 %s 部",
                         result["new_media"], result["updated_media"], result["episodes_queued"],
                         result["episodes_skipped"], result["works_failed"], result["deferred"])
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self.state["error"] = str(exc)[:200]
                self.state["last_scan_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                self.state["last_scan_ts"] = time.time()
            self._save()
            log.warning("自动追更扫描失败：%s", str(exc)[:200])
        finally:
            with self._lock:
                self._scanning = False

    def _enqueue(self, settings, media_id, min_episode=0):
        """取详情并把大于 min_episode 的分集入队；返回 (最大集号, 入队数, 跳过数)。"""
        detail = self.source_factory(settings).get_detail(media_id)
        numbers = sorted({
            int(entry["episode"]) for entry in (detail.get("episodes") or [])
            if str(entry.get("episode", "")).isdigit() and int(entry["episode"]) > min_episode
        })
        max_ep = max(
            (int(entry["episode"]) for entry in (detail.get("episodes") or [])
             if str(entry.get("episode", "")).isdigit()),
            default=0,
        )
        if not numbers:
            return max_ep, 0, 0
        result = self.manager.enqueue(detail, numbers, settings)
        skipped = int(result.get("skipped") or 0)
        # 与 batch 同口径：按「集数」计，不含封面/元数据副任务
        queued = max(0, len(numbers) - skipped)
        return max_ep, queued, skipped
