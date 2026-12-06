"""Turn orchestration shared by replay and live agents."""
from __future__ import annotations

import json
import re
from pathlib import Path

from .service import Shop
from .tools import ToolRuntime

DEMO_PATH = Path(__file__).resolve().parent.parent / "demo" / "demo_conversation.json"


def load_script(path: Path = DEMO_PATH) -> list[dict]:
    return json.loads(Path(path).read_text())["turns"]


_PH = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")


def _lookup(scope: dict, path: str):
    cur = scope
    for part in path.split("."):
        cur = cur[int(part)] if isinstance(cur, list) else cur[part]
    return cur


def resolve(value, scope: dict):
    """Fill {{tool_name.path.0.field}} placeholders from earlier tool results."""
    if isinstance(value, str):
        m = _PH.fullmatch(value.strip())
        if m:
            return _lookup(scope, m.group(1))
        return _PH.sub(lambda m: str(_lookup(scope, m.group(1))), value)
    if isinstance(value, dict):
        return {k: resolve(v, scope) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, scope) for v in value]
    return value


class ReplayAgent:
    """Plays recorded turns. Tool calls are REAL: they hit the backend, so state, prices and
    errors are genuine. Only the assistant's decisions and wording are scripted."""

    def __init__(self, turns: list[dict]):
        self.turns = turns

    def respond(self, turn_index: int, rt: ToolRuntime) -> str:
        turn = self.turns[turn_index]
        # Stateless across HTTP requests: rebuild "latest result per tool" from the logged events.
        scope: dict = {}
        for e in rt.shop.session_view(rt.session_id)["events"]:
            if e["kind"] == "tool_call":
                scope[e["name"]] = e["result"]
        scope["user_event_id"] = rt.user_event_id
        for step in turn["steps"]:
            scope[step["tool"]] = rt.call(step["tool"], resolve(step.get("args", {}), scope))
        return resolve(turn["reply"], scope)


def play_next_replay_turn(shop: Shop, session_id: str, script: list[dict]) -> dict:
    with shop.db.tx() as c:
        cur = c.execute("SELECT replay_cursor, mode FROM sessions WHERE id=?", (session_id,)).fetchone()
        if not cur or cur["mode"] != "replay":
            raise ValueError("not a replay session")
        i = cur["replay_cursor"]
        if i >= len(script):
            return {"done": True}
        c.execute("UPDATE sessions SET replay_cursor=? WHERE id=?", (i + 1, session_id))
    uid = shop.log_event(session_id, "user", {"text": script[i]["user"]})
    reply = ReplayAgent(script).respond(i, ToolRuntime(shop, session_id, uid))
    shop.log_event(session_id, "assistant", {"text": reply})
    return {"done": i + 1 >= len(script)}


def run_full_replay(shop: Shop, script: list[dict] | None = None) -> str:
    script = script or load_script()
    sid = shop.create_session("replay")
    while not play_next_replay_turn(shop, sid, script)["done"]:
        pass
    return sid
