"""Vercel serverless entry for the answer service (RAG_MODE=serverless). Owner: Akassh.

Not the demo path: the demo runs rag/service.py locally on :8001. Here all state (index,
recommended questions, pass tokens) lives in Upstash Redis (REDIS_URL), because serverless
functions keep no files between calls. Build the index locally first with REDIS_URL set, so the
INDEX phase writes it to the same Redis. See NOTES.md for the open x402 questions.
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if (os.getenv("RAG_MODE") or "").strip().lower() != "serverless":
    raise RuntimeError("api/index.py runs only with RAG_MODE=serverless")

from rag.service import create_app  # noqa: E402
from rag.store import RedisStore  # noqa: E402

app = create_app(RedisStore(os.environ["REDIS_URL"]), float(os.environ["RAG_PRICE"]),
                 os.environ["RAG_PAY_TO"], os.environ["AGENT_A_PROVIDER"], os.environ["AGENT_A_MODEL"])
