"""用 CDP 给预览站点截图，产物放 docs/screenshots/。

前置：
    1) PYTHONPATH=. python tests/preview_server.py
    2) chrome --headless=new --remote-debugging-port=9223 --window-size=1440,940 about:blank
    3) python tests/shots.py
"""

from __future__ import annotations

import base64
import json
import sys
import time
import urllib.request
from pathlib import Path

import websocket

DEBUG = "http://127.0.0.1:9223"
BASE = "http://127.0.0.1:18091"
OUT = Path(__file__).resolve().parents[1] / "docs" / "screenshots"


class CDP:
    def __init__(self) -> None:
        tabs = json.load(urllib.request.urlopen(DEBUG + "/json", timeout=5))
        page = [t for t in tabs if t.get("type") == "page"][0]
        self.ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=30, max_size=None)
        self.seq = 0

    def call(self, method: str, **params):
        self.seq += 1
        mid = self.seq
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        deadline = time.time() + 40
        while time.time() < deadline:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(method)

    def js(self, expr: str):
        r = self.call("Runtime.evaluate", expression=expr, awaitPromise=True, returnByValue=True)
        return r.get("result", {}).get("value")

    def goto(self, url: str, wait: float = 3.0) -> None:
        self.call("Page.navigate", url=url)
        time.sleep(wait)

    def shot(self, name: str, wait: float = 0.8) -> None:
        OUT.mkdir(parents=True, exist_ok=True)
        time.sleep(wait)
        vp = self.call("Page.getLayoutMetrics")["cssVisualViewport"]
        data = self.call(
            "Page.captureScreenshot",
            format="png",
            captureBeyondViewport=False,
            clip={"x": 0, "y": 0, "width": vp["clientWidth"], "height": vp["clientHeight"], "scale": 1},
        )["data"]
        raw = OUT / f"{name}.png"
        raw.write_bytes(base64.b64decode(data))
        # 压成 JPEG，README 里体积更小
        from PIL import Image

        im = Image.open(raw).convert("RGB")
        w, h = im.size
        if w > 1600:
            im = im.resize((1600, round(h * 1600 / w)), Image.LANCZOS)
        jpg = OUT / f"{name}.jpg"
        im.save(jpg, "JPEG", quality=86, optimize=True, progressive=True)
        raw.unlink()
        print(f"  OK {name}.jpg  {jpg.stat().st_size // 1024} KB")


def main() -> int:
    cdp = CDP()
    cdp.call("Page.enable")
    cdp.call("Runtime.enable")
    cdp.call("Emulation.setDeviceMetricsOverride", width=1440, height=940,
             deviceScaleFactor=2, mobile=False)

    cdp.goto(BASE + "/", 3.0)
    cdp.js("localStorage.setItem('hghub.blur','0')")
    cdp.goto(BASE + "/", 3.0)
    cdp.shot("01-home")

    cdp.goto(BASE + "/#/media/3", 3.5)
    cdp.shot("02-detail")

    cdp.goto(BASE + "/#/play/3/2", 5.0)
    cdp.js("document.getElementById('player')?.play?.().catch(()=>{})")
    cdp.shot("03-player", 2.0)

    cdp.goto(BASE + "/", 3.0)
    # 制造一些队列与日志活动，截图更有内容
    cdp.js("""
      Promise.all([4, 5, 6].map(id => fetch('/api/download', {
        method: 'POST', headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({media_id: String(id), episodes: 'all'})
      }))).then(() => 'ok')
    """)
    time.sleep(4.0)
    cdp.js("document.getElementById('openTasks').click()")
    cdp.shot("04-tasks", 1.5)
    cdp.js("document.querySelector('[data-close=tasksDrawer]').click()")
    time.sleep(0.5)

    cdp.js("document.getElementById('openSettings').click()")
    cdp.shot("05-settings", 1.5)
    cdp.js("document.querySelector('[data-close=settingsDrawer]').click()")
    time.sleep(0.5)

    cdp.js("document.getElementById('openLogs').click()")
    cdp.shot("06-logs", 1.8)
    cdp.js("document.querySelector('[data-close=logsDrawer]').click()")
    time.sleep(0.5)

    cdp.js("document.getElementById('toggleBlur').click()")
    cdp.shot("07-blur", 1.2)
    print("DONE")
    return 0


if __name__ == "__main__":
    sys.exit(main())
