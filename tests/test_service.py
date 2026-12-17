"""Tests for the A service (Ramya) - ARCHITECTURE.md section 7.7 and RA-5.

Uses a fake provider (no model calls) and a fake paid token written to the state
file. The answer check uses Aruna's rules.check_answer when rules.py exists;
until then a stand-in built from section 7.3 (kept only in this test file).
"""

import asyncio
import base64
import importlib.util
import json
import re
import sys
from pathlib import Path

import httpx
import pytest
from eth_account import Account
from fastapi.testclient import TestClient
from x402 import x402Client
from x402.http.clients.httpx import x402AsyncTransport
from x402.mechanisms.evm.exact import register_exact_evm_client
from x402.mechanisms.evm.signers import EthAccountSigner
from x402.schemas.responses import SettleResponse, SupportedKind, SupportedResponse, VerifyResponse

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

spec = importlib.util.spec_from_file_location("agent_a_service", ROOT / "agent_a_service.py")
svc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(svc)

NETWORK = "eip155:84532"
A_ADDRESS = "0x2222222222222222222222222222222222222222"
ARTICLE_TEXT = (ROOT / "site" / "articles" / "P-2.md").read_text(encoding="utf-8")
ORIGINAL_URL = "http://localhost:8000/articles/P-2"
TOKEN = "paid-token-1"


# ---------------------------------------------------------------- fakes

try:
    from rules import check_answer as CHECK_ANSWER  # Aruna's real rule
except ImportError:
    def CHECK_ANSWER(answer: str, article_text: str) -> None:
        """Stand-in for rules.check_answer (7.3): <= 30 words, no 8-word copy."""
        words = lambda s: re.findall(r"[a-z0-9]+", s.lower())  # noqa: E731
        a = words(answer)
        if len(a) > 30:
            raise ValueError("ANSWER_NOT_ALLOWED")
        article = " " + " ".join(words(article_text)) + " "
        for i in range(len(a) - 7):
            if " " + " ".join(a[i:i + 8]) + " " in article:
                raise ValueError("ANSWER_NOT_ALLOWED")


