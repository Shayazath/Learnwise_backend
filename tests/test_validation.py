from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.db import get_async_db
from app.main import app

client = TestClient(app)


def test_health_endpoint():
    db = SimpleNamespace(execute=AsyncMock())
    with patch.dict(app.dependency_overrides, {get_async_db: lambda: db}):
        response = client.get("/api/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


def test_chat_rejects_empty_message():
    with patch.dict(app.dependency_overrides, {get_current_user: object}):
        response = client.post("/api/chat", json={"message": ""})
    assert response.status_code == 422


def test_chat_rejects_oversized_message():
    with patch.dict(app.dependency_overrides, {get_current_user: object}):
        response = client.post("/api/chat", json={"message": "x" * 5001})
    assert response.status_code == 422


def test_home_page_loads():
    response = client.get("/")
    assert response.status_code == 200
    assert "<title>LearnYah" in response.text
