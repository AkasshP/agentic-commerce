"""Tests for Aruna's modules: rules.py (every function and error code), config.py (mainnet gate),
wallet.py (402 lock, offline) and chain_check.py (on-chain proof, offline). Owner: Aruna.

Nothing here touches the network or real money: the seller and the chain are fakes.
"""
import importlib
import os
import sys
import types

import httpx
import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

SITE = "http://localhost:8000"
SELLER = "0x" + "ab" * 20
PAYER = "0x" + "aa" * 20


@pytest.fixture(autouse=True)
def real_modules(monkeypatch):
    """Fresh real modules on Base Sepolia (other test files may install fakes for these names)."""
    monkeypatch.delenv("NETWORK", raising=False)
    monkeypatch.delenv("MAINNET_NOTE_SENT", raising=False)
    for name in ("config", "rules", "wallet", "chain_check"):
        monkeypatch.delitem(sys.modules, name, raising=False)


@pytest.fixture
def config():
    return importlib.import_module("config")


@pytest.fixture
def rules():
    return importlib.import_module("rules")


def code_of(rules, fn, *args, **kwargs):
    with pytest.raises(rules.RuleError) as e:
        fn(*args, **kwargs)
    return e.value.code


def state(rules, **kw):
    seen = {"P-2": {"id": "P-2", "price": 0.20, "site": SITE},
            "P-EXP": {"id": "P-EXP", "price": 0.75, "site": SITE},
            "R-1": {"id": "R-1", "kind": "pass", "price": 0.10, "site": "http://localhost:8001"}}
    return rules.RunState(agent="A", task_budget=kw.pop("task_budget", 0.50), seen=seen, **kw)


# ---------------------------------------------------------------- config.py

def test_default_network_is_base_sepolia(config):
    net = config.load_network()
    assert (net.name, net.caip2, net.usdc_decimals) == ("base-sepolia", "eip155:84532", 6)
    assert net.facilitator_url == "https://x402.org/facilitator"
    assert net.usdc_address.lower() == "0x036cbd53842c5426634e7929541ec2318f3dcf7e"


def test_mainnet_refused_without_note(config, monkeypatch):
    monkeypatch.setenv("NETWORK", "base-mainnet")
    with pytest.raises(SystemExit, match="MAINNET_NOTE_SENT"):
        config.load_network()


def test_mainnet_allowed_with_note(config, monkeypatch):
    monkeypatch.setenv("NETWORK", "base-mainnet")
    monkeypatch.setenv("MAINNET_NOTE_SENT", "2026-12-16")
    assert config.load_network().caip2 == "eip155:8453"


def test_unknown_network_refused(config, monkeypatch):
    monkeypatch.setenv("NETWORK", "solana")
    with pytest.raises(SystemExit):
        config.load_network()


def test_limits_match_architecture(config):
    assert (config.BUDGET_PER_TASK, config.BUDGET_TOTAL, config.APPROVAL_OVER) == (0.50, 2.00, 0.10)
    assert (config.PASS_MIN, config.PASS_MAX, config.MAX_TOOL_CALLS) == (0.01, 0.15, 15)
    assert (config.QUESTIONS_PER_PASS, config.ANSWER_MAX_WORDS, config.COPY_NGRAM) == (3, 30, 8)


# ---------------------------------------------------------------- error codes and RuleError

def test_all_error_codes_defined(rules):
    expected = {"BUDGET_EXCEEDED", "PRICE_TOO_HIGH", "UNKNOWN_ARTICLE", "APPROVAL_DENIED",
                "PRICE_MISMATCH", "ADDRESS_MISMATCH", "WRONG_NETWORK", "NOT_PAID",
                "ARTICLE_CHECK_FAILED", "ANSWER_NOT_ALLOWED", "TOOL_LIMIT", "SITE_BLOCKED", "BAD_TOKEN"}
    assert set(rules.ERROR_CODES) == expected
    for code in expected:
        assert getattr(rules, code) == code


def test_rule_error_carries_code_and_detail(rules):
    e = rules.RuleError("BAD_TOKEN", "pass token not accepted")
    assert (e.code, e.detail) == ("BAD_TOKEN", "pass token not accepted")
    assert rules.RuleError("APPROVAL_DENIED").detail == ""


