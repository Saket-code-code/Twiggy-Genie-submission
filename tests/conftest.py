import os
import tempfile

# Must be set before app.store creates its engine.
_tmp = tempfile.mkdtemp(prefix="twiggy-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
os.environ["JWT_SECRET"] = "test-secret-for-unit-tests"
os.environ["ENABLE_LLM"] = "0"
os.environ.setdefault("CONFIRMATION_TTL_SECONDS", "600")

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture(scope="session")
def client():
    # Session-scoped (not module): the MCP session manager's lifespan can
    # only start once per process, so one TestClient serves the suite.
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def eval_user(client):
    def make(**profile):
        payload = {"diet": "veg", "allergens": ["peanut"], "city": "Bengaluru", "budget": 500}
        payload.update(profile)
        r = client.post("/api/eval/token", json=payload)
        assert r.status_code == 200, r.text
        token = r.json()["token"]
        return token, {"Authorization": f"Bearer {token}"}
    return make
