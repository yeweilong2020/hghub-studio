"""下载队列：视频、封面、元数据三类任务，SQLite 持久化。"""

import collections
import json
import os
import queue
import sqlite3
import subprocess
import threading
import time
from pathlib import Path

import hls
import library
from logs import log
from settings import DATA_DIR

DB_PATH = DATA_DIR / "tasks.db"

# 封面 / 元数据用的小线程数：它们很小、也不占下载槽，单独跑才不会被视频任务饿死，反之亦然
SIDE_THREADS = 2

# 失败重试：最多试 3 次，退避 15s / 60s / 180s。之后停在 failed，等手动「重试失败」
MAX_ATTEMPTS = 3
RETRY_BACKOFF = (15, 60, 180)
# 这些是明确的确定性错误，重试只是白烧带宽和时间
NON_RETRYABLE = ("没有可用的播放地址", "文件已存在", "HTTP 404")

# ffmpeg 超过这个秒数没有任何输出就判为卡死，杀掉重来，不永久占用 worker
FFMPEG_STALL_SECONDS = 180

SCHEMA = """
CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    media_id TEXT NOT NULL,
    episode INTEGER NOT NULL DEFAULT 0,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    work_dir TEXT NOT NULL,
    target TEXT,
    payload TEXT,
    status TEXT NOT NULL DEFAULT 'queued',
    progress REAL NOT NULL DEFAULT 0,
    speed TEXT,
    error TEXT,
    size INTEGER NOT NULL DEFAULT 0,
    attempt INTEGER NOT NULL DEFAULT 0,
    retry_at REAL NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, kind);
CREATE INDEX IF NOT EXISTS idx_tasks_media ON tasks(media_id, episode);
"""

# 老库升级：2.5.0 之前没有这两列
MIGRATIONS = (
    ("attempt", "ALTER TABLE tasks ADD COLUMN attempt INTEGER NOT NULL DEFAULT 0"),
    ("retry_at", "ALTER TABLE tasks ADD COLUMN retry_at REAL NOT NULL DEFAULT 0"),
)


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def fmt_speed(bps):
    """字节速率转人话：3.4 MB/s。"""
    bps = max(0.0, float(bps or 0))
    if bps >= 1048576:
        return "%.1f MB/s" % (bps / 1048576)
    if bps >= 1024:
        return "%.0f KB/s" % (bps / 1024)
    if bps > 0:
        return "%.0f B/s" % bps
    return "—"


class ConcurrencyGate:
    def __init__(self, limit=1):
        self.limit = limit
        self.active = 0
        self.cond = threading.Condition()

    def set_limit(self, value):
        with self.cond:
            self.limit = max(1, min(int(value), 2))
            self.cond.notify_all()

    def __enter__(self):
        with self.cond:
            while self.active >= self.limit:
                self.cond.wait(timeout=1.0)
            self.active += 1
        return self

    def __exit__(self, *exc):
        with self.cond:
            self.active -= 1
            self.cond.notify_all()


