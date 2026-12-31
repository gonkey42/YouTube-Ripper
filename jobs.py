"""Count running jobs, so the app never restarts in the middle of one."""

from contextlib import contextmanager
import threading

# Reentrant, because garbage collection can call finish() while this thread holds it.
_lock = threading.RLock()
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


class Counted:
    """Response chunks that count as a job until they are closed or dropped.

    Do not use Response.call_on_close for this. Werkzeug skips it when the
    client resets the connection, and always skips it for files it sends. The
    server lets go of these chunks in every case, so __del__ covers those.
    Call start() before making one.
    """

    def __init__(self, chunks):
        self._open = True
        self._chunks = chunks
        self._iterator = iter(chunks)

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._iterator)

    def close(self) -> None:
        if not self._open:
            return
        self._open = False
        try:
            if hasattr(self._chunks, "close"):
                self._chunks.close()
        finally:
            finish()

    __del__ = close


def any_running() -> bool:
    return _count > 0


def close_if_idle() -> bool:
    """Refuse all further jobs, unless one is running."""
    global _closed
    with _lock:
        if _count == 0:
            _closed = True
        return _closed
