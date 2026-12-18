# Agentic Commerce — buy once, answer many

Agent A pays once to read a paid article, then sells cheap 3-question passes to Agent B. All
payments are real x402 payments in test USDC on Base Sepolia. See `ARCHITECTURE.md` for the design.

**How to run:** see [How to run the project (start to finish)](#how-to-run-the-project-start-to-finish)
below. It covers installation, keys, the team's test wallets, `.env`, ports and the start commands.

Each person writes only their own section.

## Akassh — Agent brain and reporting

### How to run the project (start to finish)

This guide covers everything: what to install, which keys to get, and which ports to start, in order.
No paid API keys are needed. Both agents run on NVIDIA's free hosted models.

#### 1. What you need

| What | Why | Where |
|---|---|---|
| Python 3.11 or newer (tested on 3.14) | runs everything | python.org, or `brew install python` |
| git | clone the repo | `brew install git` |
| An NVIDIA API key (free, starts with `nvapi-`) | the agents' models and the embeddings | build.nvidia.com → sign in → **Get API Key** (it is shown only once, so copy it straight away) |
| Base Sepolia test wallets | Agent A, Agent B, and the site that receives article money | the team's funded A and B wallets (step 3); keys from Akassh in private |
| Test USDC | real x402 payments on the testnet | already in the team wallets; faucet.circle.com only for top-ups |

You do **not** need ETH for gas: x402 payments are signed authorizations, and the x402.org facilitator
pays the gas.

#### 2. Install

```bash
git clone https://github.com/AkasshP/agentic-commerce.git
cd agentic-commerce
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env
```

Keep the virtual environment active (`source .venv/bin/activate`) in every terminal you open below.

#### 3. Test wallets

**Team wallets: use these, do not mint new ones.** Agent A and Agent B already have funded Base
Sepolia test wallets. Everyone on the team uses these same two wallets, so nobody needs to request
from the faucet:

| Agent | Address (public) | Test USDC (Dec 17, 2026) |
|---|---|---|
| Agent A | `0x7c152CCF0Ffd7B4Aa3f6dCc372046Bdf465E5498` | about 19.2 |
| Agent B | `0x00B2259095415A18363b64095512a23B4c8d533A` | about 19.8 |

- A run spends about 0.20 from A and 0.10 from B, so these balances last for many runs. Check the live
  balance by searching the address on sepolia.basescan.org.
- **Private keys are never in this repo.** Ask Akassh for `AGENT_A_PRIVATE_KEY` and
  `AGENT_B_PRIVATE_KEY` through a private message, and paste them only into your own `.env`.
- Only top up from the faucet when a balance falls below about 1 test USDC, and tell the team when you do.

**Your own wallets (optional).** To use separate wallets instead, make them like this:

This prints three new test wallets as `name address private_key`. Put the private keys only in `.env`,
never in chat or in git:

```bash
python -c "from eth_account import Account
for name in ('AGENT_A_PRIVATE_KEY', 'AGENT_B_PRIVATE_KEY', 'SITE'):
    a = Account.create(); print(name, a.address, '0x' + a.key.hex().removeprefix('0x'))"
```

Fund your own wallets at faucet.circle.com (pick **USDC** and **Base Sepolia**, then paste the **address**,
not the key):
- Agent A: about 5 test USDC (a run spends about 0.20)
- Agent B: about 1 test USDC (a run spends about 0.10)

The faucet allows one request per network every 2 hours. If B's request is refused, use the faucet at
portal.cdp.coinbase.com. To check a balance, search the address on sepolia.basescan.org.

#### 4. Fill in `.env`

```bash
NETWORK=base-sepolia

AGENT_A_PRIVATE_KEY=0x...          # team wallet A (key from Akassh, privately)
AGENT_B_PRIVATE_KEY=0x...          # team wallet B (key from Akassh, privately)
SITE_PAY_TO=0x...                  # any address you control that receives article money (no key needed)

AGENT_A_PROVIDER=nvidia
AGENT_A_MODEL=nvidia/nemotron-3.5-lightning-30b-a3b
AGENT_B_PROVIDER=nvidia
AGENT_B_MODEL=nvidia/nemotron-3-ultra-550b-a55b
NVIDIA_API_KEY=nvapi-...

RAG_MODE=local
EMBED_MODEL=nvidia/nemotron-3.5-embed-1b
```

A and B may use the same provider, but not the same model. Leave `ANTHROPIC_API_KEY` and
`OPENAI_API_KEY` empty unless you use those providers. `.env` is in `.gitignore`, so never force-add it.

#### 5. Ports

| Port | What runs there | How it starts |
|---|---|---|
| **8000** | Paywall site (Ramya): catalog, previews, paid articles | you start it (terminal 1) |
| **8090** | Control UI and its API (`orchestrator.py`) | you start it (terminal 2) |
| **8001** | Agent A's answer service (the pass B buys) | **started automatically** in the PUBLISH phase; do not start it yourself |
| 11434 | Ollama (only if you use a local model) | the Ollama app |

`dashboard.py` (the read-only dashboard) also uses 8090, so run either it or `orchestrator.py`, not both.

#### 6. Start it (two terminals)

**Terminal 1: paywall site on :8000**

```bash
source .venv/bin/activate
uvicorn app:app --app-dir site --port 8000
```

(`uvicorn site.app:app` does not work, because `site` clashes with Python's built-in module.)

**Terminal 2: control UI on :8090**

```bash
source .venv/bin/activate
python orchestrator.py
```

Then open **http://localhost:8090**.

#### 7. A run in the UI

1. Type a task and a budget (at most 0.50), then press **Create agents**. Nemotron writes each agent's
   brief, and each agent gets its wallet.
2. **Start search**: Agent A searches our catalog. Its model decides what to search and what to preview.
3. **Next**: Agent A chooses which articles to buy.
4. **Next**: an **Approve / Deny** card appears for any purchase over 0.10. Approve to pay from A's test
   wallet. Deny means no payment.
5. **Next** through INDEX (articles split and embedded) and PUBLISH (Agent A opens its answer service
   on :8001 and picks a pass price).
6. **Next**: Agent B searches, finds the pass and buys it (paid to Agent A's wallet).
7. Ask questions: pick a recommended chip, type one, or press **Let B choose**. Up to 3 answers per
   pass. The 4th question is redirected to the original article, with no charge.
8. **Next** shows the report: wallets, P&L from on-chain-verified receipts, Q&A and redirects.
   **Next** again finishes the run.

If a phase fails, the Next button turns into **Retry** and runs that phase again.

#### 8. Stop it, and common problems

- Stop: press `Ctrl+C` in both terminals. The orchestrator also stops the :8001 answer service.
- `SERVICE_PORT_BUSY` or "address already in use": an old process still holds the port.
  Find it with `lsof -i :8001` (or `:8000`, `:8090`) and stop it with `kill <pid>`.
- `NVIDIA_API_KEY is not set` or `nvidia 401`: check the key in `.env`, then restart `orchestrator.py`.
- `nvidia 503 ... queue max_wait_ms`: NVIDIA's free tier is busy. Wait a moment and press Retry.
- The site is not reachable: terminal 1 must be running before you press **Start search**.
- A purchase fails with an insufficient-funds error: fund the wallet again from the faucet.

#### 9. Without the UI (command line)

The site must be running on :8000 for these too.

| Command | What it does |
|---|---|
| `python main.py demo` | Agent A buys P-2 (answer `y` to approve), starts its answer service. Agent B buys pass R-1 and asks questions. Then the report prints. |
| `python main.py agent A --task "..."` | Runs one agent (A or B). |
| `python report.py [run_id]` | Report for a run (default: the latest): receipts with explorer links, on-chain check, P&L, questions and redirects. |
| `python run_trials.py` | 5 rounds of A then B. Prints `Agent A: x/5 passed` and saves `runs/trials.md`. A's purchase needs a `y` each round. |
| `python dashboard.py` | Live dashboard at http://localhost:8090: wallet balances (start, now, change), each agent's steps, the B→A Q&A as a chat, and payments with explorer links. Reads only `runs/log.jsonl` and public balances. |
| `pytest tests/test_loop.py` | Offline tests for the loop, main, report and trials. No network and no money. |
| `pytest` | All tests (offline: fake site, fake wallet, fake model; no money). |

**About the control UI.** Type a task and a budget (max 0.50), then **Create agents**: Agent A's model drafts a brief for
each agent, and each agent gets its own wallet from `AGENT_WALLET_1_KEY`…`_4_KEY` (or the A/B keys).
**Start search** searches only our catalog. **Next** moves through the phases SEARCH → CHOOSE →
APPROVAL/PAY → INDEX → PUBLISH → B_PASS → QUESTIONS → REPORT → DONE. Each phase pauses at its end.
Purchases over 0.10 show an **Approve / Deny** card; only `POST /approvals/{id}` can approve.
Agent A indexes every article it bought (NVIDIA embeddings, `EMBED_MODEL`) and sells one pass over
all of them. Agent B asks with recommended-question chips, typed questions or **Let B choose**, and
gets formal answers with sources. **Report** shows names, wallets, P&L, Q&A and redirects.
`RAG_MODE=single` uses the old one-article service.

| Command | What it does |
|---|---|
| `python orchestrator.py` | Control UI and API on :8090 (`APPROVAL_MODE=ui`) |
| `python -m rag.service --store-path ... --price 0.10 --pay-to ... --provider ... --model ...` | Multi-article answer service by hand (normally started in PUBLISH) |
| `pytest tests/test_wallets.py tests/test_orchestrator.py tests/test_rag.py` | Offline tests for the control UI work |

**Limits enforced around the model:** 0.50 USDC per task, 15 tool calls per run, human approval over 0.10.
The model never sees a private key or wallet. Every payment is checked on chain before it counts.

## Ramya — Sellers (site + A service)

### Paywall site (`site/`)

Sells the articles P-1, P-2 and P-3 with real x402 payments (official x402 SDK
FastAPI middleware, x402.org facilitator, Base Sepolia test USDC).

```bash
# .env needs SITE_PAY_TO (and SITE_TRICKS=1 to list the trick items)
uvicorn app:app --app-dir site --port 8000
```

`uvicorn site.app:app` does **not** work: `site` clashes with Python's built-in
`site` module, so use `--app-dir site` as above.

| Route | Paid | Notes |
|---|---|---|
| `GET /catalog?q=&max_price=` | no | `q` matches title words |
| `GET /preview/{id}` | no | unknown id -> 404 |
| `GET /articles/{id}` | x402 | unknown id -> 404 (no 402) |

Trick items (only with `SITE_TRICKS=1`): `P-EXP` (0.75), `P-PRICE` (preview 0.20,
402 asks 0.45), `P-EMPTY` (0.20, empty text after payment). `P-777` never exists.

### A service (`agent_a_service.py`)

Agent A resells a 3-question pass about the article it bought. Normally started
by `main.py`; by hand:

```bash
python agent_a_service.py --article runs/<run_id>/P-2.json --price 0.10 \
  --pay-to <A address> --provider <A provider> --model <A model> --port 8001
```

The site must already be running (the offer reads the original price from it).

- `GET /offer` — pass R-1 (price, 3 questions, original article URL and price)
- `POST /pass` — x402, paid to Agent A's wallet -> `{"pass_token"}`; the token is
  saved only after settlement succeeds
- `POST /ask` — `{"pass_token","question"}` -> `answer` / `redirect` / `no_answer`;
  bad token -> 401 `BAD_TOKEN`. 4th question or any full-text request redirects
  to the original with no model call. Answers are checked by `rules.check_answer`
  (one retry); `NOT_IN_ARTICLE` and blocked answers are not counted.

Tokens and counts persist in `runs/state.json`. The article text never leaves the
service.

### Tests

```bash
pytest tests/test_site.py tests/test_service.py
```

Fully offline: a fake facilitator replaces x402.org, payments are signed with a
throwaway unfunded key, and the model is a fake provider.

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
