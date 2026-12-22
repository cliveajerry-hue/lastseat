from fastapi.testclient import TestClient

from app.main import app


def test_health_ok_with_real_postgres_and_redis():
    with TestClient(app) as client:
        r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "postgres": "ok", "redis": "ok"}


def test_health_returns_503_when_redis_is_down(monkeypatch):
    monkeypatch.setenv("REDIS_URL", "redis://127.0.0.1:1/0")
    with TestClient(app) as client:
        r = client.get("/health")
    assert r.status_code == 503
    body = r.json()
    assert body["status"] == "error"
    assert body["postgres"] == "ok"
    assert body["redis"].startswith("error")
