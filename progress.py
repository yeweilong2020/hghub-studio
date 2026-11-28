"""观看进度：记录每部作品看到第几集、第几秒，用于「已观看」标记与续播。"""

import sqlite3
import threading
import time

from settings import DATA_DIR

DB_PATH = DATA_DIR / "watch.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS watch (
    media_id TEXT NOT NULL,
    episode INTEGER NOT NULL,
    position REAL NOT NULL DEFAULT 0,
    duration REAL NOT NULL DEFAULT 0,
    finished INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (media_id, episode)
);
CREATE INDEX IF NOT EXISTS idx_watch_time ON watch(updated_at DESC);
"""

FINISH_RATIO = 0.92


def _now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


class ProgressStore:
    def __init__(self, path=None):
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.conn = sqlite3.connect(str(path or DB_PATH), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    def report(self, media_id, episode, position=0, duration=0):
        media_id = str(media_id)
        episode = int(episode or 0)
        position = max(0.0, float(position or 0))
        duration = max(0.0, float(duration or 0))
        if episode <= 0:
            return None
        finished = 1 if (duration > 0 and position >= duration * FINISH_RATIO) else 0
        with self.lock:
            row = self.conn.execute(
                "SELECT finished FROM watch WHERE media_id=? AND episode=?", (media_id, episode)
            ).fetchone()
            if row and row["finished"]:
                finished = 1  # 看完过就保持已看完，不被后续拖回去
            self.conn.execute(
                "INSERT INTO watch (media_id, episode, position, duration, finished, updated_at)"
                " VALUES (?,?,?,?,?,?)"
                " ON CONFLICT(media_id, episode) DO UPDATE SET"
                " position=excluded.position, duration=excluded.duration,"
                " finished=excluded.finished, updated_at=excluded.updated_at",
                (media_id, episode, round(position, 1), round(duration, 1), finished, _now()),
            )
            self.conn.commit()
        return {"episode": episode, "finished": bool(finished)}

    def latest(self, media_id):
        """该作品最近看的那一集。"""
        with self.lock:
            row = self.conn.execute(
                "SELECT media_id, episode, position, duration, finished, updated_at FROM watch"
                " WHERE media_id=? ORDER BY updated_at DESC, episode DESC LIMIT 1",
                (str(media_id),),
            ).fetchone()
        return dict(row) if row else None

    def episodes(self, media_id):
        with self.lock:
            rows = self.conn.execute(
                "SELECT episode, position, duration, finished FROM watch WHERE media_id=?",
                (str(media_id),),
            ).fetchall()
        return {int(row["episode"]): dict(row) for row in rows}

    def latest_map(self, media_ids=None):
        """一次取多部的「看到第几集」，目录页做标记用。"""
        sql = ("SELECT media_id, episode, position, duration, finished, updated_at FROM watch"
               " ORDER BY updated_at DESC")
        params = ()
        if media_ids:
            ids = [str(item) for item in media_ids]
            sql = ("SELECT media_id, episode, position, duration, finished, updated_at FROM watch"
                   " WHERE media_id IN (%s) ORDER BY updated_at DESC" % ",".join("?" * len(ids)))
            params = tuple(ids)
        with self.lock:
            rows = self.conn.execute(sql, params).fetchall()
        result = {}
        for row in rows:
            key = str(row["media_id"])
            if key in result:
                continue  # 已按时间倒序，第一条就是最新的
            result[key] = dict(row)
        return result


store = ProgressStore()
