"""Offline tests for the agent loop (AK-3). Owner: Akassh.

Fakes for config, rules, wallet, chain_check (Aruna) and the paywall site / A service (Ramya) live
only in this file, built from the interfaces in ARCHITECTURE.md section 7. They are installed per
test with monkeypatch, so other test files still import the real modules.
"""

from __future__ import annotations

import json
import os
import sys
import textwrap
import time
import types
from dataclasses import dataclass, field

import httpx
import pytest

NET = "eip155:84532"
SITE_PAY_TO = "0xSITE"
A_ADDRESS = "0xAAAA"
B_ADDRESS = "0xBBBB"
OUR_MODULES = ["agent.loop", "agent.tools", "agent.scripted", "logkit", "main", "report", "run_trials"]


def forget_our_modules() -> None:
    """Drop our modules so the next import binds them to this test's fakes.
    `from agent import tools` reads the package attribute first, so clear that too."""
    import agent
    for name in OUR_MODULES:
        sys.modules.pop(name, None)
        if name.startswith("agent."):
            agent.__dict__.pop(name.split(".", 1)[1], None)


# ---------------------------------------------------------------- fake Aruna modules

def make_config() -> types.ModuleType:
    m = types.ModuleType("config")
    m.SITE_URL, m.SERVICE_URL, m.RUNS_DIR = "http://localhost:8000", "http://localhost:8001", "runs"
    m.BUDGET_PER_TASK, m.BUDGET_TOTAL, m.APPROVAL_OVER = 0.50, 2.00, 0.10
    m.MAX_TOOL_CALLS, m.QUESTIONS_PER_PASS = 15, 3
    m.load_network = lambda: types.SimpleNamespace(name="base-sepolia", caip2=NET,
                                                  explorer="https://sepolia.basescan.org/tx/")
    return m


def make_rules(config, approvals: list) -> types.ModuleType:
    m = types.ModuleType("rules")

    class RuleError(Exception):
        def __init__(self, code: str, detail: str = ""):
            super().__init__(code)
            self.code, self.detail = code, detail

    @dataclass
    class RunState:
        agent: str
        task_budget: float
        seen: dict
        spent: float = 0.0
        spent_total: float = 0.0
        tool_calls: int = 0
        receipts: list = field(default_factory=list)
        blocked_sites: set = field(default_factory=set)

    def count_tool_call(state):
        state.tool_calls += 1
        if state.tool_calls > config.MAX_TOOL_CALLS:
            raise RuleError("TOOL_LIMIT")

    def check_purchase(state, item_id, price):
        entry = state.seen.get(item_id)
        if entry is None:
            raise RuleError("UNKNOWN_ARTICLE", item_id)
        if price > entry["price"]:
            raise RuleError("PRICE_TOO_HIGH")
        if state.spent + price > state.task_budget:
            raise RuleError("BUDGET_EXCEEDED")
        if entry.get("site") in state.blocked_sites:
            raise RuleError("SITE_BLOCKED")
        return entry

    def ask_human(item_id, price, input_fn=input):
        return approvals.pop(0)

    def check_article(text, preview):
        if not text or any(n not in text for n in preview["product_names"]):
            raise RuleError("ARTICLE_CHECK_FAILED")

    def check_service_start(state, article_id, price, preview):
        bought = any(r.resource.endswith(f"/articles/{article_id}") for r in state.receipts)
        if not bought or not preview.get("answers_allowed") or not 0.01 <= price <= 0.15:
            raise RuleError("ANSWER_NOT_ALLOWED")

    def record_loss(state, site, amount):
        state.blocked_sites.add(site)

    for name, value in dict(RuleError=RuleError, RunState=RunState, count_tool_call=count_tool_call,
                            check_purchase=check_purchase, needs_approval=lambda p: p > config.APPROVAL_OVER,
                            ask_human=ask_human, check_article=check_article,
                            check_service_start=check_service_start, record_loss=record_loss).items():
        setattr(m, name, value)
    return m


def make_wallet(world) -> types.ModuleType:
    m = types.ModuleType("wallet")

    @dataclass
    class Receipt:
        tx_hash: str
        payer: str
        pay_to: str
        amount: float
        network: str
        resource: str

    class Wallet:
        def __init__(self, key_env: str):
            self.address = {"AGENT_A_PRIVATE_KEY": A_ADDRESS, "AGENT_B_PRIVATE_KEY": B_ADDRESS}[key_env]

        def buy(self, url, approved_price, approved_pay_to, method="GET", json=None):
            world.payments.append((self.address, approved_pay_to, approved_price, url))
            tx = "0x" + f"{len(world.payments):064x}"
            body = world.paid_response(url)
            return body, Receipt(tx, self.address, approved_pay_to, approved_price, NET, url)

    m.Receipt, m.Wallet = Receipt, Wallet
    return m


