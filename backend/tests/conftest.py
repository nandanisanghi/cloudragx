import os

import pytest
from fastapi.testclient import TestClient

from cloudragx.api.app import create_app
from cloudragx.core.config import Settings
from cloudragx.db.base import Database
from cloudragx.telemetry.store import MemoryStore


@pytest.fixture()
def app():
    url = os.environ.get("CLOUDRAGX_TEST_DATABASE_URL", "sqlite://")
    db = Database(url)
    if url != "sqlite://":  # clean schema per test on a real Postgres
        from cloudragx.db import models  # noqa: F401
        from cloudragx.db.base import Base

        Base.metadata.drop_all(db.engine)
    settings = Settings(database_url=url, run_embedded_runtime=True, anthropic_api_key=None,
                        admin_email="admin@test.local", admin_password="admin-pass-123", rate_limit_per_minute=100000)
    return create_app(settings, db=db, store=MemoryStore())


@pytest.fixture()
def client(app):
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def auth(client):
    r = client.post("/api/v1/auth/login", json={"email": "admin@test.local", "password": "admin-pass-123"})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}
