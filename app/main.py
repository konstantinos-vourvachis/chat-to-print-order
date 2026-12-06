from __future__ import annotations

import json
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from . import catalog
from .chat import load_script, play_next_replay_turn
from .db import Database
from .live import DEFAULT_MODEL, LiveAgent
from .service import Shop
from .tools import ToolRuntime

STATIC = Path(__file__).parent / "static"


class NewSession(BaseModel):
    mode: str = Field("replay", pattern="^(replay|live)$")


class Message(BaseModel):
    text: str = Field(min_length=1, max_length=2000)


def create_app(db_path: str | None = None, shop: Shop | None = None, live_client=None) -> FastAPI:
    if shop is None:
        db = Database(db_path or os.environ.get("SHOP_DB", "data/shop.db"))
        catalog.seed(db)
        shop = Shop(db)
    script = load_script()
    app = FastAPI(title="Print shop chat ordering (simulated)")

    def live_agent() -> LiveAgent | None:
        if live_client is not None:
            return LiveAgent(live_client)
        if not (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
            return None
        try:
            return LiveAgent.from_env()
        except ImportError:
            return None

    @app.get("/")
    def index():
        return FileResponse(STATIC / "index.html")

    @app.get("/api/config")
    def config():
        return {"live_available": live_agent() is not None, "model": DEFAULT_MODEL,
                "replay_turns": len(script)}

    @app.get("/api/catalog")
    def get_catalog():
        return shop.search_products("-", "")["products"]

    @app.post("/api/sessions")
    def new_session(body: NewSession):
        if body.mode == "live" and live_agent() is None:
            raise HTTPException(503, "Live mode unavailable: install `anthropic` and set ANTHROPIC_API_KEY.")
        return {"session_id": shop.create_session(body.mode)}

    @app.get("/api/sessions/{sid}")
    def get_session(sid: str):
        view = shop.session_view(sid)
        if not view:
            raise HTTPException(404, "no such session")
        view["replay_total"] = len(script)
        return view

    @app.post("/api/sessions/{sid}/replay/next")
    def replay_next(sid: str):
        try:
            play_next_replay_turn(shop, sid, script)
        except ValueError:
            raise HTTPException(409, "not a replay session")
        return get_session(sid)

    @app.post("/api/sessions/{sid}/messages")
    def post_message(sid: str, body: Message):
        view = shop.session_view(sid)
        if not view:
            raise HTTPException(404, "no such session")
        if view["mode"] != "live":
            raise HTTPException(409, "Replay sessions play recorded turns; use /replay/next.")
        agent = live_agent()
        if agent is None:
            raise HTTPException(503, "Live mode unavailable.")
        uid = shop.log_event(sid, "user", {"text": body.text})
        with shop.db.tx() as c:
            history = json.loads(c.execute("SELECT live_history FROM sessions WHERE id=?", (sid,)).fetchone()[0])
        try:
            reply, history = agent.respond(body.text, history, ToolRuntime(shop, sid, uid))
        except Exception as e:  # network/auth/etc: surface, don't corrupt state
            shop.log_event(sid, "assistant", {"text": f"[model error: {type(e).__name__}]"})
            raise HTTPException(502, f"model call failed: {type(e).__name__}")
        with shop.db.tx() as c:
            c.execute("UPDATE sessions SET live_history=? WHERE id=?", (json.dumps(history), sid))
        shop.log_event(sid, "assistant", {"text": reply})
        return get_session(sid)

    return app


app = None  # `uvicorn app.main:create_app --factory`
