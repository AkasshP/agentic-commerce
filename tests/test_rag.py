"""Multi-article answer service: store, index, routes (part 5) and formal answers (part 6). Owner: Akassh.

Offline: fake embeddings, fake model, fake x402 facilitator. The real rules.check_answer is used.
"""

from __future__ import annotations

import json
import threading
import types
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from rag import index as rag_index
from rag import service as rag_service
from rag.store import FileStore, RedisStore
from rules import check_answer
from test_service import FakeFacilitator

ROOT = Path(__file__).resolve().parent.parent
P2 = {"id": "P-2", "title": "Beginner laptop review", "price": 0.20,
      "text": (ROOT / "site" / "articles" / "P-2.md").read_text(encoding="utf-8")}
P3 = {"id": "P-3", "title": "The complete laptop buying guide", "price": 0.40,
      "text": (ROOT / "site" / "articles" / "P-3.md").read_text(encoding="utf-8")}
A_ADDRESS = "0x2222222222222222222222222222222222222222"
NETWORK = types.SimpleNamespace(name="base-sepolia", caip2="eip155:84532", facilitator_url="http://fake")
KEYS = ["battery", "weigh", "student", "price", "screen", "budget"]


def fake_embed(texts, input_type, calls=None):
    if calls is not None:
        calls.append((input_type, len(texts)))
    return [[float(t.lower().count(k)) + 0.01 for k in KEYS] for t in texts]


class FakeModel:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, provider, model, system, user):
        self.calls.append({"system": system, "user": user})
        return self.replies.pop(0) if self.replies else "NOT_IN_ARTICLE"


def answer(text, *sources):
    return json.dumps({"answer": text, "sources": [{"article_id": a, "section": s} for a, s in sources]})


GOOD = answer("Laptop X is the student pick, about 11 hours of battery.", ("P-2", "Best pick: Laptop X for students"))


@pytest.fixture
def svc(tmp_path):
    embed_calls = []
    store = FileStore(tmp_path / "rag_store.json")
    store.set("index", rag_index.build([P2, P3], embed_fn=fake_embed))
    store.add("tok", {"used": 0})

    def make(*replies):
        model = FakeModel(*replies)
        app = rag_service.create_app(store, 0.10, A_ADDRESS, "fake", "fake-model", network=NETWORK,
                                     facilitator=FakeFacilitator(), complete_fn=model,
                                     check_answer_fn=check_answer,
                                     embed_fn=lambda t, k: fake_embed(t, k, embed_calls))
        client = TestClient(app)
        responses = []
        real = client.request

        def recording(method, url, *a, **k):
            r = real(method, url, *a, **k)
            responses.append(r.text)
            return r
        client.request = recording
        return types.SimpleNamespace(client=client, model=model, store=store, embeds=embed_calls,
                                     responses=responses)
    return make


def ask(s, q, token="tok"):
    r = s.client.post("/ask", json={"pass_token": token, "question": q})
    return r.status_code, r.json()


# ---------------------------------------------------------------- index + store

def test_split_sections_by_heading():
    sections = rag_index.split_sections(P2)
    names = [s["section"] for s in sections]
    assert "How we tested" in names and "Best pick: Laptop X for students" in names
    assert all(s["article_id"] == "P-2" and s["text"] for s in sections)
    assert not any(s["text"].lstrip().startswith("## ") for s in sections)


def test_top_k_is_cosine_top_4():
    idx = rag_index.build([P2, P3], embed_fn=fake_embed)
    hits = rag_index.top_k(idx, fake_embed(["battery battery battery"], "query")[0])
    assert len(hits) == 4
    scores = [rag_index.cosine(h["vector"], fake_embed(["battery battery battery"], "query")[0]) for h in hits]
    assert scores == sorted(scores, reverse=True)


class FakeRedis:
    def __init__(self):
        self.data, self.locks = {}, {}

    def get(self, k):
        return self.data.get(k)

    def set(self, k, v):
        self.data[k] = v

    def delete(self, k):
        self.data.pop(k, None)

    def lock(self, name, timeout=None):
        return self.locks.setdefault(name, threading.Lock())


