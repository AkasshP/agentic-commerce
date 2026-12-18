"""Live dashboard for a demo run. Owner: Akassh.

    python dashboard.py            # then open http://localhost:8090

Reads only runs/log.jsonl (what main.py and the agents log) and public USDC balances from the
chain. It never loads a private key and never moves money. Open it before or during
`python main.py demo`; it refreshes every 2 seconds.

Starting balances are worked out from the run's own receipts (now - earned + spent), so they are
right even if the page was opened after the run began.
"""

from __future__ import annotations

import os
import time

import httpx
from dotenv import dotenv_values
from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse

import config
from report import read_log

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "dashboard", "index.html")
PORT = 8090
BALANCE_TTL = 4.0          # seconds a balance read is reused

app = FastAPI(title="Agentic Commerce dashboard")
_cache: dict[str, tuple[float, float | None]] = {}


def usdc_balance(address: str) -> float | None:
    """Public balanceOf call on the network's USDC contract. None if the chain can't be reached."""
    hit = _cache.get(address.lower())
    if hit and time.time() - hit[0] < BALANCE_TTL:
        return hit[1]
    net = config.load_network()
    data = "0x70a08231" + address[2:].lower().rjust(64, "0")
    try:
        r = httpx.post(net.rpc_url, timeout=6.0, json={
            "jsonrpc": "2.0", "id": 1, "method": "eth_call",
            "params": [{"to": net.usdc_address, "data": data}, "latest"]})
        value = int(r.json()["result"], 16) / 10 ** net.usdc_decimals
    except (httpx.HTTPError, KeyError, ValueError, TypeError):
        value = None
    _cache[address.lower()] = (time.time(), value)
    return value


def site_address() -> str | None:
    """SITE_PAY_TO is a public address; read only that key."""
    value = os.getenv("SITE_PAY_TO") or dotenv_values(os.path.join(HERE, ".env")).get("SITE_PAY_TO")
    return (value or "").strip() or None


def run_ids() -> list[str]:
    seen: list[str] = []
    for line in read_log():
        if line["run_id"] not in seen:
            seen.append(line["run_id"])
    return seen[::-1]          # newest first


HIDDEN_FIELDS = {"pass_token"}   # bearer tokens stay in the log, never in an API response


def _scrub(value):
    if isinstance(value, dict):
        return {k: ("<hidden>" if k in HIDDEN_FIELDS else _scrub(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


def build_state(run_id: str) -> dict:
    lines = [_scrub(line) for line in read_log(run_id)]
    agents: dict[str, dict] = {}
    for line in lines:
        if line["tool"] == "agent_start":
            agents[line["agent"]] = {**line["args"], "address": line["result"].get("address"),
                                     "status": "running"}
        elif line["tool"] == "agent_end" and line["agent"] in agents:
            agents[line["agent"]]["status"] = line["result"].get("status") or "done"

    wallets = {role: info["address"] for role, info in agents.items() if info.get("address")}
    if site_address():
        wallets["site"] = site_address()

    flows = {name: {"spent": 0.0, "earned": 0.0} for name in wallets}
    by_addr = {addr.lower(): name for name, addr in wallets.items()}
    receipts = []
    for line in lines:
        rc = line["result"].get("receipt")
        if not rc:
            continue
        receipts.append({"agent": line["agent"], "item": line["args"].get("id"), **rc,
                         "ok": "error" not in line["result"]})
        payer, payee = by_addr.get(rc["payer"].lower()), by_addr.get(rc["pay_to"].lower())
        if payer:
            flows[payer]["spent"] += rc["amount"]
        if payee:
            flows[payee]["earned"] += rc["amount"]

    balances = {}
    for name, addr in wallets.items():
        now = usdc_balance(addr)
        f = flows[name]
        start = None if now is None else round(now - f["earned"] + f["spent"], 6)
        balances[name] = {"address": addr, "now": now, "start": start,
                          "spent": round(f["spent"], 6), "earned": round(f["earned"], 6)}

    net = config.load_network()
    return {"run_id": run_id, "network": net.name, "explorer": net.explorer,
            "agents": agents, "balances": balances, "receipts": receipts, "events": lines,
            "finished": bool(agents) and all(a["status"] != "running" for a in agents.values())}


@app.get("/")
def page():
    return FileResponse(PAGE)


@app.get("/api/runs")
def api_runs():
    return run_ids()


@app.get("/api/state")
def api_state(run: str | None = None):
    ids = run_ids()
    run = run or (ids[0] if ids else None)
    if run is None:
        return JSONResponse({"run_id": None, "runs": []})
    return {**build_state(run), "runs": ids}


if __name__ == "__main__":
    import uvicorn
    print(f"Dashboard: http://localhost:{PORT}")
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
