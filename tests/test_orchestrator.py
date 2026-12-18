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
    if "Pick the ONE question" in system:
        return user.splitlines()[-1]
    raise AssertionError(system)


def _call(name, **args):
    return (name, args)


# What each agent's model does in each phase (the phase is known from the tools it is offered).
SCRIPTS = {
    "search": [_call("search_articles", query="laptop", max_price=0.5), _call("get_preview", id="P-2"),
               _call("done_searching", summary="P-2 is a tested review")],
    "choose": [_call("choose_articles", ids=["P-2", "P-777", "P-1"], why="P-2 is the tested review")],
    "buy": [_call("propose_purchase", id="P-2", price=0.20), _call("done_buying", summary="bought P-2")],
    "publish": [_call("start_answer_service", id="P-2", price=0.10)],
    "b_pass": [_call("search_articles", query="laptop", max_price=0.3), _call("get_preview", id="R-1"),
               _call("propose_purchase", id="R-1", price=0.10)],
}


def phase_of(names: set) -> str:
    for done, phase in (("done_searching", "search"), ("choose_articles", "choose"), ("done_buying", "buy")):
        if done in names:
            return phase
    if "start_answer_service" in names:
        return "publish"
    if names == {"finish"}:
        return "finish"
    return "b_pass"


class FakeChat:
    """A scripted model: in each phase it calls the tools in SCRIPTS, one per reply."""

    def __init__(self):
        self.scripts = {k: list(v) for k, v in SCRIPTS.items()}
        self.seen: list = []          # (phase, messages) the model was sent

    def __call__(self, provider, model, system, messages, tools):
        from agent.providers import ModelReply, ToolCall
        phase = phase_of({t["name"] for t in tools})
        self.seen.append((phase, json.dumps([m.get("content") for m in messages], default=str)))
        turn = sum(1 for m in messages if m["role"] == "assistant")
        if phase == "finish":
            facts = messages[0]["content"].split("facts): ", 1)[1]
            plan = [("finish", {"summary": facts})]
        else:
            plan = self.scripts[phase]
        if turn >= len(plan):
            return ModelReply(text="done", tool_calls=[])
        name, args = plan[turn]
        return ModelReply(text=f"calling {name}", tool_calls=[ToolCall(id=f"c{turn}", name=name, args=args)])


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
                                    complete_fn=fake_model, chat_fn=FakeChat())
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


# ---------------------------------------------------------------- agent-driven phases

def _to_choose(o):
    o.http.post("/api/agents", json={"task": "best student laptop", "budget": 0.5})
    step(o, "/api/start-search")
    return step(o)


def test_the_model_decides_the_search(o):
    o.orc.chat.scripts["search"] = [_call("search_articles", query="student laptop", max_price=0.5),
                                    _call("done_searching", summary="one search was enough")]
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    s = step(o, "/api/start-search")
    log = [json.loads(line) for line in open(o.tmp / "runs" / "log.jsonl")]
    calls = [l["tool"] for l in log if l["run_id"] == o.orc.run_id and l["agent"] == "A"]
    assert calls.count("search_articles") == 1 and "get_preview" not in calls   # only what the model asked
    assert "decide" in calls and "one search was enough" in s["message"]
    q = [l for l in log if l["tool"] == "search_articles"][-1]["args"]["query"]
    assert q == "student laptop"


def test_model_cannot_buy_what_it_did_not_choose(o):
    o.orc.chat.scripts["buy"] = [_call("propose_purchase", id="P-3", price=0.40),
                                 _call("propose_purchase", id="P-2", price=0.20),
                                 _call("done_buying", summary="ok")]
    _to_choose(o)
    o.http.post("/api/next")
    approve_pending(o)
    o.orc.wait()
    s = o.http.get("/api/control").json()
    assert [b["id"] for b in s["bought"]] == ["P-2"] and [p[2] for p in o.world.payments] == [0.20]


