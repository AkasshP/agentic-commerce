"""Agent A's multi-article answer service (RAG). Owner: Akassh.

    python -m rag.service --store-path runs/<run_id>/rag_store.json --price 0.10 \
        --pay-to <A address> --provider <A provider> --model <A model> --port 8001

Same routes and order as the single-article A service (ARCHITECTURE.md 7.7), over every article
Agent A bought, plus GET /recommended:

  GET  /offer        free   pass R-1 over all indexed articles
  POST /pass         x402   pay-to = Agent A's wallet -> {"pass_token"} (saved only after settlement)
  GET  /recommended  free   5 questions, generated once per index
  POST /ask          free   token -> count check -> full-text check -> retrieve top 4 -> model ->
                            checks (<= 30 words, no 8-word copy, sources from bought articles) ->
                            retry once -> "no_answer" (not counted)

A 4th question or a full-text request is redirected to the most related bought article with its
price: no model call, no answer, no charge. Full article text is never returned by any route.
The x402 paywall and the token commit are reused from agent_a_service.py (Ramya) unchanged.
"""

from __future__ import annotations

import argparse
import json
import secrets
import time

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import agent_a_service as single   # Ramya's service: paywall + token commit helpers, settings
from rag import index as rag_index
from rag.store import Store, from_env

QUESTIONS_PER_PASS = single.QUESTIONS_PER_PASS
FULL_TEXT_PHRASES = single.FULL_TEXT_PHRASES
PASS_ID = "R-1"
NOT_IN_ARTICLE = "NOT_IN_ARTICLE"
RECOMMENDED_COUNT = 5

ANSWER_PROMPT = """You answer one question using ONLY the sections below, taken from articles
the seller bought. Reply with JSON only:
{{"answer": "<30 words or fewer>", "sources": [{{"article_id": "<id>", "section": "<section name>"}}]}}
Copy article_id (like P-2) and section exactly from the lines that start "article_id:" and "section:". Do not quote more than 7 words in a row.
If the sections do not answer the question, reply exactly: NOT_IN_ARTICLE
SECTIONS:
{sections}"""

RECOMMEND_PROMPT = """Write {n} short questions (at most 15 words each) that a buyer could ask about these
articles and that the articles can answer. Reply with a JSON list of strings only.
ARTICLES:
{outline}"""


def _default_complete(provider, model, system, user):
    from agent.providers import complete
    return complete(provider, model, system, user)


def _default_check_answer(answer, text):
    from rules import check_answer
    check_answer(answer, text)


def _json_in(text: str):
    text = text.strip()
    for open_, close in (("{", "}"), ("[", "]")):
        start, end = text.find(open_), text.rfind(close)
        if start >= 0 and end > start:
            try:
                return json.loads(text[start:end + 1])
            except ValueError:
                continue
    raise ValueError("no JSON in model reply")


class AskRequest(BaseModel):
    pass_token: str
    question: str


