# PROVENANCE

Each person writes only their own section (ARCHITECTURE.md section 6).

## Shared (all three)

_To be written together: what existed before Dec 9, and "Changed after proposal: Radius → Base Sepolia;
saved answers → live answers via A service" (ARCHITECTURE.md section 11, item 7)._

## Akassh — Agent brain and reporting

**Existed before Dec 9:** no code of mine. Libraries used (not written by us): `anthropic`, `openai`,
`httpx`, `python-dotenv`, `pytest`.

**Built for the course:**
- `agent/providers.py`: model calls for two providers (Anthropic, OpenAI) plus a fake provider for tests.
- `agent/tools.py`: the six agent tools. Every call is checked by `rules.py` before money moves.
- `agent/loop.py`: the agent loop and the section 8 system prompts.
- `agent/scripted.py`: a scripted stand-in model, used by the six problem cases.
- `main.py`: `demo` and single-agent runs. Refuses to start when A and B use the same provider.
- `logkit.py`: run log (`runs/log.jsonl`).
- `report.py`: receipts with explorer links, checks each one again on chain, P&L per agent, own-agent sentence.
- `run_trials.py`: 5 runs per agent, results saved to `runs/trials.md`.
- `tests/test_loop.py`: offline tests with fakes for teammates' modules.

**How it was written:** with AI help (Claude Code), from prompts AK-1 … AK-5 in ARCHITECTURE.md.
Design notes and assumptions about teammates' modules are in `NOTES-akassh.md`.

## Ramya — Sellers (site + A service)

_To be written by Ramya._

## Aruna — Money and safety

_To be written by Aruna._
