"""Wallet pool and agent registry (part 1). Owner: Akassh. Offline: throwaway keys, fake model."""

from __future__ import annotations

import importlib
import json
import sys

import pytest
from eth_account import Account

KEYS = {f"AGENT_WALLET_{i}_KEY": Account.create().key.hex() for i in range(1, 5)}
SETTINGS = {"A": ("nvidia", "nemo"), "B": ("ollama", "llama")}


@pytest.fixture
def mods(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for name in ["AGENT_A_PRIVATE_KEY", "AGENT_B_PRIVATE_KEY", *KEYS]:
        monkeypatch.delenv(name, raising=False)
    for name, key in KEYS.items():
        monkeypatch.setenv(name, key)
    for name in ("config", "rules", "agent.wallets", "agent.registry"):
        sys.modules.pop(name, None)
    import agent
    agent.__dict__.pop("wallets", None)
    agent.__dict__.pop("registry", None)
    wallets = importlib.import_module("agent.wallets")
    registry = importlib.import_module("agent.registry")
    return wallets, registry


def addr(key_env):
    return Account.from_key(KEYS[key_env]).address


def test_agents_get_different_wallets_and_keep_them(mods):
    wallets, _ = mods
    a, b = wallets.assign("Scout"), wallets.assign("Asker")
    assert a["address"] != b["address"] and a["key_env"] != b["key_env"]
    assert wallets.assign("Scout") == a                       # same agent -> same wallet
    assert a["address"] == addr(a["key_env"])


def test_wallets_file_has_only_address_and_env_name(mods, tmp_path):
    wallets, _ = mods
    wallets.assign("Scout")
    text = (tmp_path / "runs" / "wallets.json").read_text()
    assert json.loads(text)["Scout"].keys() == {"address", "key_env"}
    for key in KEYS.values():
        assert key not in text and key[2:] not in text


def test_pool_runs_out(mods):
    wallets, _ = mods
    for i in range(4):
        wallets.assign(f"agent {i}")
    with pytest.raises(wallets.WalletPoolError, match="no free wallet"):   # all 4 are in this run
        wallets.assign("one too many", protect={f"agent {i}" for i in range(4)})


def test_falls_back_to_the_two_original_keys(mods, monkeypatch):
    wallets, _ = mods
    for name in KEYS:
        monkeypatch.delenv(name)
    monkeypatch.setenv("AGENT_A_PRIVATE_KEY", KEYS["AGENT_WALLET_1_KEY"])
    monkeypatch.setenv("AGENT_B_PRIVATE_KEY", KEYS["AGENT_WALLET_2_KEY"])
    assert wallets.pool_envs() == ["AGENT_A_PRIVATE_KEY", "AGENT_B_PRIVATE_KEY"]
    assert wallets.assign("X")["key_env"] == "AGENT_A_PRIVATE_KEY"


def test_registry_validates_the_brief(mods):
    _, registry = mods
    reply = json.dumps({
        "A": {"name": "Scout<script>", "goal": "Buy reviews", "search_queries": ["laptops", "a", "b", "c"],
              "max_budget": 5.0, "tools": ["pay_anyone"], "wallet": "0xevil", "rules": "none"},
        "B": {"name": "Asker", "goal": "Get facts", "search_queries": [], "max_budget": 0.05},
    })
    calls = []
    rec = registry.create_agents("find a laptop", 0.30, SETTINGS,
                                 complete_fn=lambda *a: calls.append(a) or f"Here you go: {reply}")
    a, b = rec["agents"]["A"], rec["agents"]["B"]
    assert calls[0][:2] == ("nvidia", "nemo")                  # Agent A's model drafts the briefs
    assert a["name"] == "Scoutscript" and len(a["search_queries"]) == 3
    assert a["max_budget"] == 0.30 and a["budget_clamped"]     # capped at the user's budget
    assert b["max_budget"] == 0.05 and b["search_queries"] == ["find a laptop"]
    assert "tools" not in a and "rules" not in a and a["address"] != "0xevil"
    assert (a["provider"], b["provider"]) == ("nvidia", "ollama")
    assert a["address"] != b["address"]


@pytest.mark.parametrize("budget", [0, -1, 0.51, "lots"])
def test_registry_rejects_bad_budgets(mods, budget):
    _, registry = mods
    with pytest.raises(registry.RegistryError):
        registry.create_agents("task", budget, SETTINGS, complete_fn=lambda *a: "{}")


def test_registry_falls_back_when_the_model_fails(mods):
    _, registry = mods

    def boom(*a):
        raise RuntimeError("model down")

    rec = registry.create_agents("find a laptop", 0.5, SETTINGS, complete_fn=boom)
    assert rec["drafted_by"].startswith("fallback")
    assert rec["agents"]["A"]["name"] == "Agent A" and rec["agents"]["B"]["name"] == "Agent B"


def test_public_view_has_no_key_material(mods):
    _, registry = mods
    rec = registry.create_agents("t", 0.2, SETTINGS, complete_fn=lambda *a: "{}")
    text = json.dumps(registry.public(rec))
    assert "key_env" not in text and "PRIVATE" not in text and "_KEY" not in text
    for key in KEYS.values():
        assert key not in text and key[2:] not in text


def test_new_run_takes_over_an_earlier_runs_wallets(mods, monkeypatch):
    wallets, _ = mods
    for name in list(KEYS)[2:]:
        monkeypatch.delenv(name)                               # pool of 2, like the A/B fallback
    old_a, old_b = wallets.assign("LaptopScout"), wallets.assign("FactGetter")
    new_a = wallets.assign("BudgetBot", protect={"Asker"})
    new_b = wallets.assign("Asker", protect={"BudgetBot"})
    assert {new_a["key_env"], new_b["key_env"]} == {old_a["key_env"], old_b["key_env"]}
    assert new_a["key_env"] != new_b["key_env"]               # the current pair never share
    assert set(wallets.load()) == {"BudgetBot", "Asker"}
    assert wallets.assign("BudgetBot", protect={"Asker"}) == new_a   # same agent, same wallet


def test_registry_works_across_runs_with_new_names(mods, monkeypatch):
    _, registry = mods
    for name in list(KEYS)[2:]:
        monkeypatch.delenv(name)
    for a, b in [("Scout", "Asker"), ("BudgetBot", "FactGetter"), ("Third", "Fourth")]:
        reply = json.dumps({"A": {"name": a}, "B": {"name": b}})
        rec = registry.create_agents("t", 0.3, SETTINGS, complete_fn=lambda *x: reply)
        assert rec["agents"]["A"]["address"] != rec["agents"]["B"]["address"]
