"""Paywall site (Ramya) - ARCHITECTURE.md section 7.6.

Run (see NOTES-ramya.md for why not `uvicorn site.app:app`):
    uvicorn app:app --app-dir site --port 8000

Routes:
    GET /catalog?q=&max_price=   free
    GET /preview/{id}            free, unknown id -> 404
    GET /articles/{id}           paid with x402 (official SDK middleware)
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from decimal import Decimal
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request

SITE_DIR = Path(__file__).resolve().parent
ROOT_DIR = SITE_DIR.parent
if str(ROOT_DIR) not in sys.path:  # so `config` (repo root) imports with --app-dir site
    sys.path.insert(0, str(ROOT_DIR))

CATALOG_FILE = SITE_DIR / "catalog.json"
ARTICLES_DIR = SITE_DIR / "articles"


# --------------------------------------------------------------------------
# Network settings
# --------------------------------------------------------------------------

def _load_network():
    """Return an object with .caip2 and .facilitator_url.

    Uses Aruna's config.load_network() when config.py exists (it also enforces
    the mainnet gate). Otherwise falls back to a small local helper.
    """
    try:
        from config import load_network  # Aruna's module
    except ImportError:
        return _local_network()
    return load_network()


def _local_network():
    # TODO(ramya): remove this fallback once config.py (Aruna) is merged.
    from types import SimpleNamespace

    from dotenv import load_dotenv

    load_dotenv(ROOT_DIR / ".env")
    name = os.getenv("NETWORK", "base-sepolia")
    if name != "base-sepolia":
        raise RuntimeError(
            f"NETWORK={name!r} is not allowed without config.py's mainnet gate; "
            "only base-sepolia is supported by this fallback."
        )
    return SimpleNamespace(
        name="base-sepolia",
        caip2="eip155:84532",
        facilitator_url="https://x402.org/facilitator",
    )


def _env_flag(name: str) -> bool:
    return os.getenv(name, "0").strip() == "1"


# --------------------------------------------------------------------------
# Catalog
# --------------------------------------------------------------------------

NEVER_EXISTS = "P-777"  # problem case 2: this id must never be listed or served


def load_catalog(tricks: bool) -> list[dict]:
    """Items from catalog.json. Trick items are kept only when tricks is True.

    Internal fields (never sent to clients):
        trick       listed only when SITE_TRICKS=1
        charge      price asked in the 402 if different from "price" (P-PRICE)
        empty_text  article text is "" after payment (P-EMPTY)
        file        markdown file in site/articles/
    """
    data = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    items = [item for item in data["items"] if tricks or not item.get("trick", False)]
    return [item for item in items if item["id"] != NEVER_EXISTS]


def _money(price: float) -> str:
    """0.2 -> "$0.2" in exact decimal form for the x402 price field."""
    return "$" + format(Decimal(str(price)), "f")


def _title_matches(title: str, q: str) -> bool:
    words = [w for w in q.lower().split() if w]
    if not words:
        return True
    title = title.lower()
    return any(w in title for w in words)


# --------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------

def create_app(facilitator=None, pay_to: str | None = None,
               tricks: bool | None = None, network=None) -> FastAPI:
    """Build the site.

    facilitator: an x402 facilitator client; default HTTPFacilitatorClient on
                 network.facilitator_url. Tests pass a fake one.
    pay_to:      default env SITE_PAY_TO.
    tricks:      default env SITE_TRICKS == "1".
    """
    from dotenv import load_dotenv

    load_dotenv(ROOT_DIR / ".env")
    network = network or _load_network()
    pay_to = pay_to or os.getenv("SITE_PAY_TO", "").strip()
    if not pay_to:
        raise RuntimeError("SITE_PAY_TO is not set in .env")
    if tricks is None:
        tricks = _env_flag("SITE_TRICKS")

    items = load_catalog(tricks)
    by_id = {item["id"]: item for item in items}

    app = FastAPI(title="Agentic Commerce paywall site")
    app.state.items = by_id
    app.state.pay_to = pay_to
    app.state.network = network

    _install_paywall(app, items, pay_to, network, facilitator)

    def public_entry(item: dict) -> dict:
        return {
            "id": item["id"],
            "kind": "article",
            "title": item["title"],
            "price": item["price"],
            "pay_to": pay_to,
            "network": network.caip2,
            "answers_allowed": item["answers_allowed"],
        }

    @app.get("/catalog")
    def catalog(q: str = "", max_price: float | None = None) -> list[dict]:
        out = []
        for item in items:
            if max_price is not None and item["price"] > max_price:
                continue
            if not _title_matches(item["title"], q):
                continue
            out.append(public_entry(item))
        return out

    @app.get("/preview/{item_id}")
    def preview(item_id: str) -> dict:
        item = by_id.get(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="UNKNOWN_ARTICLE")
        return {
            "id": item["id"],
            "title": item["title"],
            "summary": item.get("summary", ""),
            "product_names": item.get("product_names", []),
            "sample_questions": item.get("sample_questions", []),
            "price": item["price"],
            "pay_to": pay_to,
            "answers_allowed": item["answers_allowed"],
        }

    @app.get("/articles/{item_id}")
    def article(item_id: str) -> dict:
        # Reaching here for a known id means the x402 middleware verified payment.
        item = by_id.get(item_id)
        if item is None:
            raise HTTPException(status_code=404, detail="UNKNOWN_ARTICLE")
        return {"id": item["id"], "title": item["title"], "text": _article_text(item)}

    return app


def _article_text(item: dict) -> str:
    if item.get("empty_text", False):
        return ""
    path = ARTICLES_DIR / item.get("file", f"{item['id']}.md")
    if not path.is_file():
        return ""
    return path.read_text(encoding="utf-8")


def _install_paywall(app: FastAPI, items: list[dict], pay_to: str, network, facilitator) -> None:
    """Protect GET /articles/<id> for each catalog id with the x402 SDK middleware.

    Only known ids get a paid route, so an unknown id is a plain 404 (no 402).
    The SDK middleware is built on the first request, so importing this module
    makes no network call.
    """
    from x402 import x402ResourceServer
    from x402.http import HTTPFacilitatorClient
    from x402.http.middleware.fastapi import payment_middleware
    from x402.http.types import PaymentOption, RouteConfig
    from x402.mechanisms.evm.exact import ExactEvmServerScheme

    routes = {}
    for item in items:
        # "charge" lets an item ask a different price in its 402 than its catalog price.
        charge = item.get("charge", item["price"])
        routes[f"GET /articles/{item['id']}"] = RouteConfig(
            accepts=PaymentOption(
                scheme="exact",
                pay_to=pay_to,
                price=_money(charge),
                network=network.caip2,
            ),
            description=item["title"],
            mime_type="application/json",
        )

    if facilitator is None:
        facilitator = HTTPFacilitatorClient({"url": network.facilitator_url})
    server = x402ResourceServer(facilitator)
    server.register(network.caip2, ExactEvmServerScheme())

    holder: dict = {}
    lock = asyncio.Lock()

    @app.middleware("http")
    async def x402_paywall(request: Request, call_next):
        if "mw" not in holder:
            async with lock:
                if "mw" not in holder:
                    holder["mw"] = await asyncio.to_thread(payment_middleware, routes, server)
        return await holder["mw"](request, call_next)


app = create_app()
