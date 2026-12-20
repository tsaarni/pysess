"""Tests for the pysess CLI and session daemon."""

from __future__ import annotations

import os
import queue
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from conftest import wait_exit

if TYPE_CHECKING:
    from conftest import Gate

from pysess._cli import (
    _format_idle_duration,
    _format_repl_cell,
    _transcript_to_markdown,
    build_parser,
)


@pytest.fixture
def runtime_env() -> Iterator[dict[str, str]]:
    with tempfile.TemporaryDirectory(prefix="ps-") as short_dir:
        env = os.environ.copy()
        env["PYSESS_RUNTIME_DIR"] = short_dir
        yield env


def _run_cli(
    *args: str,
    env: dict[str, str],
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pysess", *args],
        input=input_text,
        text=True,
        capture_output=True,
        env=env,
        timeout=15,
        check=False,
    )


def _extract_session_id(output: str) -> str:
    match = re.search(r"\[pysess:\s*([a-z0-9]+)\]", output)
    assert match is not None, f"Could not find session ID in: {output!r}"
    return match.group(1)


def test_cli_default_timeouts() -> None:
    parser = build_parser()
    assert parser.parse_args(["new"]).timeout == 10.0
    assert parser.parse_args(["new"]).detach is False
    assert parser.parse_args(["new", "-d"]).detach is True
    assert parser.parse_args(["new", "--detach"]).detach is True
    assert parser.parse_args(["new", "--timeout", "2.5"]).timeout == 2.5
    assert parser.parse_args(["exec", "k9x2"]).timeout == 10.0
    assert parser.parse_args(["exec", "k9x2", "-d"]).detach is True
    assert parser.parse_args(["exec", "k9x2", "--detach"]).detach is True
    assert parser.parse_args(["exec", "k9x2", "--timeout", "1.5"]).timeout == 1.5
    assert parser.parse_args(["wait", "k9x2"]).timeout == 30.0
    assert parser.parse_args(["wait", "k9x2", "-t", "0"]).timeout == 0.0
    assert parser.parse_args(["wait", "k9x2", "--timeout", "0"]).timeout == 0.0

    with pytest.raises(SystemExit):
        parser.parse_args(["new", "-d", "-t", "1"])
    with pytest.raises(SystemExit):
        parser.parse_args(["exec", "k9x2", "--detach", "--timeout", "1"])


