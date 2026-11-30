"""Long-lived worker: `altium-visual-diff serve`.

Starting Python and importing altium-monkey costs about a second per diff, and every process forgets the boards it just parsed and
rendered. The worker keeps one warm interpreter (and the in-memory render cache) and runs ordinary `altium-visual-diff ...` command lines
for local clients such as the Altium extension. It listens on 127.0.0.1 only, every request needs the token written to
worker.json, and it exits on its own when idle or when the process that started it is gone.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import secrets
import sys
import threading
import time
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from . import __version__

ALLOWED_ENV = {"ALTIUM_VCS_THEME", "ALTIUM_VCS_NO_OPEN", "ALTIUM_VCS_NO_CACHE", "PYTHONIOENCODING", "GIT_TERMINAL_PROMPT"}


def state_file() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / ".local" / "share")
    return Path(base) / "AltiumVcs" / "worker.json"


def _process_alive(pid: int) -> bool:
    if pid <= 0:
        return True
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes

    process = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not process:
        return False
    try:
        code = ctypes.c_ulong()
        return bool(ctypes.windll.kernel32.GetExitCodeProcess(process, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
    finally:
        ctypes.windll.kernel32.CloseHandle(process)


class Runner:
    """Runs command lines one at a time (they use the process-wide working directory, environment and stdout)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.last_activity = time.monotonic()

    def run(self, cwd: str, argv: list[str], env: dict[str, str]) -> dict:
        from . import cli

        out, err = io.StringIO(), io.StringIO()
        with self._lock:
            self.last_activity = time.monotonic()
            saved_cwd = os.getcwd()
            saved_env = {k: os.environ.get(k) for k in env}
            code = 0
            try:
                os.chdir(cwd)
                os.environ.update(env)
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    try:
                        code = cli.main(argv)
                    except SystemExit as exc:  # argparse errors
                        code = exc.code if isinstance(exc.code, int) else (1 if exc.code else 0)
                    except Exception:
                        code = 1
                        err.write(traceback.format_exc())
            finally:
                os.chdir(saved_cwd)
                for key, value in saved_env.items():
                    if value is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = value
                self.last_activity = time.monotonic()
        return {"exit": code, "stdout": out.getvalue(), "stderr": err.getvalue()}


def serve(idle_minutes: float = 45.0, parent_pid: int = 0) -> int:
    # Started through a `git altium` alias, git leaves its own repository variables in the environment; requests must
    # not inherit them (each request names its working directory).
    for name in ("GIT_PREFIX", "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        os.environ.pop(name, None)
    token = secrets.token_hex(16)
    runner = Runner()
    # Import the heavy modules before announcing readiness so the first request is already fast.
    from . import cli  # noqa: F401
    import altium_monkey  # noqa: F401

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args) -> None:  # the real stdout is a pipe nobody drains
            pass

        def _send(self, status: int, payload: dict) -> None:
            body = json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorised(self) -> bool:
            host = (self.headers.get("Host") or "").split(":")[0]
            if host not in ("127.0.0.1", "localhost") or self.headers.get("X-Token") != token:
                self._send(403, {"error": "forbidden"})
                return False
            return True

        def do_GET(self) -> None:
            if not self._authorised():
                return
            if self.path == "/ping":
                self._send(200, {"pid": os.getpid(), "version": __version__})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:
            if not self._authorised():
                return
            if self.path == "/shutdown":
                self._send(200, {"ok": True})
                threading.Thread(target=server.shutdown, daemon=True).start()
                return
            if self.path != "/run":
                self._send(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                request = json.loads(self.rfile.read(length) or b"{}")
                cwd = str(request["cwd"])
                argv = [str(a) for a in request["argv"]]
                env = {str(k): str(v) for k, v in (request.get("env") or {}).items() if k in ALLOWED_ENV}
                if not os.path.isdir(cwd):
                    raise ValueError(f"no such directory: {cwd}")
            except (KeyError, ValueError, TypeError) as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, runner.run(cwd, argv, env))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    port = server.server_address[1]

    path = state_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"pid": os.getpid(), "port": port, "token": token, "version": __version__}), encoding="utf-8")

    def watchdog() -> None:
        while True:
            time.sleep(5)
            idle = time.monotonic() - runner.last_activity
            if idle > idle_minutes * 60 or (parent_pid and not _process_alive(parent_pid)):
                server.shutdown()
                return

    threading.Thread(target=watchdog, daemon=True).start()
    sys.stdout.write(json.dumps({"port": port, "token": token}) + "\n")
    sys.stdout.flush()
    try:
        server.serve_forever()
    finally:
        try:
            current = json.loads(path.read_text(encoding="utf-8"))
            if current.get("pid") == os.getpid():
                path.unlink()
        except (OSError, ValueError):
            pass
    return 0
