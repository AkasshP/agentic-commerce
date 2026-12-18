"""Orchestrator: phases, UI approvals, HTTP API (part 3). Owner: Akassh.

Reuses the offline fakes from tests/test_loop.py (site, A service, wallet, chain check).
"""

from __future__ import annotations

import json
import sys

import pytest
from eth_account import Account
from fastapi.testclient import TestClient

from test_loop import A_ADDRESS, B_ADDRESS, SITE_PAY_TO, _real_ask_human, env  # noqa: F401

EXTRA_MODULES = ["orchestrator", "agent.registry", "agent.wallets", "dashboard"]
SECRET_A, SECRET_B = Account.create().key.hex(), Account.create().key.hex()


def fake_model(provider, model, system, user):
    if "draft short briefs" in system:
        return json.dumps({"A": {"name": "Scout", "goal": "Buy laptop reviews", "search_queries": ["laptop"],
                                 "max_budget": 0.5},
                           "B": {"name": "Asker", "goal": "Get 3 laptop facts", "search_queries": ["laptop"],
                                 "max_budget": 0.3}})
    if "Pick which articles" in system:
        return '{"buy": ["P-2", "P-777", "P-1"], "why": "P-2 is the tested review"}'
    if "Pick the ONE question" in system:
        return user.splitlines()[-1]
    raise AssertionError(system)


@pytest.fixture
def o(env, monkeypatch):
    for name in EXTRA_MODULES:
        sys.modules.pop(name, None)
    import agent
    agent.__dict__.pop("registry", None)
    agent.__dict__.pop("wallets", None)
    monkeypatch.setenv("APPROVAL_MODE", "ui")
    monkeypatch.setenv("RAG_MODE", "single")              # RAG path has its own tests below
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)   # never a real embedding call in tests
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("AGENT_A_PRIVATE_KEY", SECRET_A)
    monkeypatch.setenv("AGENT_B_PRIVATE_KEY", SECRET_B)
    monkeypatch.setattr(env.tools.rules, "ask_human", _real_ask_human)
    from agent import approvals, wallets
    pool = iter([{"address": A_ADDRESS, "key_env": "AGENT_A_PRIVATE_KEY"},
                 {"address": B_ADDRESS, "key_env": "AGENT_B_PRIVATE_KEY"}])
    monkeypatch.setattr(wallets, "assign", lambda name, protect=(): next(pool))
    import dashboard
    monkeypatch.setattr(dashboard, "usdc_balance", lambda addr: 1.0)
    import orchestrator
    book = approvals.Book()
    monkeypatch.setattr(approvals, "BOOK", book)                 # the one tools.py waits on
    orc = orchestrator.Orchestrator(book=book, settings={"A": ("fake", "a"), "B": ("fake", "b")},
                                    complete_fn=fake_model)
    monkeypatch.setattr(orchestrator, "ORCH", orc)
    env.orc, env.http, env.mod = orc, TestClient(orchestrator.app), orchestrator
    responses = []
    real_request = env.http.request

    def recording(method, url, *a, **k):
        r = real_request(method, url, *a, **k)
        responses.append(r.text)
        return r
    env.http.request = recording
    env.responses = responses
    yield env
    orc._end_runs()
    for name in EXTRA_MODULES:
        sys.modules.pop(name, None)


def step(env, path="/api/next"):
    r = env.http.post(path)
    assert r.status_code == 200, r.text
    env.orc.wait()
    return env.http.get("/api/control").json()


def approve_pending(env, approve=True):
    import time
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        cards = env.http.get("/api/control").json()["approvals"]
        if cards:
            r = env.http.post(f"/approvals/{cards[0]['id']}", json={"approve": approve})
            assert r.status_code == 200, r.text
            return cards[0]
        time.sleep(0.02)
    raise AssertionError("no approval card")


