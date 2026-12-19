"""Shared fixtures: isolated temp databases, no external network, fake AI backend."""

from __future__ import annotations

import hashlib
import shutil
import socket
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

import pytest
from hypothesis import HealthCheck, settings

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import cache  # noqa: E402
import seed_cache  # noqa: E402
import server  # noqa: E402

# deadline=None: SQLite on OneDrive / Windows can have slow, uneven file I/O.
settings.register_profile(
    "gemini2g",
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
settings.load_profile("gemini2g")

def pytest_runtest_setup(item):
    """Give every test empty per-IP rate-limit windows.

    A hook rather than an autouse fixture: Hypothesis rejects function-scoped
    fixtures in @given tests.
    """
    web_app = sys.modules.get("web_app")
    if web_app is not None:
        web_app.reset_rate_limits()


REAL_DB = ROOT / "offline_cache.db"
LOOPBACK = frozenset({"127.0.0.1", "::1", "localhost"})


def _digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def _db_state() -> tuple:
    return (
        _digest(REAL_DB),
        Path(str(REAL_DB) + "-wal").exists(),
        Path(str(REAL_DB) + "-shm").exists(),
    )


@pytest.fixture(scope="session", autouse=True)
def _guard_real_db(tmp_path_factory):
    """Point cache.DB_PATH at a throwaway path and prove the real DB is untouched."""
    before = _db_state()
    sentinel = tmp_path_factory.mktemp("guard") / "unused.db"
    mp = pytest.MonkeyPatch()
    mp.setattr(cache, "DB_PATH", str(sentinel))
    yield
    mp.undo()
    assert _db_state() == before, "Tests modified the real offline_cache.db (or its -wal/-shm)"


def _host_of(address) -> str | None:
    if isinstance(address, tuple) and address:
        return str(address[0])
    return None


@pytest.fixture(scope="session", autouse=True)
def _block_network():
    """Fail any connection attempt to a non-loopback address."""

    def check(host) -> None:
        if host is None:
            return
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        if str(host) not in LOOPBACK:
            raise AssertionError(f"network access attempted during tests: {host!r}")

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_create = socket.create_connection
    real_getaddrinfo = socket.getaddrinfo

    def connect(self, address):
        check(_host_of(address))
        return real_connect(self, address)

    def connect_ex(self, address):
        check(_host_of(address))
        return real_connect_ex(self, address)

    def create_connection(address, *args, **kwargs):
        check(_host_of(address))
        return real_create(address, *args, **kwargs)

    def getaddrinfo(host, *args, **kwargs):
        check(host)
        return real_getaddrinfo(host, *args, **kwargs)

    mp = pytest.MonkeyPatch()
    mp.setattr(socket.socket, "connect", connect)
    mp.setattr(socket.socket, "connect_ex", connect_ex)
    mp.setattr(socket, "create_connection", create_connection)
    mp.setattr(socket, "getaddrinfo", getaddrinfo)
    yield
    mp.undo()


@pytest.fixture(scope="session")
def seeded_template(tmp_path_factory, _guard_real_db) -> Path:
    """A seeded DB built once per session; tests copy it, never modify it."""
    path = tmp_path_factory.mktemp("template") / "template.db"
    seed_cache.seed_database(reset=True, db_path=str(path))
    return path


@pytest.fixture(scope="session")
def fresh_db(seeded_template, tmp_path_factory):
    """Context-manager factory giving each Hypothesis example its own seeded DB copy.

    Hypothesis rejects function-scoped fixtures (tmp_path, monkeypatch) in @given tests
    because they are not reset between examples, so isolation happens per example here.
    """

    @contextmanager
    def _fresh():
        path = tmp_path_factory.mktemp("db") / "cache.db"
        shutil.copyfile(seeded_template, path)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(cache, "DB_PATH", str(path))
            yield path

    return _fresh


@pytest.fixture(scope="module")
def readonly_db(fresh_db):
    """One seeded DB copy shared by read-only tests in a module."""
    with fresh_db() as path:
        yield path


class FakeBackend:
    """Scripted stand-ins for server.web_search, server.call_gemini, and server._clock.

    ``gemini`` maps a model name to an outcome, or is a callable ``(model) -> outcome``.
    An outcome is a string (returned as the model text) or an exception (raised).
    Models without an outcome raise RuntimeError.
    """

    def __init__(self, snippets=(), gemini=None, delay: float = 0.0):
        self.snippets = [dict(s) for s in snippets]
        self.gemini = gemini if gemini is not None else {}
        self.delay = delay
        self.now = 10_000.0
        self.search_calls: list[str] = []
        self.gemini_calls: list[str] = []
        self.prompts: list[str] = []
        self._lock = threading.Lock()

    def web_search(self, query: str) -> list[dict]:
        with self._lock:
            self.search_calls.append(query)
        return [dict(s) for s in self.snippets]

    def call_gemini(self, model: str, prompt: str, api_key: str) -> str:
        with self._lock:
            self.gemini_calls.append(model)
            self.prompts.append(prompt)
        if self.delay:
            threading.Event().wait(self.delay)
        outcome = self.gemini(model) if callable(self.gemini) else self.gemini.get(
            model, RuntimeError("model unavailable")
        )
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    def clock(self) -> float:
        return self.now


@pytest.fixture(scope="session")
def fake_backend():
    """Factory: ``with fake_backend(snippets=..., gemini=...) as fb:`` patches server."""

    @contextmanager
    def _make(snippets=(), gemini=None, api_key: str | None = "test-key", delay: float = 0.0):
        fb = FakeBackend(snippets, gemini, delay)
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(server, "web_search", fb.web_search)
            mp.setattr(server, "call_gemini", fb.call_gemini)
            mp.setattr(server, "_clock", fb.clock)
            mp.setattr(server, "_cooldown_until", 0.0)
            if api_key is None:
                mp.delenv("GEMINI_API_KEY", raising=False)
            else:
                mp.setenv("GEMINI_API_KEY", api_key)
            yield fb

    return _make