def create_app(store: Store, price: float, pay_to: str, provider: str, model: str, *,
               network=None, facilitator=None, site_url: str = single.SITE_URL,
               complete_fn=None, check_answer_fn=None, embed_fn=None) -> FastAPI:
    complete_fn = complete_fn or _default_complete
    check_answer_fn = check_answer_fn or _default_check_answer
    embed_fn = embed_fn or rag_index.nvidia_embed
    if not (single.PASS_MIN <= price <= single.PASS_MAX):
        raise ValueError(f"pass price {price} is outside {single.PASS_MIN}..{single.PASS_MAX}")
    if not pay_to:
        raise ValueError("--pay-to is required")
    idx = store.get("index")
    if not idx or not idx.get("sections"):
        raise ValueError("no index in the store: run the INDEX phase first")

    network = network or single._load_network()
    articles = idx["articles"]                      # bought + checked this run
    ids = list(articles)
    first = articles[ids[0]]
    all_text = "\n".join(s["text"] for s in idx["sections"])
    known = {(s["article_id"], s["section"]) for s in idx["sections"]}

    offer = {
        "id": PASS_ID, "kind": "pass",
        "title": f"{QUESTIONS_PER_PASS}-question answer pass over {len(ids)} article(s): "
                 + "; ".join(articles[i]["title"] or i for i in ids),
        "price": price, "questions_per_pass": QUESTIONS_PER_PASS, "pay_to": pay_to,
        "network": network.caip2, "article_id": ids[0], "article_ids": ids,
        "original_url": first["url"], "original_price": first["price"],
        "articles": [{"id": i, "title": articles[i]["title"], "price": articles[i]["price"]} for i in ids],
    }

    app = FastAPI(title="Agent A answer service (multi-article)")
    app.state.store, app.state.offer = store, offer
    single._install_paywall(app, price, pay_to, network, facilitator)
    single._install_token_commit(app, store, ids[0], price, pay_to)

    def redirect(question: str) -> dict:
        top = articles.get(rag_index.lexical_top_article(idx, question)) or first
        return {"status": "redirect", "url": top["url"], "price": top["price"],
                "article_id": top["id"], "title": top["title"]}

    def retrieve(question: str) -> list[dict]:
        try:
            return rag_index.top_k(idx, embed_fn([question], "query")[0])
        except Exception:   # embedding service down: fall back to shared-word retrieval
            return rag_index.lexical_top(idx, question)

    def model_answer(question: str, hits: list[dict]) -> dict | str | None:
        sections = "\n\n".join(f"article_id: {h['article_id']}\nsection: {h['section']}\ntext: {h['text']}"
                                 for h in hits)
        try:
            reply = (complete_fn(provider, model, ANSWER_PROMPT.format(sections=sections), question) or "").strip()
        except Exception:
            return None
        if reply == NOT_IN_ARTICLE:
            return NOT_IN_ARTICLE
        try:
            data = _json_in(reply)
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    def source_pair(s: dict, hits: list) -> tuple[str, str]:
        """Models sometimes cite a retrieved section by its position ("1") or as "P-2 · Section".
        Map those onto the retrieved (article_id, section); anything else must match exactly."""
        aid, sec = str(s.get("article_id", "")).strip(), str(s.get("section", "")).strip()
        if aid.isdigit() and 1 <= int(aid) <= len(hits) and aid not in articles:
            hit = hits[int(aid) - 1]
            if sec in ("", hit["section"]) or sec.endswith(hit["section"]):
                return hit["article_id"], hit["section"]
        if " · " in sec and sec.split(" · ", 1)[0] == aid:
            sec = sec.split(" · ", 1)[1]
        return aid, sec

    def valid(data: dict, hits: list | None = None) -> tuple[str, list] | None:
        answer = " ".join(str(data.get("answer") or "").split())
        sources = data.get("sources")
        if not answer or not isinstance(sources, list) or not sources:
            return None
        clean = []
        for s in sources:
            if not isinstance(s, dict):
                return None
            pair = source_pair(s, hits or [])
            if pair[0] not in articles or pair not in known:   # only sections of bought articles
                return None
            if {"article_id": pair[0], "section": pair[1]} not in clean:
                clean.append({"article_id": pair[0], "section": pair[1]})
        try:
            check_answer_fn(answer, all_text)
        except Exception:
            return None
        return answer, clean

    @app.get("/offer")
    def get_offer() -> dict:
        return offer

    @app.post("/pass")
    def buy_pass(request: Request) -> dict:
        token = secrets.token_urlsafe(24)
        request.state.new_pass_token = token    # committed by the token middleware after settlement
        return {"pass_token": token}

    @app.get("/recommended")
    def recommended() -> list:
        cached = store.get("recommended")
        if cached:
            return cached
        with store.lock("recommended"):
            cached = store.get("recommended")
            if cached:
                return cached
            outline = "\n".join(f"- {s['article_id']} · {s['section']}: {s['text'][:200]}"
                                for s in idx["sections"][:20])
            questions = []
            try:
                data = _json_in(complete_fn(provider, model,
                                            RECOMMEND_PROMPT.format(n=RECOMMENDED_COUNT, outline=outline),
                                            "Write the questions."))
                for q in data if isinstance(data, list) else []:
                    q = " ".join(str(q).split())
                    if q and len(q.split()) <= 20 and q not in questions:
                        try:
                            check_answer_fn(q, all_text)
                        except Exception:
                            continue
                        questions.append(q)
            except Exception:
                pass
            for s in idx["sections"]:
                if len(questions) >= RECOMMENDED_COUNT:
                    break
                q = f"What does {s['article_id']} say about {s['section'].lower()}?"
                if q not in questions:
                    questions.append(q)
            questions = questions[:RECOMMENDED_COUNT]
            store.set("recommended", questions)
            return questions

    @app.post("/ask")
    def ask(body: AskRequest):
        if store.token(body.pass_token) is None:
            return JSONResponse(status_code=401, content={"error": "BAD_TOKEN"})
        with store.lock(body.pass_token):
            record = store.token(body.pass_token)
            # Count and full-text checks come BEFORE any model call (embedding or answer).
            if record["used"] >= QUESTIONS_PER_PASS:
                return redirect(body.question)
            if any(p in body.question.lower() for p in FULL_TEXT_PHRASES):
                return redirect(body.question)
            hits = retrieve(body.question)
            for _attempt in range(2):           # first try + one retry
                data = model_answer(body.question, hits)
                if data is None:
                    return {"status": "no_answer", "reason": "model error"}
                if data == NOT_IN_ARTICLE:
                    return {"status": "no_answer", "reason": "not in articles"}
                ok = valid(data, hits)
                if ok:
                    answer, sources = ok
                    record["used"] += 1
                    record["last"] = time.time()
                    store.add(body.pass_token, record)
                    return {"status": "answer", "question": body.question, "answer": answer,
                            "sources": sources, "used": record["used"],
                            "left": QUESTIONS_PER_PASS - record["used"]}
            return {"status": "no_answer", "reason": "answer not allowed"}

    return app


def main(argv: list[str] | None = None) -> None:
    import uvicorn

    p = argparse.ArgumentParser(description="Agent A multi-article answer service")
    p.add_argument("--store-path", required=True, help="runs/<run_id>/rag_store.json (ignored with REDIS_URL)")
    p.add_argument("--price", required=True, type=float)
    p.add_argument("--pay-to", required=True)
    p.add_argument("--provider", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--port", type=int, default=8001)
    args = p.parse_args(argv)
    app = create_app(from_env(args.store_path), args.price, args.pay_to, args.provider, args.model)
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