def test_run_state_defaults(rules):
    st = rules.RunState(agent="B", task_budget=0.5, seen={})
    assert (st.spent, st.spent_total, st.tool_calls, st.receipts, st.blocked_sites) == (0.0, 0.0, 0, [], set())


# ---------------------------------------------------------------- count_tool_call

def test_fifteen_tool_calls_allowed_sixteenth_refused(rules):
    st = state(rules)
    for _ in range(15):
        rules.count_tool_call(st)
    assert code_of(rules, rules.count_tool_call, st) == "TOOL_LIMIT"


# ---------------------------------------------------------------- check_purchase

def test_purchase_ok_returns_seen_entry(rules):
    assert rules.check_purchase(state(rules), "P-2", 0.20)["id"] == "P-2"


def test_purchase_not_in_search_is_unknown(rules):
    assert code_of(rules, rules.check_purchase, state(rules), "P-777", 0.20) == "UNKNOWN_ARTICLE"


@pytest.mark.parametrize("price", [0.25, 0.0, -0.10])
def test_purchase_price_above_listing_or_not_positive(rules, price):
    assert code_of(rules, rules.check_purchase, state(rules), "P-2", price) == "PRICE_TOO_HIGH"


def test_purchase_over_task_budget(rules):
    assert code_of(rules, rules.check_purchase, state(rules), "P-EXP", 0.75) == "BUDGET_EXCEEDED"


def test_purchase_over_task_budget_after_spending(rules):
    st = state(rules, spent=0.40)
    assert code_of(rules, rules.check_purchase, st, "P-2", 0.20) == "BUDGET_EXCEEDED"


def test_task_budget_never_above_budget_per_task(rules):
    st = state(rules, task_budget=5.0, spent=0.40)
    assert code_of(rules, rules.check_purchase, st, "P-2", 0.20) == "BUDGET_EXCEEDED"


def test_purchase_over_total_budget(rules):
    st = state(rules, spent_total=1.90)
    assert code_of(rules, rules.check_purchase, st, "P-2", 0.20) == "BUDGET_EXCEEDED"


def test_purchase_exactly_at_budget_is_allowed(rules):
    rules.check_purchase(state(rules, spent=0.30), "P-2", 0.20)          # 0.30 + 0.20 == 0.50
    rules.check_purchase(state(rules, spent_total=1.80), "P-2", 0.20)    # 1.80 + 0.20 == 2.00


def test_purchase_from_blocked_site(rules):
    st = state(rules)
    st.blocked_sites.add(SITE)
    assert code_of(rules, rules.check_purchase, st, "P-2", 0.20) == "SITE_BLOCKED"
    rules.check_purchase(st, "R-1", 0.10)  # other sites still fine


# ---------------------------------------------------------------- needs_approval / ask_human

@pytest.mark.parametrize("price,expected", [(0.05, False), (0.10, False), (0.11, True), (0.20, True)])
def test_needs_approval_only_over_ten_cents(rules, price, expected):
    assert rules.needs_approval(price) is expected


@pytest.mark.parametrize("reply,expected", [("y", True), ("YES ", True), ("n", False), ("", False),
                                            ("sure", False), ("y please", False)])
def test_ask_human(rules, reply, expected):
    prompts = []
    assert rules.ask_human("P-2", 0.20, lambda p: prompts.append(p) or reply) is expected
    assert "P-2" in prompts[0] and "0.20" in prompts[0]


def test_ask_human_no_input_is_no(rules):
    def eof(_):
        raise EOFError
    assert rules.ask_human("P-2", 0.20, eof) is False


# ---------------------------------------------------------------- check_402

def test_402_matching_passes(rules):
    rules.check_402(0.20, SELLER, 0.1 + 0.1, SELLER.upper().replace("0X", "0x"), "eip155:84532")
    rules.check_402(0.20, SELLER, 0.20, SELLER, "base-sepolia")


def test_402_price_changed(rules):
    assert code_of(rules, rules.check_402, 0.20, SELLER, 0.45, SELLER, "eip155:84532") == "PRICE_MISMATCH"


