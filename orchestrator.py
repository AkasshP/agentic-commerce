"""Step-by-step control UI server: run state machine + HTTP API. Owner: Akassh.

    python orchestrator.py          # then open http://localhost:8090

Phases: CREATED -> SEARCH -> CHOOSE -> APPROVAL -> PAY -> INDEX -> PUBLISH -> B_PASS -> QUESTIONS
        -> REPORT -> DONE.
A phase runs on its own and then pauses; Next continues. Purchases over 0.10 pause on an
approval card that only POST /approvals/{id} can settle.

Every money step goes through agent/tools.dispatch, so rules.py, the human approval, wallet.py's
402 lock and chain_check.verify all still apply, and every call is logged and counted (15 per run).
The brief, model replies and article text can never start a payment on their own. Search uses
only OUR catalog (config.SITE_URL); no other website is fetched.
"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel

import config
import rules
from agent import approvals, providers, registry, tools
from logkit import log_event

PHASES = ["CREATED", "SEARCH", "CHOOSE", "APPROVAL", "PAY", "INDEX", "PUBLISH", "B_PASS",
          "QUESTIONS", "REPORT", "DONE"]
STEP_OF = {"CREATED": 1, "SEARCH": 1, "CHOOSE": 1, "APPROVAL": 2, "PAY": 2, "INDEX": 3, "PUBLISH": 3,
           "B_PASS": 4, "QUESTIONS": 5, "REPORT": 6, "DONE": 6}
PASS_PRICE = 0.10
MAX_PREVIEWS = 4

CHOOSE_SYSTEM = """You are Agent A. Pick which articles to buy for the user's task. You may pick
more than one, but the total price must stay within the budget, and only articles with
answers_allowed true can be resold as answers. Reply with JSON only:
{"buy": ["<id>", ...], "why": "<one sentence>"}"""

AUTO_QUESTION_SYSTEM = """You are Agent B. Pick the ONE question from the list that best serves your goal.
Reply with the question text only."""


class PhaseError(Exception):
    """A request that does not fit the current phase (shown to the user)."""


def _now_id(kind: str) -> str:
    return f"{kind}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"


class Orchestrator:
    def __init__(self, book: approvals.Book | None = None, settings: dict | None = None,
                 complete_fn=None, embed_fn=None):
        self.book = book or approvals.BOOK
        self.book.on_change = self._on_card
        self._settings = settings
        self.complete = complete_fn or providers.complete
        self.embed = embed_fn
        self._lock = threading.RLock()
        self._worker: threading.Thread | None = None
        self._reset()

    # ------------------------------------------------------------ state

    def _reset(self) -> None:
        self.run_id: str | None = None
        self.phase = None
        self.status = "idle"          # idle | running | approval | paused | error | done
        self.message = "Type a task and a budget, then press Create agents."
        self.record: dict | None = None
        self.states: dict = {}
        self.found: list = []
        self.chosen: list = []
        self.choose_why = ""
        self.bought: list = []
        self.offer: dict | None = None
        self._pass_token: str | None = None   # server-side only
        self.qa: list = []
        self.report: dict | None = None
        self.history: list = []
        self.indexed: dict = {}
        self.b_receipt: dict | None = None
        self.rag_note = ""             # why the single-article fallback is used, if it is
        self._recommended: list = []

    def settings(self) -> dict:
        if self._settings is None:
            import main
            self._settings = main.agent_settings()
        return self._settings

    def _say(self, message: str) -> None:
        self.message = message
        self.history.append({"ts": time.time(), "phase": self.phase, "message": message})

    def _on_card(self, card: dict) -> None:
        if card.get("run_id") != self.run_id:
            return
        if card["status"] == "pending":
            self.status, self.phase = "approval", "APPROVAL"
            self._say(f"Waiting for your approval: {card['item']} for {card['price']:.2f} USDC.")
        else:
            self.status = "running"
            if card["status"] == "approved":
                self.phase = "PAY"
                self._say(f"Approved. Paying for {card['item']}...")
            else:
                self._say(f"{card['item']}: {card['status']}. No payment.")

    # ------------------------------------------------------------ controls

    def create(self, task: str, budget) -> dict:
        with self._lock:
            if self.busy():
                raise PhaseError("a phase is still running")
            self._end_runs()
            self._reset()
            self.record = registry.create_agents(task, budget, self.settings(), complete_fn=self.complete)
            self.run_id = _now_id("ui")
            self.phase, self.status = "CREATED", "paused"
            a, b = self.record["agents"]["A"], self.record["agents"]["B"]
            self._say(f"Created {a['name']} and {b['name']}. Press Start search.")
            return self.public()

    def busy(self) -> bool:
        return self._worker is not None and self._worker.is_alive()

    def next(self) -> dict:
        with self._lock:
            if self.busy():
                raise PhaseError("a phase is still running")
            if self.status not in ("paused",):
                raise PhaseError(f"cannot continue while {self.status}")
            order = PHASES.index(self.phase)
            target = {"CHOOSE": "APPROVAL", "APPROVAL": "INDEX", "PAY": "INDEX"}.get(self.phase) \
                or PHASES[min(order + 1, len(PHASES) - 1)]
            if self.phase == "DONE":
                raise PhaseError("the run is done; create agents for a new run")
            self.phase, self.status = target, "running"
            self._worker = threading.Thread(target=self._run_phase, args=(target,), daemon=True)
            self._worker.start()
            return self.public()

    def start_search(self) -> dict:
        if self.phase != "CREATED":
            raise PhaseError("Start search is only for a new run (phase CREATED)")
        return self.next()

    def wait(self, timeout: float = 30.0) -> None:
        """Tests: block until the current phase stops running."""
        if self._worker is not None:
            self._worker.join(timeout)

    def _run_phase(self, phase: str) -> None:
        handler = getattr(self, f"_phase_{phase.lower()}")
        try:
            handler()
        except Exception as e:  # shown in the UI; nothing is retried automatically
            self.status = "error"
            self._say(f"{phase} failed: {type(e).__name__}: {e}")
            return
        if self.status == "running":
            self.status = "done" if self.phase == "DONE" else "paused"

    # ------------------------------------------------------------ agents' run states

    def _state(self, role: str):
        if role not in self.states:
            agent = self.record["agents"][role]
            st = rules.RunState(agent=role, task_budget=agent["max_budget"], seen={})
            tools.start_run(role, st, self.run_id, agent["provider"], agent["model"], key_env=agent["key_env"])
            log_event(self.run_id, role, "agent_start",
                      {"provider": agent["provider"], "model": agent["model"], "task": agent["goal"],
                       "name": agent["name"]}, {"address": agent["address"]})
            self.states[role] = st
        return self.states[role]

    def _call(self, role: str, name: str, args: dict) -> dict:
        return tools.dispatch(role, self._state(role), name, args)

    def _end_runs(self) -> None:
        tools.stop_answer_service()
        for role, st in list(self.states.items()):
            tools.end_run(st)
            log_event(self.run_id, role, "agent_end", {}, {"status": "stopped"})
        self.states = {}

    # ------------------------------------------------------------ phases

    def _phase_search(self) -> None:
        a = self.record["agents"]["A"]
        found: dict = {}
        for query in a["search_queries"]:
            r = self._call("A", "search_articles", {"query": query, "max_price": a["max_budget"]})
            for item in r.get("items", []):
                found.setdefault(item["id"], item)
        articles = [i for i in found.values() if i.get("kind", "article") == "article"]
        for item in articles[:MAX_PREVIEWS]:
            p = self._call("A", "get_preview", {"id": item["id"]})
            if "error" not in p:
                item.update({k: p.get(k) for k in ("summary", "answers_allowed") if k in p})
        self.found = [{k: i.get(k) for k in ("id", "title", "price", "answers_allowed", "summary")}
                      for i in articles]
        self._say(f"Found {len(self.found)} article(s) in our catalog. Next: Agent A chooses.")

    def _phase_choose(self) -> None:
        a = self.record["agents"]["A"]
        if not self.found:
            raise PhaseError("search found nothing to buy")
        user = (f"Task: {self.record['task']}\nBudget: {a['max_budget']:.2f} USDC\nArticles:\n"
                + json.dumps(self.found, indent=1))
        picked, why = [], ""
        try:
            data = registry._first_json(self.complete(a["provider"], a["model"], CHOOSE_SYSTEM, user))
            picked = [str(x) for x in data.get("buy", []) if isinstance(x, (str, int))]
            why = " ".join(str(data.get("why", "")).split())[:240]
        except Exception as e:
            why = f"model reply unusable ({type(e).__name__}); cheapest resellable articles chosen"
        self.chosen = self._validate_choice(picked, a["max_budget"])
        if not self.chosen:
            self.chosen = self._validate_choice([i["id"] for i in sorted(self.found, key=lambda i: i["price"])],
                                                a["max_budget"])
            why = why or "cheapest resellable articles within budget"
        if not self.chosen:
            raise PhaseError("no article that allows answers fits the budget")
        self.choose_why = why
        ids = ", ".join(f"{c['id']} ({c['price']:.2f})" for c in self.chosen)
        self._say(f"Agent A chose {ids}. Next: buy (approval needed over {config.APPROVAL_OVER:.2f}).")

    def _validate_choice(self, ids: list, budget: float) -> list:
        """Only items found in this run's search, resellable, no repeats, total within budget."""
        by_id = {i["id"]: i for i in self.found}
        out, total = [], 0.0
        for item_id in ids:
            item = by_id.get(item_id)
            if not item or not item.get("answers_allowed") or any(c["id"] == item_id for c in out):
                continue
            if round((total + item["price"]) * 1e6) > round(budget * 1e6):
                continue
            total += item["price"]
            out.append({"id": item_id, "title": item["title"], "price": item["price"],
                        "needs_approval": rules.needs_approval(item["price"])})
        return out

    def _phase_approval(self) -> None:
        for item in self.chosen:
            self.phase = "APPROVAL" if item["needs_approval"] else "PAY"
            r = self._call("A", "propose_purchase", {"id": item["id"], "price": item["price"]})
            self.status = "running"
            if "error" in r:
                self.bought.append({"id": item["id"], "ok": False, "error": r["error"], "tx": r.get("tx")})
            else:
                self.bought.append({"id": item["id"], "ok": True, "title": r.get("title", ""),
                                    "price": r["price"], "tx": r["tx"]})
        self.phase = "PAY"
        ok = [b for b in self.bought if b["ok"]]
        if not ok:
            raise PhaseError("nothing was bought: " + ", ".join(f"{b['id']} {b['error']}" for b in self.bought))
        self._say(f"Bought {', '.join(b['id'] for b in ok)}, verified on chain. Next: index the articles.")

    def rag_mode(self) -> str:
        value = (os.getenv("RAG_MODE") or "local").strip().lower()
        return value if value in ("local", "single", "serverless") else "local"

    def _store_path(self) -> str:
        return os.path.join(config.RUNS_DIR, self.run_id, "rag_store.json")

    def _resellable_ids(self) -> list:
        previews = tools.previews_seen(self._state("A"))
        return [b["id"] for b in self.bought if b["ok"] and previews.get(b["id"], {}).get("answers_allowed")]

    def _phase_index(self) -> None:
        from rag import index as rag_index
        from rag import store as rag_store
        st = self._state("A")
        bought, previews = tools.bought_articles(st), tools.previews_seen(st)
        ids = self._resellable_ids()
        if not ids:
            raise PhaseError("no bought article allows answers")
        run_dir = os.path.join(config.RUNS_DIR, self.run_id, "articles")
        os.makedirs(run_dir, exist_ok=True)
        articles = []
        for item_id in ids:   # local copies for the single-article fallback; never sent to the UI
            article = {**bought[item_id], "price": previews.get(item_id, {}).get("price")}
            with open(os.path.join(run_dir, f"{item_id}.json"), "w", encoding="utf-8") as f:
                json.dump(article, f)
            articles.append(article)
        if self.rag_mode() == "single":
            self.rag_note = "RAG_MODE=single: one-article answer service"
            self.indexed = {"articles": ids[:1], "sections": 0, "mode": "single"}
            self._say(f"Single-article mode: {ids[0]} will be sold. Next: publish the pass.")
            return
        try:
            idx = rag_index.build(articles, embed_fn=self.embed or rag_index.nvidia_embed, site_url=config.SITE_URL)
        except Exception as e:
            self.rag_note = f"indexing failed ({type(e).__name__}: {e}); using the single-article service"
            self.indexed = {"articles": ids[:1], "sections": 0, "mode": "single"}
            self._say(f"Embedding failed, so falling back to the single-article service. {self.rag_note}")
            return
        store = rag_store.from_env(self._store_path())
        store.set("index", idx)
        store.delete("recommended")
        self.indexed = {"articles": ids, "sections": len(idx["sections"]), "mode": "rag",
                        "embed_model": idx["embed_model"]}
        self._say(f"Indexed {len(ids)} article(s) into {len(idx['sections'])} sections. Next: publish the pass.")

    def _phase_publish(self) -> None:
        if self.indexed.get("mode") == "rag":
            r = tools.start_rag_service(self._state("A"), self.indexed["articles"], PASS_PRICE, self._store_path())
        else:
            r = self._call("A", "start_answer_service", {"id": self.indexed["articles"][0], "price": PASS_PRICE})
        if "error" in r:
            raise PhaseError(f"{r['error']}: {r.get('detail', '')}")
        self.offer = r["offer"]
        self._say(f"Agent A sells pass {self.offer['id']} over {len(self.offer.get('article_ids') or [1])} "
                  f"article(s) for {self.offer['price']:.2f} USDC. Next: Agent B buys it.")

    def _phase_b_pass(self) -> None:
        b = self.record["agents"]["B"]
        r = self._call("B", "search_articles", {"query": b["search_queries"][0], "max_price": b["max_budget"]})
        passes = [i for i in r.get("items", []) if i.get("kind") == "pass"]
        if not passes:
            raise PhaseError("Agent B found no answer pass (is Agent A's service running?)")
        offer = passes[0]
        self._call("B", "get_preview", {"id": offer["id"]})
        r = self._call("B", "propose_purchase", {"id": offer["id"], "price": offer["price"]})
        self.status = "running"
        if "error" in r:
            raise PhaseError(f"Agent B could not buy the pass: {r['error']}")
        self._pass_token = r["pass_token"]
        self.b_receipt = {"id": offer["id"], "price": r["price"], "tx": r["tx"]}
        self._load_recommended()
        self._say(f"Agent B bought pass {offer['id']} for {r['price']:.2f} USDC. Next: ask questions.")

    def _phase_questions(self) -> None:
        self._say("Ask Agent A up to 3 questions. A 4th question is redirected to the original. "
                  "Press Next for the report.")

    def ask(self, question: str | None = None, auto: bool = False) -> dict:
        with self._lock:
            if self.phase != "QUESTIONS" or self.status != "paused":
                raise PhaseError("questions are asked in the QUESTIONS phase")
            if auto or not (question or "").strip():
                question = self._auto_question()
            question = " ".join(question.split())[:300]
            r = self._call("B", "ask", {"pass_token": self._pass_token, "question": question})
            r = {k: v for k, v in r.items() if k not in ("pass_token", "question")}
            if r.get("status") == "redirect" and not r.get("article_id"):
                r["article_id"] = str(r.get("url", "")).rstrip("/").rsplit("/", 1)[-1]
            entry = {"question": question, "auto": auto, **r}
            self.qa.append(entry)
            return entry

    def recommended(self) -> list:
        """The 5 recommended questions, loaded once after Agent B buys the pass (never fetched
        while the UI polls)."""
        return self._recommended

    def _load_recommended(self) -> None:
        questions = []
        if self.indexed.get("mode") == "rag":
            try:
                import httpx
                r = httpx.get(f"{config.SERVICE_URL}/recommended", timeout=90.0)
                if r.status_code == 200 and isinstance(r.json(), list):
                    questions = [" ".join(str(q).split()) for q in r.json()]
            except Exception:
                questions = []
        if not questions:   # single-article service: the site's own sample questions
            for item_id in self.indexed.get("articles", []):
                questions += tools.previews_seen(self._state("A")).get(item_id, {}).get("sample_questions") or []
        self._recommended = [q for q in dict.fromkeys(questions) if q][:5]

    def _auto_question(self) -> str:
        b = self.record["agents"]["B"]
        options = self.recommended() or [b["goal"]]
        asked = {q["question"] for q in self.qa}
        options = [o for o in options if o not in asked] or options
        try:
            reply = self.complete(b["provider"], b["model"], AUTO_QUESTION_SYSTEM,
                                  f"Goal: {b['goal']}\nQuestions:\n" + "\n".join(options)).strip()
        except Exception:
            reply = ""
        return reply if reply in options else options[0]

    def _phase_report(self) -> None:
        for role in ("A", "B"):
            if role in self.states:
                self._call(role, "finish", {"summary": self._summary(role)})
        tools.stop_answer_service()
        self.report = self.build_report()
        self._say("Report ready. Next: finish the run.")

    def _summary(self, role: str) -> str:
        if role == "A":
            ok = [b for b in self.bought if b["ok"]]
            spent = sum(b["price"] for b in ok)
            return (f"Bought {', '.join(b['id'] for b in ok)} for {spent:.2f} USDC and sold answer passes "
                    f"at {self.offer['price']:.2f} USDC." if self.offer else "Bought articles.")
        answers = sum(1 for q in self.qa if q.get("status") == "answer")
        return f"Bought pass for {self.b_receipt['price']:.2f} USDC and got {answers} answer(s)."

    QA_FIELDS = ("question", "auto", "status", "answer", "sources", "used", "left", "reason",
                 "article_id", "url", "price", "error")

    def build_report(self) -> dict:
        """Receipts re-verified on chain (report.collect), P&L from verified payments only, each
        agent's name and wallet, the formal Q&A table and the redirects."""
        import report
        data = report.collect(self.run_id)
        agents = {role: {k: a[k] for k in ("name", "address", "provider", "model")}
                  for role, a in self.record["agents"].items()}
        qa = [{k: q[k] for k in self.QA_FIELDS if k in q} for q in self.qa]
        return {"run_id": self.run_id, "task": self.record["task"], "agents": agents,
                "pnl": data["pnl"], "receipts": data["receipts"], "qa": qa,
                "answers": sum(1 for q in qa if q.get("status") == "answer"),
                "redirects": sum(1 for q in qa if q.get("status") == "redirect"),
                "no_answers": sum(1 for q in qa if q.get("status") == "no_answer"),
                "articles": self.indexed.get("articles", []), "offer": self.offer,
                "sentence": report.OWN_AGENT_SENTENCE}

    def _phase_done(self) -> None:
        self._end_runs()
        self._say("Done. Create agents to start a new run.")

    # ------------------------------------------------------------ view

    def public(self) -> dict:
        """Everything the UI shows. Never a key, a key's env var name, a pass token or article text."""
        import dashboard
        rec = registry.public(self.record)
        if rec:
            for agent in rec["agents"].values():
                agent["balance"] = dashboard.usdc_balance(agent["address"])
        return {
            "run_id": self.run_id, "phase": self.phase, "step": STEP_OF.get(self.phase),
            "status": self.status, "busy": self.busy(), "message": self.message,
            "phases": PHASES, "record": rec,
            "approvals": [c for c in self.book.pending() if c.get("run_id") == self.run_id],
            "found": self.found, "chosen": self.chosen, "choose_why": self.choose_why,
            "bought": self.bought, "offer": self.offer, "has_pass": self._pass_token is not None,
            "indexed": self.indexed, "rag_mode": self.rag_mode(), "rag_note": self.rag_note,
            "qa": self.qa, "recommended": self._recommended if self.phase in ("QUESTIONS", "REPORT", "DONE") else [],
            "report": self.report, "history": self.history[-30:],
        }


