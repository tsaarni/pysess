"""Tests for `pysess.import_file`."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

DRIVER_A = """\
_PREFIX = "a"

class Response:
    kind = "a"

class Client:
    def get(self):
        return Response()

def helper_value():
    return _PREFIX
"""

DRIVER_B = """\
from dataclasses import dataclass

@dataclass
class Response:
    kind: str = "b"

def make():
    return Response()
"""


@pytest.fixture
def env(tmp_path: Path) -> Iterator[dict[str, str]]:
    (tmp_path / "drv_a.py").write_text(DRIVER_A)
    (tmp_path / "drv_b.py").write_text(DRIVER_B)
    with tempfile.TemporaryDirectory(prefix="ps-") as short_dir:
        e = os.environ.copy()
        e["PYSESS_RUNTIME_DIR"] = short_dir
        try:
            yield e
        finally:
            _run("kill", "--all", env=e)


def _run(
    *args: str, env: dict[str, str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "pysess", *args],
        text=True,
        capture_output=True,
        env=env,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        timeout=15,
        check=False,
    )


def _imp(*paths: Path | str) -> str:
    """Code that imports `paths` with `pysess.import_file()`, ending in `None` (no repr)."""
    calls = "".join(f"pysess.import_file({str(p)!r}); " for p in paths)
    return f"{calls}None"


def _ok(
    *args: str, env: dict[str, str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    res = _run(*args, env=env, cwd=cwd)
    assert res.returncode == 0, f"stdout={res.stdout!r} stderr={res.stderr!r}"
    return res


def test_import_file_keeps_modules_separate(env: dict[str, str], tmp_path: Path) -> None:
    res = _ok("new", "-n", "ld", "-c", _imp("drv_a.py", "drv_b.py"), env=env, cwd=tmp_path)
    assert res.stdout.strip() == "[pysess: ld]"  # no module repr
    assert res.stderr == ""

    out = _ok(
        "exec",
        "ld",
        "-c",
        "(drv_a.Client().get().kind, drv_a.helper_value(), drv_b.make().kind,"
        " drv_a.Response.__module__, drv_b.Response.__module__)",
        env=env,
    ).stdout
    assert out.strip() == "('a', 'a', 'b', 'drv_a', 'drv_b')"


def test_import_file_name_and_alias(env: dict[str, str], tmp_path: Path) -> None:
    _ok("new", "-n", "al", env=env)
    out = _ok(
        "exec",
        "al",
        "-c",
        f"pysess.import_file({str(tmp_path / 'drv_a.py')!r}, name='kc');"
        f" b = pysess.import_file({str(tmp_path / 'drv_b.py')!r});"
        " (kc.helper_value(), 'drv_a' in globals(), b is drv_b)",
        env=env,
    ).stdout
    assert out.strip() == "('a', False, True)"


def test_import_file_again_reruns_in_same_module(env: dict[str, str], tmp_path: Path) -> None:
    _ok("new", "-n", "rl", "-c", _imp(tmp_path / "drv_a.py"), env=env)
    _ok("exec", "rl", "-c", "old = drv_a.Client(); mod = drv_a", env=env)
    (tmp_path / "drv_a.py").write_text(DRIVER_A.replace('"a"', '"a2"'))

    res = _ok("exec", "rl", "-c", "again = pysess.import_file(drv_a.__file__)", env=env)
    assert res.stderr == ""  # importing the same module again is not a replacement

    out = _ok(
        "exec",
        "rl",
        "-c",
        "(again is mod is drv_a, drv_a.Client().get().kind, drv_a.helper_value(),"
        " isinstance(old, drv_a.Client))",
        env=env,
    ).stdout
    assert out.strip() == "(True, 'a2', 'a2', False)"


def test_import_file_warns_when_replacing_session_variable(
    env: dict[str, str], tmp_path: Path
) -> None:
    _ok("new", "-n", "sv", "-c", "drv_a = 1", env=env)
    res = _ok("exec", "sv", "-c", _imp(tmp_path / "drv_a.py"), env=env)
    assert "drv_a replaces drv_a set in the session" in res.stderr


def test_import_file_traceback_shows_file(env: dict[str, str], tmp_path: Path) -> None:
    bad = tmp_path / "bad_drv.py"
    bad.write_text("x = 1\nraise ValueError('broken driver')\n")
    _ok("new", "-n", "tb", env=env)
    res = _run("exec", "tb", "-c", _imp(bad), env=env)
    assert res.returncode == 1
    assert f'File "{bad}", line 2' in res.stderr
    assert "ValueError: broken driver" in res.stderr
    assert "importlib" not in res.stderr
    # A failed first import leaves no module and binds nothing.
    out = _ok(
        "exec",
        "tb",
        "-c",
        "import sys; ('bad_drv' in sys.modules, 'bad_drv' in globals())",
        env=env,
    )
    assert out.stdout.strip() == "(False, False)"


def test_import_file_errors(env: dict[str, str], tmp_path: Path) -> None:
    _ok("new", "-n", "er", "-c", "import json, pysess", env=env)
    res = _run("exec", "er", "-c", _imp(tmp_path / "missing.py"), env=env)
    assert res.returncode == 1
    assert "No such file" in res.stderr

    (tmp_path / "json.py").write_text("x = 1\n")
    (tmp_path / "my-drv.py").write_text("x = 1\n")
    res = _run("exec", "er", "-c", f"pysess.import_file({str(tmp_path / 'json.py')!r})", env=env)
    assert "Module 'json' is already loaded from" in res.stderr
    res = _run("exec", "er", "-c", f"pysess.import_file({str(tmp_path / 'my-drv.py')!r})", env=env)
    assert "is not an identifier; pass name=..." in res.stderr
    out = _ok(
        "exec",
        "er",
        "-c",
        f"pysess.import_file({str(tmp_path / 'my-drv.py')!r}, name='my_drv').x, my_drv.x",
        env=env,
    ).stdout
    assert out.strip() == "(1, 1)"


def test_import_file_multiple_files_then_code(env: dict[str, str], tmp_path: Path) -> None:
    res = _ok(
        "new",
        "-n",
        "mc",
        "-c",
        _imp(tmp_path / "drv_a.py", tmp_path / "drv_b.py")
        + "; (drv_a.helper_value(), drv_b.make().kind)",
        env=env,
    )
    assert "('a', 'b')" in res.stdout


def test_pysess_is_preloaded_and_hidden_from_ps(env: dict[str, str]) -> None:
    _ok("new", "-n", "pl", env=env)
    out = _ok("exec", "pl", "-c", "pysess.bg(lambda: 42).result(timeout=5)", env=env).stdout
    assert out.strip().splitlines()[-1] == "42"  # after the bg#N status lines
    assert "pysess" not in _ok("ps", "pl", env=env).stdout.split("vars:")[1]
    _ok("exec", "pl", "-c", "pysess = 1", env=env)  # shown once the user replaces it
    assert "pysess" in _ok("ps", "pl", env=env).stdout.split("vars:")[1]


def test_import_file_missing_keeps_session(env: dict[str, str], tmp_path: Path) -> None:
    res = _run("new", "-n", "mf", "-c", _imp("missing.py"), env=env, cwd=tmp_path)
    assert res.returncode == 1
    assert f"No such file: {tmp_path / 'missing.py'}" in res.stderr
    assert _run("ps", "mf", env=env).returncode == 0
