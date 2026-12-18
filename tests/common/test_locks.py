"""项目文件锁的可重入性、互斥与等待时限。"""
import threading

from filelock import Timeout

from core.common.locks import DEFAULT_LOCK_TIMEOUT, lock_timeout, project_lock


def test_same_thread_nesting_does_not_deadlock(tmp_path):
    """同一线程嵌套拿同一把锁必须直接通过，不能互相等。"""
    path = str(tmp_path / ".demo.lock")
    with project_lock(path, timeout=3):
        with project_lock(path, timeout=3):
            pass  # 走到这里就说明没自锁


def test_other_thread_is_still_excluded(tmp_path):
    """可重入不能变成不互斥：另一个线程仍然要被挡在外面。"""
    path = str(tmp_path / ".demo.lock")
    outcome = []

    def contender():
        try:
            with project_lock(path, timeout=1):
                outcome.append("acquired")
        except Timeout:
            outcome.append("timeout")

    with project_lock(path, timeout=1):
        thread = threading.Thread(target=contender)
        thread.start()
        thread.join(10)

    assert outcome == ["timeout"]


def test_timeout_is_finite_by_default():
    """默认必须是有限等待——无限等待会让界面停在一个不报错的地方。"""
    assert lock_timeout() == DEFAULT_LOCK_TIMEOUT
    assert 0 < DEFAULT_LOCK_TIMEOUT < float("inf")
