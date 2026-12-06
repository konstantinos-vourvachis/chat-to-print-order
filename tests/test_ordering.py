import threading

from app.service import is_explicit_confirmation


# ---------------------------------------------------------------- pricing is backend-owned
def test_quote_price_comes_from_catalog(chat):
    qid = chat.quote(250)
    q = chat.quotes()[qid]
    assert (q["subtotal_cents"], q["delivery_cents"], q["total_cents"]) == (3900, 599, 4499)


def test_model_cannot_supply_a_price(chat):
    rt = chat.say("hi")
    r = rt.call("issue_quote", {**chat.BC, "quantity": 250, "price_cents": 1})
    assert r["error"]["code"] == "INVALID_ARGUMENTS"
    assert chat.quotes() == {}


def test_unknown_tool_and_bad_types(chat):
    rt = chat.say("hi")
    assert rt.call("refund_everything", {})["error"]["code"] == "UNKNOWN_TOOL"
    assert rt.call("issue_quote", {**chat.BC, "quantity": "lots"})["error"]["code"] == "INVALID_ARGUMENTS"


# ---------------------------------------------------------------- unsupported options
def test_unsupported_finish_lists_alternatives(chat):
    r = chat.say("foil").call("validate_configuration", {**chat.BC, "quantity": 500, "finish": "foil"})
    assert r["valid"] is False
    (issue,) = r["issues"]
    assert issue["code"] == "UNSUPPORTED_FINISH" and issue["allowed"] == ["matte", "gloss", "soft_touch"]


def test_unsupported_quantity_and_delivery_and_product(chat):
    rt = chat.say("x")
    codes = lambda **kw: {i["code"] for i in rt.call("validate_configuration", {**chat.BC, "quantity": 250, **kw})["issues"]}
    assert codes(quantity=300) == {"UNSUPPORTED_QUANTITY"}
    assert codes(delivery="drone") == {"UNSUPPORTED_DELIVERY"}
    assert codes(product_id="flyer") == {"UNKNOWN_PRODUCT"}
    assert codes(quantity=300, finish="foil", delivery="drone") == {
        "UNSUPPORTED_QUANTITY", "UNSUPPORTED_FINISH", "UNSUPPORTED_DELIVERY"}


def test_unsupported_combination(chat):  # soft-touch is not offered at 100
    r = chat.say("x").call("validate_configuration", {**chat.BC, "quantity": 100, "finish": "soft touch"})
    assert [i["code"] for i in r["issues"]] == ["UNSUPPORTED_COMBINATION"]
    assert r["issues"][0]["allowed"] == [250, 500, 1000]


def test_cannot_quote_unsupported_config(chat):
    r = chat.say("x").call("issue_quote", {**chat.BC, "quantity": 500, "finish": "foil"})
    assert r["error"]["code"] == "INVALID_CONFIGURATION" and chat.quotes() == {}


def test_search_unknown_product_is_empty(chat):
    assert chat.say("x").call("search_products", {"query": "wedding invitations"})["products"] == []
    assert chat.say("x").call("search_products", {"query": "business cards"})["products"][0]["product_id"] == "business_card"


def test_finish_input_is_normalised(chat):
    assert chat.say("x").call("validate_configuration", {**chat.BC, "quantity": 250, "finish": " Soft-Touch "})["valid"]


# ---------------------------------------------------------------- stale quotes
def test_changing_quantity_invalidates_old_quote(chat):
    old = chat.quote(250)
    rt = chat.say("make it 500")
    r = rt.call("validate_configuration", {**chat.BC, "quantity": 500})
    assert r["invalidated_quote_ids"] == [old] and r["active_quote_id"] is None
    assert chat.quotes()[old]["status"] == "superseded"
    # The model "forgets" and tries to order the old quote anyway:
    res = chat.order(old)
    assert res["error"]["code"] == "QUOTE_STALE" and chat.orders() == []


def test_changing_finish_invalidates_old_quote(chat):
    old = chat.quote(500)
    new = chat.quote(500, finish="gloss")
    assert chat.quotes()[old]["status"] == "superseded"
    assert chat.order(old)["error"]["code"] == "QUOTE_STALE"
    assert chat.order(new)["ok"]


def test_stale_error_points_at_current_quote(chat):
    old = chat.quote(250)
    new = chat.quote(500)
    assert chat.order(old)["error"]["current_quote_id"] == new


def test_rejected_config_does_not_invalidate_live_quote(chat):
    qid = chat.quote(500)
    r = chat.say("foil?").call("validate_configuration", {**chat.BC, "quantity": 500, "finish": "foil"})
    assert r["invalidated_quote_ids"] == [] and r["active_quote_id"] == qid
    assert chat.order(qid)["ok"]


def test_requoting_same_config_reuses_quote(chat):
    a = chat.quote(250)
    assert chat.quote(250) == a and len(chat.quotes()) == 1


def test_expired_quote_cannot_be_ordered(chat, clock):
    qid = chat.quote(250)
    clock.t += 31 * 60
    assert chat.order(qid)["error"]["code"] == "QUOTE_EXPIRED"
    assert chat.orders() == [] and chat.quotes()[qid]["status"] == "expired"


