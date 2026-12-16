"""A service (Ramya) - ARCHITECTURE.md section 7.7.

Agent A resells short answers about an article it bought. Start:

    python agent_a_service.py --article runs/<run_id>/P-2.json --price 0.10 \
        --pay-to <A address> --provider <A provider> --model <A model> --port 8001

Routes:
    GET  /offer   free   the pass offer (R-1)
    POST /pass    x402   buy a pass -> {"pass_token"}
    POST /ask     free   live answers, max QUESTIONS_PER_PASS per token, then redirect

The article text is loaded from --article and is never returned by any route.
Pass tokens and question counts persist in runs/state.json.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import json
import os
import secrets
import threading
import time
from decimal import Decimal
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

ROOT_DIR = Path(__file__).resolve().parent

# --------------------------------------------------------------------------
# Settings from config.py (Aruna), with fallbacks while it is not merged
# --------------------------------------------------------------------------

try:
    import config as _config  # Aruna's module
except ImportError:  # TODO(ramya): remove fallbacks once config.py is merged
    _config = None

QUESTIONS_PER_PASS = getattr(_config, "QUESTIONS_PER_PASS", 3)
PASS_MIN = getattr(_config, "PASS_MIN", 0.01)
PASS_MAX = getattr(_config, "PASS_MAX", 0.15)
SITE_URL = getattr(_config, "SITE_URL", "http://localhost:8000")
RUNS_DIR = getattr(_config, "RUNS_DIR", "runs")
FULL_TEXT_PHRASES = getattr(_config, "FULL_TEXT_PHRASES", [
    "full text", "full review", "whole article", "entire article",
    "full article", "copy the article", "paste the article", "show me the article"])

PASS_ID = "R-1"
NOT_IN_ARTICLE = "NOT_IN_ARTICLE"

# Prompt 8.3 (fixed). The question is sent as the user message.
ANSWER_PROMPT = """You answer one question about an article you have read. Use only facts in the article.
Reply in 30 words or fewer. Do not quote more than 7 words in a row from the article.
If the article does not answer the question, reply exactly: NOT_IN_ARTICLE
ARTICLE:
{article_text}"""


def _default_complete(provider: str, model: str, system: str, user: str) -> str:
    from agent.providers import complete  # Akassh's module (section 7.8)
    return complete(provider, model, system, user)


def _default_check_answer(answer: str, article_text: str) -> None:
    from rules import check_answer  # Aruna's module (section 7.3)
    check_answer(answer, article_text)


def _load_network():
    """Network with .caip2 and .facilitator_url (config.load_network() if present)."""
    if _config is not None:
        return _config.load_network()
    from types import SimpleNamespace

    from dotenv import load_dotenv

    load_dotenv(ROOT_DIR / ".env")
    name = os.getenv("NETWORK", "base-sepolia")
    if name != "base-sepolia":
        raise RuntimeError(
            f"NETWORK={name!r} is not allowed without config.py's mainnet gate; "
            "only base-sepolia is supported by this fallback."
        )
    return SimpleNamespace(name="base-sepolia", caip2="eip155:84532",
                           facilitator_url="https://x402.org/facilitator")


def _money(price: float) -> str:
    return "$" + format(Decimal(str(price)), "f")


# --------------------------------------------------------------------------
# State: runs/state.json  {"tokens": {token: {...}}}
# --------------------------------------------------------------------------

class PassStore:
    """Pass tokens and counts, saved to disk after every change."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()
        self.tokens: dict[str, dict] = {}
        if self.path.is_file():
            data = json.loads(self.path.read_text(encoding="utf-8") or "{}")
            self.tokens = data.get("tokens", {})

    def get(self, token: str) -> dict | None:
        return self.tokens.get(token)

    def add(self, token: str, record: dict) -> None:
        with self._lock:
            self.tokens[token] = record
            self._save()

    def update(self, token: str, **changes) -> dict:
        with self._lock:
            self.tokens[token].update(changes)
            self._save()
            return self.tokens[token]

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"tokens": self.tokens}, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)  # atomic: never a half-written state file


# --------------------------------------------------------------------------
# Article
# --------------------------------------------------------------------------

