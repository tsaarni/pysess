"""Persistent Python REPL sessions for coding agents.

Python API available inside sessions (preloaded as `pysess`, no import needed):

- `pysess.bg(fn, *args, **kwargs)`: run a blocking call in a daemon thread, return a `Future`.
- `pysess.import_file(path)`: import a file as a module and bind it in the session.
- `pysess.idle_timeout(seconds)`: get or set the seconds without activity before the session exits.
- `pysess.full_output()`: full text of the last output that was shortened (over 16 KB by default).
- `pysess.venv`: install packages into ephemeral virtual environments at runtime.
- `pysess.Error`: raised by API calls on failure.

See `help(pysess.bg)`, `help(pysess.import_file)` and `help(pysess.venv)` for details.
"""

from pysess import venv
from pysess._bg import bg
from pysess._import_file import import_file
from pysess._runtime import Error, full_output, idle_timeout

__all__ = ["Error", "bg", "full_output", "idle_timeout", "import_file", "venv"]
