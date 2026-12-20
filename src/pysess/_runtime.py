"""Runtime directory, session socket, and error helpers shared by the CLI and the Python API."""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import stat
from collections.abc import Iterator
from pathlib import Path
from types import EllipsisType
from typing import Any

_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,31}$")

# ID of the session this process serves, set by the session daemon at startup.
# `None` when `pysess` is imported in a regular Python process.
current_session_id: str | None = None
# Seconds without activity before the session exits (`None`: never), set by the daemon.
current_idle_timeout: float | None = None
# `(fd, start, end)` byte ranges of the last output that a response shortened, set by the daemon.
truncated_output: list[tuple[int, int, int]] = []


class Error(RuntimeError):
    """Error raised by the `pysess` Python API."""


def idle_timeout(seconds: float | EllipsisType | None = ...) -> float | None:
    """Return this session's idle timeout in seconds (`None`: never exits for being idle).

    `idle_timeout(14400)` sets it from now on and returns the old value; `None` or `0`
    disables it. The default comes from `PYSESS_IDLE_TIMEOUT` (3600).
    """
    global current_idle_timeout  # noqa: PLW0603 - process-wide session state
    if current_session_id is None:
        raise Error("Not in a pysess session.")
    old = current_idle_timeout
    if not isinstance(seconds, EllipsisType):
        current_idle_timeout = float(seconds) if seconds and seconds > 0 else None
    return old


def full_output() -> str:
    """Return the full text of the last output that was too long to show in full.

    A step's output over 16 KB (default; `PYSESS_MAX_OUTPUT`) is shown as its head and tail with a
    note. The full text stays readable here until another output is shortened; steps with
    shorter output do not replace it. Search it instead of printing it again, for example
    `re.findall(r".{0,80}needle.{0,80}", pysess.full_output())`.
    """
    if current_session_id is None:
        raise Error("Not in a pysess session.")
    if not truncated_output:
        raise Error("No output has been shortened in this session.")
    # stdout, then stderr if it was also shortened.
    parts = [os.pread(fd, end - start, start) for fd, start, end in truncated_output]
    return "\n".join(part.decode("utf-8", errors="replace") for part in parts)


def validate_name(name: str, kind: str) -> str:
    """Return `name` if it is a valid session ID or venv name, else raise `Error`."""
    if not isinstance(name, str) or not _NAME_RE.match(name):
        raise Error(f"Invalid {kind}: {name!r}.")
    return name


def runtime_dir() -> Path:
    """Return the per-user runtime directory for session sockets and venvs.

    Defaults to `/tmp/pysess-<uid>` (like tmux's `/tmp/tmux-<uid>`) rather than
    `$XDG_RUNTIME_DIR`, so a sandboxed agent needs no access to the directory that holds
    the user's keyring, D-Bus, and audio sockets. `/tmp` is hard-coded instead of using
    `$TMPDIR` so that a sandbox and the user's terminal resolve the same directory.
    """
    if custom := os.environ.get("PYSESS_RUNTIME_DIR"):
        base = Path(custom)
    else:
        base = Path("/tmp") / f"pysess-{os.getuid()}"
    base.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        base.chmod(0o700)
    st = base.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise Error(f"Runtime path '{base}' is not a directory.")
    if st.st_uid != os.getuid():
        raise Error(f"Runtime directory '{base}' is not owned by the current user.")
    if stat.S_IMODE(st.st_mode) & 0o077:
        raise Error(f"Runtime directory '{base}' has insecure permissions.")
    return base


def socket_path(session_id: str) -> Path:
    """Return the validated Unix domain socket path for `session_id`."""
    return runtime_dir() / f"{validate_name(session_id, 'session ID')}.sock"


def session_dir(session_id: str) -> Path:
    """Return the directory of session `session_id`'s files, such as its private venv."""
    return runtime_dir() / "sessions" / validate_name(session_id, "session ID")


def is_socket_alive(sock_path: Path) -> bool:
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            probe.settimeout(0.2)
            probe.connect(str(sock_path))
            return True
    except OSError:
        return False


def _connect(session_id: str, timeout: float) -> socket.socket:
    """Connect to session `session_id`'s Unix socket with `timeout`."""
    sock_path = socket_path(session_id)
    if not sock_path.exists():
        raise Error(f"Session '{session_id}' not found.")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(timeout)
        sock.connect(str(sock_path))
    except OSError as exc:
        sock.close()
        raise Error(f"Session '{session_id}' is unreachable ({exc}).") from exc
    return sock


def send_request(session_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Send one JSON request to session `session_id` and return its JSON response."""
    req_timeout = max(0.0, float(payload.get("timeout", 0.0)))
    try:
        with _connect(session_id, req_timeout + 5.0) as sock:
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            with sock.makefile("r", encoding="utf-8") as reader:
                line = reader.readline()
    except OSError as exc:
        raise Error(f"Session '{session_id}' is unreachable ({exc}).") from exc

    if not line:
        raise Error(f"Session '{session_id}' closed connection without a response.")
    return json.loads(line)


def stream_request(session_id: str, payload: dict[str, Any]) -> Iterator[bytes]:
    """Send one JSON request, verify an `ok` header line, then yield raw streamed bytes."""
    with _connect(session_id, 5.0) as sock, sock.makefile("rb") as reader:
        try:
            sock.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            header = reader.readline()
        except OSError as exc:
            raise Error(f"Session '{session_id}' is unreachable ({exc}).") from exc

        if not header:
            raise Error(f"Session '{session_id}' closed connection without a response.")
        resp = json.loads(header.decode("utf-8"))
        if resp.get("status") != "ok":
            raise Error(resp.get("error") or f"Session '{session_id}' returned error.")

        sock.settimeout(None)
        with contextlib.suppress(OSError):
            while data := reader.read1(65536):
                yield data


def live_sessions() -> Iterator[dict[str, Any]]:
    """Yield the `ps` response of every reachable session.

    Socket files nobody listens on are removed. Sessions that accept connections but do
    not answer in time (e.g. user code holding the GIL) are skipped but keep their socket.
    """
    for sock_file in sorted(runtime_dir().glob("*.sock")):
        try:
            yield send_request(sock_file.stem, {"op": "ps"})
        except Error:
            if not is_socket_alive(sock_file):
                with contextlib.suppress(OSError):
                    sock_file.unlink()
