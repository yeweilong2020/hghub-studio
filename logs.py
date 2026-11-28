"""运行日志：内存环形缓冲 + 文件轮转 + 容器 stdout，供页面「日志」入口查看。"""

import logging
import threading
import time
from collections import deque
from logging.handlers import RotatingFileHandler

from settings import DATA_DIR

LOG_DIR = DATA_DIR / "logs"
LOG_FILE = LOG_DIR / "app.log"
MAX_BUFFER = 1200

_BUFFER = deque(maxlen=MAX_BUFFER)
_LOCK = threading.Lock()
_LEVELS = {"DEBUG": 10, "INFO": 20, "WARNING": 30, "ERROR": 40, "CRITICAL": 50}


class _BufferHandler(logging.Handler):
    def emit(self, record):
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001
            message = str(record.msg)
        if record.exc_info:
            message = "%s | %s" % (message, record.exc_text or "")
        with _LOCK:
            _BUFFER.append({
                "ts": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.created)),
                "level": record.levelname,
                "name": record.name,
                "msg": message[:4000],
            })


def setup():
    logger = logging.getLogger("hghub")
    if getattr(logger, "_hghub_ready", False):
        return logger
    logger.setLevel(logging.INFO)
    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")

    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        file_handler = RotatingFileHandler(
            str(LOG_FILE), maxBytes=2 * 1024 * 1024, backupCount=3, encoding="utf-8"
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
    except OSError:
        # 数据目录只读时依然保留内存日志，不至于启动失败
        pass

    buffer_handler = _BufferHandler()
    buffer_handler.setFormatter(formatter)
    logger.addHandler(buffer_handler)

    # 同时打到 stdout，docker logs 里也能看到
    stream_handler = logging.StreamHandler()
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    logger.propagate = False
    logger._hghub_ready = True
    return logger


log = setup()


def entries(limit=300, level=None):
    with _LOCK:
        items = list(_BUFFER)
    if level:
        floor = _LEVELS.get(str(level).upper(), 0)
        items = [item for item in items if _LEVELS.get(item["level"], 0) >= floor]
    limit = max(1, min(int(limit or 300), MAX_BUFFER))
    return items[-limit:]


def clear():
    with _LOCK:
        _BUFFER.clear()


def read_file(max_bytes=2 * 1024 * 1024):
    try:
        data = LOG_FILE.read_bytes()
    except OSError:
        return ""
    return data[-max_bytes:].decode("utf-8", "replace")
