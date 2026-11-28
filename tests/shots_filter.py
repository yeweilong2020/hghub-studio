"""筛选用截图：验证筛选条与筛选结果。产物 docs/screenshots/08-filters.jpg。"""

import base64
import json
import time
import urllib.request
from pathlib import Path

import websocket
from PIL import Image

DEBUG = "http://127.0.0.1:9223"
BASE = "http://127.0.0.1:18091"
OUT = Path(__file__).resolve().parents[1] / "docs" / "screenshots"


class CDP:
    def __init__(self) -> None:
        tabs = json.load(urllib.request.urlopen(DEBUG + "/json", timeout=5))
        page = [t for t in tabs if t.get("type") == "page"][0]
        self.ws = websocket.create_connection(page["webSocketDebuggerUrl"], timeout=30, max_size=None)
        self.seq = 0

    def call(self, method, **params):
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

    def js(self, expr):
        return self.call("Runtime.evaluate", expression=expr, awaitPromise=True,
                         returnByValue=True).get("result", {}).get("value")

    def shot(self, name, wait=1.0):
        time.sleep(wait)
        vp = self.call("Page.getLayoutMetrics")["cssVisualViewport"]
        data = self.call("Page.captureScreenshot", format="png", captureBeyondViewport=False,
                         clip={"x": 0, "y": 0, "width": vp["clientWidth"],
                               "height": vp["clientHeight"], "scale": 1})["data"]
        raw = OUT / f"{name}.png"
        raw.write_bytes(base64.b64decode(data))
        im = Image.open(raw).convert("RGB")
        w, h = im.size
        if w > 1600:
            im = im.resize((1600, round(h * 1600 / w)), Image.LANCZOS)
        im.save(OUT / f"{name}.jpg", "JPEG", quality=86, optimize=True, progressive=True)
        raw.unlink()
        print("  OK", name, (OUT / f"{name}.jpg").stat().st_size // 1024, "KB")


cdp = CDP()
cdp.call("Page.enable")
cdp.call("Runtime.enable")
cdp.call("Emulation.setDeviceMetricsOverride", width=1440, height=980,
         deviceScaleFactor=2, mobile=False)
cdp.call("Page.navigate", url=BASE + "/")
time.sleep(4)
cdp.js("localStorage.setItem('hghub.blurCovers','0')")
cdp.call("Page.reload")
time.sleep(4)

# 同时打开「未下载」+ 一个标签，展示组合筛选
cdp.js("document.querySelector('#stateChips [data-state=\"undownloaded\"]').click()")
time.sleep(2.2)
cdp.js("document.querySelector('#tagChips [data-tag]').click()")
time.sleep(2.2)
print("note:", cdp.js("document.getElementById('filterNote').textContent"))
print("cards:", cdp.js("document.querySelectorAll('.card').length"))
print("activeTags:", cdp.js("Array.from(document.querySelectorAll('#tagChips .chip-btn.active')).map(b=>b.dataset.tag).join(',')"))
cdp.js("window.scrollTo(0,0)")
cdp.shot("08-filters", 1.0)
print("DONE")
