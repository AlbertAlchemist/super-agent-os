"""二进制版本探测（规格 09-admin-console.md §2 软件管理）。

不要把 help 文本当版本号糊弄人：首行含 usage: / error: / try ' / unknown option /
no such option 的一律判为 unknown。
实测参考：mmdc / qgis_process / ffprobe 能拿到版本；
自写的包装脚本和 libreoffice 返回 usage，会显示「取得不可」——这是正常的，别当 bug 修。
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from typing import Literal

log = logging.getLogger("agentos.admin.versions")

PROBE_TIMEOUT = 20
OUTPUT_CHARS = 200
CACHE_TTL = 300
MINIMAL_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

VERSION_RE = re.compile(r"\d+\.\d+(?:\.\d+)?(?:[.-][A-Za-z0-9]+)?")
NOT_A_VERSION_MARKERS = ("usage:", "error:", "try '", "unknown option", "no such option")

Status = Literal["ok", "unknown", "missing", "error"]


@dataclass
class ProbeResult:
    status: Status
    version: str | None
    output: str
    resolved_path: str | None

    @property
    def label(self) -> str:
        return {
            "ok": self.version or "ok",
            "unknown": "取得不可",
            "missing": "未安装",
            "error": "探测失败",
        }[self.status]


# key: (binary, tuple(version_args)) -> (expires_at, result)
_CACHE: dict[tuple[str, tuple[str, ...]], tuple[float, ProbeResult]] = {}


def clear_cache() -> None:
    _CACHE.clear()


def probe(binary: str, version_args: list[str] | None = None) -> ProbeResult:
    args = tuple(version_args or ["--version"])
    key = (binary, args)
    now = time.monotonic()
    cached = _CACHE.get(key)
    if cached and cached[0] > now:
        return cached[1]

    result = _probe_uncached(binary, list(args))
    _CACHE[key] = (now + CACHE_TTL, result)
    return result


def _probe_uncached(binary: str, version_args: list[str]) -> ProbeResult:
    resolved = binary if os.path.isabs(binary) else shutil.which(binary, path=MINIMAL_PATH)
    if not resolved or not os.path.exists(resolved):
        return ProbeResult("missing", None, "", None)

    env = {
        "PATH": MINIMAL_PATH,
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": "/tmp",
        "QT_QPA_PLATFORM": "offscreen",  # QGIS / Qt 系不给这个会试着开窗
    }
    try:
        proc = subprocess.run(
            [resolved, *version_args],
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return ProbeResult("error", None, f"{PROBE_TIMEOUT} 秒内没有返回", resolved)
    except OSError as exc:
        return ProbeResult("error", None, str(exc), resolved)

    raw = (proc.stdout or "").strip() or (proc.stderr or "").strip()
    output = raw[:OUTPUT_CHARS]
    if not raw:
        return ProbeResult("unknown", None, "", resolved)

    # 首行有时是纯分隔线（assimp version 就先打一行 `-------`），跳过没有字母数字的行
    lines = [ln for ln in raw.splitlines() if re.search(r"[A-Za-z0-9]", ln)]
    if not lines:
        return ProbeResult("unknown", None, output, resolved)
    first_line = lines[0]
    lowered = first_line.lower()
    if any(marker in lowered for marker in NOT_A_VERSION_MARKERS):
        return ProbeResult("unknown", None, output, resolved)

    match = VERSION_RE.search(first_line)
    if not match:
        return ProbeResult("unknown", None, output, resolved)
    return ProbeResult("ok", match.group(0), output, resolved)