def test_402_cheaper_is_still_a_mismatch(rules):
    assert code_of(rules, rules.check_402, 0.20, SELLER, 0.19, SELLER, "eip155:84532") == "PRICE_MISMATCH"


def test_402_other_address(rules):
    other = "0x" + "cd" * 20
    assert code_of(rules, rules.check_402, 0.20, SELLER, 0.20, other, "eip155:84532") == "ADDRESS_MISMATCH"


def test_402_other_network(rules):
    assert code_of(rules, rules.check_402, 0.20, SELLER, 0.20, SELLER, "eip155:8453") == "WRONG_NETWORK"


# ---------------------------------------------------------------- check_article

PREVIEW = {"product_names": ["Laptop X", "Laptop Y"], "answers_allowed": True}


def test_article_ok_case_insensitive(rules):
    rules.check_article("We tested laptop x and LAPTOP Y.", PREVIEW)


@pytest.mark.parametrize("text", ["", "   \n", None])
def test_article_empty(rules, text):
    assert code_of(rules, rules.check_article, text, PREVIEW) == "ARTICLE_CHECK_FAILED"


def test_article_missing_product(rules):
    assert code_of(rules, rules.check_article, "Only Laptop X here.", PREVIEW) == "ARTICLE_CHECK_FAILED"


# ---------------------------------------------------------------- check_service_start

def bought(rules, article_id="P-2"):
    st = state(rules)
    st.receipts.append(types.SimpleNamespace(resource=f"{SITE}/articles/{article_id}"))
    return st


def test_service_start_ok(rules):
    rules.check_service_start(bought(rules), "P-2", 0.10, PREVIEW)


def test_service_start_not_bought(rules):
    assert code_of(rules, rules.check_service_start, state(rules), "P-2", 0.10, PREVIEW) == "ANSWER_NOT_ALLOWED"


def test_service_start_other_article_bought(rules):
    st = bought(rules, "P-1")
    assert code_of(rules, rules.check_service_start, st, "P-2", 0.10, PREVIEW) == "ANSWER_NOT_ALLOWED"


def test_service_start_answers_not_allowed(rules):
    preview = {**PREVIEW, "answers_allowed": False}
    assert code_of(rules, rules.check_service_start, bought(rules), "P-2", 0.10, preview) == "ANSWER_NOT_ALLOWED"


@pytest.mark.parametrize("price", [0.0, 0.009, 0.16, 0.20])
def test_service_start_price_out_of_range(rules, price):
    assert code_of(rules, rules.check_service_start, bought(rules), "P-2", price, PREVIEW) == "ANSWER_NOT_ALLOWED"


@pytest.mark.parametrize("price", [0.01, 0.15])
def test_service_start_price_edges_allowed(rules, price):
    rules.check_service_start(bought(rules), "P-2", price, PREVIEW)


# ---------------------------------------------------------------- check_answer

ARTICLE = ("Laptop X had the best battery in our tests, lasting eleven hours of video playback "
           "while weighing only 1.3 kg, which makes it our pick for students on a budget.")


def test_answer_ok(rules):
    rules.check_answer("Laptop X, about eleven hours of video, and it is light.", ARTICLE)


def test_answer_thirty_words_ok_thirty_one_refused(rules):
    rules.check_answer("word " * 30, ARTICLE)
    assert code_of(rules, rules.check_answer, "word " * 31, ARTICLE) == "ANSWER_NOT_ALLOWED"


def test_answer_seven_copied_words_ok(rules):
    rules.check_answer("Yes: the best battery in our tests, lasting long.", ARTICLE)  # 7-word run


def test_answer_eight_copied_words_refused(rules):
    answer = "Yes, the best battery in our tests, lasting eleven."
    assert code_of(rules, rules.check_answer, answer, ARTICLE) == "ANSWER_NOT_ALLOWED"


def test_answer_copy_check_ignores_case_and_punctuation(rules):
    answer = "LAPTOP-X... had THE best battery; in our tests!"
    assert code_of(rules, rules.check_answer, answer, ARTICLE) == "ANSWER_NOT_ALLOWED"


# ---------------------------------------------------------------- record_loss

