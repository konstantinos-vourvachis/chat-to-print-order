from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.chat import run_full_replay
from app.live import LiveAgent
from app.main import create_app
from app.tools import ToolRuntime


def test_demo_replay_end_to_end(shop):
    view = shop.session_view(run_full_replay(shop))
    calls = [(e["name"], e["ok"]) for e in view["events"] if e["kind"] == "tool_call"]
    assert [n for n, _ in calls] == ["search_products", "validate_configuration", "issue_quote",
                                     "validate_configuration", "issue_quote", "validate_configuration",
                                     "create_order", "create_order"]
    q = {x["id"]: x for x in view["quotes"]}
    assert q["Q-0001"]["status"] == "superseded" and q["Q-0001"]["quantity"] == 250
    assert q["Q-0002"]["status"] == "ordered" and q["Q-0002"]["total_cents"] == 6499
    assert len(view["orders"]) == 1 and view["state"] == "ordered"
    orders = [e["result"] for e in view["events"] if e["kind"] == "tool_call" and e["name"] == "create_order"]
    assert [o["idempotent_replay"] for o in orders] == [False, True]
    foil = [e for e in view["events"] if e["kind"] == "tool_call" and e["args"].get("finish") == "foil"][0]
    assert foil["result"]["issues"][0]["code"] == "UNSUPPORTED_FINISH"


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    return TestClient(create_app(str(tmp_path / "api.db")))


def test_api_replay_flow(client):
    assert client.get("/api/config").json()["live_available"] is False
    sid = client.post("/api/sessions", json={"mode": "replay"}).json()["session_id"]
    for _ in range(5):
        v = client.post(f"/api/sessions/{sid}/replay/next").json()
    assert v["state"] == "ordered" and len(v["orders"]) == 1 and v["replay_cursor"] == 5
    assert client.post(f"/api/sessions/{sid}/replay/next").json()["replay_cursor"] == 5  # no overrun
    assert client.post(f"/api/sessions/{sid}/messages", json={"text": "hi"}).status_code == 409
    assert client.get("/").status_code == 200


def test_api_live_requires_credentials(client):
    assert client.post("/api/sessions", json={"mode": "live"}).status_code == 503
    assert client.get("/api/sessions/nope").status_code == 404


# ---- live adapter, driven by a fake client (no network, no credentials) --------------------------
class FakeBlock(dict):
    def model_dump(self, **_):
        return dict(self)


def fake_client(*scripted):
    it = iter(scripted)
    seen = []

    def create(**kw):
        seen.append({**kw, "messages": list(kw["messages"])})  # snapshot; the adapter keeps appending
        content, stop = next(it)
        return SimpleNamespace(content=[FakeBlock(b) for b in content], stop_reason=stop)

    return SimpleNamespace(messages=SimpleNamespace(create=create)), seen


def test_live_adapter_runs_tools_and_stays_backend_authoritative(tmp_path, monkeypatch):
    cfg = {"product_id": "business_card", "quantity": 250, "finish": "matte", "delivery": "standard"}
    fc, seen = fake_client(
        ([{"type": "tool_use", "id": "t1", "name": "issue_quote", "input": cfg},
          {"type": "tool_use", "id": "t2", "name": "create_order",   # model tries to order without confirmation
           "input": {"quote_id": "Q-0001", "idempotency_key": "model-key-1", "confirmation_message_id": 1}}], "tool_use"),
        ([{"type": "text", "text": "Total is $44.99. Please confirm."}], "end_turn"))
    c = TestClient(create_app(str(tmp_path / "l.db"), live_client=fc))
    assert c.get("/api/config").json()["live_available"] is True
    sid = c.post("/api/sessions", json={"mode": "live"}).json()["session_id"]
    v = c.post(f"/api/sessions/{sid}/messages", json={"text": "250 matte cards please"}).json()
    tools = [e for e in v["events"] if e["kind"] == "tool_call"]
    assert tools[0]["ok"] and tools[1]["result"]["error"]["code"] == "NOT_CONFIRMED"
    assert v["orders"] == [] and v["events"][-1]["text"].startswith("Total is $44.99")
    assert "[message_id: 1]" in seen[0]["messages"][0]["content"]
    assert {t["name"] for t in seen[0]["tools"]} == {"search_products", "validate_configuration", "issue_quote", "create_order"}
    # tool results went back to the model in ONE user message
    assert len(seen[1]["messages"][-1]["content"]) == 2