# ---------------------------------------------------------------- HTTP

HERE = os.path.dirname(os.path.abspath(__file__))
app = FastAPI(title="Agentic Commerce control")
ORCH: Orchestrator | None = None


def orch() -> Orchestrator:
    global ORCH
    if ORCH is None:
        ORCH = Orchestrator()
    return ORCH


def _guard(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (PhaseError, registry.RegistryError, approvals.ApprovalError) as e:
        raise HTTPException(status_code=409, detail=str(e)) from None
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"{type(e).__name__}: {e}") from None


class CreateBody(BaseModel):
    task: str
    budget: float


class DecisionBody(BaseModel):
    approve: bool


class AskBody(BaseModel):
    question: str | None = None
    auto: bool = False


@app.get("/")
def page():
    return FileResponse(os.path.join(HERE, "dashboard", "index.html"))


@app.get("/api/control")
def api_control():
    return orch().public()


@app.post("/api/agents")
def api_create(body: CreateBody):
    return _guard(orch().create, body.task, body.budget)


@app.post("/api/start-search")
def api_start_search():
    return _guard(orch().start_search)


@app.post("/api/next")
def api_next():
    return _guard(orch().next)


@app.post("/approvals/{card_id}")
def api_decide(card_id: str, body: DecisionBody):
    """The ONLY way to approve a purchase."""
    o = orch()
    _guard(o.book.decide, card_id, body.approve)
    return o.public()


@app.post("/api/ask")
def api_ask(body: AskBody):
    return _guard(orch().ask, body.question, body.auto)


@app.get("/api/report")
def api_report():
    o = orch()
    if o.report is None:
        raise HTTPException(status_code=409, detail="no report yet")
    return o.report


@app.get("/api/state")
def api_state(run: str | None = None):
    import dashboard
    return dashboard.api_state(run or orch().run_id)


@app.get("/api/runs")
def api_runs():
    import dashboard
    return dashboard.run_ids()


if __name__ == "__main__":
    import uvicorn
    os.environ["APPROVAL_MODE"] = "ui"           # the control UI always approves through cards
    print("Control UI: http://localhost:8090")
    uvicorn.run(app, host="127.0.0.1", port=8090, log_level="warning")
