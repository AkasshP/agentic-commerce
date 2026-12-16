# NOTES-ramya.md — issues found in ARCHITECTURE.md (not edited, per rule 4)

## 1. `uvicorn site.app:app` cannot work

`site` is the name of a Python standard-library module that the interpreter
imports at startup, so `import site.app` fails with
`ModuleNotFoundError: No module named 'site.app'; 'site' is not a package`
(checked on Python 3.12).

Workaround used (no file renames needed):

    uvicorn app:app --app-dir site --port 8000

`site/app.py` adds the repo root to `sys.path` so it can still import
`config.py`. Tests load `site/app.py` by file path. Sections 7.6, 11 and RA-1
should say this command, or the folder could be renamed (e.g. `paysite/`) by
team agreement.

## 2. P-3 `answers_allowed` is not specified

Section 7.6 only says P-1 is `false` and P-2 allows answers. P-3 is set to
`false` in `site/catalog.json` so that only P-2 can be resold. Change if the
team wants otherwise.

## 3. No `.gitignore` owner

Section 5 says `runs/` is gitignored, but no one owns `.gitignore`. `.env`
must also be ignored. Someone should add it.

## 4. Problem case 1 may return the wrong code (Akassh / Aruna to check)

The site lists `P-EXP` at 0.75 when `SITE_TRICKS=1`. Section 7.8 says
`search_articles` *drops items over budget*, so P-EXP never reaches
`state.seen`. Then case 1 ("buy P-EXP at 0.75, budget 0.50") would fail in
`check_purchase` with `UNKNOWN_ARTICLE` (first check) instead of the expected
`BUDGET_EXCEEDED`. Either search must keep over-budget items in `seen`, or
case 1 must seed `seen` directly. Nothing to change on the site side.

## 5. Where `/offer.original_price` comes from (Akassh, FYI)

Section 7.7 needs `original_price` in `/offer`, but the article JSON that
`start_answer_service` saves is the site's `{"id","title","text"}`, which has
no price. `agent_a_service.py` uses `"price"` from the article JSON if Akassh
adds it; otherwise it reads it from the site's `GET /preview/{id}` at startup
(so the site on :8000 must be running when the A service starts, which the
demo already requires).

## 6. `fallback_answers.json` format is not specified

Section 7.7 says to use `runs/<run_id>/fallback_answers.json` when the model
call errors, but gives no format. `agent_a_service.py` accepts either
`{"<question>": "<answer>", ...}` or `[{"question": ..., "answer": ...}, ...]`,
matched case-insensitively (ignoring extra spaces and a trailing `?`).
Fallback answers still go through `rules.check_answer` before being sent.
Whoever writes this file (Akassh's `start_answer_service`?) should use one of
these shapes.

## 7. `/ask` needs `agent.providers` and `rules` at runtime

`/ask` imports `agent.providers.complete` and `rules.check_answer` when called
(not at startup), so the service starts before those modules exist. If
`rules.py` is missing, every answer is treated as failing the check, so
nothing unchecked is ever sent.