def test_denied_purchase_is_not_retried_by_the_model(o):
    o.orc.chat.scripts["buy"] = [_call("propose_purchase", id="P-2", price=0.20),
                                 _call("propose_purchase", id="P-2", price=0.20),
                                 _call("done_buying", summary="refused")]
    _to_choose(o)
    o.http.post("/api/next")
    approve_pending(o, approve=False)
    o.orc.wait()
    s = o.http.get("/api/control").json()
    assert s["status"] == "error" and o.world.payments == [] and o.http.get("/api/control").json()["approvals"] == []


def test_agent_b_cannot_buy_an_article_in_the_pass_phase(o):
    o.orc.chat.scripts["b_pass"] = [_call("search_articles", query="laptop", max_price=0.3),
                                    _call("propose_purchase", id="P-2", price=0.20),
                                    _call("propose_purchase", id="R-1", price=0.10)]
    _to_choose(o)
    o.http.post("/api/next")
    approve_pending(o)
    o.orc.wait()
    for _ in range(3):
        s = step(o)
    assert s["phase"] == "B_PASS" and s["has_pass"]
    assert [p[1:3] for p in o.world.payments] == [(SITE_PAY_TO, 0.20), (A_ADDRESS, 0.10)]


def test_model_never_sees_article_text_or_pass_token(o):
    test_full_run_through_every_phase(o)
    sent = " ".join(m for _, m in o.orc.chat.seen)
    assert "<stored by Python" in sent
    assert o.world.articles["P-2"][:60] not in sent and o.orc._pass_token not in sent
    hidden = o.mod.Orchestrator._for_model({"status": "bought", "pass_token": "secret-token", "text": "abc"})
    assert "secret-token" not in json.dumps(hidden) and "abc" not in json.dumps(hidden)


def test_failed_phase_can_be_retried(o):
    o.orc.chat.scripts["search"] = []          # the model only talks: no search
    o.http.post("/api/agents", json={"task": "t", "budget": 0.5})
    s = step(o, "/api/start-search")
    assert s["status"] == "error" and s["phase"] == "SEARCH"
    o.orc.chat.scripts["search"] = list(SCRIPTS["search"])
    s = step(o)                                # Next on an error = Retry
    assert s["status"] == "paused" and s["phase"] == "SEARCH" and s["found"]


def test_agents_write_their_own_finish(o):
    test_full_run_through_every_phase(o)
    log = [json.loads(line) for line in open(o.tmp / "runs" / "log.jsonl")]
    fin = [l for l in log if l["tool"] == "finish" and l["run_id"] == o.orc.run_id]
    assert {l["agent"] for l in fin} == {"A", "B"} and all(l["result"].get("status") == "finished" for l in fin)



def test_service_refuses_to_start_while_an_old_one_holds_the_port(o, monkeypatch):
    monkeypatch.setattr(o.tools, "_fetch_offer", lambda: {"id": "R-1", "price": 0.10})
    started = []
    monkeypatch.setattr(o.tools.subprocess, "Popen", lambda *a, **k: started.append(a))
    run = o.tools._Run(role="A", state=None, run_id="r", provider="fake", model="m", network=None)
    with pytest.raises(o.tools._ToolError) as e:
        o.tools._spawn_service(run, ["python"], str(o.tmp))
    assert e.value.code == "SERVICE_PORT_BUSY" and started == []


def test_phase_done_step_is_allowed_after_the_call_cap(o):
    o.orc.chat.scripts["b_pass"] = ([_call("search_articles", query="laptop", max_price=0.3)]
                                    + [_call("get_preview", id="P-2")] * (o.mod.B_PASS_CALLS - 1)
                                    + [_call("propose_purchase", id="R-1", price=0.10)])
    _to_choose(o)
    o.http.post("/api/next")
    approve_pending(o)
    o.orc.wait()
    for _ in range(3):
        s = step(o)
    assert s["phase"] == "B_PASS" and s["status"] == "paused" and s["has_pass"]
