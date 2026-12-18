"""Agent tools (ARCHITECTURE.md section 7.8). Owner: Akassh.

The model reaches money only through propose_purchase and start_answer_service, and every
tool call is checked by rules.py (Aruna) first. dispatch() always returns a JSON-able dict;
failures come back as {"error": CODE, "detail": "..."} so the model can choose again.

Before dispatching, the loop registers the run:
    start_run(role, state, run_id, provider, model)
and calls end_run(state) when done. main.py calls stop_answer_service() on exit.

Error codes beyond section 7.2 (not rule errors): HTTP_ERROR (site/service unreachable),
BAD_ARGS, UNKNOWN_TOOL, NO_RUN, SERVICE_ERROR.
"""

from __future__ import annotations

import dataclasses
import json
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field

import httpx

import chain_check
import config
import rules
import wallet as wallet_mod
from agent import approvals
from logkit import log_event

TOOLS_A = ["search_articles", "get_preview", "propose_purchase", "start_answer_service", "finish"]
TOOLS_B = ["search_articles", "get_preview", "propose_purchase", "ask", "finish"]

HTTP_TIMEOUT = 10.0
ASK_TIMEOUT = 150.0      # an answer is retrieval + up to two model calls on the seller's side
SERVICE_START_TIMEOUT = 15.0
SERVICE_SCRIPT = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agent_a_service.py")

_SCHEMAS = {
    "search_articles": {
        "name": "search_articles",
        "description": "Search paid articles (and answer passes, if a seller offers one). "
                       "Only items returned here in this run can be bought.",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "Words to search for"},
            "max_price": {"type": "number", "description": "Highest price in USDC"}},
            "required": ["query", "max_price"]},
    },
    "get_preview": {
        "name": "get_preview",
        "description": "Free preview of an item: summary, product names, price, whether answers may be sold.",
        "parameters": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
    },
    "propose_purchase": {
        "name": "propose_purchase",
        "description": "Ask to buy an item at its listed price. Python checks budget and rules, may ask a human, "
                       "then pays. Returns the article text or a pass token.",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "string"}, "price": {"type": "number", "description": "Price in USDC"}},
            "required": ["id", "price"]},
    },
    "start_answer_service": {
        "name": "start_answer_service",
        "description": "Sell 3-question answer passes about an article you bought this run (answers must be allowed). "
                       "Pass price between 0.01 and 0.15 USDC.",
        "parameters": {"type": "object", "properties": {
            "id": {"type": "string", "description": "Article id you bought"},
            "price": {"type": "number", "description": "Pass price in USDC"}},
            "required": ["id", "price"]},
    },
    "ask": {
        "name": "ask",
        "description": "Ask one question with your pass token. Returns an answer, no_answer, or a redirect "
                       "to the original article.",
        "parameters": {"type": "object", "properties": {
            "pass_token": {"type": "string"}, "question": {"type": "string"}},
            "required": ["pass_token", "question"]},
    },
    "finish": {
        "name": "finish",
        "description": "End the task: say what you bought, what it cost, and the answer. Do not paste article text.",
        "parameters": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]},
    },
}


def _role_tools(role: str) -> list[str]:
    if role == "A":
        return TOOLS_A
    if role == "B":
        return TOOLS_B
    raise ValueError(f"unknown role: {role!r}")


def schemas(role: str) -> list:
    return [_SCHEMAS[name] for name in _role_tools(role)]


# ---------------------------------------------------------------- run context

@dataclass
class _Purchase:
    receipt: object          # wallet.Receipt
    payer: str               # values WE approved, used again by finish()
    pay_to: str
    amount: float


@dataclass
class _Run:
    role: str
    state: object            # rules.RunState
    run_id: str
    provider: str
    model: str
    network: object          # config.Network
    wallet: object = None    # created on first purchase; never shown to the model
    key_env: str = ""        # NAME of the env var holding this agent's key (wallet pool)
    previews: dict = field(default_factory=dict)
    articles: dict = field(default_factory=dict)
    purchases: list = field(default_factory=list)
    offer: dict | None = None