def test_full_run_through_every_phase(o):
    s = o.http.post("/api/agents", json={"task": "best student laptop", "budget": 0.5}).json()
    assert s["phase"] == "CREATED" and s["status"] == "paused"
    assert s["record"]["agents"]["A"]["name"] == "Scout" and s["record"]["agents"]["B"]["balance"] == 1.0

    s = step(o, "/api/start-search")
    assert s["phase"] == "SEARCH" and s["step"] == 1 and {i["id"] for i in s["found"]} >= {"P-2"}
    s = step(o)
    assert s["phase"] == "CHOOSE" and [c["id"] for c in s["chosen"]] == ["P-2"]   # P-777 and P-1 dropped

    o.http.post("/api/next")
    card = approve_pending(o)
    assert (card["item"], card["price"], card["pay_to"], card["wallet"]) == ("P-2", 0.20, SITE_PAY_TO, A_ADDRESS)
    o.orc.wait()
    s = o.http.get("/api/control").json()
    assert s["phase"] == "PAY" and s["step"] == 2 and s["bought"][0]["ok"]

    s = step(o)
    assert s["phase"] == "INDEX"
    s = step(o)
    assert s["phase"] == "PUBLISH" and s["offer"]["pay_to"] == A_ADDRESS and s["step"] == 3
    s = step(o)
    assert s["phase"] == "B_PASS" and s["has_pass"] and s["step"] == 4
    s = step(o)
    assert s["phase"] == "QUESTIONS" and s["step"] == 5

    statuses = [o.http.post("/api/ask", json={"question": q}).json()["status"]
                for q in ["Best laptop?", "Battery?", "Weight?", "Price?"]]
    assert statuses == ["answer", "answer", "answer", "redirect"]
    assert len(o.world.questions) == 3

    s = step(o)
    assert s["phase"] == "REPORT" and s["report"]["sentence"].startswith("Trade between two agents")
    s = step(o)
    assert s["phase"] == "DONE" and s["status"] == "done"
    assert [p[1:3] for p in o.world.payments] == [(SITE_PAY_TO, 0.20), (A_ADDRESS, 0.10)]


def test_no_key_in_any_api_response(o):
    test_full_run_through_every_phase(o)
    o.http.get("/api/report"), o.http.get("/api/state"), o.http.get("/api/runs")
    everything = "\n".join(o.responses)
    assert len(o.responses) > 20
    for secret in (SECRET_A, SECRET_B, SECRET_A[2:], SECRET_B[2:]):
        assert secret not in everything
    assert "PRIVATE_KEY" not in everything and "key_env" not in everything
    for i, text in enumerate(o.responses):
        assert "tok-1" not in text, (i, text[max(0, text.find("tok-1") - 300):text.find("tok-1") + 50])
    assert '"pass_token":"' not in everything.replace('"pass_token":"<hidden>"', "")


def test_deny_in_ui_means_no_payment(o):
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    step(o, "/api/start-search"), step(o)
    o.http.post("/api/next")
    approve_pending(o, approve=False)
    o.orc.wait()
    s = o.http.get("/api/control").json()
    assert s["status"] == "error" and "APPROVAL_DENIED" in s["message"]
    assert o.world.payments == []


def test_next_cannot_skip_a_pending_approval(o):
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    step(o, "/api/start-search"), step(o)
    o.http.post("/api/next")
    card = None
    import time
    for _ in range(250):
        cards = o.http.get("/api/control").json()["approvals"]
        if cards:
            card = cards[0]
            break
        time.sleep(0.02)
    assert card and o.http.post("/api/next").status_code == 409
    assert o.http.post("/api/ask", json={"question": "x"}).status_code == 409
    assert o.http.post("/approvals/not-a-card", json={"approve": True}).status_code == 409
    assert o.world.payments == []
    o.http.post(f"/approvals/{card['id']}", json={"approve": False})
    o.orc.wait()


def test_start_search_only_from_created_and_budget_checked(o):
    assert o.http.post("/api/agents", json={"task": "t", "budget": 0.9}).status_code == 409
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    step(o, "/api/start-search")
    assert o.http.post("/api/start-search").status_code == 409


def test_page_has_the_controls(o):
    html = o.http.get("/").text
    for needle in ('id="bCreate"', 'id="bSearch"', 'id="bNext"', 'id="bReport"', 'id="bAsk"', "/approvals/",
                   'id="budget"', 'id="task"', "Approve", "Deny"):
        assert needle in html


# ---------------------------------------------------------------- RAG publish path (part 5)

def fake_embed(texts, input_type):
    keys = ["battery", "weigh", "laptop", "price"]
    return [[float(k in t.lower()) + 0.01 for k in keys] for t in texts]


def test_rag_index_and_publish(o, monkeypatch):
    monkeypatch.setenv("RAG_MODE", "local")
    o.orc.embed = fake_embed
    spawned = []

    def fake_spawn(run, cmd, run_dir, cwd=None):
        spawned.append(cmd)
        return {"status": "started", "offer": {**o.world.offer, "article_ids": ["P-2"]}}

    monkeypatch.setattr(o.tools, "_spawn_service", fake_spawn)
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    step(o, "/api/start-search"), step(o)
    o.http.post("/api/next")
    approve_pending(o)
    o.orc.wait()
    s = step(o)
    assert s["phase"] == "INDEX" and s["indexed"]["mode"] == "rag" and s["indexed"]["articles"] == ["P-2"]
    store = json.load(open(o.tmp / "runs" / o.orc.run_id / "rag_store.json"))
    assert store["index"]["sections"] and "recommended" not in store
    s = step(o)
    assert s["phase"] == "PUBLISH" and s["offer"]["article_ids"] == ["P-2"]
    cmd = spawned[0]
    assert cmd[1:3] == ["-m", "rag.service"] and cmd[cmd.index("--pay-to") + 1] == A_ADDRESS
    log = [json.loads(line) for line in open(o.tmp / "runs" / "log.jsonl")]
    pub = [l for l in log if l["tool"] == "start_answer_service"][-1]
    assert pub["args"]["mode"] == "rag" and pub["result"]["status"] == "started"


