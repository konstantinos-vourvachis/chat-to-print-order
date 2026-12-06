# Chat-to-print order (simulated)

A chat-based ordering app for a fictional print shop. Business cards only. FastAPI + SQLite + a
single-file browser UI. An assistant (scripted replay, or optionally a live Claude model) talks to
the customer through **four typed tools**; the backend owns prices, quote validity and order state.
No payments, nothing is printed.

## Run it

```bash
pip install -r requirements.txt

# Replay the demo conversation, no credentials, prints the transcript with tool calls:
python -m app.replay

# Browser UI (Replay mode steps through the same demo; tool calls are inline and expandable):
uvicorn app.main:create_app --factory --port 8000      # http://localhost:8000

# Tests:
python -m pytest -q
```

Live mode (optional): `pip install anthropic`, set `ANTHROPIC_API_KEY` (or `ANTHROPIC_AUTH_TOKEN`), restart,
pick "Live model" in the UI. Model defaults to `claude-opus-5-5`; override with `CHAT_MODEL`.

## What's in the box

| Piece | File |
|---|---|
| Schema (SQLite) | `app/db.py` |
| Seed catalog: 4 quantities x 3 finishes (soft-touch not offered at 100) x 3 delivery options | `app/catalog.py` |
| Business rules: validation, quoting, ordering | `app/service.py` |
| Typed tools (pydantic, `extra=forbid`) + event logging | `app/tools.py` |
| Replay agent + demo script | `app/chat.py`, `demo/demo_conversation.json` |
| Live Claude adapter (manual tool loop) | `app/live.py` |
| HTTP API + UI | `app/main.py`, `app/static/index.html` |

### Tools

| Tool | Does | Notes |
|---|---|---|
| `search_products(query)` | Lists products with valid quantities, finishes, delivery | "from" prices only |
| `validate_configuration(product_id, quantity, finish, delivery)` | Returns all issues, each with the allowed values | No price. A *valid* change invalidates the old quote; an *invalid* one changes nothing |
| `issue_quote(...)` | Issues a binding 30-minute quote | The only source of prices. Re-validates itself |
| `create_order(quote_id, idempotency_key, confirmation_message_id)` | Creates the simulated order | Needs an explicit customer confirmation (below) |

The session id is bound server-side, not a model argument. Extra arguments (e.g. a `price_cents`) are rejected.

## State transitions

Quote (`quotes.status`):

```
            issue_quote                      create_order (confirmed, re-priced OK)
 (none) ───────────────▶ active ─────────────────────────────────────────▶ ordered
                           │
                           ├─ valid config change (validate_configuration) ─▶ superseded  (configuration_changed)
                           ├─ newer quote issued                           ─▶ superseded  (replaced_by_new_quote)
                           ├─ catalog price changed before ordering        ─▶ superseded  (price_changed)
                           └─ 30 min elapsed                               ─▶ expired     (ttl)
```
`superseded`, `expired` and `ordered` are terminal. Only `active` quotes can become orders.

Session (`sessions.state`): `draft` ⇄ `quoted` → `ordered`. A valid config change or expiry moves
`quoted → draft`; `create_order` moves `quoted → ordered`.

`create_order` checks, in this order:
1. **Idempotency**: same `(session, key)` returns the original order (`idempotent_replay: true`); same key with a different quote is `IDEMPOTENCY_KEY_REUSED`.
2. **One order per quote** (`UNIQUE(quote_id)`): a retry with a *new* key still returns the existing order.
3. Quote exists in this session (`QUOTE_NOT_FOUND`), is `active` (`QUOTE_STALE`, includes `current_quote_id`) and unexpired (`QUOTE_EXPIRED`).
4. **Confirmation** (`NOT_CONFIRMED`): `confirmation_message_id` must be a *user* message, logged *after* the quote was issued, that reads as an explicit confirmation.
5. **Re-price** against the live catalog (`PRICE_CHANGED`).
6. Insert order, mark quote `ordered`. All in one `BEGIN IMMEDIATE` transaction.

