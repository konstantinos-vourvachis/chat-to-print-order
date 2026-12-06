"""Optional live adapter: lets a Claude model drive the same four tools.

Needs `pip install anthropic` and credentials (ANTHROPIC_API_KEY, or `ant auth login`).
The backend enforces every rule, so a misbehaving model can at worst get tool errors.
"""
from __future__ import annotations

import json
import os

from .tools import ToolRuntime

DEFAULT_MODEL = os.environ.get("CHAT_MODEL", "claude-opus-5-5")
MAX_STEPS = 8

SYSTEM = """You are the ordering assistant for a print shop. Today you can sell business cards only.

Rules:
- Every price, total and availability fact must come from tool results. Never compute or guess prices.
- If the customer asks for something the catalog doesn't offer, say so plainly, quote the allowed alternatives from the tool result, and don't pretend a substitute was requested.
- If the customer didn't choose a delivery option, say which one you're assuming.
- Before ordering: call issue_quote, then show the customer the full configuration and the total, and ask them to confirm explicitly.
- Only call create_order after the customer's explicit confirmation, which must arrive in a message AFTER the quote was shown. Pass that message's id (each user turn starts with [message_id: N]) as confirmation_message_id.
- When the customer changes quantity or finish, re-validate and issue a new quote. Old quotes die automatically; never reuse an old quote id.
- Generate one idempotency_key per order attempt and reuse the same key on retries. If the customer confirms again, call create_order again with the same key and tell them the existing order was returned.
- This is a simulation: no payment is taken and nothing is printed."""


def _blocks(content) -> list[dict]:
    return [b if isinstance(b, dict) else b.model_dump(exclude_none=True) for b in content]


class LiveAgent:
    def __init__(self, client, model: str = DEFAULT_MODEL):
        self.client, self.model = client, model

    @classmethod
    def from_env(cls):
        import anthropic  # optional dependency
        return cls(anthropic.Anthropic())

    def respond(self, text: str, history: list[dict], rt: ToolRuntime) -> tuple[str, list[dict]]:
        messages = list(history) + [{"role": "user", "content": f"[message_id: {rt.user_event_id}]\n{text}"}]
        for _ in range(MAX_STEPS):
            resp = self.client.messages.create(model=self.model, max_tokens=4096, system=SYSTEM,
                                               tools=rt.schemas(), messages=messages)
            content = _blocks(resp.content)
            messages.append({"role": "assistant", "content": content})  # replayed unchanged (thinking blocks)
            if resp.stop_reason == "refusal":
                return "I can't help with that request.", messages
            uses = [b for b in content if b["type"] == "tool_use"]
            if not uses:
                return "".join(b["text"] for b in content if b["type"] == "text"), messages
            messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": u["id"],
                 "content": json.dumps(rt.call(u["name"], u["input"])),
                 } for u in uses]})
        return "Sorry, I couldn't finish that. Please try again.", messages
