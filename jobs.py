"""Count running jobs, so the app never restarts in the middle of one."""

from contextlib import contextmanager
import threading

_lock = threading.Lock()
_count = 0
_closed = False


def start() -> bool:
    """Count a job. False means the app is about to restart, so do not begin."""
    global _count
    with _lock:
        if _closed:
            return False
        _count += 1
        return True


def finish() -> None:
    global _count
    with _lock:
        _count -= 1


@contextmanager
def running():
    """Count work inside a job. It goes on if the browser disconnects."""
    counted = start()
    try:
        yield
    finally:
        if counted:
            finish()


def any_running() -> bool:
    return _count > 0


def close_if_idle() -> bool:
    """Refuse all further jobs, unless one is running."""
    global _closed
    with _lock:
        if _count == 0:
            _closed = True
        return _closed
