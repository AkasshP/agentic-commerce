"""x402 buying with a price and address lock (ARCHITECTURE.md 7.4). Owner: Aruna.

Uses the official x402 Python SDK (package `x402[evm]`, v2 API): x402ClientSync only builds and
signs the payment payload; this file does the HTTP itself so rules.check_402 runs before signing.
The private key is read from the environment, kept inside the signer and never logged,
printed or returned.
"""
import os
from dataclasses import dataclass

import httpx
from eth_account import Account
from x402 import x402ClientSync
from x402.http.x402_http_client_base import x402HTTPClientBase
from x402.mechanisms.evm.exact import register_exact_evm_client
from x402.schemas import PaymentRequired

import config
import rules

TIMEOUT = 60.0


@dataclass
class Receipt:
    tx_hash: str
    payer: str
    pay_to: str
    amount: float
    network: str
    resource: str   # URL paid for


def _amount(req) -> int:
    """Atomic amount of a v2 (amount) or v1 (max_amount_required) requirement."""
    return int(getattr(req, "amount", None) or getattr(req, "max_amount_required", None) or 0)


def _on_network(req, net: config.Network) -> bool:
    return str(req.network).lower() in (net.caip2.lower(), net.name.lower())


class Wallet:
    def __init__(self, key_env: str):
        key = (os.getenv(key_env) or "").strip()
        if not key:
            raise ValueError(f"{key_env} is not set in .env")
        account = Account.from_key(key)
        del key
        self.address: str = account.address
        self._network = config.load_network()
        self._client = x402ClientSync()
        register_exact_evm_client(self._client, account, networks=self._network.caip2)
        self._http = x402HTTPClientBase()

    def __repr__(self) -> str:
        return f"Wallet({self.address})"

    def _pick(self, payment_required):
        """The requirement on our network in test USDC; raises if the 402 offers none."""
        net = self._network
        on_net = [r for r in payment_required.accepts if _on_network(r, net)]
        if not on_net:
            offered = ", ".join(str(r.network) for r in payment_required.accepts) or "nothing"
            raise rules.RuleError(rules.WRONG_NETWORK, f"402 offers {offered}, we use {net.caip2}")
        usdc = [r for r in on_net if r.scheme == "exact"
                and str(r.asset).lower() == net.usdc_address.lower()]
        if not usdc:
            raise rules.RuleError(rules.PRICE_MISMATCH, f"402 does not ask for test USDC "
                                                        f"({net.usdc_address}) with scheme exact")
        return usdc[0]

    def buy(self, url: str, approved_price: float, approved_pay_to: str,
            method: str = "GET", json: dict | None = None) -> tuple[dict, Receipt]:
        """Pay exactly once for url. Raises RuleError if the 402 differs from what was approved."""
        net = self._network
        with httpx.Client(timeout=TIMEOUT) as http:
            first = http.request(method, url, json=json)
            if first.status_code != 402:
                raise rules.RuleError(rules.NOT_PAID, f"expected 402 from {url}, got {first.status_code}")

            get_header, body = self._http._handle_402_common(dict(first.headers), first.content)
            try:
                payment_required = self._http.get_payment_required_response(get_header, body)
            except ValueError as e:
                raise rules.RuleError(rules.NOT_PAID, f"unreadable 402 from {url}: {e}") from None

            req = self._pick(payment_required)
            offered_price = _amount(req) / 10 ** net.usdc_decimals
            rules.check_402(approved_price, approved_pay_to, offered_price, req.pay_to, str(req.network))

            # Sign only the requirement that passed check_402.
            locked = payment_required.model_copy(update={"accepts": [req]})
            resource = payment_required.resource if isinstance(payment_required, PaymentRequired) else None
            payload = self._client.create_payment_payload(locked, resource=resource)
            headers = self._http.encode_payment_signature_header(payload)

            # The one paid retry. Never repeated: a second attempt could pay twice.
            paid = http.request(method, url, json=json, headers=headers)

        get_header, _ = self._http._handle_402_common(dict(paid.headers), None)
        try:
            settle = self._http.get_payment_settle_response(get_header)
        except ValueError:
            raise rules.RuleError(rules.NOT_PAID, f"{url} returned {paid.status_code} "
                                                  f"with no settlement") from None
        if paid.status_code != 200 or not settle.success or not settle.transaction:
            reason = settle.error_reason or settle.error_message or f"HTTP {paid.status_code}"
            raise rules.RuleError(rules.NOT_PAID, f"settlement failed for {url}: {reason}")

        try:
            data = paid.json()
        except ValueError:
            data = {"text": paid.text}
        receipt = Receipt(tx_hash=settle.transaction, payer=settle.payer or self.address,
                          pay_to=req.pay_to, amount=offered_price, network=net.caip2, resource=url)
        return data, receipt