class DownloadManager:
    def __init__(self, settings_store, source_factory, threads=2):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.store = settings_store
        self.source_factory = source_factory
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.executescript(SCHEMA)
            columns = {row["name"] for row in self.conn.execute("PRAGMA table_info(tasks)")}
            for name, sql in MIGRATIONS:
                if name not in columns:
                    self.conn.execute(sql)
                    log.info("任务表补列 %s", name)
            self.conn.execute(
                "UPDATE tasks SET status='queued', updated_at=? WHERE status='running'",
                (_now(),),
            )
            self.conn.commit()
        self.gate = ConcurrencyGate(1)
        self.cancel_flags = {}
        self.processes = {}
        # 每个下载中的任务最近一次采样到的字节速率：(monotonic, bytes/s)
        self.rates = {}
        # 已完成分集的字节流水，用来在没有实时采样时给出「近一分钟平均速度」
        self.recent_bytes = collections.deque(maxlen=400)
        self.paused = False
        self._last_start = 0.0
        self._stop = threading.Event()
        # 视频独占「下载槽」，封面/元数据走独立的小线程池。
        # 以前三类任务共用一条队列 + metadata/cover 优先，结果 5000 多集视频永远抢不到槽，
        # 表现就是「速度一直是 —」。
        for index in range(max(1, threads)):
            thread = threading.Thread(target=self._video_worker, name="dl-%d" % index, daemon=True)
            thread.start()
        for index in range(SIDE_THREADS):
            thread = threading.Thread(target=self._side_worker, name="side-%d" % index, daemon=True)
            thread.start()

    # ------------------------------------------------------------- enqueue
    def enqueue(self, detail, episodes, settings, force=False):
        folder = library.work_dir(settings, detail["id"], detail["title"])
        folder_str = str(folder)
        episodes = sorted({int(item) for item in episodes if int(item) > 0})
        skipped = 0
        if not force:
            # 盘上已有完整文件的集直接跳过，避免重复下载
            present = library.scan_episodes(settings, detail["id"], detail["title"])
            kept = [episode for episode in episodes if episode not in present]
            skipped = len(episodes) - len(kept)
            episodes = kept
        created = []
        with self.lock:
            existing = {
                (row["kind"], row["episode"])
                for row in self.conn.execute(
                    "SELECT kind, episode FROM tasks WHERE media_id=? AND status IN ('queued','running')",
                    (str(detail["id"]),),
                )
            }
            rows = []
            has_cover = any(True for _ in folder.glob("cover.*"))
            if (detail.get("cover") and detail["cover"].get("raw")
                    and ("cover", 0) not in existing and not has_cover):
                rows.append((
                    str(detail["id"]), 0, "cover", detail["title"], folder_str,
                    str(folder), json.dumps({"cover": detail["cover"]["raw"]}, ensure_ascii=False),
                ))
            if ("metadata", -1) not in existing and not (folder / "metadata.json").exists():
                rows.append((
                    str(detail["id"]), -1, "metadata", detail["title"], folder_str,
                    str(folder / "metadata.json"),
                    json.dumps({"detail": detail}, ensure_ascii=False),
                ))
            for episode in episodes:
                if ("video", episode) in existing:
                    continue
                target = folder / ("S01E%03d.mp4" % episode)
                rows.append((
                    str(detail["id"]), episode, "video",
                    "%s · 第 %d 集" % (detail["title"], episode),
                    folder_str, str(target), None,
                ))
            for row in rows:
                cursor = self.conn.execute(
                    "INSERT INTO tasks (media_id, episode, kind, title, work_dir, target, payload,"
                    " status, created_at, updated_at) VALUES (?,?,?,?,?,?,?, 'queued', ?, ?)",
                    row + (_now(), _now()),
                )
                created.append(cursor.lastrowid)
            self.conn.commit()
            self.cond.notify_all()
        if created:
            log.info("入队 %s 个任务：%s（第 %s 集）", len(created), detail["title"],
                     ",".join(str(item) for item in episodes[:12]) + ("…" if len(episodes) > 12 else ""))
        if skipped:
            log.info("跳过已下载分集 %s 个：%s", skipped, detail["title"])
        return {"task_ids": created, "work_dir": folder_str, "skipped": skipped}

    # --------------------------------------------------------------- query
    def list_tasks(self, limit=80):
        with self.lock:
            rows = self.conn.execute(
                "SELECT id, media_id, episode, kind, title, work_dir, target, status,"
                " progress, speed, error, size, attempt, retry_at, created_at, updated_at"
                " FROM tasks ORDER BY id DESC LIMIT ?",
                (max(1, min(int(limit), 300)),),
            ).fetchall()
            summary_rows = self.conn.execute(
                "SELECT status, COUNT(*) AS count FROM tasks GROUP BY status"
            ).fetchall()
            paused = self.paused
        summary = {row["status"]: row["count"] for row in summary_rows}
        return {"items": [dict(row) for row in rows], "summary": summary, "paused": paused}

    def cancel(self, task_id):
        with self.lock:
            row = self.conn.execute("SELECT status FROM tasks WHERE id=?", (task_id,)).fetchone()
            if not row:
                return False
            if row["status"] == "queued":
                self.conn.execute(
                    "UPDATE tasks SET status='cancelled', updated_at=? WHERE id=?",
                    (_now(), task_id),
                )
                self.conn.commit()
            elif row["status"] == "running":
                self.cancel_flags[task_id] = True
            return True

    def clear_finished(self):
        with self.lock:
            self.conn.execute(
                "DELETE FROM tasks WHERE status IN ('done','cancelled','failed')"
            )
            self.conn.commit()

    def retry_failed(self, ids=None):
        """把失败的任务放回队列重下。ids 为空就是全部失败任务。"""
        with self.lock:
            if ids:
                marks = ",".join("?" * len(ids))
                cursor = self.conn.execute(
                    "UPDATE tasks SET status='queued', attempt=0, retry_at=0, error=NULL,"
                    " progress=0, speed=NULL, updated_at=?"
                    " WHERE status='failed' AND id IN (%s)" % marks,
                    [_now()] + [int(item) for item in ids],
                )
            else:
                cursor = self.conn.execute(
                    "UPDATE tasks SET status='queued', attempt=0, retry_at=0, error=NULL,"
                    " progress=0, speed=NULL, updated_at=? WHERE status='failed'",
                    (_now(),),
                )
            count = cursor.rowcount or 0
            self.conn.commit()
            self.cond.notify_all()
        if count:
            log.info("重新入队 %s 个失败任务", count)
        return count

    def _fail(self, task, error):
        """失败先按退避重试，试满了才落到 failed 等人来点「重试失败」。"""
        message = str(error)[:500]
        attempt = int(task.get("attempt") or 0) + 1
        retryable = not any(token in message for token in NON_RETRYABLE)
        if retryable and attempt < MAX_ATTEMPTS:
            delay = RETRY_BACKOFF[min(attempt - 1, len(RETRY_BACKOFF) - 1)]
            with self.lock:
                self.conn.execute(
                    "UPDATE tasks SET status='queued', attempt=?, retry_at=?, error=?,"
                    " progress=0, speed=NULL, updated_at=? WHERE id=?",
                    (attempt, time.time() + delay, "第 %d 次失败：%s" % (attempt, message),
                     _now(), task["id"]),
                )
                self.conn.commit()
            log.warning("任务 #%s 第 %s 次失败，%s 秒后重试「%s」：%s",
                        task["id"], attempt, delay, task["title"], message[:160])
            return "retry"
        with self.lock:
            self.conn.execute(
                "UPDATE tasks SET status='failed', attempt=?, retry_at=0, error=?, updated_at=?"
                " WHERE id=?",
                (attempt, ("第 %d 次失败：%s" % (attempt, message)) if attempt > 1 else message,
                 _now(), task["id"]),
            )
            self.conn.commit()
        with self.cond:
            self.cond.notify_all()
        log.error("任务 #%s 放弃「%s」：%s", task["id"], task["title"], message[:200])
        return "failed"

    def set_paused(self, paused):
        """暂停/继续整条队列：只影响领取新任务，正在下载的那一集让它跑完。"""
        with self.cond:
            self.paused = bool(paused)
            self.cond.notify_all()
        log.info("下载队列已%s", "暂停" if self.paused else "继续")
        return self.paused

    # -------------------------------------------------------------- stats
    def video_size_stats(self):
        """已下载分集的平均体积：给剩余时间按字节算，比按集数拍脑袋准得多。"""
        with self.lock:
            row = self.conn.execute(
                "SELECT COUNT(*) AS count, AVG(size) AS avg FROM tasks"
                " WHERE kind='video' AND status='done' AND size > 1048576"
            ).fetchone()
        return {"count": int(row["count"] or 0), "avg": float(row["avg"] or 0)}

    def stats(self, kind="video"):
        """队列计数（按状态）+ 暂停标记，给全量下载算进度用。"""
        with self.lock:
            rows = self.conn.execute(
                "SELECT status, COUNT(*) AS count FROM tasks WHERE kind=? GROUP BY status",
                (kind,),
            ).fetchall()
            paused = self.paused
        return {"counts": {row["status"]: row["count"] for row in rows}, "paused": paused}

    def note_bytes(self, size):
        """记一笔已完成分集的字节数，给近一分钟平均速度用。"""
        try:
            size = int(size)
        except (TypeError, ValueError):
            return
        if size <= 0:
            return
        with self.lock:
            self.recent_bytes.append((time.monotonic(), size))

    def aggregate_speed(self, window=6.0, avg_window=60.0):
        """所有下载中的任务加起来的速度；超过 window 秒没更新的采样视为已结束。

        另外给一个近 avg_window 秒的平均吞吐：单集下完、下一集还没起来的那几秒里，
        实时采样是 0，界面上就会闪成「—」，用平均速度兜一下更稳。
        """
        now = time.monotonic()
        total = 0.0
        active = 0
        with self.lock:
            for task_id, (stamp, bps) in list(self.rates.items()):
                if now - stamp > window:
                    self.rates.pop(task_id, None)
                    continue
                total += bps
                active += 1
            while self.recent_bytes and now - self.recent_bytes[0][0] > avg_window:
                self.recent_bytes.popleft()
            moved = float(sum(item[1] for item in self.recent_bytes))
        avg = moved / avg_window if moved > 0 else 0.0
        return {"bytes_per_second": total, "active": active,
                "avg_bytes_per_second": avg}

    # -------------------------------------------------------------- worker
    def _idle_wait(self, seconds=1.5):
        with self.cond:
            self.cond.wait(timeout=seconds)

    def _video_worker(self):
        """只领视频任务，并且先占下载槽再领，避免领到任务却卡在闸门上。"""
        while not self._stop.is_set():
            settings = self.store.get()
            self.gate.set_limit(settings.get("workers", 1))
            task = None
            with self.gate:
                task = self._claim(("video",))
                if task:
                    self._run(task, settings)
            if not task:
                self._idle_wait(1.5)

    def _side_worker(self):
        """封面 / 元数据：不占下载槽，随到随做。"""
        while not self._stop.is_set():
            task = self._claim(("metadata", "cover"))
            if not task:
                self._idle_wait(2.0)
                continue
            self._run(task, self.store.get())

    def _run(self, task, settings):
        try:
            self._execute(task, settings)
        except Exception as exc:  # noqa: BLE001
            self._fail(task, exc)
        finally:
            self.cancel_flags.pop(task["id"], None)
            self.processes.pop(task["id"], None)
            with self.lock:
                self.rates.pop(task["id"], None)

    def _claim(self, kinds=("metadata", "cover", "video")):
        marks = ",".join("?" * len(kinds))
        with self.lock:
            if self.paused:
                return None
            row = self.conn.execute(
                "SELECT * FROM tasks WHERE status='queued' AND kind IN (%s) AND retry_at <= ?"
                " ORDER BY CASE kind WHEN 'metadata' THEN 0 WHEN 'cover' THEN 1 ELSE 2 END, id"
                " LIMIT 1" % marks,
                tuple(kinds) + (time.time(),),
            ).fetchone()
            if not row:
                return None
            self.conn.execute(
                "UPDATE tasks SET status='running', updated_at=? WHERE id=?",
                (_now(), row["id"]),
            )
            self.conn.commit()
            task = dict(row)
            task["status"] = "running"
            return task

    def _finish(self, task_id, status, error=None, size=None):
        with self.lock:
            self.conn.execute(
                "UPDATE tasks SET status=?, error=?, size=COALESCE(?, size),"
                " progress=CASE WHEN ?='done' THEN 100 ELSE progress END, updated_at=?"
                " WHERE id=?",
                (status, error, size, status, _now(), task_id),
            )
            self.conn.commit()
        with self.cond:
            self.cond.notify_all()

    def _update(self, task_id, progress=None, speed=None, size=None):
        fields = ["updated_at=?"]
        values = [_now()]
        if progress is not None:
            fields.append("progress=?")
            values.append(max(0.0, min(float(progress), 100.0)))
        if speed is not None:
            fields.append("speed=?")
            values.append(speed)
        if size is not None:
            fields.append("size=?")
            values.append(int(size))
        values.append(task_id)
        with self.lock:
            self.conn.execute(
                "UPDATE tasks SET %s WHERE id=?" % ", ".join(fields), values
            )
            self.conn.commit()

    # ------------------------------------------------------------ execute
    def _execute(self, task, settings):
        folder = Path(task["work_dir"])
        folder.mkdir(parents=True, exist_ok=True)
        if task["kind"] == "cover":
            payload = json.loads(task["payload"] or "{}")
            raw_url = payload.get("cover")
            if not raw_url:
                self._finish(task["id"], "done")
                return
            data, ext = library.fetch_cover(raw_url, settings)
            target = folder / ("cover" + ext)
            target.write_bytes(data)
            library.refresh_metadata(folder)
            self._finish(task["id"], "done", size=len(data))
            return

        if task["kind"] == "metadata":
            payload = json.loads(task["payload"] or "{}")
            detail = payload.get("detail") or {}
            payload_data = library.metadata_payload(detail, settings, task["media_id"])
            payload_data["files"] = library.scan_work(folder)
            library.write_json(folder / "metadata.json", payload_data)
            self._finish(task["id"], "done", size=(folder / "metadata.json").stat().st_size)
            return

        self._download_video(task, settings, folder)

    def _download_video(self, task, settings, folder):
        target = Path(task["target"])
        if target.exists() and target.stat().st_size > 1024 * 1024:
            library.refresh_metadata(folder)
            log.info("文件已存在，跳过「%s」", task["title"])
            self._finish(task["id"], "done", size=target.stat().st_size)
            return

        source = self.source_factory(settings)
        info = source.resolve_play(task["media_id"], task["episode"])
        streams = info.get("streams") or []
        if not streams:
            raise RuntimeError("没有可用的播放地址")
        preferred = settings.get("codec_prefer", "h264")
        streams.sort(key=lambda item: 0 if item.get("codec") == preferred else 1)
        url = streams[0]["url"]
        hls.remember(url)

        duration = 0
        try:
            detail = source.get_detail(task["media_id"])
            for item in detail.get("episodes", []):
                if int(item["episode"]) == int(task["episode"]):
                    duration = int(item.get("duration") or 0)
                    break
        except Exception:
            duration = 0
        if not duration:
            duration = int(info.get("duration") or 0)

        self._wait_slot(settings)
        self._ffmpeg(task, settings, url, target, duration, folder)

    def _wait_slot(self, settings):
        delay = float(settings.get("delay_seconds", 1.5))
        with self.lock:
            now = time.monotonic()
            wait = max(0.0, self._last_start + delay - now)
            self._last_start = now + wait
        if wait:
            time.sleep(wait)

    def _ffmpeg(self, task, settings, url, target, duration, folder):
        part = target.with_suffix(".mp4.part")
        try:
            folder.mkdir(parents=True, exist_ok=True)
            probe = folder / (".write_test_%d_%d" % (os.getpid(), int(time.time() * 1000)))
            probe.write_bytes(b"ok")
            probe.unlink()
        except OSError as exc:
            raise RuntimeError("目标目录不可写：%s（%s）" % (folder, exc)) from exc
        headers = "Referer: %s\r\nUser-Agent: %s\r\n" % (
            settings.get("referer", ""), library.USER_AGENT,
        )
        command = [
            "ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
            "-progress", "pipe:1", "-nostats",
            "-headers", headers,
            "-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5",
            "-i", url,
            "-c", "copy", "-bsf:a", "aac_adtstoasc",
            # .part 结尾的文件名无法推断容器格式，必须显式指定，否则 muxer 初始化报 EINVAL
            "-f", "mp4",
            "-movflags", "+faststart",
            "-y", str(part),
        ]
        try:
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, bufsize=1,
            )
        except FileNotFoundError as exc:
            raise RuntimeError("容器里没有 ffmpeg，请检查镜像") from exc
        self.processes[task["id"]] = process
        errors = []
        # 进度与速度各自节流：ffmpeg 一个进度块里会连着发 out_time_ms / total_size / speed，
        # 共用一个计时器的话后者永远被前者刷掉，速度就永远写不进去
        last_progress_at = 0.0
        last_speed_at = 0.0
        last_size = 0
        last_size_at = 0.0
        rate = 0.0
        # 读线程 + 队列：主循环每秒醒来检查取消/停滞，
        # ffmpeg 卡死无输出时不再永久占用 worker
        lines = queue.Queue()

        def _pump():
            try:
                for raw in process.stdout:
                    lines.put(raw)
            finally:
                lines.put(None)

        threading.Thread(target=_pump, name="ffmpeg-out-%s" % task["id"], daemon=True).start()
        last_output = time.monotonic()
        try:
            while True:
                try:
                    line = lines.get(timeout=1.0)
                except queue.Empty:
                    if self.cancel_flags.get(task["id"]):
                        process.terminate()
                    if time.monotonic() - last_output > FFMPEG_STALL_SECONDS:
                        process.kill()
                        raise RuntimeError("ffmpeg 超过 %d 秒无输出，已中止" % FFMPEG_STALL_SECONDS) from None
                    continue
                if line is None:
                    break
                last_output = time.monotonic()
                line = line.strip()
                now = time.time()
                if line.startswith("out_time_ms="):
                    try:
                        seconds = int(line.split("=", 1)[1]) / 1_000_000
                    except ValueError:
                        seconds = 0
                    if duration > 0 and now - last_progress_at > 0.8:
                        self._update(task["id"], progress=min(99.0, seconds / duration * 100))
                        last_progress_at = now
                elif line.startswith("total_size="):
                    try:
                        total = int(line.split("=", 1)[1])
                    except ValueError:
                        total = 0
                    if total > 0:
                        stamp = time.monotonic()
                        if last_size_at and stamp - last_size_at >= 0.5:
                            sample = (total - last_size) / (stamp - last_size_at)
                            rate = sample if rate <= 0 else rate * 0.6 + sample * 0.4
                            last_size, last_size_at = total, stamp
                            with self.lock:
                                self.rates[task["id"]] = (stamp, max(0.0, rate))
                            if now - last_speed_at > 1.0:
                                self._update(task["id"], speed=fmt_speed(rate), size=total)
                                last_speed_at = now
                        else:
                            last_size, last_size_at = total, stamp
                elif line.startswith("speed="):
                    raw = line.split("=", 1)[1].strip()
                    # 还没采到字节（如假 ffmpeg 或极短文件）时，先用 ffmpeg 的倍速兜底
                    if rate <= 0 and now - last_speed_at > 1.0:
                        self._update(task["id"], speed=raw)
                        last_speed_at = now
                elif line and not line.startswith(("frame=", "fps=", "bitrate=",
                                                    "out_time_us=", "out_time=", "dup_frames=",
                                                    "drop_frames=", "progress=")):
                    errors.append(line)
                    errors = errors[-5:]
                if self.cancel_flags.get(task["id"]):
                    process.terminate()
            code = process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            code = -1
        if self.cancel_flags.get(task["id"]):
            part.unlink(missing_ok=True)
            self._finish(task["id"], "cancelled")
            return
        if code != 0:
            tail = " | ".join(errors[-3:]) or ("ffmpeg 退出码 %s" % code)
            raise RuntimeError("ffmpeg 失败：%s" % tail)
        if not part.exists() or part.stat().st_size < 1024:
            raise RuntimeError("ffmpeg 没有生成有效文件")
        os.replace(part, target)
        library.refresh_metadata(folder)
        # 增量更新库索引：页面立刻能显示「已下载」，不用等全量重建
        library.note_downloaded_dir(folder.name, task.get("episode"))
        size = target.stat().st_size
        log.info("下载完成「%s」→ %s（%.1f MB）", task["title"], target.name, size / 1048576)
        self._finish(task["id"], "done", size=size)
        self.note_bytes(size)
