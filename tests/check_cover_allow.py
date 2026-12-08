"""离线验证封面白名单判定（不依赖 Flask / requests / 网络）。

用法：python tests/check_cover_allow.py
关键回归点：tests/test_api.py 断言 http://evil.example/x.jpg 必须 404，
这里用同样的地址确认改动没有放开任意第三方域名。
"""

import os
import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="studio-cover-check-"))
os.environ["DATA_DIR"] = str(_TMP / "data")
os.environ["MEDIA_ROOT"] = str(_TMP / "media")
os.environ.pop("ALLOW_PRIVATE_HOSTS", None)
(_TMP / "data").mkdir(parents=True, exist_ok=True)
(_TMP / "media").mkdir(parents=True, exist_ok=True)

# ---- stub requests ----
if "requests" not in sys.modules:
    fake = types.ModuleType("requests")

    class _Session:
        def mount(self, *args, **kwargs):
            pass

        def get(self, *args, **kwargs):
            raise RuntimeError("offline")

        def request(self, *args, **kwargs):
            raise RuntimeError("offline")

    fake.Session = _Session
    fake.RequestException = Exception
    adapters = types.ModuleType("requests.adapters")

    class HTTPAdapter:
        def __init__(self, *args, **kwargs):
            pass

    adapters.HTTPAdapter = HTTPAdapter
    fake.adapters = adapters
    sys.modules["requests"] = fake
    sys.modules["requests.adapters"] = adapters

# ---- stub flask：只要能让 app.py 正常 import 即可 ----
if "flask" not in sys.modules:
    flask = types.ModuleType("flask")

    class _App:
        def __init__(self, *args, **kwargs):
            self.json = types.SimpleNamespace(ensure_ascii=True)

        def _register(self, *args, **kwargs):
            return lambda func: func

        get = post = route = before_request = after_request = errorhandler = _register

    class _Response:
        def __init__(self, *args, **kwargs):
            self.headers = {}

    flask.Flask = _App
    flask.Response = _Response
    flask.jsonify = lambda *args, **kwargs: None
    flask.render_template = lambda *args, **kwargs: ""
    flask.stream_with_context = lambda func: func
    flask.request = types.SimpleNamespace(
        path="/", args={}, headers={}, authorization=None,
        get_json=lambda *a, **k: {}, mimetype="application/json",
    )
    sys.modules["flask"] = flask

import app  # noqa: E402

FAILS = []


def check(label, condition, detail=""):
    print(("  OK   " if condition else "  FAIL ") + label + ("" if condition else "  <- " + str(detail)))
    if not condition:
        FAILS.append(label)


SETTINGS = {
    "base_url": "https://huangguoai.com",
    "cover_hosts": ["pic.qnlycc.cn"],
}

print("1) 白名单内 / 同注册域")
check("pic.qnlycc.cn 放行",
      app._cover_allowed("https://pic.qnlycc.cn/a.jpg", SETTINGS))
check("img.qnlycc.cn（同注册域换 CDN）放行",
      app._cover_allowed("https://img.qnlycc.cn/a.jpg", SETTINGS))
check("源站自身域名放行",
      app._cover_allowed("https://huangguoai.com/a.jpg", SETTINGS))

print("2) 任意第三方仍然拦截（对应 test_api.py 的回归断言）")
check("evil.example 拒绝",
      not app._cover_allowed("http://evil.example/x.jpg", SETTINGS))
check("完全无关域名拒绝",
      not app._cover_allowed("https://cdn.other.com/a.jpg", SETTINGS))

print("3) 源站亲口返回过的封面域名自动放行")
app.remember_cover_hosts([{
    "id": "1",
    "cover": {"raw": "https://newcdn.example-cdn.net/a.jpg", "url": "/api/cover?u=x"},
}])
check("登记后 newcdn.example-cdn.net 放行",
      app._cover_allowed("https://newcdn.example-cdn.net/a.jpg", SETTINGS))
check("登记不影响其他未知域名",
      not app._cover_allowed("https://cdn.other.com/a.jpg", SETTINGS))

print("4) 非 http(s) 与畸形地址")
check("ftp 拒绝", not app._cover_allowed("ftp://pic.qnlycc.cn/a.jpg", SETTINGS))
check("空串拒绝", not app._cover_allowed("", SETTINGS))
check("相对路径拒绝", not app._cover_allowed("/api/cover?u=x", SETTINGS))

print("5) 内网地址：默认拦截，ALLOW_PRIVATE_HOSTS=1 时放行")
check("127.0.0.1 默认拒绝",
      not app._cover_allowed("http://127.0.0.1:8080/a.jpg", SETTINGS))
check("192.168.1.10 默认拒绝",
      not app._cover_allowed("http://192.168.1.10/a.jpg", SETTINGS))
os.environ["ALLOW_PRIVATE_HOSTS"] = "1"
check("打开开关后 127.0.0.1 放行",
      app._cover_allowed("http://127.0.0.1:8080/a.jpg", SETTINGS))
check("打开开关后 evil.example 仍拒绝",
      not app._cover_allowed("http://evil.example/x.jpg", SETTINGS))
os.environ.pop("ALLOW_PRIVATE_HOSTS", None)

print("6) 注册域解析")
check("pic.qnlycc.cn → qnlycc.cn",
      app._registered_domain("pic.qnlycc.cn") == "qnlycc.cn",
      app._registered_domain("pic.qnlycc.cn"))
check("a.b.com.cn → b.com.cn",
      app._registered_domain("a.b.com.cn") == "b.com.cn",
      app._registered_domain("a.b.com.cn"))

print("")
if FAILS:
    print("失败 %d 项：%s" % (len(FAILS), "; ".join(FAILS)))
    sys.exit(1)
print("全部通过")