_runs: dict[int, _Run] = {}
service_process: subprocess.Popen | None = None


def start_run(role: str, state, run_id: str, provider: str, model: str, key_env: str | None = None) -> None:
    """key_env: env var NAME of the agent's pool wallet (agent/wallets.py); default AGENT_<role>_PRIVATE_KEY."""
    _role_tools(role)
    state.spent_total = max(state.spent_total, _load_spent_total(role))
    _runs[id(state)] = _Run(role, state, run_id, provider, model, config.load_network(),
                            key_env=key_env or f"AGENT_{role}_PRIVATE_KEY")


def end_run(state) -> None:
    _runs.pop(id(state), None)


def bought_articles(state) -> dict:
    """{id: {"id","title","text"}} bought and checked in this run. For the orchestrator only:
    article text must never go to the UI, an API response or the log."""
    run = _runs.get(id(state))
    return {k: dict(v) for k, v in run.articles.items()} if run else {}


def previews_seen(state) -> dict:
    run = _runs.get(id(state))
    return dict(run.previews) if run else {}


def _spent_file(role: str) -> str:
    return os.path.join(config.RUNS_DIR, f"spent_{role}.json")


def _load_spent_total(role: str) -> float:
    try:
        with open(_spent_file(role), encoding="utf-8") as f:
            return float(json.load(f).get("spent_total", 0.0))
    except (OSError, ValueError):
        return 0.0


def _save_spent_total(role: str, total: float) -> None:
    os.makedirs(config.RUNS_DIR, exist_ok=True)
    with open(_spent_file(role), "w", encoding="utf-8") as f:
        json.dump({"spent_total": round(total, 6)}, f)


# ---------------------------------------------------------------- dispatch

class _ToolError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(code)
        self.code, self.detail = code, detail


def dispatch(role: str, state, name: str, args: dict) -> dict:
    run = _runs.get(id(state))
    run_id = run.run_id if run else ""
    args = dict(args or {})
    tx = None
    try:
        if run is None:
            raise _ToolError("NO_RUN", "start_run() was not called for this state")
        rules.count_tool_call(state)
        if name not in _role_tools(role):
            raise _ToolError("UNKNOWN_TOOL", f"{name} is not a tool for agent {role}")
        result = _HANDLERS[name](run, args)
        tx = result.get("tx")
    except rules.RuleError as e:
        result = {"error": e.code, "detail": getattr(e, "detail", "") or str(e)}
    except _ToolError as e:
        result = {"error": e.code, "detail": e.detail}
    except httpx.HTTPError as e:
        result = {"error": "HTTP_ERROR", "detail": f"{type(e).__name__}: {e}"}
    log_event(run_id, role, name, args, _for_log(run, result, tx), tx)
    return result


def _for_log(run: _Run | None, result: dict, tx: str | None) -> dict:
    """Keep article text out of the log (only its length); add the full receipt for report.py."""
    logged = dict(result)
    if isinstance(logged.get("text"), str):
        logged["text"] = f"<{len(logged['text'])} chars>"
    if tx and run is not None:
        for p in run.purchases:
            if p.receipt.tx_hash == tx:
                logged["receipt"] = dataclasses.asdict(p.receipt)
    return logged


# Names small models use instead of ours ("purchase": "R-1"); only for ids and queries, never prices.
_ALIASES = {"id": ("item_id", "article_id", "purchase", "item"), "query": ("q", "search", "keywords")}


def _arg(args: dict, key: str, kind=str):
    if key not in args:
        alias = next((a for a in _ALIASES.get(key, ()) if a in args), None)
        if alias is None:
            raise _ToolError("BAD_ARGS", f"missing argument: {key}")
        args[key] = args[alias]
    try:
        return kind(args[key])
    except (TypeError, ValueError):
        raise _ToolError("BAD_ARGS", f"bad value for {key}: {args[key]!r}") from None


def _get(url: str, **params) -> httpx.Response:
    return httpx.get(url, params=params or None, timeout=HTTP_TIMEOUT)


