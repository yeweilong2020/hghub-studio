#!/usr/bin/env python3
"""极简 CDP 客户端：给本机 9222 端口上的 Chrome 发指令。

用法：
    python deploy/cdp.py js "document.title"
    python deploy/cdp.py shot out.png
    python deploy/cdp.py goto https://hub.docker.com/settings/security
"""

from __future__ import annotations

import base64
import json
import sys
import time
import urllib.request

import websocket

DEBUG = "http://127.0.0.1:9222"


def page_target(url_part: str | None = None) -> dict:
    tabs = json.load(urllib.request.urlopen(DEBUG + "/json", timeout=5))
    pages = [t for t in tabs if t.get("type") == "page"]
    if url_part:
        for p in pages:
            if url_part in p.get("url", ""):
                return p
    return pages[0]


class CDP:
    def __init__(self, url_part: str | None = None):
        self.target = page_target(url_part)
        self.ws = websocket.create_connection(self.target["webSocketDebuggerUrl"],
                                              timeout=30, max_size=None)
        self.seq = 0

    def call(self, method: str, **params):
        self.seq += 1
        mid = self.seq
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        deadline = time.time() + 30
        while time.time() < deadline:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result", {})
        raise TimeoutError(method)

    def js(self, expression: str, await_promise: bool = True):
        res = self.call("Runtime.evaluate", expression=expression,
                        returnByValue=True, awaitPromise=await_promise)
        return res.get("result", {}).get("value")

    def goto(self, url: str, wait: float = 2.5):
        self.call("Page.navigate", url=url)
        time.sleep(wait)
        return self.js("location.href")

    def shot(self, path: str, full: bool = False):
        params = {"format": "png"}
        if full:
            params["captureBeyondViewport"] = True
        data = self.call("Page.captureScreenshot", **params)["data"]
        with open(path, "wb") as f:
            f.write(base64.b64decode(data))
        return path

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    cmd = sys.argv[1]
    c = CDP(sys.argv[3] if cmd == "shot" and len(sys.argv) > 3 else None)
    try:
        if cmd == "js":
            print(json.dumps(c.js(sys.argv[2]), ensure_ascii=False, indent=2))
        elif cmd == "shot":
            print(c.shot(sys.argv[2]))
        elif cmd == "goto":
            print(c.goto(sys.argv[2]))
        elif cmd == "info":
            print(json.dumps({"url": c.js("location.href"), "title": c.js("document.title")},
                             ensure_ascii=False, indent=2))
    finally:
        c.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
