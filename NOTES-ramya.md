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
