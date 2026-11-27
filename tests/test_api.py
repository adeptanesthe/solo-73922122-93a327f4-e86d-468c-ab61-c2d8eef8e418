"""API 层自测（httpx + FastAPI TestClient）。"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def test_health():
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok"}


def test_replay_endpoint_happy_path_and_rejection():
    payload = {
        "events": [
            {"type": "open", "position_id": "A", "owner": "alice",
             "tick_lower": 0, "tick_upper": 10, "liquidity": 1},
            {"type": "open", "position_id": "B", "owner": "bob",
             "tick_lower": 0, "tick_upper": 10, "liquidity": 2},
            {"type": "fee", "tick": 5, "token": 0, "amount": 10},
            {"type": "claim", "position_id": "A", "owner": "alice", "token": 0},
            {"type": "claim", "position_id": "B", "owner": "alice", "token": 0},
            {"type": "transfer", "position_id": "B", "new_owner": "carol"},
        ]
    }
    resp = client.post("/api/v1/replay", json=payload)
    assert resp.status_code == 200
    body = resp.json()
    assert body["event_count"] == 6
    assert body["accepted_count"] == 5
    assert body["rejected_count"] == 1

    claim_a = body["results"][3]
    assert claim_a["status"] == "accepted"
    assert claim_a["amount_paid"] == 3

    claim_b = body["results"][4]
    assert claim_b["status"] == "rejected"
    assert claim_b["error_code"] == "NOT_HOLDER"

    pos_b = next(p for p in body["final_positions"] if p["position_id"] == "B")
    assert pos_b["owner"] == "carol"
    assert pos_b["unclaimed"]["token0"]["fraction"] == "20/3"
    assert pos_b["unclaimed"]["token0"]["integer_floor"] == 6


def test_replay_empty_pool():
    resp = client.post("/api/v1/replay", json={"events": []})
    assert resp.status_code == 200
    body = resp.json()
    assert body["final_positions"] == []
    assert body["accepted_count"] == 0


def test_openapi_docs_available():
    resp = client.get("/openapi.json")
    assert resp.status_code == 200
    assert "/api/v1/replay" in resp.json()["paths"]
