import pytest

from app import catalog
from app.db import Database
from app.service import Shop
from app.tools import ToolRuntime


class Clock:
    def __init__(self, t=1_700_000_000):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def shop(tmp_path, clock):
    db = Database(tmp_path / "t.db")
    catalog.seed(db)
    return Shop(db, clock=clock)


class Chat:
    """Test helper: acts as the assistant, with the customer's messages logged first."""

    def __init__(self, shop):
        self.shop, self.sid = shop, shop.create_session("live")

    def say(self, text):
        uid = self.shop.log_event(self.sid, "user", {"text": text})
        return ToolRuntime(self.shop, self.sid, uid)

    BC = dict(product_id="business_card", finish="matte", delivery="standard")

    def quote(self, quantity=250, **kw):
        rt = self.say(f"I want {quantity}")
        cfg = {**self.BC, "quantity": quantity, **kw}
        rt.call("validate_configuration", cfg)
        return rt.call("issue_quote", cfg)["quote"]["id"]

    def order(self, qid, text="Yes, confirm the order", key="order-key-0001"):
        rt = self.say(text)
        return rt.call("create_order", {"quote_id": qid, "idempotency_key": key,
                                        "confirmation_message_id": rt.user_event_id})

    def orders(self):
        return self.shop.session_view(self.sid)["orders"]

    def quotes(self):
        return {q["id"]: q for q in self.shop.session_view(self.sid)["quotes"]}


@pytest.fixture
def chat(shop):
    return Chat(shop)
