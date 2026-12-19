"""Resolve through the skill junction. No process-global Windows settings."""

import json
import os
import tempfile
from pathlib import Path

HOME = Path(__file__).resolve().parents[2]
if os.name == "nt" and HOME.drive.lower() != "d:":
    raise RuntimeError("请将 video-reader 安装到 D:\\CodexVideoReader\\video-reader")
TEMP = HOME / "tmp"
TEMP.mkdir(parents=True, exist_ok=True)
for var in ("TMP", "TEMP", "TMPDIR"):
    os.environ[var] = str(TEMP)
tempfile.tempdir = str(TEMP)
os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(HOME / "browsers")
os.environ["XDG_CACHE_HOME"] = str(TEMP)
cfg = HOME / "config.json"
config = json.loads(cfg.read_text("utf-8-sig")) if cfg.is_file() else {}


def positive(name, default):
    value = config.get(name, default)
    if type(value) != int or value < 1:
        raise ValueError(f"{name} 应为正整数")
    return value


TTL = positive("ttl_hours", 24) * 3600
LIMIT = positive("max_cache_mib", 2048) * 1024**2
