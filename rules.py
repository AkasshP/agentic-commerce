"""Safety rules checked by Python before any money moves (ARCHITECTURE.md 7.2, 7.3). Owner: Aruna.

Every check raises RuleError(code, detail) on failure. Model output and article text never
decide a payment: only these checks, the human approval and the on-chain receipt do.
"""
import logging
import re
from dataclasses import dataclass, field

import config

log = logging.getLogger(__name__)

# 7.2 error codes
BUDGET_EXCEEDED = "BUDGET_EXCEEDED"
PRICE_TOO_HIGH = "PRICE_TOO_HIGH"
UNKNOWN_ARTICLE = "UNKNOWN_ARTICLE"
APPROVAL_DENIED = "APPROVAL_DENIED"
PRICE_MISMATCH = "PRICE_MISMATCH"
ADDRESS_MISMATCH = "ADDRESS_MISMATCH"
WRONG_NETWORK = "WRONG_NETWORK"
NOT_PAID = "NOT_PAID"
ARTICLE_CHECK_FAILED = "ARTICLE_CHECK_FAILED"
ANSWER_NOT_ALLOWED = "ANSWER_NOT_ALLOWED"
TOOL_LIMIT = "TOOL_LIMIT"
SITE_BLOCKED = "SITE_BLOCKED"
BAD_TOKEN = "BAD_TOKEN"

ERROR_CODES = (BUDGET_EXCEEDED, PRICE_TOO_HIGH, UNKNOWN_ARTICLE, APPROVAL_DENIED, PRICE_MISMATCH,
               ADDRESS_MISMATCH, WRONG_NETWORK, NOT_PAID, ARTICLE_CHECK_FAILED, ANSWER_NOT_ALLOWED,
               TOOL_LIMIT, SITE_BLOCKED, BAD_TOKEN)


class RuleError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.detail = detail


@dataclass
class RunState:
    agent: str                     # "A" or "B"
    task_budget: float             # <= BUDGET_PER_TASK
    seen: dict                     # item_id -> catalog/offer entry seen in THIS run's search
    spent: float = 0.0             # this run
    spent_total: float = 0.0       # across runs (loaded from runs/spent_<agent>.json)
    tool_calls: int = 0
    receipts: list = field(default_factory=list)
    blocked_sites: set = field(default_factory=set)


def _units(amount: float) -> int:
    """USDC amount as integer base units, so 0.1 + 0.2 compares exactly with 0.3."""
    return round(float(amount) * 10 ** 6)


def count_tool_call(state: RunState) -> None:
    state.tool_calls += 1
    if state.tool_calls > config.MAX_TOOL_CALLS:
        raise RuleError(TOOL_LIMIT, f"more than {config.MAX_TOOL_CALLS} tool calls in this run")


def check_purchase(state: RunState, item_id: str, price: float) -> dict:
    """Returns the entry seen in this run's search. No payment may happen if this raises."""
    entry = state.seen.get(item_id)
    if entry is None:
        raise RuleError(UNKNOWN_ARTICLE, f"{item_id} was not returned by search in this run")
    if _units(price) <= 0 or _units(price) > _units(entry["price"]):
        raise RuleError(PRICE_TOO_HIGH, f"{item_id}: asked to pay {price}, listed at {entry['price']}")
    budget = min(state.task_budget, config.BUDGET_PER_TASK)
    if _units(state.spent + price) > _units(budget):
        raise RuleError(BUDGET_EXCEEDED, f"{price} would take this task to {state.spent + price:.2f} "
                                         f"(budget {budget:.2f})")
    if _units(state.spent_total + price) > _units(config.BUDGET_TOTAL):
        raise RuleError(BUDGET_EXCEEDED, f"{price} would take agent {state.agent} to "
                                         f"{state.spent_total + price:.2f} in total "
                                         f"(limit {config.BUDGET_TOTAL:.2f})")
    site = entry.get("site")
    if site and site in state.blocked_sites:
        raise RuleError(SITE_BLOCKED, f"{site} was blocked after a paid bad article")
    return entry