# ---------------------------------------------------------------- tools

def _on_network(run: _Run, item: dict) -> bool:
    return item.get("network") in (run.network.caip2, run.network.name)


def _search_articles(run: _Run, args: dict) -> dict:
    query = _arg(args, "query")
    max_price = _arg(args, "max_price", float)
    st = run.state
    cap = min(max_price, st.task_budget - st.spent, config.BUDGET_TOTAL - st.spent_total)

    r = _get(f"{config.SITE_URL}/catalog", q=query, max_price=max_price)
    r.raise_for_status()
    found = [{**item, "site": config.SITE_URL} for item in r.json()]

    if run.role == "B":  # A does not buy passes to its own service
        offer = _fetch_offer()
        if offer is not None:
            found.append({**offer, "site": config.SERVICE_URL})

    items, dropped = [], 0
    for item in found:
        if float(item.get("price", 0)) > cap or not _on_network(run, item):
            dropped += 1
            continue
        st.seen[item["id"]] = item
        items.append({k: v for k, v in item.items() if k != "site"})
    return {"items": items, "dropped": dropped, "budget_left": round(cap if cap > 0 else 0.0, 6)}


def _fetch_offer() -> dict | None:
    try:
        r = _get(f"{config.SERVICE_URL}/offer")
        return r.json() if r.status_code == 200 else None
    except httpx.HTTPError:
        return None


def _is_pass(run: _Run, item_id: str) -> bool:
    entry = run.state.seen.get(item_id) or {}
    return entry.get("kind") == "pass"


def _preview(run: _Run, item_id: str) -> dict:
    if _is_pass(run, item_id):
        offer = _fetch_offer()
        if offer is None or offer.get("id") != item_id:
            raise _ToolError("UNKNOWN_ARTICLE", f"no pass offer {item_id}")
        return offer
    r = _get(f"{config.SITE_URL}/preview/{item_id}")
    if r.status_code == 404:
        raise rules.RuleError("UNKNOWN_ARTICLE", f"no article {item_id}")
    r.raise_for_status()
    return r.json()


def _get_preview(run: _Run, args: dict) -> dict:
    item_id = _arg(args, "id")
    preview = _preview(run, item_id)
    run.previews[item_id] = preview
    return preview


def _propose_purchase(run: _Run, args: dict) -> dict:
    item_id = _arg(args, "id")
    price = _arg(args, "price", float)
    st = run.state

    entry = rules.check_purchase(st, item_id, price)
    is_pass = entry.get("kind") == "pass"
    pay_to = entry["pay_to"]
    if run.wallet is None:
        run.wallet = wallet_mod.Wallet(run.key_env)   # creating it signs nothing
    if rules.needs_approval(price) and not _human_approves(run, entry, item_id, price):
        raise rules.RuleError("APPROVAL_DENIED", f"human said no to {item_id} at {price}")

    if is_pass:
        url, method = f"{config.SERVICE_URL}/pass", "POST"
    else:
        url, method = f"{config.SITE_URL}/articles/{item_id}", "GET"

    # wallet.buy runs rules.check_402 with the APPROVED price and pay-to: a changed 402 fails.
    body, receipt = run.wallet.buy(url, price, pay_to, method=method)

    chain_check.verify(receipt, run.wallet.address, pay_to, price)
    st.spent += price
    st.spent_total += price
    st.receipts.append(receipt)
    run.purchases.append(_Purchase(receipt, run.wallet.address, pay_to, price))
    _save_spent_total(run.role, st.spent_total)
    paid = {"price": price, "tx": receipt.tx_hash}

    if is_pass:
        return {"status": "bought", "id": item_id, "pass_token": body["pass_token"],
                "questions_per_pass": entry.get("questions_per_pass", config.QUESTIONS_PER_PASS), **paid}

    preview = run.previews.get(item_id) or _preview(run, item_id)
    run.previews[item_id] = preview
    text = body.get("text", "")
    try:
        rules.check_article(text, preview)
    except rules.RuleError as e:
        rules.record_loss(st, entry.get("site", config.SITE_URL), price)
        return {"error": e.code, "detail": getattr(e, "detail", "") or str(e), **paid}
    run.articles[item_id] = {"id": item_id, "title": body.get("title", ""), "text": text}
    return {"status": "bought", "id": item_id, "title": body.get("title", ""), "text": text, **paid}


