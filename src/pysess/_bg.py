"""Run a blocking call in the background while the session stays free for new steps."""

from __future__ import annotations

import itertools
import reprlib
import threading
import time
from collections.abc import Callable
from concurrent.futures import Future
from typing import Any

from pysess import _runtime

_numbers = itertools.count(1)
_changed = threading.Condition()
_running = 0
_finished = 0
_repr = reprlib.Repr(maxstring=80, maxother=80, maxlist=4, maxdict=4, maxlevel=2)


def running() -> int:
    with _changed:
        return _running


def finished() -> int:
    with _changed:
        return _finished


def wait_finished(after: int, timeout: float, step_done: Callable[[], bool] | None = None) -> None:
    """Wait until more than `after` calls have finished or `step_done()` is true.

    Without `step_done` (no step to wait for), also return when no call is running.
    """
    deadline = time.monotonic() + timeout
    with _changed:
        while _finished <= after and time.monotonic() < deadline:
            if step_done() if step_done is not None else not _running:
                break
            _changed.wait(deadline - time.monotonic())


def notify() -> None:
    """Wake `wait_finished` callers to recheck `step_done`."""
    with _changed:
        _changed.notify_all()


def _say(number: int, text: str) -> None:
    if _runtime.current_session_id is not None:
        line = " ".join(text.split())[:300]
        print(f"[pysess: {_runtime.current_session_id} | bg#{number} {line}]", flush=True)


def bg[T](fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> Future[T]:
    """Call `fn(*args, **kwargs)` in a daemon thread and return a `Future` for its result.

    Use it for a call that blocks while you still need the session, for example an HTTP
    request that waits at a debugger breakpoint. Later steps read the result with
    `f.result(timeout)`, which re-raises the call's exception, or check `f.done()`.

    In a session it prints `[pysess: <id> | bg#N started: fn(args)]`, then
    `[pysess: <id> | bg#N done (1.2s): fn(args) -> result]` (or `failed`).

    The thread is a daemon thread, so `pysess kill` ends the session even while the call
    is blocked (`ThreadPoolExecutor` threads would keep the process alive until the call
    returns). A running call cannot be cancelled; give it its own timeout.
    """
    global _running  # noqa: PLW0603 - process-wide bg call counts
    future: Future[T] = Future()
    future.set_running_or_notify_cancel()
    number = next(_numbers)
    name = getattr(fn, "__qualname__", None) or type(fn).__name__
    params = [_repr.repr(a) for a in args] + [f"{k}={_repr.repr(v)}" for k, v in kwargs.items()]
    what = f"{name}({', '.join(params)})"

    def run() -> None:
        global _running, _finished  # noqa: PLW0603 - process-wide bg call counts
        started = time.monotonic()
        try:
            result = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001 - deliver every failure via the Future, like ThreadPoolExecutor
            outcome = f"failed ({time.monotonic() - started:.1f}s): {what} -> {exc!r}"
            future.set_exception(exc)
        else:
            outcome = f"done ({time.monotonic() - started:.1f}s): {what} -> {_repr.repr(result)}"
            future.set_result(result)
        _say(number, outcome)  # before the count changes: who sees the count has the line
        with _changed:
            _running -= 1
            _finished += 1
            _changed.notify_all()

    with _changed:
        _running += 1
    _say(number, f"started: {what}")
    thread_name = f"pysess.bg-{getattr(fn, '__name__', type(fn).__name__)}"
    threading.Thread(target=run, name=thread_name, daemon=True).start()
    return future
