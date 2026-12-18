"""State for the answer service behind one interface. Owner: Akassh.

Two backends:
  FileStore(path)       default, local demo (one JSON file, atomic writes)
  RedisStore(url)       REDIS_URL, e.g. Upstash Redis for the serverless deploy

Keys used by rag/service.py:
  "index"               the article sections + embeddings (never sent to any client)
  "recommended"         the 5 recommended questions, generated once per index
  "token:<t>"           pass record {"used", "article_ids", "price", "pay_to", "tx", "created"}

add(token, record) makes a store usable where agent_a_service.py expects its PassStore.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path


class Store:
    def get(self, key: str):
        raise NotImplementedError

    def set(self, key: str, value) -> None:
        raise NotImplementedError

    def delete(self, key: str) -> None:
        raise NotImplementedError

    def lock(self, name: str):
        """A context manager that serializes work on one token."""
        raise NotImplementedError

    # PassStore-compatible helpers (agent_a_service._install_token_commit calls add)
    def add(self, token: str, record: dict) -> None:
        self.set(f"token:{token}", record)

    def token(self, token: str) -> dict | None:
        return self.get(f"token:{token}")


class FileStore(Store):
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._mutex = threading.RLock()
        self._locks: dict[str, threading.Lock] = {}

    def _read(self) -> dict:
        try:
            return json.loads(self.path.read_text(encoding="utf-8") or "{}")
        except (OSError, ValueError):
            return {}

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, key: str):
        with self._mutex:
            return self._read().get(key)

    def set(self, key: str, value) -> None:
        with self._mutex:
            data = self._read()
            data[key] = value
            self._write(data)

    def delete(self, key: str) -> None:
        with self._mutex:
            data = self._read()
            if data.pop(key, None) is not None:
                self._write(data)

    def lock(self, name: str):
        with self._mutex:
            return self._locks.setdefault(name, threading.Lock())


class RedisStore(Store):
    """client: anything with get/set/delete/lock like redis.Redis (tests pass a fake)."""

    LOCK_TIMEOUT = 60

    def __init__(self, url: str | None = None, client=None, prefix: str = "agentic:"):
        if client is None:
            import redis
            client = redis.Redis.from_url(url or os.environ["REDIS_URL"])
        self.r, self.prefix = client, prefix

    def get(self, key: str):
        raw = self.r.get(self.prefix + key)
        return None if raw is None else json.loads(raw)

    def set(self, key: str, value) -> None:
        self.r.set(self.prefix + key, json.dumps(value))

    def delete(self, key: str) -> None:
        self.r.delete(self.prefix + key)

    def lock(self, name: str):
        return self.r.lock(self.prefix + "lock:" + name, timeout=self.LOCK_TIMEOUT)


def from_env(file_path: str | Path) -> Store:
    """REDIS_URL set -> RedisStore, else FileStore(file_path)."""
    url = (os.getenv("REDIS_URL") or "").strip()
    return RedisStore(url) if url else FileStore(file_path)
