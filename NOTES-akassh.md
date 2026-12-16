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
