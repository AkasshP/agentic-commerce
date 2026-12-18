"""Split bought articles into sections, embed them, retrieve the top 4. Owner: Akassh.

Sections come from markdown headings. Embeddings use an NVIDIA embedding model (EMBED_MODEL,
default nvidia/nemotron-3.5-embed-1b) through NVIDIA's OpenAI-compatible endpoint. Retrieval is
cosine similarity, top 4. lexical_top_article() picks an article with NO model call, for redirects.
"""

from __future__ import annotations

import math
import os
import re

DEFAULT_EMBED_MODEL = "nvidia/nemotron-3.5-embed-1b"
TOP_K = 4
HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
WORD = re.compile(r"[a-z0-9]+")
STOP = {"the", "a", "an", "of", "and", "or", "to", "in", "on", "for", "is", "are", "what", "which", "how",
        "does", "do", "it", "its", "with", "about", "me", "i", "you", "this", "that", "best", "much"}


def split_sections(article: dict) -> list[dict]:
    """[{"article_id", "section", "text"}] split at markdown headings; text before any heading -> title."""
    sections, title, lines = [], article.get("title") or article["id"], []
    current = title

    def flush():
        text = "\n".join(lines).strip()
        if text:
            sections.append({"article_id": article["id"], "section": current, "text": text})

    for line in article["text"].splitlines():
        m = HEADING.match(line)
        if m:
            flush()
            current, lines = m.group(2).strip(), []
        else:
            lines.append(line)
    flush()
    return sections


def nvidia_embed(texts: list[str], input_type: str) -> list[list[float]]:
    """input_type: "passage" for sections, "query" for questions."""
    import openai
    key = (os.getenv("NVIDIA_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("NVIDIA_API_KEY is not set (needed for embeddings)")
    client = openai.OpenAI(base_url=os.getenv("NVIDIA_BASE_URL") or "https://integrate.api.nvidia.com/v1",
                           api_key=key)
    model = os.getenv("EMBED_MODEL") or DEFAULT_EMBED_MODEL
    resp = client.embeddings.create(model=model, input=texts, extra_body={"input_type": input_type})
    return [d.embedding for d in sorted(resp.data, key=lambda d: d.index)]


def build(articles: list[dict], embed_fn=None, site_url: str = "http://localhost:8000") -> dict:
    """articles: [{"id","title","text","price"}] bought and checked this run."""
    embed_fn = embed_fn or nvidia_embed
    sections = [s for a in articles for s in split_sections(a)]
    if not sections:
        raise ValueError("no text to index")
    vectors = embed_fn([f"{s['section']}\n{s['text']}" for s in sections], "passage")
    for s, v in zip(sections, vectors):
        s["vector"] = list(v)
    meta = {a["id"]: {"id": a["id"], "title": a.get("title", ""), "price": a.get("price"),
                      "url": f"{site_url}/articles/{a['id']}"} for a in articles}
    return {"articles": meta, "sections": sections,
            "embed_model": os.getenv("EMBED_MODEL") or DEFAULT_EMBED_MODEL}


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


def top_k(index: dict, query_vector: list[float], k: int = TOP_K) -> list[dict]:
    scored = sorted(index["sections"], key=lambda s: cosine(s["vector"], query_vector), reverse=True)
    return scored[:k]


def _terms(text: str) -> set[str]:
    return {w for w in WORD.findall(text.lower()) if w not in STOP and len(w) > 1}


def lexical_top(index: dict, question: str, k: int = TOP_K) -> list[dict]:
    q = _terms(question)
    scored = sorted(index["sections"], key=lambda s: len(q & _terms(s["section"] + " " + s["text"])),
                    reverse=True)
    return scored[:k]


def lexical_top_article(index: dict, question: str) -> str:
    """The article most related to the question by shared words. No model call."""
    best = lexical_top(index, question, k=1)
    return best[0]["article_id"] if best else next(iter(index["articles"]))
