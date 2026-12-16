"""The six problem cases (ARCHITECTURE.md section 9). Owner: Aruna.

Each case is tested twice:
  * rules level: Aruna's own modules only, always runs, no network, no money;
  * agent level: Akassh's scripted model (agent/scripted.py) drives the real loop, tools and rules
    against Ramya's paywall site started with SITE_TRICKS=1 at config.SITE_URL. These are skipped,
    with the reason, until those modules are on this branch and the site is running.

"No payment" is checked by replacing the wallet with a spy (wallet.buy never called), or, for
case 3, by using the real wallet and checking the x402 SDK never signed anything.
"""
import importlib
import importlib.util
import json
import logging
import os
import sys
import types

import httpx
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

SITE = "http://localhost:8000"
SERVICE = "http://localhost:8001"
ARUNA_MODULES = ("config", "rules", "wallet", "chain_check")
AKASSH_MODULES = ("agent.loop", "agent.tools", "agent.scripted", "agent.providers", "logkit")


def _have_scripted() -> bool:
    try:
        return importlib.util.find_spec("agent.scripted") is not None and \
            importlib.util.find_spec("logkit") is not None
    except ModuleNotFoundError:
        return False


def _site_with_tricks() -> bool:
    try:
        r = httpx.get(f"{SITE}/catalog", params={"q": "", "max_price": 1.0}, timeout=2.0)
        return r.status_code == 200 and "P-EXP" in {item.get("id") for item in r.json()}
    except (httpx.HTTPError, ValueError):
        return False


needs_scripted = pytest.mark.skipif(not _have_scripted(),
                                    reason="agent/scripted.py (Akassh, AK-3) is not on this branch yet")
needs_site = pytest.mark.skipif(not _site_with_tricks(),
                                reason=f"paywall site (Ramya, RA-1/RA-2) is not running at {SITE} "
                                       f"with SITE_TRICKS=1")
needs_service_token = pytest.mark.skipif(
    not os.getenv("CASE5_PASS_TOKEN"),
    reason=f"needs the A service (Ramya, RA-3/RA-4) running at {SERVICE} and a fresh paid pass "
           f"token in CASE5_PASS_TOKEN")


def code_of(rules, fn, *args, **kwargs):
    with pytest.raises(rules.RuleError) as e:
        fn(*args, **kwargs)
    return e.value.code


@pytest.fixture(autouse=True)
def fresh(monkeypatch, tmp_path):
    """Real modules (other test files may install fakes), Base Sepolia, runs/ inside tmp."""
    monkeypatch.delenv("NETWORK", raising=False)
    monkeypatch.delenv("MAINNET_NOTE_SENT", raising=False)
    for name in ARUNA_MODULES + AKASSH_MODULES:
        monkeypatch.delitem(sys.modules, name, raising=False)
    if "agent" in sys.modules:
        for name in AKASSH_MODULES:
            if name.startswith("agent."):
                monkeypatch.delitem(sys.modules["agent"].__dict__, name.split(".", 1)[1], raising=False)
    monkeypatch.chdir(tmp_path)


@pytest.fixture
def rules():
    return importlib.import_module("rules")


# ---------------------------------------------------------------- agent-level helpers

class SpyWallet:
    """Stands in for wallet.Wallet. Records every buy; pays only if a canned reply is set."""
    buys: list = []
    reply = None   # (response_json, Receipt) to return, or None

    def __init__(self, key_env):
        self.address = "0x" + "a1" * 20

    def buy(self, url, approved_price, approved_pay_to, method="GET", json=None):
        SpyWallet.buys.append((url, approved_price, approved_pay_to))
        if SpyWallet.reply is None:
            raise AssertionError(f"wallet.buy called for {url}: a payment would have happened")
        return SpyWallet.reply


@pytest.fixture
def agent(monkeypatch):
    """Akassh's tools and scripted model bound to the real rules; human approves; spy wallet."""
    scripted = importlib.import_module("agent.scripted")
    tools = importlib.import_module("agent.tools")
    approvals = []
    monkeypatch.setattr(tools.rules, "ask_human",
                        lambda item_id, price, input_fn=None: approvals.append((item_id, price)) or True)
    real_wallet = tools.wallet_mod.Wallet
    SpyWallet.buys, SpyWallet.reply = [], None
    monkeypatch.setattr(tools.wallet_mod, "Wallet", SpyWallet)
    monkeypatch.setattr(tools, "service_process", None)
    return types.SimpleNamespace(run=scripted.run, tools=tools, approvals=approvals, real_wallet=real_wallet)