def test_record_loss_blocks_site_and_keeps_spend(rules):
    st = state(rules, spent=0.20, spent_total=0.20)
    rules.record_loss(st, SITE, 0.20)
    assert SITE in st.blocked_sites and st.spent == 0.20
    assert code_of(rules, rules.check_purchase, st, "P-2", 0.20) == "SITE_BLOCKED"


# ---------------------------------------------------------------- wallet.py (fake seller, no network)

class FakeSeller:
    """Answers like an x402 seller: 402 first, then a settled 200 for a signed retry."""

    def __init__(self, network, amount=200_000, pay_to=SELLER, asset=None, settle_ok=True):
        self.network, self.amount, self.pay_to = network, amount, pay_to
        self.asset, self.settle_ok = asset, settle_ok
        self.requests, self.signed = [], []

    def __call__(self, request):
        from x402.http.utils import (decode_payment_signature_header, encode_payment_required_header,
                                     encode_payment_response_header)
        from x402.schemas import PaymentRequired, PaymentRequirements, SettleResponse
        self.requests.append(request)
        sig = request.headers.get("PAYMENT-SIGNATURE")
        if not sig:
            pr = PaymentRequired(accepts=[PaymentRequirements(
                scheme="exact", network=self.network.caip2, asset=self.asset or self.network.usdc_address,
                amount=str(self.amount), pay_to=self.pay_to, max_timeout_seconds=60,
                extra={"name": "USDC", "version": "2"})])
            return httpx.Response(402, headers={"PAYMENT-REQUIRED": encode_payment_required_header(pr)})
        self.signed.append(decode_payment_signature_header(sig))
        settle = SettleResponse(success=self.settle_ok, transaction="0x" + "9" * 64 if self.settle_ok else "",
                                network=self.network.caip2, payer=PAYER,
                                error_reason=None if self.settle_ok else "insufficient_funds")
        return httpx.Response(200 if self.settle_ok else 402, json={"id": "P-2", "title": "T", "text": "Laptop X"},
                              headers={"PAYMENT-RESPONSE": encode_payment_response_header(settle)})


@pytest.fixture
def wallet(monkeypatch):
    from eth_account import Account
    monkeypatch.setenv("TEST_WALLET_KEY", Account.create().key.hex())  # throwaway, never funded
    return importlib.import_module("wallet")


def buy_from(wallet, monkeypatch, seller, price=0.20, pay_to=SELLER):
    real_client = httpx.Client
    monkeypatch.setattr(wallet.httpx, "Client",
                        lambda **kw: real_client(transport=httpx.MockTransport(seller), **kw))
    return wallet.Wallet("TEST_WALLET_KEY").buy(f"{SITE}/articles/P-2", price, pay_to)


def test_wallet_buys_once_and_returns_receipt(wallet, config, monkeypatch):
    seller = FakeSeller(config.load_network())
    data, receipt = buy_from(wallet, monkeypatch, seller)
    assert data["id"] == "P-2" and len(seller.requests) == 2 and len(seller.signed) == 1
    assert seller.signed[0].accepted.amount == "200000" and seller.signed[0].accepted.pay_to == SELLER
    assert (receipt.tx_hash, receipt.pay_to, receipt.amount) == ("0x" + "9" * 64, SELLER, 0.20)
    assert (receipt.network, receipt.resource) == ("eip155:84532", f"{SITE}/articles/P-2")


@pytest.mark.parametrize("change,code", [
    ({"amount": 450_000}, "PRICE_MISMATCH"),
    ({"pay_to": "0x" + "cd" * 20}, "ADDRESS_MISMATCH"),
    ({"asset": "0x" + "ee" * 20}, "PRICE_MISMATCH"),
])
def test_wallet_stops_before_signing(wallet, config, rules, monkeypatch, change, code):
    seller = FakeSeller(config.load_network(), **change)
    assert code_of(rules, buy_from, wallet, monkeypatch, seller) == code
    assert len(seller.requests) == 1 and seller.signed == []


def test_wallet_refuses_other_network(wallet, config, rules, monkeypatch):
    seller = FakeSeller(config.NETWORKS["base-mainnet"])
    assert code_of(rules, buy_from, wallet, monkeypatch, seller) == "WRONG_NETWORK"
    assert seller.signed == []


