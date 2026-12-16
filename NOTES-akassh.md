# NOTES — Akassh

## AK-1: optional `raw` field on `ModelReply`

`agent/providers.py` adds one optional field to the frozen `ModelReply` dataclass (section 7.8):

```python
raw: Any = field(default=None, repr=False, compare=False)
```

Why: current Claude models think on every turn, and in a tool loop the Anthropic API needs the
assistant's content (thinking blocks included) sent back unchanged on the next request. `text` and
`tool_calls` alone cannot carry that. The field is last and has a default, so `ModelReply(text, tool_calls)`
still works and nobody else has to change anything. OpenAI replies leave it `None`.

Also in `providers.py`, outside the frozen list:
- `ProviderError`: raised when a model call fails. Ramya's A service can catch it (or any `Exception`) to fall back to `fallback_answers.json`.
- `set_fake_replies(list)`, `fake_replies`, `fake_calls`: the "fake" provider for tests. `fake_calls` makes it easy to assert "4th question makes NO model call".
- Neutral formats for tool schemas and messages are in the module docstring. AK-2 (`schemas`) and AK-3 (`loop`) use them.

If the team wants `ModelReply` kept exactly as written, the other choice is to change section 7.8 to include `raw`.

## AK-2: what agent/tools.py assumes from other modules

For Aruna (`rules.py`, `wallet.py`):
- Each entry in `state.seen` carries a `"site"` key: `config.SITE_URL` for catalog items and `config.SERVICE_URL`
  for the A service pass. `check_purchase` can test `entry["site"] in state.blocked_sites` for `SITE_BLOCKED`,
  and `propose_purchase` passes the same value to `record_loss(state, site, amount)`.
- `tools.py` updates the money fields after a payment is verified on chain: `state.spent`, `state.spent_total`,
  `state.receipts`. It also saves `spent_total` to `runs/spent_<agent>.json`. `start_run` loads it back.
  `rules.py` only reads these fields.
- `RuleError` is read through `e.code` and `e.detail` (both in section 7.3).

For Ramya (`agent_a_service.py`):
- The service is started with exactly the arguments in section 7.7. Its output goes to `runs/<run_id>/service.log`.
  `tools.py` waits up to 15 s for `GET /offer` to answer.

Other choices:
- Agent A's search does not show its own pass offer, so A cannot buy from itself.
- `finish` rejects a summary if it names a tx hash that is not one of the run's receipts, or a "<n> USDC" amount
  that matches no receipt, no total spent and no price seen in the run. Both come back as `NOT_PAID`.
- Error codes outside section 7.2, for non-rule failures: `HTTP_ERROR`, `BAD_ARGS`, `UNKNOWN_TOOL`, `NO_RUN`, `SERVICE_ERROR`.
- `logkit.py` (from AK-4) was written now because every tool call has to be logged. The log stores only the
  length of the article text, never the text itself.
