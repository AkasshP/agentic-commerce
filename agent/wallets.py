"""Wallet pool: each named agent gets its own test wallet. Owner: Akassh.

The pool is AGENT_WALLET_1_KEY ... AGENT_WALLET_4_KEY in .env. If none of those are set, the two
original keys (AGENT_A_PRIVATE_KEY, AGENT_B_PRIVATE_KEY) form the pool, so old setups keep working.

runs/wallets.json maps agent name -> {"address", "key_env"}. Only the public address and the NAME
of the env var are saved. The key itself is read only to work out the address, here and inside
wallet.Wallet (which signs); it is never stored, logged, returned or shown to a model.
"""

from __future__ import annotations

import json
import os
import threading

from eth_account import Account

import config

POOL_SIZE = 4
POOL_ENVS = [f"AGENT_WALLET_{i}_KEY" for i in range(1, POOL_SIZE + 1)]
FALLBACK_ENVS = ["AGENT_A_PRIVATE_KEY", "AGENT_B_PRIVATE_KEY"]

_lock = threading.Lock()


class WalletPoolError(Exception):
    """No free wallet, or a key in .env is missing or malformed. Message never contains a key."""


def _path() -> str:
    return os.path.join(config.RUNS_DIR, "wallets.json")


def pool_envs() -> list[str]:
    """Env var names that hold a key, in pool order."""
    pool = [name for name in POOL_ENVS if (os.getenv(name) or "").strip()]
    if pool:
        return pool
    return [name for name in FALLBACK_ENVS if (os.getenv(name) or "").strip()]


def address_of(key_env: str) -> str:
    key = (os.getenv(key_env) or "").strip()
    if not key:
        raise WalletPoolError(f"{key_env} is not set in .env")
    try:
        return Account.from_key(key).address
    except Exception:
        raise WalletPoolError(f"{key_env} in .env is not a valid private key") from None


def load() -> dict:
    try:
        with open(_path(), encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return {}
    # Keep only the two allowed fields, whatever the file holds.
    return {name: {"address": v.get("address"), "key_env": v.get("key_env")}
            for name, v in data.items() if isinstance(v, dict)}


def _save(data: dict) -> None:
    os.makedirs(config.RUNS_DIR, exist_ok=True)
    tmp = _path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, _path())


def assign(agent_name: str, protect: set | frozenset = frozenset()) -> dict:
    """{"address", "key_env"} for this agent: the same wallet every time, never one another agent has.

    protect: names of the other agents in the CURRENT run. When the pool is full, a wallet held by
    an agent outside that set (an earlier run's agent) is taken over; protected agents keep theirs.
    """
    name = agent_name.strip()
    if not name:
        raise WalletPoolError("agent name is empty")
    with _lock:
        data = load()
        envs = pool_envs()
        mine = data.get(name)
        if mine and mine["key_env"] in envs:
            mine = {"address": address_of(mine["key_env"]), "key_env": mine["key_env"]}
        else:
            taken = {v["key_env"] for n, v in data.items() if n != name}
            free = [e for e in envs if e not in taken]
            if not free:
                keep = {n.strip() for n in protect} | {name}
                held = [e for e in envs if not any(v["key_env"] == e for n, v in data.items() if n in keep)]
                if not held:
                    raise WalletPoolError(f"no free wallet for {name!r}: set more of "
                                          f"{', '.join(POOL_ENVS)} in .env")
                for old in [n for n, v in data.items() if v["key_env"] == held[0]]:
                    del data[old]          # an earlier run's agent gives its wallet up
                free = held
            mine = {"address": address_of(free[0]), "key_env": free[0]}
        data[name] = mine
        _save(data)
        return dict(mine)


def release(agent_name: str) -> None:
    with _lock:
        data = load()
        if data.pop(agent_name.strip(), None) is not None:
            _save(data)