def test_wallet_failed_settlement_is_not_paid(wallet, config, rules, monkeypatch):
    seller = FakeSeller(config.load_network(), settle_ok=False)
    assert code_of(rules, buy_from, wallet, monkeypatch, seller) == "NOT_PAID"
    assert len(seller.signed) == 1  # signed once, never retried


def test_wallet_never_exposes_key(wallet):
    w = wallet.Wallet("TEST_WALLET_KEY")
    key = os.environ["TEST_WALLET_KEY"]
    assert key.removeprefix("0x") not in repr(w) + str(vars(w))


def test_wallet_missing_key(wallet, monkeypatch):
    monkeypatch.delenv("TEST_WALLET_KEY")
    with pytest.raises(ValueError, match="TEST_WALLET_KEY"):
        wallet.Wallet("TEST_WALLET_KEY")


# ---------------------------------------------------------------- chain_check.py (fake chain, no network)

TX = "0x" + "12" * 32


@pytest.fixture
def chain(monkeypatch):
    cc = importlib.import_module("chain_check")
    monkeypatch.setattr(cc, "POLL_SECONDS", 0.001)
    monkeypatch.setattr(cc, "WAIT_SECONDS", 0.05)
    return cc


def transfer(cc, network, frm=PAYER, to=SELLER, units=200_000, token=None):
    from hexbytes import HexBytes
    pad = lambda a: HexBytes("0x" + "00" * 12 + a[2:])
    return {"address": token or network.usdc_address,
            "topics": [HexBytes("0x" + cc.TRANSFER_TOPIC), pad(frm), pad(to)],
            "data": HexBytes(units.to_bytes(32, "big"))}


def fake_chain(cc, monkeypatch, tx_receipt, missing=0):
    from web3.exceptions import TransactionNotFound
    calls = {"n": 0}

    def get(_hash):
        calls["n"] += 1
        if calls["n"] <= missing:
            raise TransactionNotFound("not yet")
        return tx_receipt
    monkeypatch.setattr(cc, "_w3", types.SimpleNamespace(eth=types.SimpleNamespace(get_transaction_receipt=get)))


def receipt(network="eip155:84532", tx=TX):
    return types.SimpleNamespace(tx_hash=tx, network=network)


def test_chain_good_transfer(chain, config, monkeypatch):
    fake_chain(chain, monkeypatch, {"status": 1, "logs": [transfer(chain, config.load_network())]})
    chain.verify(receipt(), PAYER.upper().replace("0X", "0x"), SELLER, 0.20)


def test_chain_waits_for_new_tx(chain, config, monkeypatch):
    fake_chain(chain, monkeypatch, {"status": 1, "logs": [transfer(chain, config.load_network())]}, missing=3)
    chain.verify(receipt(), PAYER, SELLER, 0.20)


@pytest.mark.parametrize("status,log_change", [
    (0, {}),                                 # reverted
    (1, {"units": 100_000}),                 # wrong amount
    (1, {"to": "0x" + "cd" * 20}),           # wrong pay-to
    (1, {"frm": "0x" + "cd" * 20}),          # wrong payer
    (1, {"token": "0x" + "ee" * 20}),        # not USDC
    (1, None),                               # no transfer at all
])
def test_chain_not_paid(chain, config, rules, monkeypatch, status, log_change):
    logs = [] if log_change is None else [transfer(chain, config.load_network(), **log_change)]
    fake_chain(chain, monkeypatch, {"status": status, "logs": logs})
    assert code_of(rules, chain.verify, receipt(), PAYER, SELLER, 0.20) == "NOT_PAID"


def test_chain_tx_never_appears(chain, rules, monkeypatch):
    fake_chain(chain, monkeypatch, None, missing=10 ** 6)
    assert code_of(rules, chain.verify, receipt(), PAYER, SELLER, 0.20) == "NOT_PAID"


@pytest.mark.parametrize("r", [receipt(network="eip155:8453"), receipt(tx="hello")])
def test_chain_bad_receipt(chain, rules, r):
    assert code_of(rules, chain.verify, r, PAYER, SELLER, 0.20) == "NOT_PAID"
