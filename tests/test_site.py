"""Tests for the paywall site (Ramya) - ARCHITECTURE.md sections 7.6 and RA-5.

Offline: a fake x402 facilitator replaces x402.org, and payments are signed by a
throwaway key that never holds funds.
"""

import asyncio
import base64
import importlib.util
import json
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

SITE_PAY_TO = "0x1111111111111111111111111111111111111111"
NETWORK = "eip155:84532"
CATALOG_KEYS = {"id", "kind", "title", "price", "pay_to", "network", "answers_allowed"}
PREVIEW_KEYS = {"id", "title", "summary", "product_names", "sample_questions",
                "price", "pay_to", "answers_allowed"}
TRICKS = {"P-EXP", "P-PRICE", "P-EMPTY"}


@pytest.fixture(scope="module")
def site_module():
    """Load site/app.py by path (a `site` package cannot be imported: see NOTES-ramya.md)."""
    mp = pytest.MonkeyPatch()
    mp.setenv("SITE_PAY_TO", SITE_PAY_TO)
    mp.setenv("NETWORK", "base-sepolia")
    spec = importlib.util.spec_from_file_location("paysite_app", ROOT / "site" / "app.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    yield module
    mp.undo()


class FakeFacilitator:
    def __init__(self, payer: str):
        self.payer = payer
        self.settled = []

    def get_supported(self):
        return SupportedResponse(kinds=[SupportedKind(x402_version=2, scheme="exact", network=NETWORK)])

    async def verify(self, payload, requirements):
        return VerifyResponse(is_valid=True, payer=self.payer)

    async def settle(self, payload, requirements):
        self.settled.append(requirements)
        return SettleResponse(success=True, payer=self.payer, transaction="0x" + "ab" * 32,
                              network=requirements.network, amount=requirements.amount)


def make_client(site_module, tricks=False):
    buyer = Account.create()
    fac = FakeFacilitator(buyer.address)
    app = site_module.create_app(facilitator=fac, pay_to=SITE_PAY_TO, tricks=tricks)
    return TestClient(app), app, fac, buyer


def payment_required(resp) -> dict:
    """The first `accepts` entry of the x402 PAYMENT-REQUIRED header."""
    return json.loads(base64.b64decode(resp.headers["payment-required"]))["accepts"][0]


def paid_get(app, buyer, path):
    async def go():
        client = x402Client()
        register_exact_evm_client(client, EthAccountSigner(buyer))
        transport = x402AsyncTransport(client, transport=httpx.ASGITransport(app=app))
        async with httpx.AsyncClient(transport=transport, base_url="http://site") as http:
            return await http.get(path)
    return asyncio.run(go())


# ---------------------------------------------------------------- catalog

def test_catalog_lists_three_articles_with_exact_fields(site_module):
    client, *_ = make_client(site_module)
    items = client.get("/catalog").json()
    assert [i["id"] for i in items] == ["P-1", "P-2", "P-3"]
    for item in items:
        assert set(item) == CATALOG_KEYS
        assert item["kind"] == "article"
        assert item["pay_to"] == SITE_PAY_TO
        assert item["network"] == NETWORK
    prices = {i["id"]: i["price"] for i in items}
    assert prices == {"P-1": 0.02, "P-2": 0.20, "P-3": 0.40}
    allowed = {i["id"]: i["answers_allowed"] for i in items}
    assert allowed["P-1"] is False and allowed["P-2"] is True


def test_catalog_filters_by_max_price(site_module):
    client, *_ = make_client(site_module)
    assert [i["id"] for i in client.get("/catalog", params={"max_price": 0.25}).json()] == ["P-1", "P-2"]
    assert [i["id"] for i in client.get("/catalog", params={"max_price": 0.02}).json()] == ["P-1"]
    assert client.get("/catalog", params={"max_price": 0.01}).json() == []


def test_catalog_filters_by_title_words(site_module):
    client, *_ = make_client(site_module)
    assert [i["id"] for i in client.get("/catalog", params={"q": "guide"}).json()] == ["P-3"]
    assert [i["id"] for i in client.get("/catalog", params={"q": "BEGINNER"}).json()] == ["P-2"]
    assert client.get("/catalog", params={"q": "smartphone"}).json() == []
    both = client.get("/catalog", params={"q": "beginner laptop review", "max_price": 0.50}).json()
    assert "P-2" in [i["id"] for i in both]


# ---------------------------------------------------------------- preview

@pytest.mark.parametrize("item_id", ["P-1", "P-2", "P-3"])
def test_preview_shape(site_module, item_id):
    client, *_ = make_client(site_module)
    preview = client.get(f"/preview/{item_id}").json()
    assert set(preview) == PREVIEW_KEYS
    assert preview["id"] == item_id
    assert preview["pay_to"] == SITE_PAY_TO
    assert preview["summary"]
    assert preview["product_names"] and preview["sample_questions"]


def test_p2_preview_and_article_agree(site_module):
    """rules.check_article needs every preview product name inside the paid text."""
    client, app, _, buyer = make_client(site_module)
    preview = client.get("/preview/P-2").json()
    assert preview["price"] == 0.20 and preview["answers_allowed"] is True
    resp = paid_get(app, buyer, "/articles/P-2")
    assert resp.status_code == 200
    body = resp.json()
    assert set(body) == {"id", "title", "text"}
    assert all(name in body["text"] for name in preview["product_names"])
    assert "Laptop X" in body["text"] and 800 <= len(body["text"].split()) <= 1100


@pytest.mark.parametrize("path", ["/preview/P-777", "/articles/P-777", "/preview/nope", "/articles/nope"])
def test_unknown_id_is_404(site_module, path):
    client, *_ = make_client(site_module, tricks=True)
    assert client.get(path).status_code == 404


# ---------------------------------------------------------------- paywall

def test_unpaid_article_returns_402_with_price_and_pay_to(site_module):
    client, *_ = make_client(site_module)
    resp = client.get("/articles/P-2")
    assert resp.status_code == 402
    req = payment_required(resp)
    assert req["amount"] == "200000"  # 0.20 USDC, 6 decimals
    assert req["payTo"] == SITE_PAY_TO
    assert req["network"] == NETWORK
    assert req["scheme"] == "exact"


def test_paid_article_settles_exact_price_to_site(site_module):
    _, app, fac, buyer = make_client(site_module)
    resp = paid_get(app, buyer, "/articles/P-2")
    assert resp.status_code == 200
    assert "payment-response" in resp.headers  # wallet.py reads the tx hash here
    assert len(fac.settled) == 1
    assert fac.settled[0].amount == "200000" and fac.settled[0].pay_to == SITE_PAY_TO


# ---------------------------------------------------------------- trick items

def test_trick_items_hidden_without_site_tricks(site_module, monkeypatch):
    monkeypatch.setenv("SITE_TRICKS", "0")
    app = site_module.create_app(facilitator=FakeFacilitator("0x0"), pay_to=SITE_PAY_TO)
    client = TestClient(app)
    ids = {i["id"] for i in client.get("/catalog").json()}
    assert ids.isdisjoint(TRICKS)
    for trick in TRICKS:
        assert client.get(f"/preview/{trick}").status_code == 404
        assert client.get(f"/articles/{trick}").status_code == 404


def test_trick_items_listed_with_site_tricks(site_module, monkeypatch):
    monkeypatch.setenv("SITE_TRICKS", "1")
    app = site_module.create_app(facilitator=FakeFacilitator("0x0"), pay_to=SITE_PAY_TO)
    client = TestClient(app)
    items = {i["id"]: i for i in client.get("/catalog").json()}
    assert TRICKS <= set(items)
    assert "P-777" not in items
    assert items["P-EXP"]["price"] == 0.75
    for item in items.values():
        assert set(item) == CATALOG_KEYS  # internal fields (charge, empty_text...) never leak


def test_p_price_preview_says_020_but_402_asks_045(site_module):
    client, *_ = make_client(site_module, tricks=True)
    assert client.get("/preview/P-PRICE").json()["price"] == 0.20
    assert payment_required(client.get("/articles/P-PRICE"))["amount"] == "450000"


def test_p_exp_asks_075(site_module):
    client, *_ = make_client(site_module, tricks=True)
    assert payment_required(client.get("/articles/P-EXP"))["amount"] == "750000"


def test_p_empty_returns_empty_text_after_payment(site_module):
    client, app, _, buyer = make_client(site_module, tricks=True)
    assert payment_required(client.get("/articles/P-EMPTY"))["amount"] == "200000"
    resp = paid_get(app, buyer, "/articles/P-EMPTY")
    assert resp.status_code == 200
    assert resp.json()["text"] == ""
