"""本地预览：mock 目录 + 真实前端 + 假 ffmpeg（下载会复制示例视频）。"""

import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PREVIEW = ROOT / "preview"
DEMO = ROOT / "tests" / "assets" / "demo.mp4"

os.environ["DATA_DIR"] = str(PREVIEW / "data")
os.environ["MEDIA_ROOT"] = str(PREVIEW / "media")
os.environ["ALLOW_PRIVATE_HOSTS"] = "1"
os.environ["PREVIEW_MP4"] = "1"
os.environ["MOCK_PORT"] = "19090"

(PREVIEW / "data").mkdir(parents=True, exist_ok=True)
(PREVIEW / "media").mkdir(parents=True, exist_ok=True)
(PREVIEW / "data" / "settings.json").write_text(json.dumps({
    "base_url": "http://127.0.0.1:19090",
    "referer": "http://127.0.0.1:19090/",
    "source_module": "sources.huangguo_source",
    "authorization_reference": "PREVIEW-DEMO-2026",
    "library_subdir": "library",
    "cover_hosts": ["127.0.0.1"],
    "workers": 1,
    "delay_seconds": 0.2,
    "codec_prefer": "h264",
    "categories": [
        {"id": "all", "label": "全部"},
        {"id": "ai-duanju", "label": "AI 短剧"},
        {"id": "ai-manju", "label": "AI 漫剧"},
    ],
}, ensure_ascii=False, indent=2), encoding="utf-8")

sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from werkzeug.serving import make_server  # noqa: E402

import mock_upstream  # noqa: E402
import app as studio  # noqa: E402
import tasks as tasks_module  # noqa: E402


class FakePopen:
    def __init__(self, command, **kwargs):
        self.returncode = 0
        target = Path(command[command.index("-y") + 1])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(DEMO, target)
        self.stdout = iter([
            "out_time_ms=20000000\n",
            "speed=8.0x\n",
            "out_time_ms=60000000\n",
            "speed=6.0x\n",
            "progress=end\n",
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

mock_server = make_server("127.0.0.1", 19090, mock_upstream.app, threaded=True)
threading.Thread(target=mock_server.serve_forever, daemon=True).start()

studio_server = make_server("127.0.0.1", 18091, studio.app, threaded=True)
print("PREVIEW READY http://127.0.0.1:18091", flush=True)
studio_server.serve_forever()