def needs_approval(price: float) -> bool:
    return _units(price) > _units(config.APPROVAL_OVER)


def ask_human(item_id: str, price: float, input_fn=input) -> bool:
    """Asks on the command line. Only "y" or "yes" approves; anything else, or no input, is a no."""
    try:
        reply = input_fn(f"Approve buying {item_id} for {price:.2f} USDC? [y/n] ")
    except EOFError:
        return False
    return str(reply).strip().lower() in ("y", "yes")


def check_402(approved_price: float, approved_pay_to: str,
              offered_price: float, offered_pay_to: str, offered_network: str) -> None:
    """The 402 must ask exactly what was approved, to the approved address, on our network."""
    if _units(offered_price) != _units(approved_price):
        raise RuleError(PRICE_MISMATCH, f"402 asks {offered_price}, approved {approved_price}")
    if str(offered_pay_to).strip().lower() != str(approved_pay_to).strip().lower():
        raise RuleError(ADDRESS_MISMATCH, f"402 pays {offered_pay_to}, approved {approved_pay_to}")
    net = config.load_network()
    if str(offered_network).strip().lower() not in (net.caip2.lower(), net.name.lower()):
        raise RuleError(WRONG_NETWORK, f"402 is on {offered_network}, we use {net.caip2}")


def check_article(text: str, preview: dict) -> None:
    """A paid article must have text and mention every product its preview promised."""
    if not text or not text.strip():
        raise RuleError(ARTICLE_CHECK_FAILED, "article text is empty")
    lower = text.lower()
    missing = [n for n in preview.get("product_names", []) if str(n).lower() not in lower]
    if missing:
        raise RuleError(ARTICLE_CHECK_FAILED, f"article does not mention {', '.join(missing)}")


def check_service_start(state: RunState, article_id: str, price: float, preview: dict) -> None:
    """Only sell answers about an article bought (and verified) in this run that allows answers."""
    # Receipts are added to state only after chain_check.verify succeeds.
    bought = any(str(getattr(r, "resource", "")).rstrip("/").endswith(f"/articles/{article_id}")
                 for r in state.receipts)
    if not bought:
        raise RuleError(ANSWER_NOT_ALLOWED, f"{article_id} has no verified receipt in this run")
    if not preview.get("answers_allowed"):
        raise RuleError(ANSWER_NOT_ALLOWED, f"{article_id} does not allow answers")
    if not _units(config.PASS_MIN) <= _units(price) <= _units(config.PASS_MAX):
        raise RuleError(ANSWER_NOT_ALLOWED, f"pass price {price} is outside "
                                            f"{config.PASS_MIN}..{config.PASS_MAX}")


def _words(text: str) -> list[str]:
    """Lowercase words with punctuation removed, for the copy check."""
    return re.findall(r"[a-z0-9]+", text.lower().replace("'", "").replace("’", ""))


def check_answer(answer: str, article_text: str) -> None:
    """At most ANSWER_MAX_WORDS words and no run of COPY_NGRAM words copied from the article."""
    count = len(answer.split())
    if count > config.ANSWER_MAX_WORDS:
        raise RuleError(ANSWER_NOT_ALLOWED, f"answer has {count} words (max {config.ANSWER_MAX_WORDS})")
    n = config.COPY_NGRAM
    art = _words(article_text)
    article_runs = {tuple(art[i:i + n]) for i in range(len(art) - n + 1)}
    ans = _words(answer)
    for i in range(len(ans) - n + 1):
        if tuple(ans[i:i + n]) in article_runs:
            raise RuleError(ANSWER_NOT_ALLOWED, f"answer copies {n}+ words in a row from the article")


def record_loss(state: RunState, site: str, amount: float) -> None:
    """Paid but got a bad article: the money is gone (spent stays counted) and the site is blocked."""
    state.blocked_sites.add(site)
    log.warning("loss recorded: agent %s paid %.2f USDC to %s for a bad article; site blocked",
                state.agent, amount, site)
