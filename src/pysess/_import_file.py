"""Import a Python file as its own module and export its names into the session."""

from __future__ import annotations

import importlib.util
import sys
import types
from pathlib import Path

from pysess._runtime import Error

# Session variable name -> (module name, object) last assigned to it by `import_file()`.
_exported: dict[str, tuple[str, object]] = {}


def import_file(path: str | Path, *, name: str | None = None) -> types.ModuleType:
    """Import the file at `path` as module `name` and export its public names into the session.

    Like `import name; from name import *` for a file that is not on `sys.path`:

    - The file runs in its own module namespace (default name: the file name without `.py`),
      registered in `sys.modules`. Its functions keep using their own module's names, so
      files imported into one session do not replace each other's helpers.
    - The module and the names in its `__all__` (without `__all__`: names not starting with
      `_`) are assigned in the session's namespace (`__main__`). If that replaces a different
      object set by another `import_file()` or by you, a warning names it; reach the replaced
      name through its module, e.g. `kc_driver.Response`.
    - Importing the same file again runs its code again in the same module object, like
      `importlib.reload()`, and exports its names again. Objects created before keep the
      old classes.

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

    _export(module, mod_name)
    return module


def _export(module: types.ModuleType, mod_name: str) -> None:
    namespace = sys.modules["__main__"].__dict__
    public = getattr(module, "__all__", None)
    if public is None:
        public = [k for k in module.__dict__ if not k.startswith("_")]
    exports = {mod_name: module, **{k: getattr(module, k) for k in public}}

    for key, value in exports.items():
        if key in namespace and namespace[key] is not value:
            previous = _exported.get(key)
            if previous is None or previous[1] is not namespace[key]:
                origin = "set in the session"
            elif previous[0] != mod_name:
                origin = f"from {previous[0]}"
            else:
                origin = None  # reload of the same module
            if origin is not None:
                print(
                    f"pysess.import_file: {key} from {mod_name} replaces {key} {origin}",
                    file=sys.stderr,
                )
        namespace[key] = value
        _exported[key] = (mod_name, value)
