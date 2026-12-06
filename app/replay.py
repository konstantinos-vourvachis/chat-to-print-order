"""Replay the demo conversation with no credentials, against a throwaway database.

    python -m app.replay            # human-readable transcript with tool calls
    python -m app.replay --json     # full session view as JSON
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

from . import catalog
from .chat import run_full_replay
from .db import Database
from .service import Shop


def render(view: dict) -> str:
    out = []
    for e in view["events"]:
        if e["kind"] == "user":
            out.append(f"\n[{e['id']}] CUSTOMER: {e['text']}")
        elif e["kind"] == "assistant":
            out.append(f"[{e['id']}] ASSISTANT: {e['text']}")
        else:
            out.append(f"[{e['id']}]   tool> {e['name']}({json.dumps(e['args'], sort_keys=True)})")
            r = e["result"]
            brief = ({"ok": True, **{k: r[k] for k in ("valid", "invalidated_quote_ids", "idempotent_replay", "reused") if k in r}}
                     if r["ok"] else {"ok": False, "error": r["error"]["code"]})
            if r.get("quote"):
                brief["quote"] = f"{r['quote']['id']} {r['quote']['status']} {r['quote']['total_display']}"
            if r.get("order"):
                brief["order"] = r["order"]["id"]
            if r.get("issues"):
                brief["issues"] = [i["code"] for i in r["issues"]]
            out.append(f"[{e['id']}]   <tool {json.dumps(brief)}")
    out.append("\nFINAL BACKEND STATE")
    out += [f"  quote {q['id']}: {q['status']:<10} {q['summary']} = {q['total_display']}"
            + (f" ({q['status_reason']})" if q["status_reason"] else "") for q in view["quotes"]]
    out += [f"  order {o['id']}: for {o['quote_id']}, {o['total_display']}" for o in view["orders"]]
    out.append(f"  session state: {view['state']}")
    return "\n".join(out)


def main() -> None:
    with tempfile.TemporaryDirectory() as d:
        db = Database(Path(d) / "replay.db")
        catalog.seed(db)
        shop = Shop(db)
        view = shop.session_view(run_full_replay(shop))
    print(json.dumps(view, indent=2) if "--json" in sys.argv else render(view))


if __name__ == "__main__":
    main()
