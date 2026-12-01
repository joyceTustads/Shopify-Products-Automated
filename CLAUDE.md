# Shopify listing audit tool

A Python 3.12+ CLI (`shopify-audit`) that audits ARCHIVED products in each store listed in `config/stores.json`. It writes reports to `reports/<store>/<date>.md|.json` and, only with `--apply --store <slug>`, fixes products and sets them ACTIVE. The team web app in `src/shopify_audit/web/` uses the same pipeline, reporting and apply code. Read `README.md` for the user-facing details.

## Hard rules (from the owner; never break them)

- **Never call Shopify, a store, Google Vision or any external service while building or testing.** Tests use fixtures only. `tests/conftest.py` disables sockets. Use `--fixtures tests/fixtures/demo_store` for demo runs.
- **Never write to a store.** The tool defaults to dry run. Do not run `shopify-audit audit --apply` against a real store yourself, and never deploy or run the web app against a real store. The owner runs apply after approving a report. In the web app, writes only happen after an employee approves a report, or for stores an admin switched to automatic mode.
- **Never hardcode, print, log or commit tokens or API keys.** They come from env vars named in `stores.json` (`token_env`, `api_key_env`) or a git-ignored `.env`. The web app keeps store tokens and the Vision key Fernet-encrypted in its database (key: `APP_ENCRYPTION_KEY`) and never shows them again. Pass any text that might contain one through `tokens.mask()`. Never read or echo `.env`.
- **Ask the owner before** adding a dependency (beyond httpx, pillow, opencv-python-headless, numpy, pandas, pytest, and for the web app fastapi, uvicorn, jinja2, python-multipart, sqlalchemy, cryptography, apscheduler, authlib, itsdangerous, psycopg[binary]; all pinned exactly in `requirements.txt` and `pyproject.toml`), changing the store list, or changing a business rule. Business rules live in: `config/rules/*.json`, `config/banned_words.txt`, thresholds in `stores.json`, and the decision logic in `src/shopify_audit/checks/`. In the web app, employees edit rules, banned words and thresholds at run time (stored in its database); only admins (`ADMIN_EMAILS`) may switch a store to automatic or change its daily activation limit.
- Writes must stay idempotent (read first, skip if already done). Never retry a write blindly: re-read to confirm.

## Common commands

```bash
source .venv/bin/activate            # Windows: .venv\Scripts\Activate.ps1
pytest                               # full offline test suite
pytest tests/test_banned_words.py    # one area
shopify-audit audit --fixtures tests/fixtures/demo_store --out /tmp/reports   # offline demo dry run
shopify-audit check-text "some text" # banned-word hits
shopify-audit image-metrics img.jpg  # image quality numbers
python tests/fixtures/build_demo_store.py   # rebuild the demo fixture store
python -m shopify_audit.web          # web app on http://127.0.0.1:8000 (env vars from .env; APP_FIXTURES_DIR for offline)
```

## Layout and conventions

- `src/shopify_audit/checks/<step>.py` exposes `STEP` and `check(product, ctx) -> StepResult`. Status: `PASS` (may carry `Change`s), `FLAG` (needs review) or `BLOCK` (breaks a rule). Any FLAG/BLOCK keeps the product archived.
- `pipeline.py` runs steps 1–7 in order and adds step 8 (activate) only when everything passes.
- `apply.py` maps each `Change.kind` to a gateway write with a read-before-write check. Add new kinds to `APPLY_ORDER`.
- `shopify/gateway.py`: `ShopifyGateway` (real API) and `FakeGateway` (in-memory, used by tests). Any new read or write must be added to both.
- `shopify/queries.py` holds every GraphQL document (Admin API version set in `stores.json`).
- Add a test for every new rule or step under `tests/`, using `make_product()` / `make_ctx()` from `tests/conftest.py`.
- Web app (`src/shopify_audit/web/`): `app.create_app()` builds it; `auth.py` Google sign-in (any Google account with a Google-verified email at `ALLOWED_EMAIL_DOMAIN`; Workspace is not required, owner decision 2026-12-01; an `hd` claim, if present, must match); `stores.py` store forms and `store_config()` (a store row → the pipeline's `StoreConfig`); `shopify_oauth.py` Connect with Shopify (one custom-distribution Dev Dashboard app per client store, OAuth authorization code grant with HMAC + one-time state, expiring offline tokens); `store_tokens.py` renews them (the GraphQL client takes a token function); `runner.py` jobs, the per-store lock (`stores.running_run_id`, conditional UPDATE), apply with the daily limit (calls `apply_store` one product at a time, apply.py unchanged); `scheduler.py` APScheduler daily jobs and automatic mode; `banned_words.py` the list in the database; `audit.py` the audit log (record every user action there). Every POST needs the CSRF token; templates must not use inline styles or scripts (CSP). Database: a new table needs only a model in `models.py`; a change to an existing table also needs a function appended to `db.MIGRATIONS` (never edit a shipped one).
- Web tests use `tests/web_support.py`: `FakeGoogle` (no Google calls), `FixtureStores` (every store is the demo FakeGateway), `InlineExecutor`, `start_scheduler=False`, `login()`, `csrf()`, `add_store()`. The socket guard only lets asyncio's local socket pair through.
