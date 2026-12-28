from __future__ import annotations

import importlib

import pytest

from server import config, db


@pytest.fixture
def core(tmp_path, monkeypatch):
    """Keep SQLite handles and all persistent state local to this test."""
    try:
        with monkeypatch.context() as env:
            env.setenv("AGENTDECK_DATA_DIR", str(tmp_path / "data"))
            env.setenv("AGENTDECK_DB_PATH", str(tmp_path / "data" / "test.db"))
            env.setenv("AGENTDECK_ROOMS_DIR", str(tmp_path / "rooms"))
            importlib.reload(config)
            importlib.reload(db)
            # db_session closes in the owning thread before each context exits.
            db.init_db()
            yield config, db
    finally:
        importlib.reload(config)
        importlib.reload(db)
