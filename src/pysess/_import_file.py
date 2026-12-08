"""Import a Python file as its own module and bind it in the session."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

from pysess._runtime import Error


def import_file(path: str | Path, *, name: str | None = None) -> types.ModuleType:
    """Import the file at `path` as module `name` and bind the module in the session.

    Like `import name` for a file that is not on `sys.path`:

    - The file runs in its own module namespace (default name: the file name without `.py`),
      registered in `sys.modules`.
    - The module is assigned to `name` in the session's namespace (`__main__`), for example
      `kc_driver.login()`. Pass `name="kc"` to use `kc.login()`, like
      `import kc_driver as kc`. If `name` replaces a different object, a warning says so.
    - Importing the same file again runs its code again in the same module object, like
      `importlib.reload()`. Objects created before keep the old classes.

    Returns the module. Raises `Error` if `name` is not an identifier or is already used by
    a module from another file (pass another `name`).
    """
    file = Path(path).expanduser().resolve()
    if not file.is_file():
        raise Error(f"No such file: {file}")
    mod_name = file.stem if name is None else name
    if not mod_name.isidentifier():
        raise Error(f"Module name {mod_name!r} is not an identifier; pass name=...")

    existing = sys.modules.get(mod_name)
    if existing is not None and getattr(existing, "__file__", None) != str(file):
        where = getattr(existing, "__file__", None) or "built-in"
        raise Error(f"Module {mod_name!r} is already loaded from {where}; pass name=...")

    spec = importlib.util.spec_from_file_location(mod_name, file)
    if spec is None:
        raise Error(f"Cannot import {file}")
    # Compile and run the code here instead of `spec.loader.exec_module()`, so tracebacks
    # go from the session step to the file without importlib frames in between.
    code = compile(file.read_bytes(), str(file), "exec")
    if existing is not None:
        module = existing
        exec(code, module.__dict__)
    else:
        module = importlib.util.module_from_spec(spec)
        # Registered before running it, as `import` does: `dataclasses`, `pickle` and
        # `typing.get_type_hints()` look the module up in `sys.modules`.
        sys.modules[mod_name] = module
        try:
            exec(code, module.__dict__)
        except BaseException:
            del sys.modules[mod_name]
            raise

    _bind(module, mod_name)
    return module


def _bind(module: types.ModuleType, mod_name: str) -> None:
    namespace = sys.modules["__main__"].__dict__
    if mod_name in namespace and namespace[mod_name] is not module:
        print(
            f"pysess.import_file: {mod_name} replaces {mod_name} set in the session",
            file=sys.stderr,
        )
    namespace[mod_name] = module
