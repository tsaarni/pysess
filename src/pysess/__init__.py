"""Persistent Python REPL sessions for coding agents.

Python API available inside sessions (preloaded as `pysess`, no import needed):

- `pysess.bg(fn, *args, **kwargs)`: run a blocking call in a daemon thread, return a `Future`.
- `pysess.import_file(path)`: import a file as its own module and export its public names.
- `pysess.venv`: install packages into ephemeral virtual environments at runtime.
- `pysess.Error`: raised by API calls on failure.

See `help(pysess.bg)`, `help(pysess.import_file)` and `help(pysess.venv)` for details.
"""

from pysess import venv
from pysess._bg import bg
from pysess._import_file import import_file
from pysess._runtime import Error

__all__ = ["Error", "bg", "import_file", "venv"]
