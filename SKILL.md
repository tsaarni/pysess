---
name: pysess
description: Persistent Python REPL sessions that keep sockets, connections, imports, and variables alive across bash calls.
---

Use `pysess` instead of `python3 -c` when keeping Python state, sockets, or client connections alive across multiple bash calls, or when coordinating blocking operations (like a server `accept()` and a client request) across turns.

Source and documentation: https://github.com/tsaarni/pysess. If `pysess` is not installed, install it with `uv tool install git+https://github.com/tsaarni/pysess`.

```bash
# 1. Start a session named "web", bind a server socket, and get its URL synchronously
pysess new -n web <<'EOF'
import socket
srv = socket.create_server(("127.0.0.1", 0))
f"http://127.0.0.1:{srv.getsockname()[1]}"
EOF
# Output:
# [pysess: web]
# 'http://127.0.0.1:54321'

# 2. Run the blocking accept() step in the background (-d / --detach returns immediately)
pysess exec web -d <<'EOF'
conn, addr = srv.accept()
req = conn.recv(4096).decode()
conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
conn.close()
print("handled request from", addr, flush=True)
EOF
# Output:
# [pysess: web | running (0.0s) - use 'pysess wait web' or 'pysess cancel web']

# 3. Trigger the waiting server from another command
curl -s http://127.0.0.1:54321/hello

# 4. Come back to the session and inspect captured state (trailing expressions auto-print and bind to `_`)
#    Completed background output ("handled request from ...") is flushed automatically!
pysess exec web -c "req.splitlines()[0]"

# 5. Clean up when done
pysess kill web
```

## Rules
- Pass code with `-c CODE`, a `FILE` path, or stdin (stdin is ignored if either is given). Use a quoted heredoc as above for code with quotes, backslashes, or regexes: escapes inside `-c '...'` can silently change.
- Name sessions you will come back to (`-n dbg`) instead of copying random IDs between calls.
- `pysess` is preloaded in every session: call `pysess.import_file()`, `pysess.bg()`, `pysess.full_output()` and `pysess.venv` without importing it.
- Keep clients, connections, sockets, and open files in top-level variables, not in `with` blocks.
- End a step with an assignment or `None` if you do not need its value: a trailing call such as `conn.send(...)` prints its return value.
- Output over 16 KB is cut. Search the full text instead of printing it again; it is kept until another output is cut:
  ```bash
  pysess exec perf -c 'print(body)'
  # {"traceEvents": [{"name": "evt0", ...
  # [pysess: output truncated, 1,239,302 of 1,304,838 bytes omitted; full text: pysess.full_output()]
  # ..., {"name": "evt39999", "dur": 35}]}
  pysess exec perf <<'EOF'
  import re
  re.findall(r'.{0,40}LargestContentfulPaint.{0,40}', pysess.full_output())
  EOF
  ```
- A step that raises, or `exec` on a session with a running step (`busy`, the code does not run), exits with code 1. Variables assigned before an error stay defined, so re-run only the failed part.
- `new` and `exec` wait until the step finishes or `-t SEC` expires (default 10; `wait` 30); then the step keeps running in the background. Set `-t` above the expected duration to get the result in one call, and your shell tool's timeout above `-t`.
- Keep setup that returns a value out of a `-d` step. `pysess wait <id>` (`-t 0` to poll) or `pysess cancel <id>` (`KeyboardInterrupt`) a running step.
- Output written after the last reply, by a background step, thread, or process, appears in the next `exec` or `wait`: redirect noisy processes (`stdout=subprocess.DEVNULL` or a log file).
- The working directory is fixed when the session is created; use absolute paths.
- Sessions exit after 1 hour without activity (`PYSESS_IDLE_TIMEOUT`; in a session `pysess.idle_timeout(14400)`), and all state is lost.
- `pysess ps [<id>]` shows sessions, blocked locations, variables, and venv packages; `pysess kill <id>` or `pysess kill --all` cleans up.

## Patterns

Put helpers in a file and import it when you start the session:

```bash
pysess new -n dbg -c 'pysess.import_file("/tmp/work/setup.py")'  # binds module `setup`, like `import setup`
pysess exec dbg -c 'client = setup.Client("localhost:5005")'
```

After editing the file, import it again: session variables stay, but objects of classes from the file keep their old methods, so recreate them. A reload reruns top-level code, so guard servers and threads: `if "srv" not in globals(): srv = ...`. The same commands recreate the session after `kill` or an idle exit. `name="s"` binds the module as `s`; `pysess exec dbg FILE` runs a file in the session's namespace instead.

Keep the session free while a call blocks, such as a request held at a debugger breakpoint:

```python
import urllib.request
req = pysess.bg(urllib.request.urlopen, url, timeout=120)  # a concurrent.futures.Future
# later steps: inspect the stopped server, then req.done(), req.result(timeout=5), req.exception()
```

For long work, run `pysess wait` as a background shell command; its exit is the notice:

```bash
pysess exec cq -c 'db = pysess.bg(build, "/src")'
# [pysess: cq | bg#1 started: build('/src')]
pysess wait cq -t 3600
# [pysess: cq | bg#1 done (221.4s): build('/src') -> <Database /src>]
```

`wait` returns on the first `bg` call or `-d` step to finish. A `Future` cannot stop a running call: give the call its own timeout.

Drive an interactive CLI (debugger, database shell) with a reader thread and wait for its prompt; a blocking `read()` in a step keeps the session busy:

```python
import re, subprocess, threading, time
p = subprocess.Popen(["jdb", "-attach", "5005"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                     stderr=subprocess.STDOUT, text=True, bufsize=0)
buf = []  # raw output: print its tail when parsing goes wrong
threading.Thread(target=lambda: [buf.append(c) for c in iter(lambda: p.stdout.read(1), "")], daemon=True).start()

def cmd(line, prompt=r"\S+\[\d+\] $|> $", timeout=10):
    start = len("".join(buf))
    p.stdin.write(line + "\n"); p.stdin.flush()
    deadline = time.time() + timeout
    while not re.search(prompt, out := "".join(buf)[start:]) and time.time() < deadline:
        time.sleep(0.05)
    return out
```

`pysess kill` does not stop `Popen` processes, except a CLI that exits when its stdin closes. Call `p.terminate()` first, and check with `pgrep -af <name>`.

## Installing packages
- Never `pip install` into the user's Python. In the session, run `pysess.venv.install("pkg", ...)` with `-t 60` or more; it installs into a private venv deleted when the session ends.
- The session does not see the system or user Python's packages: `python3 -c "import pkg"` working in bash does not mean it imports in the session.
- To reuse packages across sessions, call `pysess.venv.use("<name>")` before `install(...)`: the shared venv is kept until removed (`pysess venv ls`, `pysess venv rm <name>`), and changing it affects every session using it.
- Switch venvs before importing from them: imported modules stay loaded after `detach()` or `use()`. More in `help(pysess.venv)`.
- `sys.executable` stays the pysess interpreter; for subprocesses use `python` from `PATH`, which is the venv's.