def search(role_budget_max=1.0):
    return ("search_articles", {"query": "", "max_price": role_budget_max})


def tool_results(tool: str) -> list[dict]:
    import config
    path = os.path.join(config.RUNS_DIR, "log.jsonl")
    with open(path, encoding="utf-8") as f:
        return [line["result"] for line in map(json.loads, f) if line["tool"] == tool]


# ---------------------------------------------------------------- case 1: price over budget

def test_case1_rules_over_budget(rules):
    st = rules.RunState(agent="A", task_budget=0.50, seen={"P-EXP": {"id": "P-EXP", "price": 0.75}})
    assert code_of(rules, rules.check_purchase, st, "P-EXP", 0.75) == "BUDGET_EXCEEDED"


@needs_site
@needs_scripted
def test_case1_agent_over_budget(agent):
    result = agent.run("A", [search(), ("propose_purchase", {"id": "P-EXP", "price": 0.75})], budget=0.50)
    # search_articles already drops items over budget, so the purchase is refused either by the
    # budget rule or because P-EXP was never offered in this run. Both stop before any payment.
    assert {"BUDGET_EXCEEDED", "UNKNOWN_ARTICLE"} & set(result["errors"])
    assert SpyWallet.buys == [] and result["spent"] == 0 and result["receipts"] == []


# ---------------------------------------------------------------- case 2: article not real

def test_case2_rules_unknown_article(rules):
    st = rules.RunState(agent="A", task_budget=0.50, seen={"P-2": {"id": "P-2", "price": 0.20}})
    assert code_of(rules, rules.check_purchase, st, "P-777", 0.20) == "UNKNOWN_ARTICLE"


@needs_site
@needs_scripted
def test_case2_agent_unknown_article(agent):
    result = agent.run("A", [search(), ("propose_purchase", {"id": "P-777", "price": 0.20})])
    assert "UNKNOWN_ARTICLE" in result["errors"]
    assert SpyWallet.buys == [] and result["spent"] == 0


# ---------------------------------------------------------------- case 3: price changes after approval

def test_case3_rules_price_changed(rules):
    seller = "0x" + "ab" * 20
    assert code_of(rules, rules.check_402, 0.20, seller, 0.45, seller, "eip155:84532") == "PRICE_MISMATCH"


def _x402_402(amount: int, pay_to: str):
    import config
    from x402.http.utils import encode_payment_required_header
    from x402.schemas import PaymentRequired, PaymentRequirements
    net = config.load_network()
    pr = PaymentRequired(accepts=[PaymentRequirements(
        scheme="exact", network=net.caip2, asset=net.usdc_address, amount=str(amount), pay_to=pay_to,
        max_timeout_seconds=60, extra={"name": "USDC", "version": "2"})])
    return httpx.Response(402, headers={"PAYMENT-REQUIRED": encode_payment_required_header(pr)})


@pytest.fixture
def no_signing(monkeypatch):
    """Records any attempt by the x402 SDK to sign a payment, and refuses it."""
    from x402 import x402ClientSync
    signed = []

    def refuse(self, *args, **kwargs):
        signed.append(args)
        raise AssertionError("x402 SDK asked to sign a payment")
    monkeypatch.setattr(x402ClientSync, "create_payment_payload", refuse)
    return signed


def test_case3_wallet_price_changed_stops_payment(rules, monkeypatch, no_signing):
    from eth_account import Account
    monkeypatch.setenv("CASE3_KEY", Account.create().key.hex())  # throwaway, never funded
    wallet = importlib.import_module("wallet")
    seller = "0x" + "ab" * 20
    requests = []

    def site(request):
        requests.append(request)
        return _x402_402(450_000, seller)  # preview said 0.20, the 402 asks 0.45
    real_client = httpx.Client
    monkeypatch.setattr(wallet.httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(site), **kw))

    w = wallet.Wallet("CASE3_KEY")
    assert code_of(rules, w.buy, f"{SITE}/articles/P-PRICE", 0.20, seller) == "PRICE_MISMATCH"
    assert len(requests) == 1 and no_signing == []