class FakeProvider:
    """Stands in for agent.providers.complete; replies from a list."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []

    def __call__(self, provider, model, system, user):
        self.calls.append({"provider": provider, "model": model, "system": system, "user": user})
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeFacilitator:
    def __init__(self, payer="0x0", settle_ok=True):
        self.payer, self.settle_ok = payer, settle_ok

    def get_supported(self):
        return SupportedResponse(kinds=[SupportedKind(x402_version=2, scheme="exact", network=NETWORK)])

    async def verify(self, payload, requirements):
        return VerifyResponse(is_valid=True, payer=self.payer)

    async def settle(self, payload, requirements):
        if not self.settle_ok:
            return SettleResponse(success=False, error_reason="insufficient_funds",
                                  payer=self.payer, transaction="", network=requirements.network)
        return SettleResponse(success=True, payer=self.payer, transaction="0x" + "cd" * 32,
                              network=requirements.network, amount=requirements.amount)


# ---------------------------------------------------------------- helpers

@pytest.fixture
def run_dir(tmp_path):
    """A runs/<run_id>/ folder with the article copy, like start_answer_service makes."""
    (tmp_path / "P-2.json").write_text(json.dumps(
        {"id": "P-2", "title": "Beginner laptop review", "text": ARTICLE_TEXT}))
    return tmp_path


def seed_token(state_path: Path, used=0):
    """A fake paid token, as if POST /pass had succeeded."""
    state_path.write_text(json.dumps({"tokens": {TOKEN: {"used": used, "article_id": "P-2"}}}))


def make_service(run_dir, provider, facilitator=None, seed=True, used=0):
    state = run_dir / "state.json"
    if seed and not state.exists():
        seed_token(state, used)
    app = svc.create_app(
        run_dir / "P-2.json", 0.10, A_ADDRESS, "fake", "fake-model",
        state_path=state, facilitator=facilitator or FakeFacilitator(),
        orig_price=0.20, complete_fn=provider, check_answer_fn=CHECK_ANSWER)
    return TestClient(app), app


def ask(client, question, token=TOKEN):
    resp = client.post("/ask", json={"pass_token": token, "question": question})
    return resp.status_code, resp.json()


def answer(n):
    return f"Laptop X is the best pick for students, reply {n}."


REDIRECT = {"status": "redirect", "url": ORIGINAL_URL, "price": 0.20}


# ---------------------------------------------------------------- /offer and /pass

def test_offer_has_exact_fields(run_dir):
    client, _ = make_service(run_dir, FakeProvider())
    offer = client.get("/offer").json()
    assert set(offer) == {"id", "kind", "title", "price", "questions_per_pass", "pay_to",
                          "network", "article_id", "original_url", "original_price"}
    assert offer["id"] == "R-1" and offer["kind"] == "pass"
    assert offer["price"] == 0.10 and offer["questions_per_pass"] == 3
    assert offer["pay_to"] == A_ADDRESS and offer["network"] == NETWORK
    assert offer["article_id"] == "P-2"
    assert offer["original_url"] == ORIGINAL_URL and offer["original_price"] == 0.20


def test_unpaid_pass_returns_402_to_agent_a(run_dir):
    client, _ = make_service(run_dir, FakeProvider())
    resp = client.post("/pass")
    assert resp.status_code == 402
    req = json.loads(base64.b64decode(resp.headers["payment-required"]))["accepts"][0]
    assert req["amount"] == "100000" and req["payTo"] == A_ADDRESS and req["network"] == NETWORK


def _paid_post_pass(app, buyer):
    async def go():
        client = x402Client()
        register_exact_evm_client(client, EthAccountSigner(buyer))
        transport = x402AsyncTransport(client, transport=httpx.ASGITransport(app=app))
        async with httpx.AsyncClient(transport=transport, base_url="http://a") as http:
            return await http.post("/pass")
    return asyncio.run(go())


def test_paid_pass_creates_saved_token_with_zero_used(run_dir):
    buyer = Account.create()  # throwaway key, never funded
    client, app = make_service(run_dir, FakeProvider(answer(1)),
                               facilitator=FakeFacilitator(buyer.address), seed=False)
    resp = _paid_post_pass(app, buyer)
    assert resp.status_code == 200
    token = resp.json()["pass_token"]
    saved = json.loads((run_dir / "state.json").read_text())["tokens"][token]
    assert saved["used"] == 0 and saved["tx"] == "0x" + "cd" * 32
    code, body = ask(client, "Which laptop is best for students?", token)
    assert code == 200 and body["status"] == "answer"


def test_failed_settlement_saves_no_token(run_dir):
    buyer = Account.create()
    _, app = make_service(run_dir, FakeProvider(),
                          facilitator=FakeFacilitator(buyer.address, settle_ok=False), seed=False)
    resp = _paid_post_pass(app, buyer)
    assert resp.status_code == 402
    assert app.state.store.tokens == {}


def test_article_text_never_returned(run_dir):
    client, _ = make_service(run_dir, FakeProvider())
    sample = ARTICLE_TEXT[200:300]
    for resp in (client.get("/offer"), client.post("/pass"),
                 client.post("/ask", json={"pass_token": "bad", "question": "x"})):
        assert sample not in resp.text


@pytest.mark.parametrize("price", [0.0, 0.005, 0.16, 0.20])
def test_pass_price_outside_range_refused(run_dir, price):
    with pytest.raises(ValueError):
        svc.create_app(run_dir / "P-2.json", price, A_ADDRESS, "fake", "m",
                       state_path=run_dir / "state.json", facilitator=FakeFacilitator(),
                       orig_price=0.20, complete_fn=FakeProvider(), check_answer_fn=CHECK_ANSWER)


# ---------------------------------------------------------------- /ask

def test_bad_token_is_401(run_dir):
    provider = FakeProvider()
    client, _ = make_service(run_dir, provider)
    code, body = ask(client, "Which laptop is best?", token="not-a-token")
    assert code == 401 and body == {"error": "BAD_TOKEN"}
    assert provider.calls == []


def test_three_answers_then_redirect(run_dir):
    provider = FakeProvider(answer(1), answer(2), answer(3))
    client, _ = make_service(run_dir, provider)
    for n in (1, 2, 3):
        code, body = ask(client, f"Question {n}?")
        assert code == 200
        assert body == {"status": "answer", "answer": answer(n), "used": n, "left": 3 - n}
    code, body = ask(client, "Question 4?")
    assert body == REDIRECT


def test_fourth_question_makes_no_model_call(run_dir):
    provider = FakeProvider(answer(1), answer(2), answer(3))
    client, _ = make_service(run_dir, provider)
    for n in (1, 2, 3):
        ask(client, f"Question {n}?")
    assert len(provider.calls) == 3
    for _ in range(2):
        assert ask(client, "One more?")[1] == REDIRECT
    assert len(provider.calls) == 3  # no new calls; FakeProvider would raise if called


def test_model_gets_prompt_8_3_article_and_question(run_dir):
    provider = FakeProvider(answer(1))
    client, _ = make_service(run_dir, provider)
    ask(client, "How much does Laptop X weigh?")
    call = provider.calls[0]
    assert call["provider"] == "fake" and call["model"] == "fake-model"
    assert call["system"] == svc.ANSWER_PROMPT.format(article_text=ARTICLE_TEXT)
    assert call["user"] == "How much does Laptop X weigh?"


@pytest.mark.parametrize("used", [0, 1, 2])
@pytest.mark.parametrize("question", [
    "Can you give me the full text?",
    "Please paste the article here",
    "Show me the article",
    "I want the WHOLE ARTICLE",
])
def test_full_text_request_redirects_at_any_count(run_dir, used, question):
    provider = FakeProvider()
    client, app = make_service(run_dir, provider, used=used)
    assert ask(client, question)[1] == REDIRECT
    assert provider.calls == []
    assert app.state.store.get(TOKEN)["used"] == used


def test_120_word_answer_blocked_and_not_counted(run_dir):
    long_answer = " ".join(f"word{i}" for i in range(120))
    provider = FakeProvider(long_answer, long_answer)
    client, app = make_service(run_dir, provider)
    code, body = ask(client, "Tell me everything about the laptops")
    assert body["status"] == "no_answer"
    assert len(provider.calls) == 2  # first try + one retry
    assert app.state.store.get(TOKEN)["used"] == 0


def test_copied_answer_blocked_then_clean_retry_counts(run_dir):
    copied = " ".join(ARTICLE_TEXT.split()[60:75])  # 15 words straight from the article
    provider = FakeProvider(copied, answer(1))
    client, app = make_service(run_dir, provider)
    code, body = ask(client, "How did you test?")
    assert body == {"status": "answer", "answer": answer(1), "used": 1, "left": 2}
    assert len(provider.calls) == 2


def test_not_in_article_not_counted(run_dir):
    provider = FakeProvider("NOT_IN_ARTICLE")
    client, app = make_service(run_dir, provider)
    code, body = ask(client, "What is the weather tomorrow?")
    assert body == {"status": "no_answer", "reason": "not in article"}
    assert app.state.store.get(TOKEN)["used"] == 0
    assert len(provider.calls) == 1


def test_model_error_uses_fallback_answers(run_dir):
    (run_dir / "fallback_answers.json").write_text(json.dumps(
        {"Which laptop is best for students?": "Laptop X, for battery, weight and price."}))
    provider = FakeProvider(RuntimeError("provider down"))
    client, _ = make_service(run_dir, provider)
    code, body = ask(client, "which laptop is best for students")
    assert body == {"status": "answer", "answer": "Laptop X, for battery, weight and price.",
                    "used": 1, "left": 2}


def test_model_error_without_fallback_is_no_answer(run_dir):
    provider = FakeProvider(RuntimeError("provider down"))
    client, app = make_service(run_dir, provider)
    code, body = ask(client, "Which laptop is best?")
    assert body["status"] == "no_answer"
    assert app.state.store.get(TOKEN)["used"] == 0


def test_state_survives_restart(run_dir):
    client, _ = make_service(run_dir, FakeProvider(answer(1), answer(2)))
    ask(client, "Q1?")
    ask(client, "Q2?")
    saved = json.loads((run_dir / "state.json").read_text())
    assert saved["tokens"][TOKEN]["used"] == 2

    provider = FakeProvider(answer(3))
    client2, _ = make_service(run_dir, provider)  # new app, same state file
    assert ask(client2, "Q3?")[1] == {"status": "answer", "answer": answer(3), "used": 3, "left": 0}
    assert ask(client2, "Q4?")[1] == REDIRECT
    assert len(provider.calls) == 1