def test_price_change_after_quote_blocks_order(chat, shop):
    qid = chat.quote(250)
    with shop.db.tx() as c:
        c.execute("UPDATE prices SET price_cents=9999 WHERE quantity=250 AND finish='matte'")
    assert chat.order(qid)["error"]["code"] == "PRICE_CHANGED"
    assert chat.orders() == [] and chat.quotes()[qid]["status_reason"] == "price_changed"


def test_quote_from_another_session_is_invisible(shop, chat):
    qid = chat.quote(250)
    other = type(chat)(shop)
    assert other.order(qid)["error"]["code"] == "QUOTE_NOT_FOUND"


# ---------------------------------------------------------------- confirmation
def test_no_order_without_customer_confirmation(chat):
    qid = chat.quote(250)
    for text in ["ok that looks fine", "can I confirm the price?", "don't confirm yet", "hmm, wait, confirm later"]:
        assert chat.order(qid, text=text)["error"]["code"] == "NOT_CONFIRMED", text
    assert chat.orders() == []


def test_confirmation_must_postdate_quote(chat):
    early = chat.say("yes confirm").user_event_id          # said before any quote existed
    qid = chat.quote(250)
    r = chat.say("x").call("create_order", {"quote_id": qid, "idempotency_key": "k-0000001", "confirmation_message_id": early})
    assert r["error"]["code"] == "NOT_CONFIRMED" and chat.orders() == []


def test_confirmation_must_be_a_user_message(chat):
    qid = chat.quote(250)
    tool_event = chat.shop.session_view(chat.sid)["events"][-1]["id"]   # a tool_call event id
    r = chat.say("x").call("create_order", {"quote_id": qid, "idempotency_key": "k-0000001", "confirmation_message_id": tool_event})
    assert r["error"]["code"] == "NOT_CONFIRMED"
    r = chat.say("x").call("create_order", {"quote_id": qid, "idempotency_key": "k-0000001", "confirmation_message_id": 99999})
    assert r["error"]["code"] == "NOT_CONFIRMED"


def test_requote_after_confirmation_cannot_reuse_it(chat):
    chat.quote(250)
    confirm = chat.say("Yes, confirm").user_event_id
    new = chat.quote(500)                                   # quote changes after the "confirm"
    r = chat.say("x").call("create_order", {"quote_id": new, "idempotency_key": "k-0000001", "confirmation_message_id": confirm})
    assert r["error"]["code"] == "NOT_CONFIRMED"


def test_confirmation_phrases():
    assert all(map(is_explicit_confirmation, ["confirm", "Yes, confirm the order!", "go ahead", "place my order"]))
    assert not any(map(is_explicit_confirmation, ["maybe", "confirm?", "not yet, don't confirm", "ok"]))


# ---------------------------------------------------------------- duplicate confirmations
def test_duplicate_confirmation_same_key_returns_same_order(chat):
    qid = chat.quote(500)
    first, second = chat.order(qid), chat.order(qid, text="yes confirm again")
    assert first["ok"] and not first["idempotent_replay"]
    assert second["ok"] and second["idempotent_replay"]
    assert first["order"]["id"] == second["order"]["id"] and len(chat.orders()) == 1


def test_duplicate_confirmation_new_key_still_one_order(chat):
    qid = chat.quote(500)
    a = chat.order(qid, key="key-AAAAAAAA")
    b = chat.order(qid, key="key-BBBBBBBB")
    assert b["idempotent_replay"] and a["order"]["id"] == b["order"]["id"] and len(chat.orders()) == 1


def test_idempotency_key_cannot_be_reused_for_another_quote(chat):
    a = chat.quote(250)
    chat.order(a, key="shared-key-1")
    b = chat.quote(500)
    assert chat.order(b, key="shared-key-1")["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    assert len(chat.orders()) == 1


def test_replay_wins_even_if_catalog_changed_after_order(chat, shop):
    qid = chat.quote(250)
    first = chat.order(qid)
    with shop.db.tx() as c:
        c.execute("UPDATE prices SET price_cents=1 WHERE quantity=250")
    again = chat.order(qid)
    assert again["idempotent_replay"] and again["order"]["id"] == first["order"]["id"]


def test_requote_after_order_returns_ordered_quote_not_a_new_one(chat):
    qid = chat.quote(250)
    chat.order(qid)
    assert chat.quote(250) == qid  # can't be re-ordered as a "new" quote by accident
    assert len(chat.orders()) == 1


def test_concurrent_confirmations_create_one_order(chat):
    qid = chat.quote(250)
    results, errors = [], []
    rts = [chat.say("Yes, confirm") for _ in range(8)]

    def go(rt, i):
        try:
            results.append(rt.call("create_order", {"quote_id": qid, "idempotency_key": f"key-{i:08d}",
                                                    "confirmation_message_id": rt.user_event_id}))
        except Exception as e:  # pragma: no cover
            errors.append(e)

    ts = [threading.Thread(target=go, args=(rt, i)) for i, rt in enumerate(rts)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert not errors and all(r["ok"] for r in results)
    assert len({r["order"]["id"] for r in results}) == 1 and len(chat.orders()) == 1
    assert sum(not r["idempotent_replay"] for r in results) == 1