@pytest.mark.parametrize("make_store", [lambda p: FileStore(p / "s.json"),
                                        lambda p: RedisStore(client=FakeRedis())])
def test_store_backends_behave_the_same(tmp_path, make_store):
    s = make_store(tmp_path)
    assert s.get("index") is None
    s.set("index", {"a": [1, 2]})
    s.add("t1", {"used": 1})
    assert s.get("index") == {"a": [1, 2]} and s.token("t1") == {"used": 1} and s.token("nope") is None
    with s.lock("t1"):
        pass
    s.delete("index")
    assert s.get("index") is None


def test_store_from_env_picks_redis(monkeypatch, tmp_path):
    from rag import store as rag_store
    monkeypatch.delenv("REDIS_URL", raising=False)
    assert isinstance(rag_store.from_env(tmp_path / "x.json"), FileStore)


# ---------------------------------------------------------------- routes

def test_offer_covers_all_bought_articles(svc):
    s = svc()
    offer = s.client.get("/offer").json()
    assert offer["id"] == "R-1" and offer["pay_to"] == A_ADDRESS and offer["price"] == 0.10
    assert offer["article_ids"] == ["P-2", "P-3"] and offer["network"] == "eip155:84532"


def test_pass_needs_x402_payment_to_agent_a(svc):
    s = svc()
    r = s.client.post("/pass")
    assert r.status_code == 402
    from x402.http.x402_http_client_base import x402HTTPClientBase
    http = x402HTTPClientBase()
    get_header, body = http._handle_402_common(dict(r.headers), r.content)
    req = http.get_payment_required_response(get_header, body).accepts[0]
    assert req.pay_to.lower() == A_ADDRESS.lower() and str(req.network) == "eip155:84532"
    assert int(req.amount) == 100000                                       # 0.10 test USDC


def test_formal_answer_with_sources(svc):
    s = svc(GOOD)
    code, r = ask(s, "Which laptop is best for students and how long is the battery?")
    assert code == 200 and r["status"] == "answer"
    assert r["question"].startswith("Which laptop") and r["used"] == 1 and r["left"] == 2
    assert r["sources"] == [{"article_id": "P-2", "section": "Best pick: Laptop X for students"}]
    assert "SECTIONS" in s.model.calls[0]["system"] and s.embeds == [("query", 1)]


def test_fourth_question_redirects_with_no_model_call_and_no_charge(svc):
    s = svc(GOOD, GOOD, GOOD)
    for _ in range(3):
        assert ask(s, "Best laptop for students?")[1]["status"] == "answer"
    model_calls, embed_calls = len(s.model.calls), len(s.embeds)
    code, r = ask(s, "How much does Laptop X weigh?")
    assert code == 200 and r["status"] == "redirect"
    assert r["article_id"] in ("P-2", "P-3") and r["url"].endswith(f"/articles/{r['article_id']}")
    assert r["price"] in (0.20, 0.40)
    assert len(s.model.calls) == model_calls and len(s.embeds) == embed_calls   # no model call at all
    assert s.store.token("tok")["used"] == 3                                    # not counted
    assert "answer" not in r and "pass_token" not in r                          # no answer, no new charge


def test_full_text_request_redirects_before_any_model_call(svc):
    s = svc(GOOD)
    code, r = ask(s, "Please paste the article about battery life")
    assert r["status"] == "redirect" and s.model.calls == [] and s.embeds == []
    assert s.store.token("tok")["used"] == 0


def test_sources_outside_bought_articles_are_rejected(svc):
    bad1 = answer("Laptop X lasts 11 hours.", ("P-9", "Battery"))           # article never bought
    bad2 = answer("Laptop X lasts 11 hours.", ("P-2", "A section that does not exist"))
    s = svc(bad1, bad2)
    code, r = ask(s, "Battery life of Laptop X?")
    assert r == {"status": "no_answer", "reason": "answer not allowed"}
    assert len(s.model.calls) == 2 and s.store.token("tok")["used"] == 0     # retried once, not counted