def _human_approves(run: _Run, entry: dict, item_id: str, price: float) -> bool:
    """rules.ask_human decides. In UI mode its answer comes from an approval card (agent/approvals.py),
    which only POST /approvals/{id} can settle. Nothing an agent sends can approve."""
    if approvals.mode() != "ui":
        return rules.ask_human(item_id, price)
    title = (run.previews.get(item_id) or {}).get("title") or entry.get("title", "")
    card = {"run_id": run.run_id, "agent": run.role, "item": item_id, "title": title, "price": price,
            "pay_to": entry["pay_to"], "network": entry.get("network") or run.network.caip2,
            "wallet": run.wallet.address}
    approved = approvals.BOOK.request(card)
    return rules.ask_human(item_id, price, input_fn=lambda _prompt: "y" if approved else "n")


def _start_answer_service(run: _Run, args: dict) -> dict:
    global service_process
    item_id = _arg(args, "id")
    price = _arg(args, "price", float)

    preview = run.previews.get(item_id) or _preview(run, item_id)
    run.previews[item_id] = preview
    rules.check_service_start(run.state, item_id, price, preview)
    article = run.articles.get(item_id)
    if article is None:
        raise rules.RuleError("ANSWER_NOT_ALLOWED", f"{item_id} was not bought and checked in this run")
    if service_process is not None and service_process.poll() is None:
        raise _ToolError("SERVICE_ERROR", "answer service is already running")
    if not os.path.exists(SERVICE_SCRIPT):
        raise _ToolError("SERVICE_ERROR", "agent_a_service.py not found")

    run_dir = os.path.join(config.RUNS_DIR, run.run_id)
    os.makedirs(run_dir, exist_ok=True)
    article_path = os.path.join(run_dir, f"{item_id}.json")
    with open(article_path, "w", encoding="utf-8") as f:
        json.dump(article, f)

    port = config.SERVICE_URL.rsplit(":", 1)[-1].strip("/")
    cmd = [sys.executable, SERVICE_SCRIPT, "--article", article_path, "--price", str(price),
           "--pay-to", run.wallet.address, "--provider", run.provider, "--model", run.model,
           "--port", port]
    return _spawn_service(run, cmd, run_dir)


