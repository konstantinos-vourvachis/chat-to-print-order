"""Typed tools exposed to the assistant. Arguments are validated by pydantic (extra fields are
rejected, so the model cannot pass a price). Every call and result is logged to the event stream."""
from __future__ import annotations

from typing import Callable

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .service import Shop, err


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SearchProductsArgs(_Args):
    query: str = Field("", description="Free text, e.g. 'business cards'. Empty lists everything.")
    max_results: int = Field(5, ge=1, le=20)


class ConfigArgs(_Args):
    product_id: str = Field(description="Product id from search_products, e.g. 'business_card'.")
    quantity: int = Field(description="Number of cards.")
    finish: str = Field(description="Finish id, e.g. 'matte'.")
    delivery: str = Field(description="Delivery option id, e.g. 'standard'.")


class CreateOrderArgs(_Args):
    quote_id: str = Field(description="Id of the active quote the customer confirmed.")
    idempotency_key: str = Field(min_length=8, max_length=64,
                                 description="Stable key for this order attempt. Reuse the SAME key if you retry.")
    confirmation_message_id: int = Field(description="The message_id of the customer's explicit confirmation "
                                                     "message, which must come after the quote was issued.")


class Tool:
    def __init__(self, name: str, description: str, args: type[_Args], fn: Callable[..., dict]):
        self.name, self.description, self.args, self.fn = name, description, args, fn

    def schema(self) -> dict:  # Anthropic tool-definition shape
        s = self.args.model_json_schema()
        s.pop("title", None)
        return {"name": self.name, "description": self.description, "input_schema": s}


def build_tools(shop: Shop) -> dict[str, Tool]:
    tools = [
        Tool("search_products", "Find products and their valid quantities, finishes and delivery options. "
             "Prices shown are 'from' prices only.", SearchProductsArgs, shop.search_products),
        Tool("validate_configuration", "Check a configuration against the catalog. Returns issues with the allowed "
             "values. Has no price. Changing a valid configuration invalidates any older quote.",
             ConfigArgs, shop.validate_configuration),
        Tool("issue_quote", "Issue a binding, time-limited quote for a valid configuration. This is the only source "
             "of prices you may state to the customer.", ConfigArgs, shop.issue_quote),
        Tool("create_order", "Create the (simulated) order for a quote. Only call after the customer has seen the "
             "quote's configuration and total and explicitly confirmed in a message after it. Safe to retry with the "
             "same idempotency_key.", CreateOrderArgs, shop.create_order),
    ]
    return {t.name: t for t in tools}


class ToolRuntime:
    """Bound to one session; executes tools and logs each call."""

    def __init__(self, shop: Shop, session_id: str, user_event_id: int):
        self.shop, self.session_id, self.user_event_id = shop, session_id, user_event_id
        self.tools = build_tools(shop)

    def schemas(self) -> list[dict]:
        return [t.schema() for t in self.tools.values()]

    def call(self, name: str, raw_args: dict) -> dict:
        tool = self.tools.get(name)
        if not tool:
            result = err("UNKNOWN_TOOL", f"No tool named {name}. Available: {', '.join(self.tools)}.")
        else:
            try:
                args = tool.args(**(raw_args or {}))
                result = tool.fn(self.session_id, **args.model_dump())
            except ValidationError as e:
                result = err("INVALID_ARGUMENTS", "Arguments rejected.",
                             details=[{"field": ".".join(map(str, x["loc"])), "problem": x["msg"]}
                                      for x in e.errors(include_url=False, include_context=False, include_input=False)])
        self.shop.log_event(self.session_id, "tool_call",
                            {"name": name, "args": raw_args, "result": result, "ok": result.get("ok", False)})
        return result
