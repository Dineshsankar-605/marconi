"""SeaLite one-command launcher: seed cache if needed, start server.py quietly, run the TUI.

Usage: python demo.py
The lifecycle helpers here are also used by web_demo.py.
"""

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB_FILE = ROOT / "offline_cache.db"
CERT_FILE = ROOT / "cert.pem"
LOG_FILE = ROOT / "server.log"

# Keep in sync with server.PORT and client.SERVER_PORT (client is not imported: it loads Textual).
SERVER_HOST = "127.0.0.1"
SERVER_PORT = 7070
STARTUP_TIMEOUT_SEC = 15.0
STOP_TIMEOUT_SEC = 5.0


class ServerStartupError(RuntimeError):
    """The background server could not be started; message is shown to the user."""


def ensure_seeded() -> bool:
    """Seed offline_cache.db with the verified packs only if it does not exist yet."""
    if DB_FILE.exists():
        return False
    import seed_cache

    seed_cache.DB_PATH = str(DB_FILE)
    seed_cache.seed_database()
    return True


def port_accepts(host: str = SERVER_HOST, port: int = SERVER_PORT, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_port_free() -> None:
    if port_accepts():
        raise ServerStartupError(
            f"Port {SERVER_PORT} is already in use. Stop the other SeaLite server first."
        )


def warn_if_no_api_key() -> None:
    if not os.getenv("GEMINI_API_KEY"):
        print(
            "[!] GEMINI_API_KEY is not set: live AI answers will fail. "
            "Verified offline packs (F2) still work.",
            file=sys.stderr,
            flush=True,
        )


def start_server(log_file) -> subprocess.Popen:
    """Start server.py in its own process group so console Ctrl+C only reaches the client."""
    kwargs = {}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    return subprocess.Popen(
        [sys.executable, str(ROOT / "server.py")],
        cwd=ROOT,
        stdin=subprocess.DEVNULL,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
        **kwargs,
    )


def wait_until_ready(proc: subprocess.Popen, timeout: float = STARTUP_TIMEOUT_SEC) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            raise ServerStartupError(f"server.py exited early (code {code}). See {LOG_FILE.name}.")
        if CERT_FILE.exists() and port_accepts():
            return
        time.sleep(0.2)
    raise ServerStartupError(
        f"server.py was not ready on port {SERVER_PORT} within {timeout:.0f}s. See {LOG_FILE.name}."
    )


def stop_server(proc: subprocess.Popen | None) -> None:
    """Terminate the server, escalating to kill after STOP_TIMEOUT_SEC. Safe to call repeatedly."""
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=STOP_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def start_background_server(log_file) -> subprocess.Popen:
    """Shared startup sequence for demo.py and web_demo.py. Caller must stop_server() in finally."""
    os.chdir(ROOT)
    if ensure_seeded():
        print(f"[*] Seeded {DB_FILE.name} with verified maritime packs.", flush=True)
    check_port_free()
    warn_if_no_api_key()
    print(f"[*] Starting SeaLite server on port {SERVER_PORT} (log: {LOG_FILE.name})...", flush=True)
    proc = start_server(log_file)
    try:
        wait_until_ready(proc)
    except BaseException:
        stop_server(proc)
        raise
    print("[*] Server ready.", flush=True)
    return proc


def main() -> int:
    proc = None
    with open(LOG_FILE, "w", encoding="utf-8") as log_file:
        try:
            proc = start_background_server(log_file)
            return subprocess.call([sys.executable, str(ROOT / "client.py")], cwd=ROOT)
        except ServerStartupError as exc:
            print(f"[x] {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
        finally:
            stop_server(proc)


if __name__ == "__main__":
    sys.exit(main())
