"""On-chain proof of payment (ARCHITECTURE.md 7.5). Owner: Aruna.

A payment counts only if its transaction succeeded on our network (Base Sepolia by default) and
contains a USDC Transfer event payer -> pay_to of exactly the expected amount. What a site or a
model says never counts.
"""
import time

from web3 import Web3
from web3.exceptions import TransactionNotFound

import config
import rules

WAIT_SECONDS = 30      # how long to wait for a fresh tx to appear
POLL_SECONDS = 2
# keccak256("Transfer(address,address,uint256)")
TRANSFER_TOPIC = "ddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

_w3 = None


def _web3() -> Web3:
    global _w3
    if _w3 is None:
        _w3 = Web3(Web3.HTTPProvider(config.load_network().rpc_url, request_kwargs={"timeout": 15}))
    return _w3


def _hex(value) -> str:
    """bytes / HexBytes / "0x.." -> lowercase hex without 0x."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    return str(value).lower().removeprefix("0x")


def _topic_address(topic) -> str:
    return "0x" + _hex(topic)[-40:]


def _get_receipt(tx_hash: str):
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        try:
            return _web3().eth.get_transaction_receipt(tx_hash)
        except TransactionNotFound:
            pass
        except Exception as e:  # RPC down or bad hash: wait and try again until the deadline
            last = e
            if time.monotonic() >= deadline:
                raise rules.RuleError(rules.NOT_PAID, f"cannot read {tx_hash} on chain: {last}") from None
        if time.monotonic() >= deadline:
            raise rules.RuleError(rules.NOT_PAID, f"{tx_hash} not found on chain after {WAIT_SECONDS} s")
        time.sleep(POLL_SECONDS)


def verify(receipt, expected_payer: str, expected_pay_to: str, expected_amount: float) -> None:
    """Raises RuleError("NOT_PAID") unless the tx succeeded on our network with a USDC
    Transfer expected_payer -> expected_pay_to of exactly expected_amount."""
    net = config.load_network()
    if str(receipt.network).lower() not in (net.caip2.lower(), net.name.lower()):
        raise rules.RuleError(rules.NOT_PAID, f"receipt is for {receipt.network}, we use {net.caip2}")
    tx_hash = str(receipt.tx_hash)
    if len(_hex(tx_hash)) != 64:
        raise rules.RuleError(rules.NOT_PAID, f"{tx_hash!r} is not a transaction hash")

    tx = _get_receipt(tx_hash)
    if tx["status"] != 1:
        raise rules.RuleError(rules.NOT_PAID, f"{tx_hash} failed on chain")

    usdc = _hex(net.usdc_address)
    payer = expected_payer.lower()
    pay_to = expected_pay_to.lower()
    units = round(float(expected_amount) * 10 ** net.usdc_decimals)
    for log in tx["logs"]:
        topics = log["topics"]
        if (_hex(log["address"]) == usdc and len(topics) == 3 and _hex(topics[0]) == TRANSFER_TOPIC
                and _topic_address(topics[1]) == payer and _topic_address(topics[2]) == pay_to
                and int(_hex(log["data"]) or "0", 16) == units):
            return
    raise rules.RuleError(rules.NOT_PAID, f"{tx_hash} has no USDC transfer of {expected_amount} "
                                          f"from {expected_payer} to {expected_pay_to}")
