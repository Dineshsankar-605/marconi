"""Serve the SeaLite TUI in a browser via textual-serve (one client.py per browser session).

Usage: python web_demo.py
Env:   PORT        HTTP port to bind on 0.0.0.0 (default 7860)
       PUBLIC_URL  Public base URL browsers use, e.g. https://example.hf.space
                   (default http://localhost:<PORT>; textual-serve builds its websocket URL from it)
"""

import os
import shlex
import subprocess
import sys

from demo import LOG_FILE, ROOT, ServerStartupError, start_background_server, stop_server

DEFAULT_PORT = 7860


def get_port() -> int:
    raw = os.environ.get("PORT", str(DEFAULT_PORT))
    try:
        port = int(raw)
    except ValueError:
        raise ServerStartupError(f"PORT must be an integer, got {raw!r}.") from None
    if not 1 <= port <= 65535:
        raise ServerStartupError(f"PORT must be between 1 and 65535, got {port}.")
    return port


def client_command() -> str:
    """textual-serve runs this via a shell, so quote paths (they may contain spaces)."""
    args = [sys.executable, str(ROOT / "client.py")]
    return subprocess.list2cmdline(args) if os.name == "nt" else shlex.join(args)


def main() -> int:
    try:
        from textual_serve.server import Server
    except ImportError:
        print("[x] textual-serve is not installed. Run: pip install textual-serve", file=sys.stderr)
        return 1

    proc = None
    with open(LOG_FILE, "w", encoding="utf-8") as log_file:
        try:
            port = get_port()
            public_url = os.environ.get("PUBLIC_URL") or f"http://localhost:{port}"
            proc = start_background_server(log_file)
            print(f"[*] Serving SeaLite on 0.0.0.0:{port} (open {public_url})", flush=True)
            Server(client_command(), host="0.0.0.0", port=port, title="SeaLite", public_url=public_url).serve()
            return 0
        except ServerStartupError as exc:
            print(f"[x] {exc}", file=sys.stderr)
            return 1
        except KeyboardInterrupt:
            return 130
        finally:
            stop_server(proc)


if __name__ == "__main__":
    sys.exit(main())
