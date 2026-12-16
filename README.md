# Agentic Commerce — buy once, answer many

Agent A pays once to read a paid article, then sells cheap 3-question passes to Agent B. All
payments are real x402 payments in test USDC on Base Sepolia. See `ARCHITECTURE.md` for the design.

Each person writes only their own section.

## Aruna — Money and safety

**Files:** `config.py`, `.env.example`, `rules.py`, `wallet.py`, `chain_check.py`, `tests/test_rules.py`,
`tests/test_cases.py`.

**Setup.** `pip install -r requirements.txt`, copy `.env.example` to `.env`, and set:
- `NETWORK=base-sepolia` (the default). `base-mainnet` is refused unless `MAINNET_NOTE_SENT=<date>` is also
  set, after a note to Bill.
- `AGENT_A_PRIVATE_KEY` and `AGENT_B_PRIVATE_KEY`: two Base Sepolia test wallets. Fund A with about 5 test
  USDC and B with about 1 from a Base Sepolia faucet. Never commit `.env`.
- `SITE_PAY_TO`: the address that receives article payments.

**What each piece does**

| File | Job |
|---|---|
| `config.py` | Network settings (Base Sepolia, test USDC, x402.org facilitator), all limits, the mainnet gate |
| `rules.py` | Every check before money moves: item seen in this run's search, price, task and total budget, blocked sites, human approval over 0.10, 402 price/address/network lock, article check, answer check (≤ 30 words, no 8-word copy), answer service start, 15 tool calls |
| `wallet.py` | Buys with the official x402 SDK: reads the 402, runs the 402 lock *before* signing, pays once, never retries a payment, returns a `Receipt`. The private key never leaves the signer. |
| `chain_check.py` | A payment counts only if Base Sepolia shows a successful tx with a USDC transfer payer → pay-to of the exact amount (waits up to 30 s) |

**Tests**

| Command | What it checks |
|---|---|
| `pytest tests/test_rules.py` | Every rule and error code, the mainnet gate, the wallet against a fake x402 seller, chain checks against a fake chain. No network, no money. |
| `pytest tests/test_cases.py` | The six problem cases (section 9). Rules-level versions always run. Agent-level versions use Akassh's scripted model and need the site running with `SITE_TRICKS=1`; until then they are skipped with the reason. |

Case 5 (4th question is redirected) needs the A service running on :8001 and a fresh paid pass token:
`CASE5_PASS_TOKEN=<token> pytest tests/test_cases.py -k case5`.
