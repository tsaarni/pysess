"""Tests for the `pysess.bg` Python API."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from typing import TYPE_CHECKING

import pytest
from conftest import wait_exit

if TYPE_CHECKING:
    from conftest import Gate

from pysess import bg


@pytest.fixture
def runtime_env() -> Iterator[dict[str, str]]:
    with tempfile.TemporaryDirectory(prefix="ps-") as short_dir:
        env = os.environ.copy()
        env["PYSESS_RUNTIME_DIR"] = short_dir
        try:
            yield env
        finally:
            _run_cli("kill", "--all", env=env)


def _run_cli(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pysess", *args],
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )


def _ok(*args: str, env: dict[str, str]) -> str:
    res = _run_cli(*args, env=env)
    assert res.returncode == 0, f"stdout={res.stdout!r} stderr={res.stderr!r}"
    return res.stdout


def test_bg_returns_result_and_passes_arguments() -> None:
    f = bg(lambda a, b=0: a + b, 1, b=2)
    assert f.result(timeout=5) == 3


def test_bg_keeps_exception_in_future() -> None:
    def fail() -> None:
        raise ValueError("boom")

    f = bg(fail)
    assert isinstance(f.exception(timeout=5), ValueError)
    with pytest.raises(ValueError, match="boom"):
        f.result()


def test_bg_runs_in_daemon_thread_and_is_running_until_done() -> None:
    started, release = threading.Event(), threading.Event()
    seen: list[threading.Thread] = []

    def blocked() -> str:
        seen.append(threading.current_thread())
        started.set()
        release.wait(5)
        return "done"

    f = bg(blocked)
    assert started.wait(5)
    assert seen[0].daemon
    assert seen[0].name == "pysess.bg-blocked"
    assert f.running()
    assert not f.done()
    assert not f.cancel()
    release.set()
    assert f.result(timeout=5) == "done"


def test_bg_keeps_session_free_and_kill_ends_blocked_session(
    runtime_env: dict[str, str],
) -> None:
    # A call blocked in accept() must not make the session busy.
    _ok("new", "-n", "bgt", env=runtime_env)
    _ok(
        "exec",
        "bgt",
        "-c",
        "import os, socket, pysess\n"
        "srv = socket.create_server(('127.0.0.1', 0))\n"
        "f = pysess.bg(lambda: srv.accept()[1][0])\n"
        "pid = os.getpid()",
        env=runtime_env,
    )
    out = _ok("exec", "bgt", "-c", "f.done()", env=runtime_env)
    assert "False" in out

    out = _ok(
        "exec",
        "bgt",
        "-c",
        "socket.create_connection(srv.getsockname()).close()\nf.result(timeout=5)",
        env=runtime_env,
    )
    assert "'127.0.0.1'" in out

    # A second call stays blocked forever; kill must still end the session process.
    out = _ok("exec", "bgt", "-c", "g = pysess.bg(srv.accept)\nprint('pid', pid)", env=runtime_env)
    pid = int(out.split("pid ")[1].split()[0])
    _ok("kill", "bgt", env=runtime_env)
    wait_exit(pid)


def test_bg_prints_nothing_outside_a_session(capsys: pytest.CaptureFixture[str]) -> None:
    from pysess import _bg

    before = _bg.finished()
    assert bg(lambda: 1).result(timeout=5) == 1
    _bg.wait_finished(before, 5)  # its `done` line would be printed by now
    assert capsys.readouterr().out == ""


def _exec(sid: str, code: str, env: dict[str, str]) -> str:
    return _ok("exec", sid, "-c", code, env=env)


def test_wait_returns_when_bg_call_finishes(
    runtime_env: dict[str, str], gate: Callable[[], Gate]
) -> None:
    build_gate = gate()
    _ok("new", "-n", "bgw", env=runtime_env)
    code = f"def build(src, lang):\n    {build_gate.wait}\n    return src + '-' + lang\n"
    out = _exec("bgw", code + "f = pysess.bg(build, '/tmp/x', 'go'); None", runtime_env)
    assert "[pysess: bgw | bg#1 started: build('/tmp/x', 'go')]" in out

    build_gate.open()
    out = _ok("wait", "bgw", "-t", "30", env=runtime_env)
    assert "| bg#1 done (" in out
    assert "build('/tmp/x', 'go') -> '/tmp/x-go'" in out
    assert "bg running" not in out

    _ok("wait", "bgw", "-t", "30", env=runtime_env)  # nothing running: returns at once


def test_wait_reports_failure_and_still_running_calls(
    runtime_env: dict[str, str], gate: Callable[[], Gate]
) -> None:
    slow_gate, fail_gate = gate(), gate()
    _ok("new", "-n", "bgf", env=runtime_env)
    code = f"def fail():\n    {fail_gate.wait}\n    raise ValueError('boom')\n"
    code += f"slow = pysess.bg(lambda: {slow_gate.wait})\nbad = pysess.bg(fail); None"
    _exec("bgf", code, runtime_env)

    fail_gate.open()  # reported at once, not after `slow`
    out = _ok("wait", "bgf", "-t", "30", env=runtime_env)
    assert "[pysess: bgf | bg#2 failed (" in out
    assert "fail() -> ValueError('boom')" in out
    assert "[pysess: bgf | bg running: 1 - use 'pysess wait']" in out

    assert "bg running: 1" in _ok("wait", "bgf", "-t", "0", env=runtime_env)
    assert "bg=1" in _ok("ps", env=runtime_env)

    slow_gate.open()
    assert "| bg#1 done (" in _ok("wait", "bgf", "-t", "30", env=runtime_env)


def test_wait_fails_when_session_is_killed(runtime_env: dict[str, str]) -> None:
    _ok(
        "new",
        "-n",
        "bgk",
        "-c",
        "import threading\nf = pysess.bg(threading.Event().wait); None",
        env=runtime_env,
    )
    waiter = subprocess.Popen(
        [sys.executable, "-m", "pysess", "wait", "bgk", "-t", "30"],
        env=runtime_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    time.sleep(0.2)  # likely connected; if not, wait fails with "not found" instead
    _ok("kill", "bgk", env=runtime_env)
    _out, err = waiter.communicate(timeout=10)
    assert waiter.returncode != 0, err


def test_wait_returns_on_whichever_finishes_first(
    runtime_env: dict[str, str], gate: Callable[[], Gate]
) -> None:
    bg_gate, step_gate = gate(), gate()
    _ok("new", "-n", "bgs", env=runtime_env)
    _exec("bgs", f"f = pysess.bg(lambda: {bg_gate.wait}); None", runtime_env)
    _ok("exec", "bgs", "-d", "-c", f"{step_gate.wait}; print('step done')", env=runtime_env)

    bg_gate.open()  # the bg call finishes first: wait returns, the step still runs
    out = _ok("wait", "bgs", "-t", "10", env=runtime_env)
    assert "| bg#1 done (" in out
    assert "| running" in out
    assert "step done" not in out

    step_gate.open()  # then the step
    assert "step done" in _ok("wait", "bgs", "-t", "10", env=runtime_env)