def _spawn_service(run: _Run, cmd: list, run_dir: str, cwd: str | None = None) -> dict:
    global service_process
    stop_answer_service()
    old = _fetch_offer()
    if old is not None:   # something else (an earlier run's service) still holds the port
        raise _ToolError("SERVICE_PORT_BUSY", f"another answer service is already running at {config.SERVICE_URL} "
                         f"(offer {old.get('id')} at {old.get('price')} USDC); stop it and try again")
    log = open(os.path.join(run_dir, "service.log"), "ab")
    service_process = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT, cwd=cwd)
    log.close()

    deadline = time.monotonic() + SERVICE_START_TIMEOUT
    while time.monotonic() < deadline:
        if service_process.poll() is not None:
            code = service_process.returncode
            service_process = None
            raise _ToolError("SERVICE_ERROR", f"answer service exited with code {code}; see {run_dir}/service.log")
        offer = _fetch_offer()
        if offer is not None:
            run.offer = offer
            return {"status": "started", "offer": offer}
        time.sleep(0.3)
    stop_answer_service()
    raise _ToolError("SERVICE_ERROR", "answer service did not start in time")


ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def start_rag_service(state, ids: list, price: float, store_path: str) -> dict:
    """Publish one answer pass over several bought articles (rag/service.py). Called by the
    orchestrator, not a model tool: same checks as start_answer_service for EVERY article
    (verified receipt, answers allowed, pass price range), counted and logged like a tool call."""
    run = _runs.get(id(state))
    args = {"ids": list(ids), "price": price, "mode": "rag"}
    try:
        if run is None:
            raise _ToolError("NO_RUN", "start_run() was not called for this state")
        rules.count_tool_call(state)
        if run.role != "A":
            raise _ToolError("UNKNOWN_TOOL", "only Agent A sells answers")
        if not ids:
            raise rules.RuleError("ANSWER_NOT_ALLOWED", "no articles to sell answers about")
        for item_id in ids:
            preview = run.previews.get(item_id) or _preview(run, item_id)
            run.previews[item_id] = preview
            rules.check_service_start(state, item_id, price, preview)
            if item_id not in run.articles:
                raise rules.RuleError("ANSWER_NOT_ALLOWED", f"{item_id} was not bought and checked in this run")
        if service_process is not None and service_process.poll() is None:
            raise _ToolError("SERVICE_ERROR", "answer service is already running")
        run_dir = os.path.join(config.RUNS_DIR, run.run_id)
        os.makedirs(run_dir, exist_ok=True)
        port = config.SERVICE_URL.rsplit(":", 1)[-1].strip("/")
        cmd = [sys.executable, "-m", "rag.service", "--store-path", os.path.abspath(store_path),
               "--price", str(price), "--pay-to", run.wallet.address, "--provider", run.provider,
               "--model", run.model, "--port", port]
        result = _spawn_service(run, cmd, os.path.abspath(run_dir), cwd=ROOT_DIR)
    except rules.RuleError as e:
        result = {"error": e.code, "detail": getattr(e, "detail", "") or str(e)}
    except _ToolError as e:
        result = {"error": e.code, "detail": e.detail}
    except httpx.HTTPError as e:
        result = {"error": "HTTP_ERROR", "detail": f"{type(e).__name__}: {e}"}
    log_event(run.run_id if run else "", run.role if run else "A", "start_answer_service", args, result)
    return result


def stop_answer_service() -> None:
    global service_process
    proc, service_process = service_process, None
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def _ask(run: _Run, args: dict) -> dict:
    token = _arg(args, "pass_token")
    question = _arg(args, "question")
    r = httpx.post(f"{config.SERVICE_URL}/ask", json={"pass_token": token, "question": question},
                   timeout=ASK_TIMEOUT)
    if r.status_code == 401:
        raise rules.RuleError("BAD_TOKEN", "pass token not accepted")
    r.raise_for_status()
    return r.json()


_TX_RE = re.compile(r"0x[0-9a-fA-F]{64}")
_USDC_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:test\s+)?USDC", re.IGNORECASE)


def _finish(run: _Run, args: dict) -> dict:
    summary = _arg(args, "summary")
    st = run.state

    for p in run.purchases:
        chain_check.verify(p.receipt, p.payer, p.pay_to, p.amount)

    known_tx = {p.receipt.tx_hash.lower() for p in run.purchases}
    for tx in _TX_RE.findall(summary):
        if tx.lower() not in known_tx:
            raise rules.RuleError("NOT_PAID", f"summary mentions {tx}, which is not one of this run's receipts")

    allowed = {0.0, round(st.spent, 6)} | {round(p.amount, 6) for p in run.purchases}
    allowed |= {round(float(e.get("price", 0)), 6) for e in st.seen.values()}
    if run.offer:
        allowed.add(round(float(run.offer.get("price", 0)), 6))
    for amount in _USDC_RE.findall(summary):
        if round(float(amount), 6) not in allowed:
            raise rules.RuleError("NOT_PAID", f"summary claims {amount} USDC, which matches no receipt or price "
                                              f"seen this run")

    receipts = [dataclasses.asdict(p.receipt) for p in run.purchases]
    return {"status": "finished", "summary": summary, "spent": round(st.spent, 6), "receipts": receipts}


_HANDLERS = {
    "search_articles": _search_articles,
    "get_preview": _get_preview,
    "propose_purchase": _propose_purchase,
    "start_answer_service": _start_answer_service,
    "ask": _ask,
    "finish": _finish,
}