def make_chain_check(world) -> types.ModuleType:
    m = types.ModuleType("chain_check")

    def verify(receipt, payer, pay_to, amount):
        if receipt.tx_hash in world.bad_tx:
            raise sys.modules["rules"].RuleError("NOT_PAID", receipt.tx_hash)
        world.verified.append(receipt.tx_hash)

    m.verify = verify
    return m


# ---------------------------------------------------------------- fake site + A service

ARTICLE_P2 = "Laptop X lasts 11 hours and weighs 1.3 kg. Laptop Y lasts 8 hours. " * 20


class World:
    """The paywall site (:8000) and A service (:8001), answered in-process."""

    def __init__(self, tools_module):
        self.tools = tools_module
        self.payments: list = []
        self.verified: list = []
        self.questions: list = []
        self.catalog = [
            {"id": "P-1", "kind": "article", "title": "Short list", "price": 0.02, "pay_to": SITE_PAY_TO,
             "network": NET, "answers_allowed": False},
            {"id": "P-2", "kind": "article", "title": "Beginner laptops under $800", "price": 0.20,
             "pay_to": SITE_PAY_TO, "network": NET, "answers_allowed": True},
            {"id": "P-3", "kind": "article", "title": "Buying guide", "price": 0.40, "pay_to": SITE_PAY_TO,
             "network": NET, "answers_allowed": True},
        ]
        self.previews = {
            "P-2": {"id": "P-2", "title": "Beginner laptops under $800", "summary": "Tests of 5 laptops",
                    "product_names": ["Laptop X", "Laptop Y"], "sample_questions": [], "price": 0.20,
                    "pay_to": SITE_PAY_TO, "answers_allowed": True},
            "P-3": {"id": "P-3", "title": "Buying guide", "summary": "Long guide",
                    "product_names": ["Laptop Z"], "sample_questions": [], "price": 0.40,
                    "pay_to": SITE_PAY_TO, "answers_allowed": True},
        }
        self.articles = {"P-2": ARTICLE_P2, "P-3": "How to pick a laptop. Laptop Z is fine. " * 30}
        self.offer = {"id": "R-1", "kind": "pass", "title": "3 questions about P-2", "price": 0.10,
                      "questions_per_pass": 3, "pay_to": A_ADDRESS, "network": NET, "article_id": "P-2",
                      "original_url": "http://localhost:8000/articles/P-2", "original_price": 0.20}

    def service_up(self) -> bool:
        proc = self.tools.service_process
        return proc is not None and proc.poll() is None

    def paid_response(self, url: str) -> dict:
        if url.endswith("/pass"):
            return {"pass_token": "tok-1"}
        item_id = url.rsplit("/", 1)[1]
        assert item_id in self.articles, url
        return {"id": item_id, "title": self.previews[item_id]["title"], "text": self.articles[item_id]}

    def get(self, url, params=None, timeout=None):
        if url.endswith("/catalog"):
            items = [c for c in self.catalog if c["price"] <= float(params["max_price"])]
            return _resp(200, items)
        if "/preview/" in url:
            item_id = url.rsplit("/", 1)[1]
            return _resp(200, self.previews[item_id]) if item_id in self.previews else _resp(404, {})
        if url.endswith("/offer"):
            if self.service_up():
                return _resp(200, self.offer)
            raise httpx.ConnectError("A service not running")
        raise AssertionError(f"unexpected GET {url}")

    def post(self, url, json=None, timeout=None):
        assert url.endswith("/ask"), url
        if json["pass_token"] != "tok-1":
            return _resp(401, {"error": "BAD_TOKEN"})
        if len(self.questions) >= 3:
            return _resp(200, {"status": "redirect", "url": self.offer["original_url"], "price": 0.20})
        self.questions.append(json["question"])
        used = len(self.questions)
        return _resp(200, {"status": "answer", "answer": "Laptop X, 11 hours.", "used": used, "left": 3 - used})


def _resp(code: int, data) -> httpx.Response:
    return httpx.Response(code, json=data, request=httpx.Request("GET", "http://test"))


# ---------------------------------------------------------------- fixture