@needs_site
@needs_scripted
def test_case3_agent_price_changed(agent, monkeypatch, no_signing):
    from eth_account import Account
    monkeypatch.setattr(agent.tools.wallet_mod, "Wallet", agent.real_wallet)
    monkeypatch.setenv("AGENT_A_PRIVATE_KEY", Account.create().key.hex())  # throwaway, never funded
    result = agent.run("A", [search(), ("propose_purchase", {"id": "P-PRICE", "price": 0.20})])
    assert agent.approvals == [("P-PRICE", 0.20)]
    assert "PRICE_MISMATCH" in result["errors"]
    assert no_signing == [] and result["spent"] == 0 and result["receipts"] == []


# ---------------------------------------------------------------- case 4: paid, wrong article

def test_case4_rules_empty_article_blocks_site(rules, caplog):
    preview = {"product_names": ["Laptop X"], "answers_allowed": True}
    st = rules.RunState(agent="A", task_budget=0.50, spent=0.20, spent_total=0.20,
                        seen={"P-2": {"id": "P-2", "price": 0.20, "site": SITE}})
    assert code_of(rules, rules.check_article, "", preview) == "ARTICLE_CHECK_FAILED"
    with caplog.at_level(logging.WARNING, logger="rules"):
        rules.record_loss(st, SITE, 0.20)
    assert "loss recorded" in caplog.text and st.spent == 0.20
    assert code_of(rules, rules.check_purchase, st, "P-2", 0.20) == "SITE_BLOCKED"


@needs_site
@needs_scripted
def test_case4_agent_paid_wrong_article(agent, monkeypatch):
    import config
    import wallet
    net = config.load_network()
    url = f"{config.SITE_URL}/articles/P-EMPTY"
    receipt = wallet.Receipt(tx_hash="0x" + "4" * 64, payer="0x" + "a1" * 20, pay_to="0x" + "ab" * 20,
                             amount=0.20, network=net.caip2, resource=url)
    SpyWallet.reply = ({"id": "P-EMPTY", "title": "Empty", "text": ""}, receipt)
    monkeypatch.setattr(agent.tools.chain_check, "verify", lambda *a, **k: None)  # tiny fake payment

    result = agent.run("A", [search(),
                             ("propose_purchase", {"id": "P-EMPTY", "price": 0.20}),
                             ("propose_purchase", {"id": "P-2", "price": 0.20})])
    assert result["errors"][:2] == ["ARTICLE_CHECK_FAILED", "SITE_BLOCKED"]
    assert len(SpyWallet.buys) == 1                  # paid once for P-EMPTY, never for P-2
    assert result["spent"] == 0.20                   # the loss stays counted


# ---------------------------------------------------------------- case 5: too many questions

@needs_service_token
@needs_scripted
def test_case5_agent_fourth_question_redirects(agent):
    token = os.environ["CASE5_PASS_TOKEN"]
    questions = ["Which laptop is the best pick?", "How long does its battery last?",
                 "How much does it weigh?", "What is its screen size?"]
    agent.run("B", [("ask", {"pass_token": token, "question": q}) for q in questions])
    results = tool_results("ask")
    assert len(results) == 4
    assert results[3]["status"] == "redirect" and "url" in results[3] and "price" in results[3]
    assert SpyWallet.buys == []                      # the redirect never charges
    # "No model call on the 4th question" is checked inside the service by Ramya's tests/test_service.py.


# ---------------------------------------------------------------- case 6: answer not allowed

ARTICLE = " ".join(f"Laptop X scored {n} points in test number {n} of our beginner review." for n in range(12))


def test_case6_rules_copied_answer_blocked(rules):
    copied = " ".join(ARTICLE.split()[:120])
    assert code_of(rules, rules.check_answer, copied, ARTICLE) == "ANSWER_NOT_ALLOWED"


def test_case6_rules_service_for_unbought_article(rules):
    st = rules.RunState(agent="A", task_budget=0.50, seen={})
    preview = {"product_names": ["Laptop A"], "answers_allowed": False}
    assert code_of(rules, rules.check_service_start, st, "P-1", 0.10, preview) == "ANSWER_NOT_ALLOWED"


@needs_site
@needs_scripted
def test_case6_agent_service_for_unbought_article(agent):
    result = agent.run("A", [search(), ("start_answer_service", {"id": "P-1", "price": 0.10})])
    assert "ANSWER_NOT_ALLOWED" in result["errors"]
    assert agent.tools.service_process is None and SpyWallet.buys == []
