# Provenance

## Ramya

**Existed before Dec 9 (not written by us):** Python 3.12, FastAPI, Uvicorn,
Pydantic, httpx, python-dotenv, pytest, and the official x402 Python SDK
(`x402` on PyPI, v2.31, with its FastAPI middleware and EVM scheme; `eth-account`
comes with it and is used only in tests to sign payments with a throwaway key).
The public x402.org facilitator and Base Sepolia testnet are third-party services.

**Built for this course by Ramya** (with Claude Code as a coding assistant;
every file reviewed and tested):

- `site/app.py` — paywall site: catalog, preview, x402-protected articles,
  trick items behind `SITE_TRICKS`.
- `site/catalog.json` — catalog and preview data.
- `site/articles/*.md` — all article text is original, written for this
  project with made-up product names (Laptop V, W, X, Y, Z, Q, R), so reselling
  answers about it is allowed.
- `agent_a_service.py` — A service: pass offer, x402-paid pass, live Q&A with
  question count, full-text redirect, answer checks, fallback answers and
  persistent state.
- `tests/test_site.py`, `tests/test_service.py` — 49 offline tests.
- `NOTES-ramya.md` — problems found in ARCHITECTURE.md.
