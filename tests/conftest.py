"""pytest 公共夹具：把 DATA_DIR / MEDIA_ROOT 指到临时目录，测试不碰真实数据。"""

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_TMP = Path(tempfile.mkdtemp(prefix="studio-pytest-"))
os.environ["DATA_DIR"] = str(_TMP / "data")
os.environ["MEDIA_ROOT"] = str(_TMP / "media")
os.environ["ALLOW_PRIVATE_HOSTS"] = "1"
(_TMP / "data").mkdir(parents=True, exist_ok=True)
(_TMP / "media").mkdir(parents=True, exist_ok=True)
