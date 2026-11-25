from tests.conftest import TOKEN


def test_health_is_public(client):
    r = client.get("/health", headers={"X-Agent-Token": ""})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "version": "1"}


def test_other_routes_need_token(client):
    client.headers.pop("X-Agent-Token")
    r = client.get("/summary")
    assert r.status_code == 401
    assert r.json() == {"detail": "missing or wrong agent token"}
    r = client.get("/summary", headers={"X-Agent-Token": "wrong"})
    assert r.status_code == 401


def test_right_token_passes_auth(client):
    r = client.get("/summary", headers={"X-Agent-Token": TOKEN})
    assert r.status_code != 401
