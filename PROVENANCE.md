# Provenance

What existed before the course work (Dec 9, 2026) and what each person built for it. Each person
writes only their own section.

## Aruna — Money and safety

**Existed before (libraries, not written by us):**

| Library | Used for |
|---|---|
| `x402` (official x402 Python SDK, with `[evm]` extras; v2.31.0 when written) | Building and signing x402 payment payloads, reading 402 and settlement headers |
| `web3` | Reading transaction receipts on Base Sepolia |
| `eth-account` (installed with `x402[evm]`) | Loading the test wallet key for signing |
| `httpx` | HTTP requests to sellers |
| `python-dotenv` | Reading `.env` |
| `pytest` | Tests |

Public services: the x402.org facilitator (testnet), the Base Sepolia public RPC, and Circle's test USDC
contract on Base Sepolia (address from https://developers.circle.com/stablecoins/usdc-contract-addresses).

**No old code reused.** Built for the course, following prompts AR-1 to AR-5 in `ARCHITECTURE.md`:
`config.py`, `.env.example`, `rules.py`, `wallet.py`, `chain_check.py`, `tests/test_rules.py`,
`tests/test_cases.py`, and this section and the Aruna section of `README.md`.

**Changed after the proposal (my part):**
- Network: Radius → Base Sepolia testnet (Radius was shut down). Mainnet is refused unless
  `MAINNET_NOTE_SENT` is set.
- Payments are real x402 payments through the official SDK, and each one is verified on chain by
  `chain_check.py` before it counts.
