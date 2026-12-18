"""Shared fixtures: every SQLite test runs on an isolated temporary database."""

import hashlib
import shutil
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest
from hypothesis import settings

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import client  # noqa: E402
import seed_cache  # noqa: E402

# deadline=None: SQLite on OneDrive / Windows can have slow, uneven file I/O.
settings.register_profile("sealite", max_examples=200, deadline=None)
settings.load_profile("sealite")

REAL_DB = ROOT / "offline_cache.db"


def _digest(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


@pytest.fixture(scope="session", autouse=True)
def _guard_real_db(tmp_path_factory):
    """Point both modules at a throwaway DB for the whole session and prove the real DB is untouched."""
    before = _digest(REAL_DB)
    sentinel = tmp_path_factory.mktemp("guard") / "unused.db"
    mp = pytest.MonkeyPatch()
    mp.setattr(client, "DB_PATH", str(sentinel))
    mp.setattr(seed_cache, "DB_PATH", str(sentinel))
    yield
    mp.undo()
    assert _digest(REAL_DB) == before, "Tests modified the real offline_cache.db"


@pytest.fixture(scope="session")
def seeded_template(tmp_path_factory, _guard_real_db) -> Path:
    """A seeded DB built once per session; tests copy it, never modify it."""
    path = tmp_path_factory.mktemp("template") / "template.db"
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(seed_cache, "DB_PATH", str(path))
        mp.setattr(client, "DB_PATH", str(path))
        seed_cache.seed_database()
        client.init_cache()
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
            mp.setattr(client, "DB_PATH", str(path))
            yield path

    return _fresh


@pytest.fixture(scope="module")
def readonly_db(fresh_db):
    """One seeded DB copy shared by read-only tests in a module."""
    with fresh_db() as path:
        yield path
