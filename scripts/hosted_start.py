"""Start the whole app in ONE container for hosting such as Render (free plan: one web service, 512 MB).

    UI on $PORT (no secrets) -> setup (owner credentials) -> drop them -> API on 127.0.0.1

The page starts FIRST. The port is the only public one, so the host sees it open at once and a visitor sees
a page ("cannot reach the API" until the API is ready) instead of a request that hangs for minutes.

The Docker stack keeps setup, API and UI in separate containers; a single free web service cannot, so
this script re-executes itself with the owner URL REMOVED from the environment before any server starts.
(The URL is still stored in the host's environment settings: weaker than the stack, and documented.)
The UI process gets no database URL and no LLM key. It refuses to start without a password.
"""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import urllib.request

API_PORT = 8000
OWNER_VARS = ("DATABASE_URL", "POSTGRES_USER", "POSTGRES_PASSWORD")
SERVER_ONLY = ("DATABASE_URL_READONLY", "READER_DB_PASSWORD", "OPENROUTER_API_KEY", "OPENROUTER_API_KEY_1",
               "OPENROUTER_API_KEY_2")


def api_env(env: dict[str, str]) -> dict[str, str]:
    """The environment the servers run with: the restricted reader URL instead of the owner's."""
    from sqlalchemy.engine import make_url

    from text2sql.config import with_driver
    from text2sql.sandbox import READER_ROLE

    reader = make_url(with_driver(env["DATABASE_URL"])).set(username=READER_ROLE, password=env["READER_DB_PASSWORD"])
    out = {k: v for k, v in env.items() if k not in OWNER_VARS}
    out.update(DATABASE_URL_READONLY=reader.render_as_string(hide_password=False), API_EAGER_START="1")
    out.setdefault("SCHEMA_SNAPSHOT", "/shared/schema.json")
    out.setdefault("APP_DB_PATH", "/data/app.db")
    return out


def ui_env(env: dict[str, str]) -> dict[str, str]:
    out = {k: v for k, v in env.items() if k not in OWNER_VARS + SERVER_ONLY}
    out["TEXT2SQL_API_URL"] = f"http://127.0.0.1:{API_PORT}"
    return out


def missing(env: dict[str, str]) -> list[str]:
    return [k for k in ("DATABASE_URL", "READER_DB_PASSWORD", "APP_PASSWORD") if not env.get(k)]


def start_ui(env: dict[str, str]) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, "-m", "streamlit", "run", "src/text2sql/ui/app.py",
                             "--server.address=0.0.0.0", f"--server.port={env.get('PORT', '10000')}",
                             "--server.headless=true", "--server.fileWatcherType=none", "--browser.gatherUsageStats=false",
                             "--client.toolbarMode=viewer"],          # no developer "Deploy" menu on a public page
                            env=ui_env(env))


def setup_phase() -> None:
    lacking = missing(dict(os.environ))
    if lacking:
        sys.exit(f"refusing to start: set {', '.join(lacking)} (APP_PASSWORD protects your LLM quota)")
    os.environ.setdefault("SCHEMA_SNAPSHOT", "/shared/schema.json")
    ui = start_ui(dict(os.environ))
    try:
        subprocess.run([sys.executable, "scripts/stack_setup.py"], check=True)
    except BaseException:
        ui.terminate()              # a broken setup must fail the deploy, not leave a page with no API behind it
        raise
    # re-execute without the owner URL; the page's process stays our child across execve
    os.execve(sys.executable, [sys.executable, "scripts/hosted_start.py", "--serve"],
              {**api_env(dict(os.environ)), "UI_PID": str(ui.pid)})


def wait_for_api(proc: subprocess.Popen, seconds: int) -> None:
    deadline = time.time() + seconds
    while time.time() < deadline:
        if proc.poll() is not None:
            sys.exit(f"the API stopped during start-up (exit {proc.returncode})")
        try:
            if urllib.request.urlopen(f"http://127.0.0.1:{API_PORT}/healthz", timeout=5).status == 200:
                return
        except OSError:
            time.sleep(2)
    proc.terminate()
    sys.exit(f"the API did not become healthy within {seconds}s")


def ui_has_exited(pid: int) -> bool:
    return os.waitpid(pid, os.WNOHANG) != (0, 0)


def serve_phase() -> None:
    assert "DATABASE_URL" not in os.environ
    ui_pid = int(os.environ.pop("UI_PID"))
    api = subprocess.Popen([sys.executable, "-m", "uvicorn", "text2sql.api.app:app", "--host", "127.0.0.1", "--port", str(API_PORT)])

    def stop(*_) -> None:
        if api.poll() is None:
            api.terminate()
        try:
            os.kill(ui_pid, signal.SIGTERM)
        except ProcessLookupError:
            pass

    signal.signal(signal.SIGTERM, lambda *a: (stop(), sys.exit(0)))
    try:
        wait_for_api(api, int(os.environ.get("API_START_TIMEOUT", "600")))
    except SystemExit:
        stop()
        raise
    while True:                                  # if either server dies, stop both so the host restarts us
        if api.poll() is not None or ui_has_exited(ui_pid):
            stop()
            sys.exit(1)
        time.sleep(2)


if __name__ == "__main__":
    serve_phase() if "--serve" in sys.argv else setup_phase()