def test_rag_publish_refuses_articles_not_bought(o, monkeypatch):
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    step(o, "/api/start-search")
    st = o.orc._state("A")
    r = o.tools.start_rag_service(st, ["P-2"], 0.10, str(o.tmp / "store.json"))
    assert r["error"] == "ANSWER_NOT_ALLOWED"            # searched and previewed, never paid


def test_embedding_failure_falls_back_to_single_service(o, monkeypatch):
    monkeypatch.setenv("RAG_MODE", "local")

    def broken(texts, input_type):
        raise RuntimeError("embedding service down")
    o.orc.embed = broken
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    step(o, "/api/start-search"), step(o)
    o.http.post("/api/next")
    approve_pending(o)
    o.orc.wait()
    s = step(o)
    assert s["indexed"]["mode"] == "single" and "indexing failed" in s["rag_note"]
    s = step(o)
    assert s["phase"] == "PUBLISH" and s["offer"]["id"] == "R-1"


# ---------------------------------------------------------------- recommended questions + formal answers (part 6)

def _to_questions(o):
    o.world.previews["P-2"]["sample_questions"] = ["Best laptop for students?", "Battery life of Laptop X?",
                                                    "Weight of Laptop X?"]
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    step(o, "/api/start-search"), step(o)
    o.http.post("/api/next")
    approve_pending(o)
    o.orc.wait()
    for _ in range(4):
        s = step(o)
    assert s["phase"] == "QUESTIONS"
    return s


def test_recommended_questions_shown_after_the_pass(o):
    s = _to_questions(o)
    assert s["recommended"] == ["Best laptop for students?", "Battery life of Laptop X?", "Weight of Laptop X?"]


def test_agent_b_can_choose_a_recommended_question(o):
    s = _to_questions(o)
    entry = o.http.post("/api/ask", json={"auto": True}).json()
    assert entry["auto"] and entry["question"] in s["recommended"] and entry["status"] == "answer"
    assert entry["used"] == 1 and entry["left"] == 2


def test_redirect_card_names_the_article_and_price(o):
    _to_questions(o)
    for q in ["a?", "b?", "c?"]:
        o.http.post("/api/ask", json={"question": q})
    card = o.http.post("/api/ask", json={"question": "d?"}).json()
    assert card["status"] == "redirect" and card["article_id"] == "P-2" and card["price"] == 0.20
    assert len(o.world.questions) == 3 and len(o.world.payments) == 2       # no model call, no charge


# ---------------------------------------------------------------- report (part 7)

def test_report_has_names_wallets_qa_redirects_pnl_and_sentence(o):
    _to_questions(o)
    for q in ["Best laptop?", "Battery?", "Weight?", "Price?"]:
        o.http.post("/api/ask", json={"question": q})
    s = step(o)
    assert s["phase"] == "REPORT"
    r = o.http.get("/api/report").json()
    assert r["agents"]["A"] == {"name": "Scout", "address": A_ADDRESS, "provider": "fake", "model": "a"}
    assert r["agents"]["B"]["name"] == "Asker" and r["agents"]["B"]["address"] == B_ADDRESS
    assert [q["status"] for q in r["qa"]] == ["answer", "answer", "answer", "redirect"]
    assert r["answers"] == 3 and r["redirects"] == 1 and r["qa"][3]["article_id"] == "P-2"
    assert r["pnl"]["A"] == {"spent": 0.2, "earned": 0.1, "net": -0.1}
    assert r["pnl"]["B"] == {"spent": 0.1, "earned": 0.0, "net": -0.1}
    assert all(x["verified"] for x in r["receipts"]) and len(r["receipts"]) == 2
    assert r["sentence"] == "Trade between two agents built by this team, on Base Sepolia testnet. Not a real market."
    assert "tok-1" not in json.dumps(r) and "text" not in r


def test_report_route_waits_for_the_report_phase(o):
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    assert o.http.get("/api/report").status_code == 409
