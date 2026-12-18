"""跨进程项目写入锁。

同路径共用一个 FileLock，允许同线程嵌套，并以有限的等待时间报告冲突。
"""

from __future__ import annotations

import os
from typing import Optional

from filelock import FileLock, Timeout


#: 锁内做的都是本地文件读写，正常情况远低于一秒。这个值只用来把「陈旧锁」和
#: 「真冲突」区分出来：超过它就不是在等一次正常提交，而是出了别的问题。
DEFAULT_LOCK_TIMEOUT = 120.0

#: 覆盖用的环境变量，给需要长时间批处理的场合留一个出口。
LOCK_TIMEOUT_ENV = "NOVELWRITER_LOCK_TIMEOUT"


class LockBusy(RuntimeError):
    """等锁超时。消息面向使用者，可以直接显示。"""


def lock_timeout() -> float:
    raw = os.environ.get(LOCK_TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_LOCK_TIMEOUT
    try:
        value = float(raw)
    except ValueError:
        return DEFAULT_LOCK_TIMEOUT
    return value if value > 0 else DEFAULT_LOCK_TIMEOUT


def project_lock(path: str, timeout: Optional[float] = None) -> FileLock:
    """返回一把可重入、有超时的项目锁。

    同一路径返回同一个实例，所以同一线程嵌套获取是安全的；不同线程仍然互斥。
    """
    return FileLock(
        path,
        timeout=lock_timeout() if timeout is None else timeout,
        is_singleton=True,
    )


def describe_lock_timeout(path: str) -> str:
    return (
        f"等待文件锁超时（{lock_timeout():.0f} 秒）：{path}\n"
        "可能是另一个 NovelWriter 进程正在写同一个项目，"
        "也可能是上次异常退出留下了未释放的锁文件。确认没有其他进程后可以删除该文件重试。"
    )


__all__ = [
    "DEFAULT_LOCK_TIMEOUT",
    "LOCK_TIMEOUT_ENV",
    "LockBusy",
    "Timeout",
    "describe_lock_timeout",
    "lock_timeout",
    "project_lock",
]