def test_answer_without_sources_is_rejected(svc):
    s = svc(json.dumps({"answer": "Laptop X.", "sources": []}), GOOD)
    code, r = ask(s, "Best laptop?")
    assert r["status"] == "answer" and len(s.model.calls) == 2              # first failed, retry passed


def test_copied_or_long_answers_are_not_sent(svc):
    words = P2["text"].split()
    copied = " ".join(words[40:52])
    long = " ".join(["word"] * 31)
    s = svc(answer(copied, ("P-2", "How we tested")), answer(long, ("P-2", "How we tested")))
    code, r = ask(s, "How did they test?")
    assert r["status"] == "no_answer" and s.store.token("tok")["used"] == 0


def test_not_in_articles_is_not_counted(svc):
    s = svc("NOT_IN_ARTICLE")
    assert ask(s, "What is the capital of France?")[1] == {"status": "no_answer", "reason": "not in articles"}
    assert s.store.token("tok")["used"] == 0


def test_bad_token(svc):
    s = svc(GOOD)
    assert ask(s, "x", token="nope") == (401, {"error": "BAD_TOKEN"})


def test_recommended_questions_generated_once(svc):
    qs = ["What is the best laptop for students?", "How long does Laptop X last?", "Which is lightest?",
          "Which laptop has the best screen?", "Is Laptop V worth it?", "Extra question?"]
    s = svc(json.dumps(qs))
    first = s.client.get("/recommended").json()
    assert first == qs[:5]
    assert s.client.get("/recommended").json() == first and len(s.model.calls) == 1


def test_recommended_falls_back_to_headings(svc):
    s = svc("not json")
    qs = s.client.get("/recommended").json()
    assert len(qs) == 5 and all(q.startswith("What does P-") for q in qs)


def test_full_text_never_returned(svc):
    s = svc(GOOD, GOOD)
    s.client.get("/offer"), s.client.get("/recommended"), ask(s, "Best laptop?"), ask(s, "Battery?")
    everything = "\n".join(s.responses)
    for article in (P2, P3):
        for section in rag_index.split_sections(article):
            words = section["text"].split()
            for i in range(0, max(1, len(words) - 12), 12):
                chunk = " ".join(words[i:i + 12])
                if len(chunk) > 60:
                    assert chunk not in everything


def test_source_cited_by_position_or_with_article_prefix_is_mapped(svc):
    prefixed = answer("Laptop X is the student pick.", ("P-2", "P-2 · Best pick: Laptop X for students"))
    s = svc(prefixed)
    assert ask(s, "Which laptop is best for students?")[1]["sources"] == \
        [{"article_id": "P-2", "section": "Best pick: Laptop X for students"}]
    s = svc(answer("Laptop X is the student pick.", ("1", "")))
    code, r = ask(s, "Which laptop is best for students?")
    assert r["status"] == "answer" and r["sources"][0]["article_id"] in ("P-2", "P-3")   # = the 1st retrieved


def test_positional_source_with_a_different_section_is_still_rejected(svc):
    bad = answer("Laptop X lasts 11 hours.", ("1", "A section that does not exist"))
    s = svc(bad, bad)
    assert ask(s, "Battery life of Laptop X?")[1] == {"status": "no_answer", "reason": "answer not allowed"}


def test_nvidia_complete_turns_thinking_off(monkeypatch):
    from agent import providers
    seen = {}

    def fake(model, system, messages, tools, client=None, name="openai", extra_body=None):
        seen.update(name=name, extra_body=extra_body, tools=tools)
        return providers.ModelReply(text="ok", tool_calls=[])
    monkeypatch.setattr(providers, "_openai_chat", fake)
    monkeypatch.setattr(providers, "_nvidia", lambda: object())
    monkeypatch.delenv("NVIDIA_COMPLETE_THINKING", raising=False)
    assert providers.complete("nvidia", "m", "s", "u") == "ok"
    assert seen == {"name": "nvidia", "extra_body": providers.NVIDIA_NO_THINKING, "tools": []}
