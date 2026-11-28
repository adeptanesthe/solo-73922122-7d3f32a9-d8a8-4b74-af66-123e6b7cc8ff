import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import create_app  # noqa: E402


@pytest.fixture()
def app(tmp_path):
    database = str(tmp_path / "test.sqlite3")
    app = create_app(
        {
            "DATABASE": database,
            "SEED_DEMO": False,
            "TESTING": True,
        }
    )
    yield app
    if os.path.exists(database):
        os.remove(database)


@pytest.fixture()
def client(app):
    return app.test_client()


@pytest.fixture()
def db(app):
    from app.db import get_db

    with app.app_context():
        yield get_db()