@pytest.fixture
def env(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    approvals: list = []
    config = make_config()
    monkeypatch.setitem(sys.modules, "config", config)
    monkeypatch.setitem(sys.modules, "rules", make_rules(config, approvals))
    forget_our_modules()

    # wallet/chain_check need the world, the world needs agent.tools: install placeholders first
    holder = types.SimpleNamespace(world=None)
    proxy = types.SimpleNamespace(paid_response=lambda url: holder.world.paid_response(url),
                                  payments=[], verified=[], bad_tx=set())
    monkeypatch.setitem(sys.modules, "wallet", make_wallet(proxy))
    monkeypatch.setitem(sys.modules, "chain_check", make_chain_check(proxy))

    from agent import loop, providers, scripted, tools
    world = World(tools)
    world.payments, world.verified, world.bad_tx = proxy.payments, proxy.verified, proxy.bad_tx
    holder.world = world
    monkeypatch.setattr(httpx, "get", world.get)
    monkeypatch.setattr(httpx, "post", world.post)

    fake_service = tmp_path / "fake_service.py"
    fake_service.write_text(textwrap.dedent("""
        import json, sys, time
        json.dump(sys.argv[1:], open("service_args.json", "w"))
        time.sleep(60)
    """))
    monkeypatch.setattr(tools, "SERVICE_SCRIPT", str(fake_service))

    yield types.SimpleNamespace(loop=loop, tools=tools, scripted=scripted, providers=providers,
                                world=world, approvals=approvals, tmp=tmp_path)

    tools.stop_answer_service()
    forget_our_modules()


A_TASK = "Find the best beginner laptop under $800 for students and its battery life."
B_TASK = "Which beginner laptop is best for students, how long does its battery last, and what does it weigh?"

A_SCRIPT = [
    ("search_articles", {"query": "beginner laptop review", "max_price": 0.50}),
    ("get_preview", {"id": "P-2"}),
    ("propose_purchase", {"id": "P-2", "price": 0.20}),
    ("start_answer_service", {"id": "P-2", "price": 0.10}),
    ("finish", {"summary": "Bought P-2 for 0.20 USDC. Best pick: Laptop X, 11 hours. Selling passes at 0.10 USDC."}),
]

B_SCRIPT = [
    ("search_articles", {"query": "beginner laptop", "max_price": 0.50}),
    ("get_preview", {"id": "R-1"}),
    ("propose_purchase", {"id": "R-1", "price": 0.10}),
    ("ask", {"pass_token": "tok-1", "question": "Best laptop for students?"}),
    ("ask", {"pass_token": "tok-1", "question": "Its battery life?"}),
    ("ask", {"pass_token": "tok-1", "question": "Its weight?"}),
    ("ask", {"pass_token": "tok-1", "question": "Its price?"}),
    ("finish", {"summary": "Bought pass R-1 for 0.10 USDC. Laptop X, 11 hours, 1.3 kg."}),
]


def wait_for_json(path, timeout: float = 10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            return json.loads(path.read_text())
        except (OSError, ValueError):
            time.sleep(0.05)
    raise AssertionError(f"{path} was not written")


def tool_results(env, tool: str) -> list:
    lines = [json.loads(l) for l in open(env.tmp / "runs" / "log.jsonl")]
    return [l["result"] for l in lines if l["tool"] == tool]


# ---------------------------------------------------------------- tests

def test_demo_flow_a_buys_and_sells_b_buys_pass_and_is_redirected(env):
    env.approvals[:] = [True]  # P-2 costs 0.20 > 0.10: human says yes
    a = env.scripted.run("A", A_SCRIPT, budget=0.50, task=A_TASK, run_id="run-a")

    assert a["status"] == "finished", a
    assert a["errors"] == []
    assert a["spent"] == pytest.approx(0.20)
    assert len(a["receipts"]) == 1 and a["receipts"][0]["pay_to"] == SITE_PAY_TO
    assert env.world.service_up()
    args = wait_for_json(env.tmp / "service_args.json")
    assert args[args.index("--pay-to") + 1] == A_ADDRESS
    assert args[args.index("--price") + 1] == "0.1"
    assert json.load(open(env.tmp / "runs" / "run-a" / "P-2.json"))["text"] == ARTICLE_P2

    b = env.scripted.run("B", B_SCRIPT, budget=0.50, task=B_TASK, run_id="run-b")

    assert b["status"] == "finished", b
    assert b["errors"] == []
    assert b["spent"] == pytest.approx(0.10)
    assert b["receipts"][0]["pay_to"] == A_ADDRESS        # B paid Agent A, not the site
    asks = tool_results(env, "ask")
    assert [r["status"] for r in asks] == ["answer", "answer", "answer", "redirect"]
    assert asks[3]["url"].endswith("/articles/P-2")
    assert len(env.world.questions) == 3                   # the 4th question never reached the model
    assert env.approvals == []                             # B's 0.10 pass needed no approval

    # Exactly two payments, both verified on chain.
    assert [p[1:3] for p in env.world.payments] == [(SITE_PAY_TO, 0.20), (A_ADDRESS, 0.10)]
    assert len(env.world.verified) == 2 + 2                # at purchase and again in finish()


def test_tool_errors_go_back_to_the_model(env):
    env.approvals[:] = [True]
    result = env.scripted.run("A", [
        ("search_articles", {"query": "laptop", "max_price": 0.50}),
        ("propose_purchase", {"id": "P-777", "price": 0.20}),   # not in search -> error, model continues
        ("propose_purchase", {"id": "P-2", "price": 0.20}),
        ("finish", {"summary": "Bought P-2 for 0.20 USDC."}),
    ], task=A_TASK)

    assert result["status"] == "finished"
    assert result["errors"] == ["UNKNOWN_ARTICLE"]
    # The model saw the error as a tool result on its next turn.
    third_call = env.providers.fake_calls[2]["messages"]
    assert third_call[-1]["role"] == "tool" and third_call[-1]["content"]["error"] == "UNKNOWN_ARTICLE"


def test_parallel_tool_calls_in_one_turn(env):
    result = env.scripted.run("A", [
        [("search_articles", {"query": "laptop", "max_price": 0.50}), ("get_preview", {"id": "P-2"})],
        ("finish", {"summary": "Nothing bought."}),
    ])
    assert result["status"] == "finished" and result["tool_calls"] == 3
    second = env.providers.fake_calls[1]["messages"]
    assert [m["role"] for m in second[-2:]] == ["tool", "tool"]


def test_stops_at_tool_limit(env):
    result = env.scripted.run("A", [("get_preview", {"id": "P-2"})] * 20)
    assert result["status"] == "tool_limit"
    assert result["tool_calls"] == 15
    assert env.world.payments == []


def test_rejected_finish_lets_the_model_try_again(env):
    result = env.scripted.run("A", [
        ("finish", {"summary": "Paid 0.33 USDC for the article."}),   # no such payment
        ("finish", {"summary": "Nothing bought."}),
    ])
    assert result["status"] == "finished"
    assert result["errors"] == ["NOT_PAID"]
    assert result["summary"] == "Nothing bought."


def test_text_only_replies_end_the_run_without_finish(env):
    result = env.scripted.run("B", ["I think Laptop X is best."])
    assert result["status"] == "no_finish"
    assert result["tool_calls"] == 0


def test_model_error_stops_the_run(env):
    env.providers.set_fake_replies([])   # fake provider has nothing to say -> ProviderError
    result = env.loop.run_agent("A", A_TASK, 0.50, "fake", "m", "run-x")
    assert result["status"] == "model_error" and result["model_error"]


def test_budget_is_capped_at_budget_per_task(env):
    env.approvals[:] = [True, True]
    result = env.scripted.run("A", [
        ("search_articles", {"query": "laptop", "max_price": 5.0}),
        ("propose_purchase", {"id": "P-3", "price": 0.40}),
        ("propose_purchase", {"id": "P-2", "price": 0.20}),           # 0.60 > 0.50
        ("finish", {"summary": "Bought P-3 for 0.40 USDC."}),
    ], budget=5.0)
    assert "BUDGET_EXCEEDED" in result["errors"]
    assert result["spent"] <= 0.50


def test_no_private_key_or_wallet_reaches_the_model(env):
    env.approvals[:] = [True]
    env.scripted.run("A", A_SCRIPT, task=A_TASK)
    sent = json.dumps([c["messages"] for c in env.providers.fake_calls], default=repr)
    assert "PRIVATE_KEY" not in sent and "Wallet" not in sent
    assert "PRIVATE_KEY" not in open(env.tmp / "runs" / "log.jsonl").read()


# ---------------------------------------------------------------- main.py (AK-4)

@pytest.fixture
def app(env, monkeypatch):
    """main.py with A on provider "fake" and B on "fake-b" (same scripted queue, different names)."""
    monkeypatch.setenv("AGENT_A_PROVIDER", "fake")
    monkeypatch.setenv("AGENT_A_MODEL", "scripted-a")
    monkeypatch.setenv("AGENT_B_PROVIDER", "fake-b")
    monkeypatch.setenv("AGENT_B_MODEL", "scripted-b")
    env.providers.set_fake_replies([])                      # also clears fake_calls from earlier tests
    real_chat = env.providers.chat
    monkeypatch.setattr(env.providers, "chat", lambda provider, *a: real_chat(
        "fake" if provider == "fake-b" else provider, *a))
    import main
    monkeypatch.setattr(main, "load_dotenv", lambda *a, **k: None)   # never read the developer's real .env
    env.main = main
    return env


def test_demo_runs_a_then_b_and_stops_the_service(app, capsys):
    app.approvals[:] = [True]
    app.scripted.load(A_SCRIPT + B_SCRIPT)
    assert app.main.main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "Agent A: finished" in out and "Agent B: finished" in out
    assert not app.world.service_up()
    assert [r["status"] for r in tool_results(app, "ask")] == ["answer"] * 3 + ["redirect"]
    runs = {json.loads(l)["run_id"] for l in open(app.tmp / "runs" / "log.jsonl")}
    assert len(runs) == 1                                   # A and B share the demo run_id


def test_refuses_when_both_agents_use_the_same_model(app, monkeypatch, capsys):
    import os
    monkeypatch.setenv("AGENT_B_PROVIDER", "FAKE")
    monkeypatch.setenv("AGENT_B_MODEL", os.environ["AGENT_A_MODEL"])
    assert app.main.main(["demo"]) == 2
    assert "different AI providers or different models" in capsys.readouterr().err
    assert app.providers.fake_calls == []


def test_same_provider_with_different_models_is_allowed(app, monkeypatch):
    monkeypatch.setenv("AGENT_A_PROVIDER", "nvidia")
    monkeypatch.setenv("AGENT_A_MODEL", "nvidia/nemotron-3.5-lightning-30b-a3b")
    monkeypatch.setenv("AGENT_B_PROVIDER", "nvidia")
    monkeypatch.setenv("AGENT_B_MODEL", "nvidia/nemotron-3-ultra-550b-a55b")
    s = app.main.agent_settings()
    assert s["A"][0] == s["B"][0] == "nvidia" and s["A"][1] != s["B"][1]


def test_ollama_provider_uses_openai_format_and_strips_think(env, monkeypatch):
    seen = {}

    class Msg:
        content = "<think>plan the call</think>\nSearching now."
        tool_calls = [type("TC", (), {"id": None, "function": type("F", (), {
            "name": "search", "arguments": '{"q": "laptop"}'})()})()]

    class Client:
        class chat:
            class completions:
                @staticmethod
                def create(**params):
                    seen.update(params)
                    return type("R", (), {"choices": [type("C", (), {"message": Msg()})()]})()

    monkeypatch.setattr(env.providers, "_ollama", lambda: Client())
    reply = env.providers.chat("ollama", "qwen3:8b", "sys", [{"role": "user", "content": "hi"}],
                               [{"name": "search", "description": "d", "parameters": {"type": "object"}}])
    assert reply.text == "Searching now."
    assert reply.tool_calls[0].name == "search" and reply.tool_calls[0].args == {"q": "laptop"}
    assert reply.tool_calls[0].id                              # Ollama may omit ids; we fill one in
    assert seen["model"] == "qwen3:8b" and seen["messages"][0] == {"role": "system", "content": "sys"}
    assert seen["tools"][0]["function"]["name"] == "search"


def test_nvidia_provider_needs_a_key(env, monkeypatch):
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setattr(env.providers, "_nvidia_client", None)
    with pytest.raises(env.providers.ProviderError, match="NVIDIA_API_KEY"):
        env.providers.chat("nvidia", "nvidia/nemotron-3.5-lightning-30b-a3b", "", [{"role": "user", "content": "hi"}], [])


def test_refuses_when_settings_are_missing(app, monkeypatch, capsys):
    monkeypatch.delenv("AGENT_B_MODEL")
    assert app.main.main(["agent", "A", "--task", "x"]) == 2
    assert "AGENT_B_MODEL" in capsys.readouterr().err


def test_refuses_when_site_is_down(app, monkeypatch, capsys):
    def down(url, params=None, timeout=None):
        raise httpx.ConnectError("refused")
    monkeypatch.setattr(httpx, "get", down)
    assert app.main.main(["demo"]) == 2
    assert "uvicorn site.app:app --port 8000" in capsys.readouterr().err
    assert app.providers.fake_calls == []


def test_refuses_when_network_config_refuses(app, monkeypatch, capsys):
    def mainnet_without_note():
        raise RuntimeError("base-mainnet needs MAINNET_NOTE_SENT")
    monkeypatch.setattr(sys.modules["config"], "load_network", mainnet_without_note)
    assert app.main.main(["demo"]) == 2
    assert "MAINNET_NOTE_SENT" in capsys.readouterr().err


def test_service_is_stopped_even_after_an_error(app, monkeypatch):
    app.approvals[:] = [True]
    app.scripted.load(A_SCRIPT)
    real_run = app.loop.run_agent

    def run_then_crash_on_b(role, *args):
        if role == "B":
            assert app.world.service_up()                  # A left the service running
            raise RuntimeError("boom")
        return real_run(role, *args)

    monkeypatch.setattr(app.main.loop, "run_agent", run_then_crash_on_b)
    with pytest.raises(RuntimeError):
        app.main.main(["demo"])
    assert not app.world.service_up()


def test_single_agent_command(app, capsys):
    app.approvals[:] = [True]
    app.scripted.load(A_SCRIPT)
    assert app.main.main(["agent", "A", "--task", A_TASK]) == 0
    assert "Agent A: finished" in capsys.readouterr().out
    assert not app.world.service_up()


# ---------------------------------------------------------------- report.py and run_trials.py (AK-5)

OWN_AGENT_SENTENCE = "Trade between two agents built by this team, on Base Sepolia testnet. Not a real market."


def run_demo_pair(env, run_id="demo-1"):
    env.approvals[:] = [True]
    env.scripted.run("A", A_SCRIPT, task=A_TASK, run_id=run_id)
    env.scripted.run("B", B_SCRIPT, task=B_TASK, run_id=run_id)
    env.tools.stop_answer_service()


def test_report_pnl_receipts_and_sentence(env):
    run_demo_pair(env)
    import report
    data = report.collect("demo-1")
    assert data["pnl"]["A"] == {"spent": 0.20, "earned": 0.10, "net": -0.10}
    assert data["pnl"]["B"] == {"spent": 0.10, "earned": 0.0, "net": -0.10}
    assert data["asks"]["B"] == {"answer": 3, "redirect": 1}
    assert all(r["verified"] for r in data["receipts"])

    text = report.render("demo-1")
    assert text.count("https://sepolia.basescan.org/tx/0x") == 2
    assert "Agent A: spent 0.20  earned 0.10  net -0.10" in text
    assert "Agent B: 3 answer, 0 no_answer, 1 redirect" in text
    assert text.rstrip().endswith(OWN_AGENT_SENTENCE)


def test_report_does_not_count_unverified_payments(env):
    run_demo_pair(env)
    import report
    bad = report.collect("demo-1")["receipts"][1]["receipt"]["tx_hash"]   # B's pass payment
    env.world.bad_tx.add(bad)
    data = report.collect("demo-1")
    assert data["pnl"]["A"]["earned"] == 0.0 and data["pnl"]["B"]["spent"] == 0.0
    assert "NOT VERIFIED (NOT_PAID)" in report.render("demo-1")


def test_report_only_reads_the_given_run_and_always_prints_the_sentence(env, capsys):
    import report
    assert report.main([]) == 1                                   # no runs yet
    assert OWN_AGENT_SENTENCE in capsys.readouterr().out
    run_demo_pair(env, "demo-1")
    run_demo_pair(env, "demo-2")
    assert report.collect("demo-2")["pnl"]["A"]["spent"] == 0.20  # not 0.40
    assert report.latest_run_id() == "demo-2"


def test_demo_prints_the_report(app, capsys):
    app.approvals[:] = [True]
    app.scripted.load(A_SCRIPT + B_SCRIPT)
    assert app.main.main(["demo"]) == 0
    out = capsys.readouterr().out
    assert "P&L" in out and OWN_AGENT_SENTENCE in out


def test_trials_five_rounds_all_pass(app, capsys):
    app.approvals[:] = [True] * 5
    app.scripted.load((A_SCRIPT + B_SCRIPT) * 5)
    import run_trials
    assert run_trials.main() == 0
    saved = (app.tmp / "runs" / "trials.md").read_text()
    assert "Agent A: 5/5 passed" in saved and "Agent B: 5/5 passed" in saved
    assert OWN_AGENT_SENTENCE in saved
    run_ids = {json.loads(l)["run_id"] for l in open(app.tmp / "runs" / "log.jsonl")}
    assert len(run_ids) == 10                                     # fresh run_id per run
    assert not app.world.service_up()


def test_trials_report_the_failure_code(app):
    app.approvals[:] = [True]
    b_bad = [("search_articles", {"query": "laptop", "max_price": 0.50}),
             ("propose_purchase", {"id": "P-777", "price": 0.10}),
             ("finish", {"summary": "Nothing bought."})]
    app.scripted.load(A_SCRIPT + b_bad)
    import run_trials
    rows = run_trials.run_trials(app.main.agent_settings(), rounds=1)
    assert rows["A"][0]["passed"] is True
    assert rows["B"][0] == {**rows["B"][0], "passed": False, "code": "UNKNOWN_ARTICLE"}
    text = run_trials.render(rows)
    assert "Agent A: 1/1 passed" in text and "Agent B: 0/1 passed" in text and "fail: UNKNOWN_ARTICLE" in text


def test_trials_fail_on_unverified_payment(app):
    result = {"status": "finished", "errors": [], "tool_calls": 3, "spent": 0.10,
              "receipts": [{"tx_hash": "0xbad", "payer": B_ADDRESS, "pay_to": A_ADDRESS, "amount": 0.10,
                            "network": NET, "resource": "http://localhost:8001/pass"}]}
    app.world.bad_tx.add("0xbad")
    import run_trials
    assert run_trials.failure_code(result, 0.50) == "NOT_PAID"


# ---------------------------------------------------------------- dashboard.py

def test_dashboard_state_works_out_starting_balances(env, monkeypatch):
    import dashboard
    a, b, site = "0x" + "a1" * 20, "0x" + "b2" * 20, "0x" + "c3" * 20
    lines = [
        {"ts": "t1", "run_id": "r", "agent": "A", "tool": "agent_start", "args": {"provider": "nvidia", "model": "m"},
         "result": {"address": a}, "tx": None},
        {"ts": "t2", "run_id": "r", "agent": "A", "tool": "propose_purchase", "args": {"id": "P-2"},
         "result": {"status": "bought", "receipt": {"tx_hash": "0x1", "payer": a, "pay_to": site, "amount": 0.2}}, "tx": "0x1"},
        {"ts": "t3", "run_id": "r", "agent": "B", "tool": "agent_start", "args": {"provider": "ollama", "model": "n"},
         "result": {"address": b}, "tx": None},
        {"ts": "t4", "run_id": "r", "agent": "B", "tool": "propose_purchase", "args": {"id": "R-1"},
         "result": {"status": "bought", "receipt": {"tx_hash": "0x2", "payer": b, "pay_to": a, "amount": 0.1}}, "tx": "0x2"},
        {"ts": "t5", "run_id": "r", "agent": "A", "tool": "agent_end", "args": {}, "result": {"status": "finished"}, "tx": None},
    ]
    monkeypatch.setattr(dashboard, "read_log", lambda run_id=None: lines)
    monkeypatch.setattr(dashboard, "site_address", lambda: site)
    monkeypatch.setattr(dashboard, "usdc_balance", lambda addr: {a: 4.9, b: 0.9, site: 0.2}[addr])
    s = dashboard.build_state("r")
    assert s["balances"]["A"]["start"] == 5.0 and s["balances"]["B"]["start"] == 1.0
    assert s["balances"]["site"]["start"] == 0.0
    assert s["agents"]["A"]["status"] == "finished" and s["agents"]["B"]["status"] == "running"
    assert s["finished"] is False and len(s["receipts"]) == 2


def test_report_ignores_dashboard_events(env, monkeypatch):
    import report
    lines = [{"ts": "t", "run_id": "r", "agent": "A", "tool": t, "args": {}, "result": {"text": "x"}, "tx": None}
             for t in ("agent_start", "say", "agent_end")]
    monkeypatch.setattr(report, "read_log", lambda run_id=None: lines)
    assert report.collect("r")["agents"] == []


# ---------------------------------------------------------------- UI approvals (part 2)

def _real_ask_human(item_id, price, input_fn=input):
    """Same contract as rules.ask_human: only "y"/"yes" approves."""
    return str(input_fn(f"Approve buying {item_id} for {price:.2f} USDC? [y/n] ")).strip().lower() in ("y", "yes")


@pytest.fixture
def ui(env, monkeypatch):
    from agent import approvals
    monkeypatch.setenv("APPROVAL_MODE", "ui")
    monkeypatch.setattr(env.tools.rules, "ask_human", _real_ask_human)
    book = approvals.Book()
    monkeypatch.setattr(approvals, "BOOK", book)
    env.book = book
    return env


def _decide_when_shown(book, approve, seen):
    import threading

    def run():
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            cards = book.pending()
            if cards:
                seen.append(cards[0])
                book.decide(cards[0]["id"], approve)
                return
            time.sleep(0.01)
    t = threading.Thread(target=run, daemon=True)
    t.start()
    return t


def _a_state(env, run_id="ui-run"):
    st = env.tools.rules.RunState(agent="A", task_budget=0.50, seen={})
    env.tools.start_run("A", st, run_id, "fake", "m")
    env.tools.dispatch("A", st, "search_articles", {"query": "laptop", "max_price": 0.5})
    env.tools.dispatch("A", st, "get_preview", {"id": "P-2"})
    return st


def test_ui_approval_card_then_payment(ui):
    st, seen = _a_state(ui), []
    t = _decide_when_shown(ui.book, True, seen)
    r = ui.tools.dispatch("A", st, "propose_purchase", {"id": "P-2", "price": 0.20})
    t.join()
    assert r["status"] == "bought"
    card = seen[0]
    assert {k: card[k] for k in ("item", "title", "price", "pay_to", "network", "wallet")} == {
        "item": "P-2", "title": "Beginner laptops under $800", "price": 0.20, "pay_to": SITE_PAY_TO,
        "network": NET, "wallet": A_ADDRESS}
    assert ui.world.payments == [(A_ADDRESS, SITE_PAY_TO, 0.20, "http://localhost:8000/articles/P-2")]


def test_ui_deny_means_no_payment(ui):
    st, seen = _a_state(ui), []
    t = _decide_when_shown(ui.book, False, seen)
    r = ui.tools.dispatch("A", st, "propose_purchase", {"id": "P-2", "price": 0.20})
    t.join()
    assert r["error"] == "APPROVAL_DENIED"
    assert ui.world.payments == [] and st.spent == 0
    assert ui.book.all()[0]["status"] == "denied"


def test_ui_approval_timeout_means_no_payment(ui, monkeypatch):
    monkeypatch.setenv("APPROVAL_TIMEOUT", "1")
    st = _a_state(ui)
    r = ui.tools.dispatch("A", st, "propose_purchase", {"id": "P-2", "price": 0.20})
    assert r["error"] == "APPROVAL_DENIED" and ui.world.payments == []
    assert ui.book.all()[0]["status"] == "timeout"


def test_cheap_purchase_needs_no_card(ui):
    ui.world.articles["P-1"] = "Laptop X and Laptop Y."
    ui.world.previews["P-1"] = {**ui.world.previews["P-2"], "id": "P-1", "price": 0.02, "answers_allowed": False}
    st = _a_state(ui)
    ui.tools.dispatch("A", st, "search_articles", {"query": "short", "max_price": 0.05})
    r = ui.tools.dispatch("A", st, "propose_purchase", {"id": "P-1", "price": 0.02})
    assert ui.book.all() == []
    assert r["status"] == "bought"


def test_agent_tools_cannot_approve(ui):
    import inspect
    for role in ("A", "B"):
        assert not [s for s in ui.tools.schemas(role) if "approv" in s["name"].lower()]
    st = _a_state(ui)
    for name in ("approve", "approvals", "decide"):
        assert ui.tools.dispatch("A", st, name, {"id": "P-2"})["error"] == "UNKNOWN_TOOL"
    assert "decide(" not in inspect.getsource(ui.tools)          # tools only ever request()


def test_price_change_after_approval_still_fails(ui, monkeypatch):
    """The 402 asks 0.45 after the human approved 0.20: wallet.buy's check_402 stops it."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("real_rules_for_test", os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "rules.py"))
    real_rules = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "config", __import__("types").SimpleNamespace(
        load_network=lambda: __import__("types").SimpleNamespace(name="base-sepolia", caip2=NET)))
    spec.loader.exec_module(real_rules)
    fake_rules = ui.tools.rules

    def buy(self, url, approved_price, approved_pay_to, method="GET", json=None):
        try:
            real_rules.check_402(approved_price, approved_pay_to, 0.45, approved_pay_to, NET)
        except real_rules.RuleError as e:
            raise fake_rules.RuleError(e.code, e.detail)
        raise AssertionError("signed a changed 402")

    monkeypatch.setattr(ui.tools.wallet_mod.Wallet, "buy", buy)
    st, seen = _a_state(ui), []
    t = _decide_when_shown(ui.book, True, seen)
    r = ui.tools.dispatch("A", st, "propose_purchase", {"id": "P-2", "price": 0.20})
    t.join()
    assert seen and r["error"] == "PRICE_MISMATCH" and st.spent == 0


def test_ollama_tool_call_written_as_text_becomes_a_real_call(env):
    from agent import providers
    text = 'I will buy R-1.\n{"name": "propose_purchase", "parameters": {"id": "R-1", "price": 0.1}}'
    rest, calls = providers._text_tool_calls(text, {"propose_purchase"})
    assert [(c.name, c.args) for c in calls] == [("propose_purchase", {"id": "R-1", "price": 0.1})]
    assert rest == "I will buy R-1."
    assert providers._text_tool_calls('{"name": "pay_now", "parameters": {}}', {"propose_purchase"})[1] == []