def test_persistent_state_and_jupyter_eval(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-c", "x = 40\ny = 2", env=runtime_env)
    assert res.returncode == 0, res.stderr
    sid = _extract_session_id(res.stdout)

    try:
        res = _run_cli("exec", sid, "-c", "x + y", env=runtime_env)
        assert res.returncode == 0
        assert res.stdout.strip() == "42"

        res = _run_cli("exec", sid, "-c", "_ * 2", env=runtime_env)
        assert res.returncode == 0
        assert res.stdout.strip() == "84"
    finally:
        _run_cli("kill", sid, env=runtime_env)


def test_trailing_value_is_output_like_print(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", env=runtime_env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)

    try:
        # The value comes after the step's `print()` output.
        res = _run_cli("exec", sid, "-c", "print('first'); 40 + 2", env=runtime_env)
        assert res.stdout == "first\n42\n"

        # A long value is cut like long output; `_` holds the value itself.
        res = _run_cli("exec", sid, "-c", "'a' * 40000", env=runtime_env)
        assert res.returncode == 0
        assert " of 40,003 bytes omitted; full text: pysess.full_output()]\n" in res.stdout
        res = _run_cli("exec", sid, "-c", "len(_), len(pysess.full_output())", env=runtime_env)
        assert res.stdout.strip() == "(40000, 40003)"

        res = _run_cli("exec", sid, "-c", "print('b' * 10000)", env=runtime_env)
        assert res.returncode == 0
        assert res.stdout.strip() == "b" * 10000

        # The value of a step that finished in the background comes with its other output.
        res = _run_cli(
            "exec", sid, "-d", "-c", "import time; time.sleep(0.2); 'late'", env=runtime_env
        )
        assert "running" in res.stdout
        res = _run_cli("wait", sid, env=runtime_env)
        assert res.stdout.strip() == "'late'"
    finally:
        _run_cli("kill", sid, env=runtime_env)


def test_long_output_shortened_and_kept_for_output(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-n", "big", env=runtime_env)
    assert res.returncode == 0

    try:
        code = "print('head-' + 'x' * 200000 + 'needle' + 'y' * 200000 + '-tail')"
        res = _run_cli("exec", "big", "-c", code, env=runtime_env)
        assert res.returncode == 0
        assert len(res.stdout) < 17 * 1024
        assert res.stdout.startswith("head-")
        assert res.stdout.rstrip().endswith("-tail")
        assert "\n[pysess: output truncated, " in res.stdout
        assert " of 400,017 bytes omitted; full text: pysess.full_output()]\n" in res.stdout
        assert "needle" not in res.stdout

        # Short outputs, such as searching the shortened one, do not replace it.
        for _ in range(2):
            res = _run_cli(
                "exec",
                "big",
                "-c",
                "s = pysess.full_output(); len(s), s.find('needle')",
                env=runtime_env,
            )
            assert res.returncode == 0, res.stderr
            assert res.stdout.strip() == "(400017, 200005)"

        res = _run_cli("exec", "big", "-c", "print('z' * 100000)", env=runtime_env)
        assert "full text: pysess.full_output()" in res.stdout
        res = _run_cli(
            "exec", "big", "-c", "pysess.full_output() == 'z' * 100000 + '\\n'", env=runtime_env
        )
        assert res.stdout.strip() == "True"

        # A trailing value under the limit does not replace it.
        res = _run_cli("exec", "big", "-c", "pysess.full_output()[:3]", env=runtime_env)
        assert res.stdout.strip() == "'zzz'"
    finally:
        _run_cli("kill", "big", env=runtime_env)


def test_long_output_cut_at_line_breaks(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-n", "lines", env=runtime_env)
    assert res.returncode == 0
    try:
        code = "for i in range(20000): print(f'line {i:05} ' + 'x' * 20)"
        res = _run_cli("exec", "lines", "-c", code, env=runtime_env)
        assert res.returncode == 0
        head, note, tail = res.stdout.partition("[pysess: output truncated, ")
        assert note
        # Every line shown is whole: the head ends and the tail starts at a line break.
        assert head.endswith("\n")
        tail_lines = tail.splitlines()[1:]  # skip the rest of the note
        assert all(re.fullmatch(r"line \d{5} x{20}", line) for line in head.splitlines())
        assert all(re.fullmatch(r"line \d{5} x{20}", line) for line in tail_lines)
        assert tail_lines[-1] == "line 19999 " + "x" * 20
    finally:
        _run_cli("kill", "lines", env=runtime_env)


def test_max_output_env_and_no_shortened_output(runtime_env: dict[str, str]) -> None:
    env = {**runtime_env, "PYSESS_MAX_OUTPUT": "0"}
    res = _run_cli("new", "-n", "nocap", env=env)
    assert res.returncode == 0
    try:
        res = _run_cli("exec", "nocap", "-c", "pysess.full_output()", env=env)
        assert res.returncode == 1
        assert "No output has been shortened" in res.stderr
        res = _run_cli("exec", "nocap", "-c", "print('b' * 100000)", env=env)
        assert res.stdout.strip() == "b" * 100000
    finally:
        _run_cli("kill", "nocap", env=env)


def test_traceback_strips_internal_frames(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", env=runtime_env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)

    try:
        res = _run_cli("exec", sid, "-c", "def boom():\n    return 1 / 0\nboom()", env=runtime_env)
        assert res.returncode == 1
        assert 'File "<repl>"' in res.stderr
        assert "ZeroDivisionError" in res.stderr
        assert "_execute_cell" not in res.stderr
    finally:
        _run_cli("kill", sid, env=runtime_env)


def test_slow_call_detach_location_incremental_wait_and_busy_guard(
    runtime_env: dict[str, str], gate: Callable[[], Gate]
) -> None:
    res = _run_cli("new", env=runtime_env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)

    try:
        step = gate()
        code = f"print('step1', flush=True)\n{step.wait}\nprint('step2', flush=True)\n'done'"
        res = _run_cli("exec", sid, "-t", "0.15", "-c", code, env=runtime_env)
        assert res.returncode == 0
        assert "step1" in res.stdout
        assert f"[pysess: {sid} | running" in res.stdout
        assert "<repl>:2" in res.stdout

        busy = _run_cli("exec", sid, "-c", "1 + 1", env=runtime_env)
        assert busy.returncode == 1
        assert f"[pysess: {sid} | busy" in busy.stderr

        poll = _run_cli("wait", sid, "-t", "0", env=runtime_env)
        assert poll.returncode == 0
        assert "step1" not in poll.stdout

        step.open()
        done = _run_cli("wait", sid, "-t", "5", env=runtime_env)
        assert done.returncode == 0
        assert "step2" in done.stdout
        assert "'done'" in done.stdout
    finally:
        _run_cli("kill", sid, env=runtime_env)


def test_blocking_server_accept_and_auto_flush_on_next_exec(
    runtime_env: dict[str, str],
) -> None:
    setup = (
        "import socket\n"
        "srv = socket.create_server(('127.0.0.1', 0))\n"
        "print(f'PORT={srv.getsockname()[1]}', flush=True)\n"
        "conn, addr = srv.accept()\n"
        "msg = conn.recv(64)\n"
        "print('received:', msg.decode(), flush=True)\n"
        "srv.close()\n"
        "conn.close()\n"  # last: the client's EOF means the step is done
    )
    res = _run_cli("new", "-t", "0.2", "-c", setup, env=runtime_env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)

    try:
        assert f"[pysess: {sid} | running" in res.stdout
        assert "in accept()" in res.stdout
        port_match = re.search(r"PORT=(\d+)", res.stdout)
        assert port_match is not None
        port = int(port_match.group(1))

        with socket.create_connection(("127.0.0.1", port), timeout=2.0) as client:
            client.sendall(b"hello_from_client")
            assert client.recv(1) == b""

        # Jump straight to the next `exec` without calling `wait`:
        follow_up = _run_cli("exec", sid, "-c", "msg", env=runtime_env)
        assert follow_up.returncode == 0
        assert "received: hello_from_client" in follow_up.stdout
        assert "b'hello_from_client'" in follow_up.stdout
    finally:
        _run_cli("kill", sid, env=runtime_env)


def test_cancel_interrupts_blocking_call(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-c", "import time", env=runtime_env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)

    try:
        res = _run_cli("exec", sid, "-d", "-c", "time.sleep(30)", env=runtime_env)
        assert res.returncode == 0
        assert f"[pysess: {sid} | running" in res.stdout

        cancel_res = _run_cli("cancel", sid, env=runtime_env)
        assert cancel_res.returncode == 1
        assert "KeyboardInterrupt" in cancel_res.stderr
        assert "_sigint_handler" not in cancel_res.stderr

        after = _run_cli("exec", sid, "-c", "123", env=runtime_env)
        assert after.returncode == 0
        assert after.stdout.strip() == "123"
    finally:
        _run_cli("kill", sid, env=runtime_env)


def test_ps_and_kill_all(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-c", "alpha = [1, 2, 3]", env=runtime_env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)

    try:
        ps_all = _run_cli("ps", env=runtime_env)
        assert ps_all.returncode == 0
        assert sid in ps_all.stdout

        ps_one = _run_cli("ps", sid, env=runtime_env)
        assert ps_one.returncode == 0
        assert "alpha  list" in ps_one.stdout
    finally:
        kill_res = _run_cli("kill", "--all", env=runtime_env)
        assert kill_res.returncode == 0
        assert f"[pysess: {sid} | killed]" in kill_res.stdout

    kill_empty = _run_cli("kill", "--all", env=runtime_env)
    assert kill_empty.returncode == 0
    assert "No active sessions." in kill_empty.stdout

    ps_empty = _run_cli("ps", env=runtime_env)
    assert ps_empty.returncode == 0
    assert "No active sessions." in ps_empty.stdout


def test_idle_timeout_triggers_clean_exit_and_atexit(
    runtime_env: dict[str, str],
    tmp_path: Path,
) -> None:
    marker = tmp_path / "atexit.txt"
    env = dict(runtime_env)
    env["PYSESS_IDLE_TIMEOUT"] = "0.1"

    code = f"import atexit\natexit.register(lambda: open({str(marker)!r}, 'w').write('closed'))"
    res = _run_cli("new", "-c", code, env=env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)
    wait_exit(int(_run_cli("ps", sid, env=env).stdout.split("pid=")[1].split()[0]))

    assert marker.exists()
    assert marker.read_text() == "closed"

    missing = _run_cli("exec", sid, "-c", "1", env=env)
    assert missing.returncode == 1


def test_idle_timeout_set_in_session_and_kept_by_running_bg_call(
    runtime_env: dict[str, str], gate: Callable[[], Gate]
) -> None:
    bg_gate = gate()
    code = f"f = pysess.bg(lambda: {bg_gate.wait})\n"
    code += "(pysess.idle_timeout(), pysess.idle_timeout(0.1))"
    res = _run_cli("new", "-c", code, env=runtime_env)
    assert res.returncode == 0
    assert "(3600.0, 3600.0)" in res.stdout  # get, then set (returns the old value)
    sid = _extract_session_id(res.stdout)

    time.sleep(0.7)  # past the 0.1 s timeout and a 0.5 s idle check: the bg call keeps it
    assert _run_cli("ps", sid, env=runtime_env).returncode == 0  # `ps` is not activity

    bg_gate.open()  # idle again: exits, which ends the follower
    _run_cli("logs", sid, "-f", "--tail", "0", env=runtime_env)


def test_idle_timeout_outside_session_raises() -> None:
    import pysess

    with pytest.raises(pysess.Error, match="Not in a pysess session"):
        pysess.idle_timeout()


def test_kill_while_job_is_running(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-c", "import time", env=runtime_env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)

    res = _run_cli("exec", sid, "-d", "-c", "time.sleep(30)", env=runtime_env)
    assert res.returncode == 0
    assert f"[pysess: {sid} | running" in res.stdout

    kill_res = _run_cli("kill", sid, env=runtime_env)
    assert kill_res.returncode == 0
    assert f"[pysess: {sid} | killed]" in kill_res.stdout

    ps_res = _run_cli("ps", env=runtime_env)
    assert ps_res.returncode == 0
    assert "No active sessions." in ps_res.stdout


def test_new_session_survives_exit_of_killed_namesake(runtime_env: dict[str, str]) -> None:
    """A killed session that is still exiting must not delete files of a new namesake."""
    ignore_ctrl_c = (
        "import time\nwhile True:\n    try:\n        time.sleep(1)\n"
        "    except KeyboardInterrupt:\n        pass"
    )
    assert _run_cli("new", "-n", "rc", "-d", "-c", ignore_ctrl_c, env=runtime_env).returncode == 0
    old_pid = int(_run_cli("ps", "rc", env=runtime_env).stdout.split("pid=")[1].split()[0])
    assert _run_cli("kill", "rc", env=runtime_env).returncode == 0
    res = _run_cli("new", "-n", "rc", "-c", "x = 1", env=runtime_env)
    assert res.returncode == 0, res.stderr
    new_dir = Path(runtime_env["PYSESS_RUNTIME_DIR"]) / "sessions" / "rc"
    new_dir.mkdir(parents=True)  # as the new session's private venv would

    try:
        wait_exit(old_pid)  # about 0.5 s after `kill`: it ignores KeyboardInterrupt

        res = _run_cli("exec", "rc", "-c", "x", env=runtime_env)
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "1"
        assert new_dir.exists()
    finally:
        _run_cli("kill", "--all", env=runtime_env)


def test_kill_idle_session(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-c", "x = 1", env=runtime_env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)

    kill_res = _run_cli("kill", sid, env=runtime_env)
    assert kill_res.returncode == 0
    assert f"[pysess: {sid} | killed]" in kill_res.stdout
    assert kill_res.stderr == ""

    ps_res = _run_cli("ps", env=runtime_env)
    assert ps_res.returncode == 0
    assert "No active sessions." in ps_res.stdout


def test_session_stdout_encoding_is_utf8(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-c", "import sys; print(sys.stdout.encoding)", env=runtime_env)
    assert res.returncode == 0
    sid = _extract_session_id(res.stdout)
    try:
        assert "utf-8" in res.stdout
    finally:
        _run_cli("kill", sid, env=runtime_env)


def test_sys_exit_zero_and_nonzero_deliver_responses(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", env=runtime_env)
    assert res.returncode == 0
    sid1 = _extract_session_id(res.stdout)

    exit_ok = _run_cli("exec", sid1, "-c", "import sys; print('bye'); sys.exit(0)", env=runtime_env)
    assert exit_ok.returncode == 0
    assert exit_ok.stdout.strip() == "bye"

    res2 = _run_cli("new", env=runtime_env)
    assert res2.returncode == 0
    sid2 = _extract_session_id(res2.stdout)

    exit_err = _run_cli("exec", sid2, "-c", "import sys; sys.exit('fatal error')", env=runtime_env)
    assert exit_err.returncode == 1
    assert "fatal error" in exit_err.stderr


def test_main_module_semantics_and_builtins_module(runtime_env: dict[str, str]) -> None:
    code = (
        "from __future__ import annotations\n"
        "import types, typing\n"
        "from dataclasses import dataclass\n"
        "class Inner:\n"
        "    pass\n"
        "@dataclass\n"
        "class Outer:\n"
        "    item: Inner\n"
        "hints = typing.get_type_hints(Outer)\n"
        "(hints['item'] is Inner, isinstance(__builtins__, types.ModuleType))\n"
    )
    res = _run_cli("new", "-c", code, env=runtime_env)
    assert res.returncode == 0, res.stderr
    sid = _extract_session_id(res.stdout)
    try:
        assert "(True, True)" in res.stdout
    finally:
        _run_cli("kill", sid, env=runtime_env)


def test_new_with_missing_file_does_not_leak_session(
    runtime_env: dict[str, str],
    tmp_path: Path,
) -> None:
    missing_file = tmp_path / "does_not_exist.py"
    res = _run_cli("new", str(missing_file), env=runtime_env)
    assert res.returncode == 1
    assert "[pysess:" not in res.stdout

    ps_res = _run_cli("ps", env=runtime_env)
    assert ps_res.returncode == 0
    assert "No active sessions." in ps_res.stdout


def test_invalid_session_id_rejected(runtime_env: dict[str, str]) -> None:
    res = _run_cli("exec", "../traversal", "-c", "1", env=runtime_env)
    assert res.returncode == 1
    assert "Invalid session ID" in res.stderr


def test_format_idle_duration() -> None:
    assert _format_idle_duration(0.0) == "0s"
    assert _format_idle_duration(0.9) == "0s"
    assert _format_idle_duration(5.2) == "5s"
    assert _format_idle_duration(59.9) == "59s"
    assert _format_idle_duration(60.0) == "1m"
    assert _format_idle_duration(65.0) == "1m5s"
    assert _format_idle_duration(3600.0) == "1h"
    assert _format_idle_duration(3660.0) == "1h1m"
    assert _format_idle_duration(86400.0) == "1d"
    assert _format_idle_duration(90000.0) == "1d1h"


def test_detach_flag_on_new_and_exec(runtime_env: dict[str, str], gate: Callable[[], Gate]) -> None:
    g1, g2 = gate(), gate()
    res = _run_cli("new", "-d", "-c", f"{g1.wait}\nprint('new_done')", env=runtime_env)
    assert res.returncode == 0, res.stderr
    sid = _extract_session_id(res.stdout)
    assert f"[pysess: {sid} | running" in res.stdout

    try:
        g1.open()
        wait_res = _run_cli("wait", sid, "--timeout", "10", env=runtime_env)
        assert wait_res.returncode == 0, wait_res.stderr
        assert "new_done" in wait_res.stdout

        code = f"{g2.wait}\nprint('exec_done')"
        exec_res = _run_cli("exec", sid, "--detach", "-c", code, env=runtime_env)
        assert exec_res.returncode == 0, exec_res.stderr
        assert f"[pysess: {sid} | running" in exec_res.stdout

        g2.open()
        wait_res2 = _run_cli("wait", sid, "-t", "10", env=runtime_env)
        assert wait_res2.returncode == 0, wait_res2.stderr
        assert "exec_done" in wait_res2.stdout
    finally:
        _run_cli("kill", sid, env=runtime_env)


def test_named_session_and_collision_guard(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-n", "http-srv", "-c", "port = 8080", env=runtime_env)
    assert res.returncode == 0, res.stderr
    assert "[pysess: http-srv]" in res.stdout

    try:
        dup = _run_cli("new", "--name", "http-srv", env=runtime_env)
        assert dup.returncode == 1
        assert "already exists" in dup.stderr

        exec_res = _run_cli("exec", "http-srv", "-c", "port", env=runtime_env)
        assert exec_res.returncode == 0, exec_res.stderr
        assert exec_res.stdout.strip() == "8080"
    finally:
        kill_res = _run_cli("kill", "http-srv", env=runtime_env)
        assert kill_res.returncode == 0

    bad = _run_cli("new", "-n", "../bad", env=runtime_env)
    assert bad.returncode == 1
    assert "Invalid session ID" in bad.stderr


def test_format_repl_cell() -> None:
    assert _format_repl_cell("x = 1\n") == ">>> x = 1\n"
    assert _format_repl_cell("for i in range(2):\n    print(i)\n") == (
        ">>> for i in range(2):\n...     print(i)\n"
    )
    assert _format_repl_cell("a = 1\n\nb = 2") == ">>> a = 1\n...\n... b = 2\n"
    assert _format_repl_cell("") == ">>> \n"


def test_session_log_dir_disabled_by_default(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-n", "nolog", "-c", "x = 1", env=runtime_env)
    assert res.returncode == 0, res.stderr
    try:
        log_files = list(Path(runtime_env["PYSESS_RUNTIME_DIR"]).glob("*.log"))
        assert log_files == []
    finally:
        _run_cli("kill", "nolog", env=runtime_env)


def test_session_log_dir_records_repl_transcript(runtime_env: dict[str, str]) -> None:
    with tempfile.TemporaryDirectory(prefix="pslog-") as log_dir:
        env = runtime_env.copy()
        env["PYSESS_LOG_DIR"] = log_dir

        res = _run_cli("new", "-n", "audit", "-c", "x = 40\ny = 2\n", env=env)
        assert res.returncode == 0, res.stderr

        try:
            res = _run_cli("exec", "audit", "-c", "x + y", env=env)
            assert res.returncode == 0

            res = _run_cli(
                "exec",
                "audit",
                "-c",
                "for i in range(2):\n    print(i)\n",
                env=env,
            )
            assert res.returncode == 0

            res = _run_cli("exec", "audit", "-c", "print('no_nl', end='')", env=env)
            assert res.returncode == 0

            res = _run_cli("exec", "audit", "-c", "1 / 0", env=env)
            assert res.returncode == 1
        finally:
            _run_cli("kill", "audit", env=env)

        log_files = list(Path(log_dir).glob("*.log"))
        assert len(log_files) == 1
        log_path = log_files[0]
        assert re.fullmatch(r"\d{8}-\d{6}-audit\.log", log_path.name)

        content = log_path.read_text(encoding="utf-8")
        ts_re = r"# pysess \d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:[+-]\d{2}:\d{2}|Z)"
        expected_re = (
            f"^{ts_re}\n"
            r">>> x = 40\n"
            r"\.\.\. y = 2\n"
            f"{ts_re}\n"
            r">>> x \+ y\n"
            r"42\n"
            f"{ts_re}\n"
            r">>> for i in range\(2\):\n"
            r"\.\.\.     print\(i\)\n"
            r"0\n"
            r"1\n"
            f"{ts_re}\n"
            r">>> print\('no_nl', end=''\)\n"
            r"no_nl\n"
            f"{ts_re}\n"
            r">>> 1 / 0\n"
            r"Traceback \(most recent call last\):"
        )
        assert re.search(expected_re, content) is not None, content
        assert "ZeroDivisionError: division by zero\n" in content


def test_fd_level_output_from_subprocesses_is_captured(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-n", "fdcap", "-c", "import os, subprocess, sys", env=runtime_env)
    assert res.returncode == 0, res.stderr
    try:
        code = (
            "print('before')\n"
            "subprocess.run(['sh', '-c', 'echo child-out; echo child-err >&2'])\n"
            "os.system('echo from-system')\n"
            "os.write(1, b'raw-fd\\n')\n"
            "print('after')\n"
        )
        res = _run_cli("exec", "fdcap", "-c", code, env=runtime_env)
        assert res.returncode == 0, res.stderr
        # Python and child-process output share one pipe, so their order is kept.
        assert res.stdout.splitlines() == ["before", "child-out", "from-system", "raw-fd", "after"]
        assert res.stderr.strip() == "child-err"

        res = _run_cli("exec", "fdcap", "-c", "print('ü', end='')\n1 / 0", env=runtime_env)
        assert res.returncode == 1
        assert res.stdout == "ü"
        assert "ZeroDivisionError" in res.stderr
    finally:
        _run_cli("kill", "fdcap", env=runtime_env)


def test_output_after_step_finished_is_delivered_later(
    runtime_env: dict[str, str], gate: Callable[[], Gate]
) -> None:
    go, printed = gate(), gate()
    res = _run_cli("new", "-n", "late", "-c", "import subprocess", env=runtime_env)
    assert res.returncode == 0, res.stderr
    try:
        res = _run_cli(
            "exec",
            "late",
            "-c",
            f"sh = 'read _ < {go.path}; echo late-out; echo > {printed.path}'\n"
            "p = subprocess.Popen(['sh', '-c', sh])",
            env=runtime_env,
        )
        assert res.returncode == 0, res.stderr
        assert "late-out" not in res.stdout
        go.open()
        printed.passed()

        res = _run_cli("exec", "late", "-c", "p.wait()", env=runtime_env)
        assert res.returncode == 0, res.stderr
        assert res.stdout.splitlines() == ["late-out", "0"]
    finally:
        _run_cli("kill", "late", env=runtime_env)


def test_reassigned_sys_streams_are_restored_after_step(runtime_env: dict[str, str]) -> None:
    res = _run_cli(
        "new", "-n", "streams", "-c", "import io, sys; sys.stderr = io.StringIO()", env=runtime_env
    )
    assert res.returncode == 0, res.stderr
    try:
        res = _run_cli("exec", "streams", "-c", "1 / 0", env=runtime_env)
        assert res.returncode == 1
        assert "ZeroDivisionError" in res.stderr

        code = "sys.__stdout__.write('a\\n')\nsys.stdout.buffer.write(b'b\\n')\nprint('c', end='')"
        res = _run_cli("exec", "streams", "-c", code, env=runtime_env)
        assert res.returncode == 0, res.stderr
        assert res.stdout == "a\nb\nc"
    finally:
        _run_cli("kill", "streams", env=runtime_env)


def test_logs_shows_transcript_and_tail(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-n", "logview", "-c", "x = 40\ny = 2\n", env=runtime_env)
    assert res.returncode == 0, res.stderr
    try:
        assert _run_cli("exec", "logview", "-c", "x + y", env=runtime_env).returncode == 0
        assert _run_cli("exec", "logview", "-c", "print('hello')", env=runtime_env).returncode == 0

        # Ephemeral transcript uses an unlinked file: no .log files in runtime_dir.
        assert list(Path(runtime_env["PYSESS_RUNTIME_DIR"]).rglob("*.log")) == []

        logs = _run_cli("logs", "logview", env=runtime_env)
        assert logs.returncode == 0, logs.stderr
        assert ">>> x = 40\n... y = 2\n" in logs.stdout
        assert ">>> x + y\n42\n" in logs.stdout
        assert ">>> print('hello')\nhello\n" in logs.stdout

        tailed = _run_cli("logs", "logview", "--tail", "2", env=runtime_env)
        assert tailed.returncode == 0, tailed.stderr
        assert tailed.stdout == ">>> print('hello')\nhello\n"

        zero = _run_cli("logs", "logview", "--tail", "0", env=runtime_env)
        assert zero.returncode == 0, zero.stderr
        assert zero.stdout == ""

        neg = _run_cli("logs", "logview", "--tail", "-1", env=runtime_env)
        assert neg.returncode == 2
        assert "must be >= 0" in neg.stderr
    finally:
        _run_cli("kill", "logview", env=runtime_env)

    missing = _run_cli("logs", "logview", env=runtime_env)
    assert missing.returncode == 1
    assert "not found" in missing.stderr


def test_logs_follow_streams_live_output_and_exits_on_kill(
    runtime_env: dict[str, str], gate: Callable[[], Gate]
) -> None:
    res = _run_cli("new", "-n", "live", "-c", "'ready'", env=runtime_env)
    assert res.returncode == 0, res.stderr
    follower = subprocess.Popen(
        [sys.executable, "-m", "pysess", "logs", "live", "-f"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=runtime_env,
    )
    lines: queue.Queue[str] = queue.Queue()
    assert follower.stdout is not None
    stdout = follower.stdout
    threading.Thread(target=lambda: [lines.put(x) for x in stdout], daemon=True).start()

    def read_until(text: str) -> list[str]:
        seen: list[str] = []
        while not seen or text not in seen[-1]:
            try:
                seen.append(lines.get(timeout=10))
            except queue.Empty:
                pytest.fail(f"no {text!r} from follower, got: {seen}")
        return seen

    try:
        read_until("'ready'")  # the follower is attached
        step_gate = gate()  # tick-1 streams while the step still runs
        code = f"print('tick-1', flush=True)\n{step_gate.wait}\nprint('tick-2', flush=True)"
        step = _run_cli("exec", "live", "-d", "-c", code, env=runtime_env)
        assert step.returncode == 0, step.stderr
        read_until("tick-1")

        step_gate.open()
        wait_res = _run_cli("wait", "live", "-t", "5", env=runtime_env)
        assert wait_res.returncode == 0, wait_res.stderr
        read_until("tick-2")

        _run_cli("kill", "live", env=runtime_env)
        assert follower.wait(timeout=5) == 0
    finally:
        if follower.poll() is None:
            follower.kill()
            follower.wait(timeout=2)
        _run_cli("kill", "live", env=runtime_env)


def test_logs_color_formatting(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-n", "colorlog", "-c", "print('plain')", env=runtime_env)
    assert res.returncode == 0, res.stderr
    try:
        assert _run_cli("exec", "colorlog", "-c", "1 / 0", env=runtime_env).returncode == 1

        # Default on non-TTY pipe emits plain text with no ANSI codes.
        plain = _run_cli("logs", "colorlog", env=runtime_env)
        assert plain.returncode == 0, plain.stderr
        assert "\033[" not in plain.stdout

        # FORCE_COLOR enables ANSI styling; NO_COLOR overrides FORCE_COLOR.
        colored = _run_cli("logs", "colorlog", env={**runtime_env, "FORCE_COLOR": "1"})
        assert colored.returncode == 0, colored.stderr
        assert "\033[2m# pysess " in colored.stdout
        assert "\033[1;36m>>>\033[0m\033[1m print('plain')\033[0m\nplain\n" in colored.stdout
        assert "\033[31mTraceback (most recent call last):\033[0m\n" in colored.stdout
        assert "\033[1;31mZeroDivisionError: division by zero\033[0m\n" in colored.stdout

        disabled = _run_cli(
            "logs", "colorlog", env={**runtime_env, "FORCE_COLOR": "1", "NO_COLOR": "1"}
        )
        assert disabled.returncode == 0, disabled.stderr
        assert "\033[" not in disabled.stdout
    finally:
        _run_cli("kill", "colorlog", env=runtime_env)


def test_transcript_to_markdown() -> None:
    transcript = (
        "# pysess 2026-11-17T20:26:36+02:00\n"
        ">>> x = 40\n"
        "... y = 2\n"
        "# pysess 2026-11-17T20:26:37+02:00\n"
        ">>> print('```')\n"
        "```\n"
        "# pysess <not-a-timestamp>\n"
        ">>> pass\n"
    )
    assert _transcript_to_markdown(transcript) == (
        "<sub>2026-11-17 20:26:36</sub>\n\n"
        "```pycon\n>>> x = 40\n... y = 2\n```\n\n"
        "<sub>2026-11-17 20:26:37</sub>\n\n"
        "````pycon\n>>> print('```')\n```\n````\n\n"
        "<sub>&lt;not-a-timestamp&gt;</sub>\n\n"
        "```pycon\n>>> pass\n```\n"
    )
    # Output before the first step header (`--tail`) gets its own block.
    assert _transcript_to_markdown("late\n") == "```pycon\nlate\n```\n"
    assert _transcript_to_markdown("") == ""


def test_logs_markdown(runtime_env: dict[str, str]) -> None:
    res = _run_cli("new", "-n", "mdlog", "-c", "print('hello')", env=runtime_env)
    assert res.returncode == 0, res.stderr
    try:
        md = _run_cli("logs", "mdlog", "--md", env={**runtime_env, "FORCE_COLOR": "1"})
        assert md.returncode == 0, md.stderr
        assert re.fullmatch(
            r"<sub>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}</sub>\n\n"
            r"```pycon\n>>> print\('hello'\)\nhello\n```\n",
            md.stdout,
        ), md.stdout

        both = _run_cli("logs", "mdlog", "--md", "-f", env=runtime_env)
        assert both.returncode == 2
        assert "not allowed with argument" in both.stderr
    finally:
        _run_cli("kill", "mdlog", env=runtime_env)
