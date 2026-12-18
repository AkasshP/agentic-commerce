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

# Agent-driven phases: tool calls each phase may make (all still count toward the 15 per run).
SEARCH_CALLS, CHOOSE_CALLS, PUBLISH_CALLS, B_PASS_CALLS, FINISH_CALLS = 6, 2, 2, 6, 2
MAX_TURNS = 8        # model replies per phase
MAX_NUDGES = 2       # text-only replies before the phase gives up
SAY_LOG_CHARS = 300

PHASE_RULES = """Rules: you cannot pay directly; propose_purchase asks Python, which checks the budget and
rules and may ask a human. Only items returned by search_articles can be bought. Stay within budget.
Never paste article text."""
SEARCH_TEXT = ("search OUR catalog for articles that fit the task (try different words if needed) and "
               "preview the promising ones to see their summary and whether answers may be resold.")
CHOOSE_TEXT = ("choose which articles to buy. You may pick more than one if the total fits the budget. Only "
               "articles with answers_allowed true can be resold as answers. Preview first if unsure.")
BUY_TEXT = "buy the articles you chose with propose_purchase. If a purchase is refused, do not retry it."
PUBLISH_TEXT = "open your answer service with start_answer_service and a pass price you choose."
B_PASS_TEXT = ("you need a few facts, not a whole article. Search, preview, and buy the cheapest answer pass "
               "(kind \"pass\") that fits your goal with propose_purchase.")
FINISH_TEXT = ("end your task with finish(summary): what you bought or sold and what it cost, using only "
               "the amounts in the facts.")

AUTO_QUESTION_SYSTEM = """You are Agent B. Pick the ONE question from the list that best serves your goal.
Reply with the question text only."""


class PhaseError(Exception):
    """A request that does not fit the current phase (shown to the user)."""


def _now_id(kind: str) -> str:
    return f"{kind}-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}"