Check order matters: replays are answered before staleness/price checks, so a client retry after a
timeout gets the original order even if the catalog moved afterwards.

## Demo conversation and replay

`python -m app.replay` output (abridged; every tool call runs against the real backend, only the
assistant's choices and wording are recorded):

```
[1] CUSTOMER: Hi! I'd like 250 matte business cards, please.
[4]   tool> issue_quote({"delivery":"standard","finish":"matte","product_id":"business_card","quantity":250})
[4]   <tool {"ok": true, "reused": false, "quote": "Q-0001 active $44.99"}
[6] CUSTOMER: Actually, make it 500 instead.
[7]   <tool {"ok": true, "valid": true, "invalidated_quote_ids": ["Q-0001"]}
[8]   <tool {"ok": true, "reused": false, "quote": "Q-0002 active $64.99"}
[10] CUSTOMER: Can I get them with a foil finish?
[11]  <tool {"ok": true, "valid": false, "invalidated_quote_ids": [], "issues": ["UNSUPPORTED_FINISH"]}
[13] CUSTOMER: Okay, matte it is. Yes, confirm the order.
[14]  <tool {"ok": true, "idempotent_replay": false, "quote": "Q-0002 ordered $64.99", "order": "ORD-0001"}
[16] CUSTOMER: Yes, confirm! Go ahead.
[17]  <tool {"ok": true, "idempotent_replay": true, "order": "ORD-0001"}

FINAL BACKEND STATE
  quote Q-0001: superseded 250 x Business Cards ... = $44.99 (configuration_changed)
  quote Q-0002: ordered    500 x Business Cards ... = $64.99
  order ORD-0001: for Q-0002, $64.99
```

The foil request is rejected without disturbing Q-0002, which stays orderable. The second
confirmation returns ORD-0001 instead of creating a second order.

## Tests

`python -m pytest -q` runs 32 tests: unsupported finish/quantity/delivery/combination/product, stale
quotes after quantity and finish changes, expiry, price drift, cross-session quote ids, missing /
premature / non-user / hedged confirmations, duplicate confirmations (same key, new key, key reuse,
8 concurrent threads), the full demo, the HTTP API, and the live adapter against a fake client.
I also checked the tests bite by temporarily disabling invalidation, the confirmation check and
idempotent replay; each broke tests.

## Limits you should know about

- **The live adapter has not been run against the real API.** No credentials here. It is tested only
  with a fake client, so SDK shape errors would only show up on a real call. It also doesn't enable
  Anthropic's server-side refusal fallbacks; it just returns a polite message on `stop_reason: "refusal"`.
- **Replay proves the backend, not the model.** The scripted assistant always does the right thing.
  What replay and the tests show is that the backend would stop a wrong thing; how often a real
  model would attempt one is unmeasured.
- Quote/order ids are sequential and enumerable (fine here because they're session-scoped).
- A session can't re-order an identical, already-ordered configuration (`issue_quote` hands back the ordered quote). Start a new session. This is deliberate duplicate protection.
- SQLite, no auth, no payment, single process assumed for the demo UI.

## One design decision I would revisit: confirmation is a regex

"Explicit confirmation" is enforced by `is_explicit_confirmation()`: a keyword regex over the user's
message, plus a requirement that the message be a real user event newer than the quote. The
event-id binding is solid, since a model can't self-confirm or reuse an old "yes". The regex is
not: "yes, but only if it's cheaper" or "confirm" typed in another language are misjudged either way. I
chose it to keep the backend deterministic and free of an LLM call.

What I'd do instead: make confirmation a **structured UI action**, not text. The quote card gets a
"Confirm order" button that posts `{quote_id, quote_total_cents}` to a confirm endpoint, and the
backend records a confirmation event bound to that exact quote and total. `create_order` then needs
that event rather than parsing prose. It removes the NLU guess and ties the customer's consent to
the exact price they saw. The cost is that pure-text channels (SMS, voice) would need a "reply with the code" step instead.