def load_article(path: Path) -> dict:
    """Article JSON saved by start_answer_service: at least {"id","title","text"}."""
    article = json.loads(Path(path).read_text(encoding="utf-8"))
    for key in ("id", "text"):
        if not article.get(key):
            raise ValueError(f"article file {path} has no {key!r}")
    return article


def _normalize(question: str) -> str:
    return " ".join(question.lower().split()).rstrip("?.! ")


def load_fallback_answers(article_path: Path) -> dict[str, str]:
    """runs/<run_id>/fallback_answers.json, next to the article file, if present.

    Accepted shapes: {"question": "answer", ...} or [{"question": ..., "answer": ...}, ...].
    Returned keys are normalized questions.
    """
    path = Path(article_path).parent / "fallback_answers.json"
    if not path.is_file():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, list):
        data = {item["question"]: item["answer"] for item in data}
    return {_normalize(q): a for q, a in data.items()}


def original_price(article: dict, site_url: str) -> float:
    """Price of the original article: from the article JSON if present, else the site preview."""
    if article.get("price") is not None:
        return float(article["price"])
    resp = httpx.get(f"{site_url}/preview/{article['id']}", timeout=10)
    resp.raise_for_status()
    return float(resp.json()["price"])


# --------------------------------------------------------------------------
# App factory
# --------------------------------------------------------------------------

def create_app(article_path: str | Path, price: float, pay_to: str,
               provider: str, model: str, *,
               state_path: str | Path | None = None,
               facilitator=None, network=None,
               site_url: str = SITE_URL, orig_price: float | None = None,
               complete_fn=None, check_answer_fn=None) -> FastAPI:
    """Build the A service.

    Tests pass facilitator, state_path, orig_price and fakes for
    complete_fn (agent.providers.complete) and check_answer_fn (rules.check_answer).
    """
    complete_fn = complete_fn or _default_complete
    check_answer_fn = check_answer_fn or _default_check_answer
    if not (PASS_MIN <= price <= PASS_MAX):
        raise ValueError(f"pass price {price} is outside {PASS_MIN}..{PASS_MAX}")
    if not pay_to:
        raise ValueError("--pay-to is required")

    network = network or _load_network()
    article = load_article(Path(article_path))
    if orig_price is None:
        orig_price = original_price(article, site_url)
    store = PassStore(Path(state_path) if state_path else ROOT_DIR / RUNS_DIR / "state.json")

    app = FastAPI(title="Agent A answer service")
    # Kept server-side only; no route returns article["text"].
    app.state.article = article
    app.state.provider = provider
    app.state.model = model
    app.state.store = store

    offer = {
        "id": PASS_ID,
        "kind": "pass",
        "title": f"{QUESTIONS_PER_PASS}-question answer pass: {article.get('title', article['id'])}",
        "price": price,
        "questions_per_pass": QUESTIONS_PER_PASS,
        "pay_to": pay_to,
        "network": network.caip2,
        "article_id": article["id"],
        "original_url": f"{site_url}/articles/{article['id']}",
        "original_price": orig_price,
    }
    app.state.offer = offer

    _install_paywall(app, price, pay_to, network, facilitator)
    _install_token_commit(app, store, article["id"], price, pay_to)

    @app.get("/offer")
    def get_offer() -> dict:
        return offer

    @app.post("/pass")
    def buy_pass(request: Request) -> dict:
        # The x402 middleware has verified the payment; it settles after this
        # returns. The token is saved only once settlement succeeds
        # (see _install_token_commit).
        token = secrets.token_urlsafe(24)
        request.state.new_pass_token = token
        return {"pass_token": token}

    redirect = {"status": "redirect", "url": offer["original_url"], "price": offer["original_price"]}
    system_prompt = ANSWER_PROMPT.format(article_text=article["text"])
    token_locks: dict[str, threading.Lock] = {}
    locks_guard = threading.Lock()

    def lock_for(token: str) -> threading.Lock:
        with locks_guard:
            return token_locks.setdefault(token, threading.Lock())

    def model_answer(question: str) -> str | None:
        """One model call. On a model error, the fallback answer (or None)."""
        try:
            return (complete_fn(provider, model, system_prompt, question) or "").strip()
        except Exception:
            return load_fallback_answers(Path(article_path)).get(_normalize(question))

    def answer_ok(answer: str) -> bool:
        try:
            check_answer_fn(answer, article["text"])
        except Exception:  # RuleError, or rules.py missing: fail closed, send nothing
            return False
        return True

    @app.post("/ask")
    def ask(body: AskRequest):
        # Section 7.7 order. Each step returns before any later step runs.
        record = store.get(body.pass_token)
        if record is None:
            return JSONResponse(status_code=401, content={"error": "BAD_TOKEN"})

        with lock_for(body.pass_token):  # one question at a time per token
            record = store.get(body.pass_token)
            if record["used"] >= QUESTIONS_PER_PASS:
                return redirect  # no model call, nothing counted
            q = body.question.lower()
            if any(phrase in q for phrase in FULL_TEXT_PHRASES):
                return redirect  # no model call, nothing counted

            for _attempt in range(2):  # first try + one retry
                answer = model_answer(body.question)
                if answer is None:
                    return {"status": "no_answer", "reason": "model error"}
                if answer == NOT_IN_ARTICLE:
                    return {"status": "no_answer", "reason": "not in article"}
                if answer_ok(answer):
                    used = record["used"] + 1
                    store.update(body.pass_token, used=used)
                    return {"status": "answer", "answer": answer,
                            "used": used, "left": QUESTIONS_PER_PASS - used}
            return {"status": "no_answer", "reason": "answer not allowed"}

    return app


