"""Business logic. The backend owns prices, quote validity and order state.

Every public method returns a plain dict: {"ok": True, ...} or {"ok": False, "error": {...}}.
Nothing here trusts the caller (the model) for prices, totals or "the customer confirmed".
"""
from __future__ import annotations

import json
import re
import time
from typing import Callable

from .db import Database, dumps

QUOTE_TTL_SECONDS = 30 * 60

# Crude on purpose: see README ("design decision to revisit").
_CONFIRM = re.compile(r"\b(confirm(ed)?|place (the |my )?order|go ahead|yes,? (please )?order)\b", re.I)
_BLOCK = re.compile(r"\b(don'?t|do not|not yet|wait|hold on|cancel|stop)\b|\?", re.I)


def is_explicit_confirmation(text: str) -> bool:
    return bool(_CONFIRM.search(text)) and not _BLOCK.search(text)


def money(cents: int) -> str:
    return f"${cents // 100:,}.{cents % 100:02d}"


def norm(value) -> str:
    return re.sub(r"[\s\-]+", "_", str(value).strip().lower())


def err(code: str, message: str, **extra) -> dict:
    return {"ok": False, "error": {"code": code, "message": message, **extra}}


class Shop:
    def __init__(self, db: Database, clock: Callable[[], float] = time.time,
                 quote_ttl: int = QUOTE_TTL_SECONDS):
        self.db, self.clock, self.quote_ttl = db, clock, quote_ttl

    # ------------------------------------------------------------------ sessions / events
    def create_session(self, mode: str) -> str:
        import uuid
        sid = "S-" + uuid.uuid4().hex[:10]
        with self.db.tx() as c:
            c.execute("INSERT INTO sessions(id, mode, created_at) VALUES (?,?,?)",
                      (sid, mode, int(self.clock())))
        return sid

    def log_event(self, session_id: str, kind: str, payload: dict) -> int:
        with self.db.tx() as c:
            cur = c.execute("INSERT INTO events(session_id, kind, payload, created_at) VALUES (?,?,?,?)",
                            (session_id, kind, dumps(payload), int(self.clock())))
            return cur.lastrowid

    def session_view(self, session_id: str) -> dict | None:
        with self.db.tx() as c:
            s = c.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
            if not s:
                return None
            events = [{"id": r["id"], "kind": r["kind"], **json.loads(r["payload"])}
                      for r in c.execute("SELECT * FROM events WHERE session_id=? ORDER BY id", (session_id,))]
            quotes = [self._quote_view(c, r) for r in
                      c.execute("SELECT * FROM quotes WHERE session_id=? ORDER BY n", (session_id,))]
            orders = [self._order_view(r) for r in
                      c.execute("SELECT * FROM orders WHERE session_id=? ORDER BY n", (session_id,))]
            return {"id": s["id"], "mode": s["mode"], "state": s["state"],
                    "draft": json.loads(s["draft"]) if s["draft"] else None,
                    "replay_cursor": s["replay_cursor"],
                    "events": events, "quotes": quotes, "orders": orders}

    # ------------------------------------------------------------------ tool: search_products
    def search_products(self, session_id: str, query: str = "", max_results: int = 5) -> dict:
        tokens = [t[:-1] if t.endswith("s") and len(t) > 3 else t
                  for t in re.findall(r"[a-z0-9]+", query.lower()) if len(t) > 2]
        with self.db.tx() as c:
            out = []
            for p in c.execute("SELECT * FROM products ORDER BY name"):
                hay = f"{p['name']} {p['description']} {p['keywords']}".lower()
                if tokens and not any(t in hay for t in tokens):
                    continue
                out.append(self._product_view(c, p))
        return {"ok": True, "products": out[:max_results],
                "note": "Prices here are 'from' prices only. Binding prices come from issue_quote."}

    def _product_view(self, c, p) -> dict:
        pid = p["id"]
        prices = c.execute("SELECT quantity, finish, price_cents FROM prices WHERE product_id=?", (pid,)).fetchall()
        return {
            "product_id": pid, "name": p["name"], "description": p["description"],
            "quantities": sorted({r["quantity"] for r in prices}),
            "finishes": [{"id": f["id"], "label": f["label"],
                          "quantities": sorted(r["quantity"] for r in prices if r["finish"] == f["id"])}
                         for f in c.execute("SELECT * FROM finishes ORDER BY sort")
                         if any(r["finish"] == f["id"] for r in prices)],
            "delivery_options": [{"id": d["id"], "label": d["label"], "business_days": d["business_days"],
                                  "price_display": money(d["price_cents"])}
                                 for d in c.execute("SELECT * FROM delivery_options ORDER BY sort")],
            "from_price_display": money(min(r["price_cents"] for r in prices)),
        }

    # ------------------------------------------------------------------ validation core
    def _normalise(self, product_id, quantity, finish, delivery) -> dict:
        return {"product_id": norm(product_id), "quantity": int(quantity),
                "finish": norm(finish), "delivery": norm(delivery)}

    def _issues(self, c, cfg: dict, raw_finish: str) -> list[dict]:
        p = c.execute("SELECT * FROM products WHERE id=?", (cfg["product_id"],)).fetchone()
        if not p:
            ids = [r["id"] for r in c.execute("SELECT id FROM products")]
            return [{"code": "UNKNOWN_PRODUCT", "field": "product_id", "allowed": ids,
                     "message": f"We don't carry '{cfg['product_id']}'. Available: {', '.join(ids)}."}]
        rows = c.execute("SELECT quantity, finish FROM prices WHERE product_id=?", (p["id"],)).fetchall()
        labels = {f["id"]: f["label"] for f in c.execute("SELECT * FROM finishes ORDER BY sort")}
        qtys = sorted({r["quantity"] for r in rows})
        fins = [f for f in labels if any(r["finish"] == f for r in rows)]
        issues = []
        q_ok, f_ok = cfg["quantity"] in qtys, cfg["finish"] in fins
        if not q_ok:
            issues.append({"code": "UNSUPPORTED_QUANTITY", "field": "quantity", "allowed": qtys,
                           "message": f"{cfg['quantity']} is not an available quantity for {p['name']}. "
                                      f"Available: {', '.join(map(str, qtys))}."})
        if not f_ok:
            issues.append({"code": "UNSUPPORTED_FINISH", "field": "finish", "allowed": fins,
                           "message": f"'{raw_finish.strip()}' is not an available finish for {p['name']}. "
                                      f"Available: {', '.join(labels[f] for f in fins)}."})
        if q_ok and f_ok and not any(r["quantity"] == cfg["quantity"] and r["finish"] == cfg["finish"] for r in rows):
            ok_q = sorted(r["quantity"] for r in rows if r["finish"] == cfg["finish"])
            issues.append({"code": "UNSUPPORTED_COMBINATION", "field": "finish", "allowed": ok_q,
                           "message": f"{labels[cfg['finish']]} is not offered at {cfg['quantity']} cards. "
                                      f"{labels[cfg['finish']]} is available at: {', '.join(map(str, ok_q))}."})
        d_ids = [r["id"] for r in c.execute("SELECT id FROM delivery_options ORDER BY sort")]
        if cfg["delivery"] not in d_ids:
            issues.append({"code": "UNSUPPORTED_DELIVERY", "field": "delivery", "allowed": d_ids,
                           "message": f"'{cfg['delivery']}' is not a delivery option. Available: {', '.join(d_ids)}."})
        return issues

    def _price(self, c, cfg: dict) -> tuple[int, int]:
        row = c.execute("SELECT price_cents FROM prices WHERE product_id=? AND quantity=? AND finish=?",
                        (cfg["product_id"], cfg["quantity"], cfg["finish"])).fetchone()
        d = c.execute("SELECT price_cents FROM delivery_options WHERE id=?", (cfg["delivery"],)).fetchone()
        return row["price_cents"], d["price_cents"]

    @staticmethod
    def _cfg_of(row) -> dict:
        return {k: row[k] for k in ("product_id", "quantity", "finish", "delivery")}

    def _active_quote(self, c, session_id: str):
        q = c.execute("SELECT * FROM quotes WHERE session_id=? AND status='active'", (session_id,)).fetchone()
        if q and q["expires_at"] <= self.clock():
            c.execute("UPDATE quotes SET status='expired', status_reason='ttl' WHERE n=?", (q["n"],))
            c.execute("UPDATE sessions SET state='draft' WHERE id=? AND state='quoted'", (session_id,))
            return None
        return q

    def _supersede_active(self, c, session_id: str, reason: str) -> list[str]:
        ids = [r["id"] for r in c.execute("SELECT id FROM quotes WHERE session_id=? AND status='active'", (session_id,))]
        c.execute("UPDATE quotes SET status='superseded', status_reason=? WHERE session_id=? AND status='active'",
                  (reason, session_id))
        return ids

    # ------------------------------------------------------------------ tool: validate_configuration
    def validate_configuration(self, session_id: str, product_id: str, quantity: int, finish: str,
                               delivery: str) -> dict:
        cfg = self._normalise(product_id, quantity, finish, delivery)
        with self.db.tx() as c:
            issues = self._issues(c, cfg, str(finish))
            invalidated: list[str] = []
            if not issues:
                active = self._active_quote(c, session_id)
                # Changing quantity/finish/etc. invalidates the old quote *in the backend*, whether or
                # not the model remembers to say so. A rejected config changes nothing.
                if active and self._cfg_of(active) != cfg:
                    invalidated = self._supersede_active(c, session_id, "configuration_changed")
                c.execute("UPDATE sessions SET draft=?, state=CASE WHEN ? THEN state ELSE 'draft' END WHERE id=?",
                          (dumps(cfg), bool(active) and not invalidated, session_id))
            active = self._active_quote(c, session_id)
            return {"ok": True, "valid": not issues, "configuration": cfg, "issues": issues,
                    "invalidated_quote_ids": invalidated,
                    "active_quote_id": active["id"] if active else None,
                    "note": "No price here. Call issue_quote to get a binding price."}

    # ------------------------------------------------------------------ tool: issue_quote
    def issue_quote(self, session_id: str, product_id: str, quantity: int, finish: str, delivery: str) -> dict:
        cfg = self._normalise(product_id, quantity, finish, delivery)
        with self.db.tx() as c:
            issues = self._issues(c, cfg, str(finish))
            if issues:
                return err("INVALID_CONFIGURATION", "Cannot quote an unsupported configuration.", issues=issues)
            # Same config already quoted (or ordered) in this session -> hand back that quote.
            same = c.execute("SELECT * FROM quotes WHERE session_id=? AND product_id=? AND quantity=? AND finish=? "
                             "AND delivery=? AND status IN ('active','ordered') ORDER BY n DESC",
                             (session_id, *[cfg[k] for k in ("product_id", "quantity", "finish", "delivery")])).fetchone()
            if same and same["status"] == "active" and same["expires_at"] > self.clock():
                return {"ok": True, "reused": True, "quote": self._quote_view(c, same)}
            if same and same["status"] == "ordered":
                return {"ok": True, "reused": True, "already_ordered": True, "quote": self._quote_view(c, same)}
            self._supersede_active(c, session_id, "replaced_by_new_quote")
            sub, ship = self._price(c, cfg)
            now = int(self.clock())
            after = c.execute("SELECT COALESCE(MAX(id),0) m FROM events WHERE session_id=?", (session_id,)).fetchone()["m"]
            cur = c.execute(
                "INSERT INTO quotes(session_id, product_id, quantity, finish, delivery, subtotal_cents, delivery_cents,"
                " total_cents, status, issued_after_event, expires_at, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                (session_id, cfg["product_id"], cfg["quantity"], cfg["finish"], cfg["delivery"], sub, ship, sub + ship,
                 "active", after, now + self.quote_ttl, now))
            qid = f"Q-{cur.lastrowid:04d}"
            c.execute("UPDATE quotes SET id=? WHERE n=?", (qid, cur.lastrowid))
            c.execute("UPDATE sessions SET state='quoted', draft=? WHERE id=?", (dumps(cfg), session_id))
            q = c.execute("SELECT * FROM quotes WHERE n=?", (cur.lastrowid,)).fetchone()
            return {"ok": True, "reused": False, "quote": self._quote_view(c, q),
                    "next_step": "Show the customer this configuration and total, then ask them to explicitly "
                                 "confirm. Do not call create_order until they have."}

    def _quote_view(self, c, q) -> dict:
        p = c.execute("SELECT name FROM products WHERE id=?", (q["product_id"],)).fetchone()["name"]
        fin = c.execute("SELECT label FROM finishes WHERE id=?", (q["finish"],)).fetchone()["label"]
        d = c.execute("SELECT * FROM delivery_options WHERE id=?", (q["delivery"],)).fetchone()
        status = q["status"]
        if status == "active" and q["expires_at"] <= self.clock():
            status = "expired"
        return {
            "id": q["id"], "status": status, "status_reason": q["status_reason"],
            "product_id": q["product_id"], "quantity": q["quantity"], "finish": q["finish"], "delivery": q["delivery"],
            "summary": f"{q['quantity']} x {p}, {fin} finish, {d['label']} ({d['business_days']} business days)"
                       if d["id"] != "pickup" else f"{q['quantity']} x {p}, {fin} finish, {d['label']}",
            "subtotal_cents": q["subtotal_cents"], "delivery_cents": q["delivery_cents"],
            "total_cents": q["total_cents"], "currency": "USD",
            "subtotal_display": money(q["subtotal_cents"]), "delivery_display": money(q["delivery_cents"]),
            "total_display": money(q["total_cents"]), "expires_at": q["expires_at"],
        }

    # ------------------------------------------------------------------ tool: create_order
    def create_order(self, session_id: str, quote_id: str, idempotency_key: str,
                     confirmation_message_id: int) -> dict:
        with self.db.tx() as c:
            # 1. Idempotency first: a retry must return the original result, whatever has changed since.
            by_key = c.execute("SELECT * FROM orders WHERE session_id=? AND idempotency_key=?",
                               (session_id, idempotency_key)).fetchone()
            if by_key:
                if by_key["quote_id"] != quote_id:
                    return err("IDEMPOTENCY_KEY_REUSED",
                               "That idempotency_key was already used for a different quote.")
                return self._order_ok(by_key, replay=True)

            q = c.execute("SELECT * FROM quotes WHERE id=? AND session_id=?", (quote_id, session_id)).fetchone()
            if not q:
                return err("QUOTE_NOT_FOUND", f"No quote {quote_id} in this session.")
            # 2. Hard backstop: one order per quote, even if the model invents a fresh key.
            by_quote = c.execute("SELECT * FROM orders WHERE quote_id=?", (quote_id,)).fetchone()
            if by_quote:
                return self._order_ok(by_quote, replay=True)

            # 3. Quote must still be the live one.
            if q["status"] == "active" and q["expires_at"] <= self.clock():
                c.execute("UPDATE quotes SET status='expired', status_reason='ttl' WHERE n=?", (q["n"],))
                c.execute("UPDATE sessions SET state='draft' WHERE id=?", (session_id,))
                return err("QUOTE_EXPIRED", f"Quote {quote_id} has expired. Issue a new quote.")
            if q["status"] == "expired":
                return err("QUOTE_EXPIRED", f"Quote {quote_id} has expired. Issue a new quote.")
            if q["status"] != "active":
                cur = self._active_quote(c, session_id)
                return err("QUOTE_STALE", f"Quote {quote_id} is {q['status']} ({q['status_reason']}) and cannot be "
                                          f"ordered.", current_quote_id=cur["id"] if cur else None)

            # 4. Explicit confirmation from the customer, after this quote was issued.
            msg = c.execute("SELECT * FROM events WHERE id=? AND session_id=?",
                            (confirmation_message_id, session_id)).fetchone()
            text = json.loads(msg["payload"]).get("text", "") if msg and msg["kind"] == "user" else ""
            if not (msg and msg["kind"] == "user" and msg["id"] > q["issued_after_event"]
                    and is_explicit_confirmation(text)):
                return err("NOT_CONFIRMED", "No explicit customer confirmation found for this quote. Show the "
                                            "price and configuration, then ask the customer to confirm.")

            # 5. Re-price against the live catalog; never honour a quote the catalog no longer supports.
            cfg = self._cfg_of(q)
            sub = ship = None
            if not self._issues(c, cfg, cfg["finish"]):
                sub, ship = self._price(c, cfg)
            if (sub, ship) != (q["subtotal_cents"], q["delivery_cents"]):
                c.execute("UPDATE quotes SET status='superseded', status_reason='price_changed' WHERE n=?", (q["n"],))
                c.execute("UPDATE sessions SET state='draft' WHERE id=?", (session_id,))
                return err("PRICE_CHANGED", "The catalog changed since this quote was issued. Issue a new quote.")

            cur = c.execute("INSERT INTO orders(session_id, quote_id, idempotency_key, confirmation_event_id,"
                            " total_cents, created_at) VALUES (?,?,?,?,?,?)",
                            (session_id, quote_id, idempotency_key, confirmation_message_id,
                             q["total_cents"], int(self.clock())))
            oid = f"ORD-{cur.lastrowid:04d}"
            c.execute("UPDATE orders SET id=? WHERE n=?", (oid, cur.lastrowid))
            c.execute("UPDATE quotes SET status='ordered' WHERE n=?", (q["n"],))
            c.execute("UPDATE sessions SET state='ordered' WHERE id=?", (session_id,))
            row = c.execute("SELECT * FROM orders WHERE n=?", (cur.lastrowid,)).fetchone()
            done = c.execute("SELECT * FROM quotes WHERE n=?", (q["n"],)).fetchone()
            return self._order_ok(row, replay=False, quote=self._quote_view(c, done))

    def _order_view(self, o) -> dict:
        return {"id": o["id"], "quote_id": o["quote_id"], "status": o["status"], "total_cents": o["total_cents"],
                "total_display": money(o["total_cents"]), "simulated": True}

    def _order_ok(self, o, replay: bool, quote: dict | None = None) -> dict:
        out = {"ok": True, "idempotent_replay": replay, "order": self._order_view(o)}
        if quote:
            out["quote"] = quote
        return out
