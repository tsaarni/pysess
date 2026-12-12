from __future__ import annotations

import os
import select
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest


class Gate:
    """A FIFO that orders the test and the session without sleeps.

    Test to session: session code `gate.wait` blocks until the test calls `gate.open()`.
    Session to test: `gate.passed()` blocks until session code `gate.signal` runs (or a
    shell writes a line to `gate.path`).
    """

    def __init__(self, path: Path) -> None:
        os.mkfifo(path)
        # Read-write keeps the FIFO open, so neither side's `open` blocks, whichever
        # side comes first.
        self._fd = os.open(path, os.O_RDWR)
        self.path = str(path)
        self.wait = f"open({self.path!r}).readline()"
        self.signal = f"open({self.path!r}, 'w').write('\\n')"

    def open(self) -> None:
        os.write(self._fd, b"\n")

    def passed(self, timeout: float = 10.0) -> None:
        ready, _, _ = select.select([self._fd], [], [], timeout)
        assert ready, f"gate {self.path} not passed in {timeout} s"
        os.read(self._fd, 1)

    def close(self) -> None:
        os.close(self._fd)


@pytest.fixture
def gate(tmp_path: Path) -> Iterator[Callable[[], Gate]]:
    gates: list[Gate] = []

    def make() -> Gate:
        gates.append(Gate(tmp_path / f"gate{len(gates)}"))
        return gates[-1]

    yield make
    for g in gates:
        g.close()


def wait_exit(pid: int, timeout: float = 10.0) -> None:
    """Wait until process `pid` (not a child) exits."""
    try:
        if hasattr(os, "pidfd_open"):
            fd = os.pidfd_open(pid)
            try:
                exited = bool(select.select([fd], [], [], timeout)[0])
            finally:
                os.close(fd)
        else:
            kq = select.kqueue()
            try:
                ev = select.kevent(
                    pid, select.KQ_FILTER_PROC, select.KQ_EV_ADD, select.KQ_NOTE_EXIT
                )
                exited = bool(kq.control([ev], 1, timeout))
            finally:
                kq.close()
    except ProcessLookupError:
        return  # already gone
    assert exited, f"process {pid} still running after {timeout} s"