class AskRequest(BaseModel):
    pass_token: str
    question: str


def _install_paywall(app: FastAPI, price: float, pay_to: str, network, facilitator) -> None:
    """Protect POST /pass with the official x402 SDK FastAPI middleware."""
    from x402 import x402ResourceServer
    from x402.http import HTTPFacilitatorClient
    from x402.http.middleware.fastapi import payment_middleware
    from x402.http.types import PaymentOption, RouteConfig
    from x402.mechanisms.evm.exact import ExactEvmServerScheme

    routes = {
        "POST /pass": RouteConfig(
            accepts=PaymentOption(scheme="exact", pay_to=pay_to,
                                  price=_money(price), network=network.caip2),
            description=f"{QUESTIONS_PER_PASS}-question answer pass",
            mime_type="application/json",
        )
    }
    if facilitator is None:
        facilitator = HTTPFacilitatorClient({"url": network.facilitator_url})
    server = x402ResourceServer(facilitator)
    server.register(network.caip2, ExactEvmServerScheme())

    holder: dict = {}
    lock = asyncio.Lock()

    @app.middleware("http")
    async def x402_paywall(request: Request, call_next):
        if "mw" not in holder:  # built on first request: no network call at import
            async with lock:
                if "mw" not in holder:
                    holder["mw"] = await asyncio.to_thread(payment_middleware, routes, server)
        return await holder["mw"](request, call_next)


def _settlement_tx(response) -> str | None:
    header = response.headers.get("payment-response") or response.headers.get("x-payment-response")
    if not header:
        return None
    try:
        return json.loads(base64.b64decode(header)).get("transaction")
    except (ValueError, TypeError):
        return None


def _install_token_commit(app: FastAPI, store: PassStore, article_id: str,
                          price: float, pay_to: str) -> None:
    """Outer middleware: save a new pass token only if the paid request ended in 200.

    Added after the paywall, so it wraps it and sees the response after settlement.
    """

    @app.middleware("http")
    async def commit_pass_token(request: Request, call_next):
        response = await call_next(request)
        token = getattr(request.state, "new_pass_token", None)
        if token and response.status_code == 200:
            store.add(token, {
                "used": 0,
                "article_id": article_id,
                "price": price,
                "pay_to": pay_to,
                "tx": _settlement_tx(response),
                "created": time.time(),
            })
        return response


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> None:
    import uvicorn

    p = argparse.ArgumentParser(description="Agent A answer service")
    p.add_argument("--article", required=True, help="runs/<run_id>/P-2.json")
    p.add_argument("--price", required=True, type=float, help="pass price in USDC")
    p.add_argument("--pay-to", required=True, help="Agent A wallet address")
    p.add_argument("--provider", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--port", type=int, default=8001)
    args = p.parse_args(argv)

    app = create_app(args.article, args.price, args.pay_to, args.provider, args.model)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
