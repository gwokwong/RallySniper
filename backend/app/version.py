"""版本号信息（页面底部展示 + 接口查询）。

版本号唯一来源是仓库根目录的 `VERSION` 文件，由 `scripts/bump_version.sh`
自增。**每完成一次改动并提交，先跑一次脚本把末位 +1**，不要手改散落在
各处的字符串。

同时附带 git 短 hash 与进程启动时间：
- hash 让线上页面能直接对上是哪次提交（VERSION 忘了加时也能看出来）；
- 部署环境没有 .git 时 hash 为空，页面只显示版本号，不报错。
"""
from __future__ import annotations

import subprocess
from datetime import datetime
from functools import lru_cache
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
VERSION_FILE = ROOT / "VERSION"

# 进程启动时刻：用来判断线上页面是不是旧进程（改完未重启）
_STARTED_AT = datetime.now().isoformat(timespec="seconds")


@lru_cache(maxsize=1)
def version() -> str:
    """读取 VERSION 文件；缺失/损坏时退回 0.0.0（不抛错，页面照样能渲染）。"""
    try:
        raw = VERSION_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return "0.0.0"
    raw = raw.splitlines()[0].strip() if raw else ""
    return raw or "0.0.0"


@lru_cache(maxsize=1)
def git_hash() -> str:
    """当前提交短 hash；无 git 或无提交时返回空串。"""
    for args in (["git", "rev-parse", "--short", "HEAD"],
                 ["git", "rev-parse", "--short", "HEAD~1"]):
        try:
            out = subprocess.run(args, cwd=str(ROOT), capture_output=True,
                                 text=True, timeout=3)
        except (OSError, subprocess.SubprocessError):
            return ""
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    return ""


@lru_cache(maxsize=1)
def git_branch() -> str:
    try:
        out = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                             cwd=str(ROOT), capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return ""
    return out.stdout.strip() if out.returncode == 0 else ""


def info() -> dict[str, str]:
    """页面底部 / 自检接口用的一整组版本信息。"""
    v = version()
    h = git_hash()
    return {
        "version": v,
        "label": f"v{v}" + (f" · {h}" if h else ""),
        "git_hash": h,
        "git_branch": git_branch(),
        "started_at": _STARTED_AT,
    }
