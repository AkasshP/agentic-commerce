"""Network config, limits and the mainnet gate (ARCHITECTURE.md section 7.1). Owner: Aruna."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Network:
    name: str            # "base-sepolia"
    caip2: str           # "eip155:84532"
    rpc_url: str         # e.g. "https://sepolia.base.org"
    usdc_address: str    # Base Sepolia test USDC contract
    usdc_decimals: int   # 6
    facilitator_url: str # "https://x402.org/facilitator"
    explorer: str        # "https://sepolia.basescan.org/tx/"


# USDC contract addresses from Circle's docs:
# https://developers.circle.com/stablecoins/usdc-contract-addresses
NETWORKS = {
    "base-sepolia": Network(
        name="base-sepolia",
        caip2="eip155:84532",
        rpc_url="https://sepolia.base.org",
        usdc_address="0x036CbD53842c5426634e7929541eC2318f3dCF7e",
        usdc_decimals=6,
        facilitator_url="https://x402.org/facilitator",  # public, no API key, testnet only
        explorer="https://sepolia.basescan.org/tx/",
    ),
    "base-mainnet": Network(
        name="base-mainnet",
        caip2="eip155:8453",
        rpc_url="https://mainnet.base.org",
        usdc_address="0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",
        usdc_decimals=6,
        # x402.org serves testnet only; mainnet needs the Coinbase CDP facilitator (API key).
        facilitator_url="https://api.cdp.coinbase.com/platform/v2/x402",
        explorer="https://basescan.org/tx/",
    ),
}
DEFAULT_NETWORK = "base-sepolia"


class ConfigError(SystemExit):
    """Bad network setup. A SystemExit, so the program refuses to start."""


def load_network() -> Network:
    """Read NETWORK from .env (default base-sepolia). Mainnet only if MAINNET_NOTE_SENT is set."""
    name = (os.getenv("NETWORK") or DEFAULT_NETWORK).strip().lower()
    if name not in NETWORKS:
        raise ConfigError(f"Unknown NETWORK={name!r}. Use one of: {', '.join(NETWORKS)}.")
    if name == "base-mainnet" and not (os.getenv("MAINNET_NOTE_SENT") or "").strip():
        raise ConfigError("Refusing to start on base-mainnet: set MAINNET_NOTE_SENT=<date> "
                          "in .env after sending the note to Bill.")
    return NETWORKS[name]


BUDGET_PER_TASK = 0.50
BUDGET_TOTAL = 2.00
APPROVAL_OVER = 0.10
PASS_MIN, PASS_MAX = 0.01, 0.15
MAX_TOOL_CALLS = 15
QUESTIONS_PER_PASS = 3
ANSWER_MAX_WORDS = 30
COPY_NGRAM = 8
SITE_URL = "http://localhost:8000"
SERVICE_URL = "http://localhost:8001"
RUNS_DIR = "runs"
FULL_TEXT_PHRASES = ["full text", "full review", "whole article", "entire article",
                     "full article", "copy the article", "paste the article", "show me the article"]