class Orchestrator:
    def __init__(self, book: approvals.Book | None = None, settings: dict | None = None,
                 complete_fn=None, embed_fn=None, chat_fn=None):
        self.book = book or approvals.BOOK
        self.book.on_change = self._on_card
        self._settings = settings
        self.complete = complete_fn or providers.complete
        self.chat = chat_fn                       # None: providers.chat, looked up at call time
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
            if self.status not in ("paused", "error"):
                raise PhaseError(f"cannot continue while {self.status}")
            if self.phase == "DONE":
                raise PhaseError("the run is done; create agents for a new run")
            if self.status == "error":    # Retry: run the failed phase again
                target = {"PAY": "APPROVAL"}.get(self.phase, self.phase)
                if target == "CREATED":
                    raise PhaseError("create agents again")
            else:
                order = PHASES.index(self.phase)
                target = {"CHOOSE": "APPROVAL", "APPROVAL": "INDEX", "PAY": "INDEX"}.get(self.phase) \
                    or PHASES[min(order + 1, len(PHASES) - 1)]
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

    # ------------------------------------------------------------ agent-driven phase loop
    #
    # In each phase the agent's own model decides which tools to call, through a tool loop like
    # agent/loop.py. Python only limits WHICH tools a phase offers, how many calls it may make,
    # and checks every call (rules.py, approval card, 402 lock, chain_check) exactly as before.

    def _phase_system(self, role: str, phase_text: str, done_name: str) -> str:
        agent = self.record["agents"][role]
        return (f"You are {agent['name']}, Agent {role}. Your goal: {agent['goal']}\n"
                f"{PHASE_RULES}\nThis phase: {phase_text}\n"
                f"Use only the tools offered. When this phase is done, call {done_name}.")

    def _agent_phase(self, role: str, phase_text: str, context: str, real: dict, local: dict,
                     done_name: str, max_calls: int, max_turns: int = MAX_TURNS) -> dict:
        """Run one phase as a tool loop. `real` maps an agent tool name to a guard(args) that may
        return an error dict instead of calling it, and `local` maps a phase tool name to
        (schema, handler). Ends when `done_name` returns without an error; returns that result."""
        agent = self.record["agents"][role]
        st = self._state(role)
        schemas = [s for s in tools.schemas(role) if s["name"] in real] + [s for s, _ in local.values()]
        messages: list = [{"role": "user", "content": context}]
        system = self._phase_system(role, phase_text, done_name)
        calls = nudges = 0
        chat = self.chat or providers.chat
        for _ in range(max_turns):
            reply = chat(agent["provider"], agent["model"], system, messages, schemas)
            messages.append({"role": "assistant", "reply": reply})
            if reply.text.strip():
                log_event(self.run_id, role, "say", {}, {"text": reply.text.strip()[:SAY_LOG_CHARS]})
            if not reply.tool_calls:
                if nudges >= MAX_NUDGES:
                    break
                nudges += 1
                messages.append({"role": "user", "content": f"Use the tools. When done, call {done_name}."})
                continue
            for call in reply.tool_calls:
                result, done = self._phase_call(role, st, call, real, local, calls, max_calls, done_name)
                if call.name in real:
                    calls += 1
                messages.append({"role": "tool", "tool_call_id": call.id, "content": result})
                if done:
                    return result
                if result.get("error") == "TOOL_LIMIT":
                    raise PhaseError(f"Agent {role} hit the {config.MAX_TOOL_CALLS}-call limit")
        raise PhaseError(f"{agent['name']} ({agent['model']}) gave up without calling {done_name} after "
                         f"{max_turns} replies; press Retry")

    def _phase_call(self, role, st, call, real, local, calls, max_calls, done_name):
        args = dict(call.args or {})
        if call.name in local:
            _, handler = local[call.name]
            result = handler(args)
            if call.name not in tools.TOOLS_A + tools.TOOLS_B:   # agent tools log themselves
                log_event(self.run_id, role, "decide", {"tool": call.name, **args}, result)
        elif call.name in real:
            if calls >= max_calls and call.name != done_name:   # the phase's own last step is always allowed
                result = {"error": "PHASE_LIMIT", "detail": f"no more tool calls this phase; call {done_name}"}
            else:
                guard = real[call.name]
                result = (guard(args) if guard else None) or self._call(role, call.name, args)
                result = self._for_model(result)
        else:
            result = {"error": "UNKNOWN_TOOL", "detail": f"{call.name} is not offered in this phase"}
        return result, call.name == done_name and "error" not in result

    @staticmethod
    def _for_model(result: dict) -> dict:
        """Article text and pass tokens stay in Python (kept in tools' run state); the model only
        needs to know the purchase worked."""
        out = dict(result)
        if "text" in out:
            out["text"] = f"<stored by Python for indexing, {len(result['text'])} characters>"
        if "pass_token" in out:
            out["pass_token"] = "<kept by Python>"
        return out

    @staticmethod
    def _local(name: str, description: str, props: dict, required: list, handler) -> tuple:
        schema = {"name": name, "description": description,
                  "parameters": {"type": "object", "properties": props, "required": required}}
        return name, (schema, handler)

    # ------------------------------------------------------------ phases

    def _refresh_found(self) -> None:
        st = self._state("A")
        previews = tools.previews_seen(st)
        found = []
        for item_id, item in st.seen.items():
            if item.get("kind", "article") != "article":
                continue
            p = previews.get(item_id, {})
            found.append({"id": item_id, "title": p.get("title") or item.get("title"),
                          "price": float(item.get("price", 0)),
                          "answers_allowed": p.get("answers_allowed", item.get("answers_allowed")),
                          "summary": p.get("summary"), "previewed": item_id in previews})
        self.found = found

    def _phase_search(self) -> None:
        a = self.record["agents"]["A"]
        context = (f"Task: {self.record['task']}\nBudget: {a['max_budget']:.2f} USDC\n"
                   f"Suggested searches: {', '.join(a['search_queries'])}")
        notes = {}
        local = dict([self._local(
            "done_searching", "End the search phase once you know which articles are worth considering.",
            {"summary": {"type": "string", "description": "One sentence on what you found"}}, ["summary"],
            lambda args: notes.update(summary=str(args.get("summary", ""))[:240]) or {"status": "ok"})])
        self._agent_phase("A", SEARCH_TEXT, context, {"search_articles": None, "get_preview": None}, local,
                          "done_searching", max_calls=SEARCH_CALLS)
        self._refresh_found()
        if not self.found:
            raise PhaseError("Agent A's search found no article; press Retry")
        self._say(f"Agent A found {len(self.found)} article(s): {notes.get('summary', '')} Next: Agent A chooses.")

    def _phase_choose(self) -> None:
        a = self.record["agents"]["A"]
        self._refresh_found()
        if not self.found:
            raise PhaseError("search found nothing to buy")
        picked = {}

        def choose(args):
            ids = [str(x) for x in (args.get("ids") or []) if isinstance(x, (str, int))]
            chosen = self._validate_choice(ids, a["max_budget"])
            if not chosen:
                return {"error": "BAD_CHOICE", "detail": "pick ids from the list that are previewed, have "
                        f"answers_allowed true and fit {a['max_budget']:.2f} USDC in total"}
            picked.update(chosen=chosen, why=" ".join(str(args.get("why", "")).split())[:240])
            return {"status": "ok", "chosen": [c["id"] for c in chosen]}

        local = dict([self._local(
            "choose_articles", "Choose which articles to buy. Total price must fit the budget.",
            {"ids": {"type": "array", "items": {"type": "string"}}, "why": {"type": "string"}},
            ["ids", "why"], choose)])

        def preview_guard(args):
            return None if any(i["id"] == args.get("id") for i in self.found) else \
                {"error": "NOT_FOUND", "detail": "preview only articles from the list"}

        context = (f"Task: {self.record['task']}\nBudget: {a['max_budget']:.2f} USDC\nArticles you found:\n"
                   + json.dumps(self.found, indent=1))
        self._agent_phase("A", CHOOSE_TEXT, context, {"get_preview": preview_guard}, local,
                          "choose_articles", max_calls=CHOOSE_CALLS)
        self._refresh_found()
        self.chosen, self.choose_why = picked["chosen"], picked["why"]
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
        chosen = {c["id"]: c for c in self.chosen}

        def buy_guard(args):
            item_id = str(args.get("id", ""))
            if item_id not in chosen:
                return {"error": "NOT_CHOSEN", "detail": f"buy only what you chose: {', '.join(chosen)}"}
            tried = [b for b in self.bought if b["id"] == item_id]
            if any(b["ok"] for b in tried):
                return {"error": "ALREADY_BOUGHT", "detail": item_id}
            if any(b.get("error") == "APPROVAL_DENIED" for b in tried):
                return {"error": "APPROVAL_DENIED", "detail": "the human already said no to this item"}
            self.phase = "APPROVAL" if chosen[item_id]["needs_approval"] else "PAY"
            r = self._call("A", "propose_purchase", args)
            self.status = "running"
            if "error" in r:
                self.bought.append({"id": item_id, "ok": False, "error": r["error"], "tx": r.get("tx")})
            else:
                self.bought.append({"id": item_id, "ok": True, "title": r.get("title", ""),
                                    "price": r["price"], "tx": r["tx"]})
            return r

        local = dict([self._local(
            "done_buying", "End the buying phase (after buying, or if a purchase was refused).",
            {"summary": {"type": "string"}}, ["summary"], lambda args: {"status": "ok"})])
        context = ("Buy the articles you chose, one propose_purchase per article at its listed price. "
                   "Purchases over 0.10 USDC wait for a human. Chosen:\n" + json.dumps(self.chosen, indent=1))
        self._agent_phase("A", BUY_TEXT, context, {"propose_purchase": buy_guard}, local, "done_buying",
                          max_calls=len(chosen) + 1)
        self.phase = "PAY"
        ok = [b for b in self.bought if b["ok"]]
        if not ok:
            raise PhaseError("nothing was bought: " + (", ".join(f"{b['id']} {b['error']}" for b in self.bought)
                                                       or "Agent A made no purchase"))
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
        ids = self.indexed["articles"]
        if self.indexed.get("mode") == "rag":
            def publish(args):
                try:
                    price = float(args.get("price"))
                except (TypeError, ValueError):
                    return {"error": "BAD_ARGS", "detail": "price must be a number"}
                return tools.start_rag_service(self._state("A"), ids, price, self._store_path())
            real = {}
            local = dict([self._local(
                "start_answer_service",
                f"Sell 3-question answer passes over the articles you bought ({', '.join(ids)}). "
                "Pass price between 0.01 and 0.15 USDC.",
                {"price": {"type": "number", "description": "Pass price in USDC"}}, ["price"], publish)])
        else:
            real = {"start_answer_service": lambda args: None if args.get("id") == ids[0] else
                    {"error": "NOT_INDEXED", "detail": f"sell answers about {ids[0]}"}}
            local = {}
        context = (f"You bought {', '.join(ids)}. Open your answer service so other agents can buy a pass. "
                   f"Pick a pass price (0.01 to 0.15 USDC); cheaper than the article sells better.")
        r = self._agent_phase("A", PUBLISH_TEXT, context, real, local, "start_answer_service",
                              max_calls=PUBLISH_CALLS)
        self.offer = r["offer"]
        self._say(f"Agent A sells pass {self.offer['id']} over {len(self.offer.get('article_ids') or [1])} "
                  f"article(s) for {self.offer['price']:.2f} USDC. Next: Agent B buys it.")

    def _phase_b_pass(self) -> None:
        b = self.record["agents"]["B"]
        st = self._state("B")
        got = {}

        def buy_guard(args):
            item_id = str(next((args[k] for k in ("id", "item_id", "purchase", "item") if k in args), ""))
            passes = {k: v for k, v in st.seen.items() if v.get("kind") == "pass"}
            if not passes:
                return {"error": "NO_PASS_SEEN", "detail": "call search_articles first; the answer pass "
                        "shows up there with kind \"pass\""}
            if item_id not in passes:
                example = next(iter(passes.values()))
                return {"error": "NOT_A_PASS", "detail": "in this phase buy only an answer pass: call "
                        f"propose_purchase with {{\"id\": \"{example['id']}\", \"price\": {example['price']}}}"}
            if "price" not in args:
                return {"error": "BAD_ARGS", "detail": f"missing price: use the listed price {passes[item_id]['price']}"}
            args = {"id": item_id, "price": args["price"]}
            r = self._call("B", "propose_purchase", args)
            self.status = "running"
            if "error" not in r:
                got.update(r)
            return r

        context = (f"Task: {b['goal']}\nBudget: {b['max_budget']:.2f} USDC\n"
                   f"Suggested searches: {', '.join(b['search_queries'])}")
        self._agent_phase("B", B_PASS_TEXT, context,
                          {"search_articles": None, "get_preview": None, "propose_purchase": buy_guard}, {},
                          "propose_purchase", max_calls=B_PASS_CALLS)
        self._pass_token = got["pass_token"]
        self.b_receipt = {"id": got["id"], "price": got["price"], "tx": got["tx"]}
        self._load_recommended()
        self._say(f"Agent B bought pass {got['id']} for {got['price']:.2f} USDC. Next: ask questions.")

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
                self._agent_finish(role)
        tools.stop_answer_service()
        self.report = self.build_report()
        self._say("Report ready. Next: finish the run.")

    def _agent_finish(self, role: str) -> None:
        """The agent writes its own summary with finish(); tools._finish rejects any amount or tx
        that is not a receipt. If the model cannot finish, Python's summary is used."""
        facts = self._summary(role)
        try:
            self._agent_phase(role, FINISH_TEXT, f"What happened (facts): {facts}", {"finish": None}, {},
                              "finish", max_calls=FINISH_CALLS, max_turns=3)
        except (PhaseError, providers.ProviderError):
            if self._state(role).tool_calls < config.MAX_TOOL_CALLS:
                self._call(role, "finish", {"summary": facts})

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
    import atexit
    os.environ["APPROVAL_MODE"] = "ui"           # the control UI always approves through cards
    atexit.register(tools.stop_answer_service)   # never leave Agent A's service running behind us
    print("Control UI: http://localhost:8090")
    uvicorn.run(app, host="127.0.0.1", port=8090, log_level="warning")
