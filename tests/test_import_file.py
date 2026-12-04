"""Tests for `pysess.import_file` and the `--import` CLI option."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

DRIVER_A = """\
__all__ = ["Response", "Client", "helper_value"]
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

_PREFIX = "b"

@dataclass
class Response:
    kind: str = "b"

def make():
    return Response()

def _private():
    return _PREFIX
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


def _ok(
    *args: str, env: dict[str, str], cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    res = _run(*args, env=env, cwd=cwd)
    assert res.returncode == 0, f"stdout={res.stdout!r} stderr={res.stderr!r}"
    return res


def test_import_file_keeps_modules_separate_and_warns_on_replaced_names(
    env: dict[str, str], tmp_path: Path
) -> None:
    res = _ok("new", "-n", "ld", "--import", "drv_a.py", env=env, cwd=tmp_path)
    assert res.stdout.strip() == "[pysess: ld]"  # no module repr
    assert res.stderr == ""

    res = _ok("exec", "ld", "--import", str(tmp_path / "drv_b.py"), env=env)
    assert "pysess.import_file: Response from drv_b replaces Response from drv_a" in res.stderr

    out = _ok(
        "exec",
        "ld",
        "-c",
        "(Client().get().kind, helper_value(), make().kind, Response.__module__,"
        " drv_a.Response.kind, 'Client' in dir(drv_a), '_private' in globals(),"
        " 'dataclass' in globals(), 'helper_value' in dir(drv_b))",
        env=env,
    ).stdout
    # drv_a's code still uses its own Response and _PREFIX after drv_b replaced them in the
    # session; drv_a has __all__, drv_b exports every public name (also imported ones).
    assert out.strip() == "('a', 'a', 'b', 'drv_b', 'a', True, False, True, False)"


def test_import_file_again_reruns_in_same_module(env: dict[str, str], tmp_path: Path) -> None:
    _ok("new", "-n", "rl", "--import", str(tmp_path / "drv_a.py"), env=env)
    _ok("exec", "rl", "-c", "old = Client(); mod = drv_a", env=env)
    (tmp_path / "drv_a.py").write_text(DRIVER_A.replace('"a"', '"a2"'))

    res = _ok(
        "exec", "rl", "-c", "pysess_mod = __import__('pysess').import_file(drv_a.__file__)", env=env
    )
    assert res.stderr == ""  # importing the same module again is not a replacement

    out = _ok(
        "exec",
        "rl",
        "-c",
        "(pysess_mod is mod is drv_a, Client().get().kind, helper_value(),"
        " isinstance(old, Client))",
        env=env,
    ).stdout
    assert out.strip() == "(True, 'a2', 'a2', False)"


def test_import_file_warns_when_replacing_session_variable(
    env: dict[str, str], tmp_path: Path
) -> None:
    _ok("new", "-n", "sv", "-c", "Response = 1", env=env)
    res = _ok("exec", "sv", "--import", str(tmp_path / "drv_a.py"), env=env)
    assert "Response from drv_a replaces Response set in the session" in res.stderr


def test_import_file_traceback_shows_file(env: dict[str, str], tmp_path: Path) -> None:
    bad = tmp_path / "bad_drv.py"
    bad.write_text("x = 1\nraise ValueError('broken driver')\n")
    _ok("new", "-n", "tb", env=env)
    res = _run("exec", "tb", "--import", str(bad), env=env)
    assert res.returncode == 1
    assert f'File "{bad}", line 2' in res.stderr
    assert "ValueError: broken driver" in res.stderr
    assert "importlib" not in res.stderr
    # A failed first import leaves no module and exports nothing.
    out = _ok(
        "exec", "tb", "-c", "import sys; ('bad_drv' in sys.modules, 'x' in globals())", env=env
    )
    assert out.stdout.strip() == "(False, False)"


def test_import_file_errors(env: dict[str, str], tmp_path: Path) -> None:
    res = _run("new", "-n", "er", "--import", str(tmp_path / "missing.py"), env=env)
    assert res.returncode == 1
    assert "No such file" in res.stderr
    assert _run("ps", "er", env=env).returncode != 0  # checked before the session starts

    (tmp_path / "json.py").write_text("x = 1\n")
    (tmp_path / "my-drv.py").write_text("x = 1\n")
    _ok("new", "-n", "er", "-c", "import json, pysess", env=env)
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


def test_import_file_with_code_and_multiple_files(env: dict[str, str], tmp_path: Path) -> None:
    res = _ok(
        "new",
        "-n",
        "mc",
        "--import",
        str(tmp_path / "drv_a.py"),
        "--import",
        str(tmp_path / "drv_b.py"),
        "-c",
        "(helper_value(), make().kind)",
        env=env,
    )
    assert "('a', 'b')" in res.stdout
