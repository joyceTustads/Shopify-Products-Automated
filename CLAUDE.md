# Shopify listing audit tool

A Python 3.12+ CLI (`shopify-audit`) that audits ARCHIVED products in each store listed in `config/stores.json`. It writes reports to `reports/<store>/<date>.md|.json` and, only with `--apply --store <slug>`, fixes products and sets them ACTIVE. Read `README.md` for the user-facing details.

## Hard rules (from the owner; never break them)

- **Never call Shopify, a store, Google Vision or any external service while building or testing.** Tests use fixtures only. `tests/conftest.py` disables sockets. Use `--fixtures tests/fixtures/demo_store` for demo runs.
- **Never write to a store.** The tool defaults to dry run. Do not run `shopify-audit audit --apply` against a real store yourself. The owner runs apply after approving a report.
- **Never hardcode, print, log or commit tokens or API keys.** They come from env vars named in `stores.json` (`token_env`, `api_key_env`) or a git-ignored `.env`. Pass any text that might contain one through `tokens.mask()`. Never read or echo `.env`.
- **Ask the owner before** adding a dependency (beyond httpx, pillow, opencv-python-headless, numpy, pandas, pytest), changing the store list, or changing a business rule. Business rules live in: `config/rules/*.json`, `config/banned_words.txt`, thresholds in `stores.json`, and the decision logic in `src/shopify_audit/checks/`.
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
```

## Layout and conventions

- `src/shopify_audit/checks/<step>.py` exposes `STEP` and `check(product, ctx) -> StepResult`. Status: `PASS` (may carry `Change`s), `FLAG` (needs review) or `BLOCK` (breaks a rule). Any FLAG/BLOCK keeps the product archived.
- `pipeline.py` runs steps 1–7 in order and adds step 8 (activate) only when everything passes.
- `apply.py` maps each `Change.kind` to a gateway write with a read-before-write check. Add new kinds to `APPLY_ORDER`.
- `shopify/gateway.py`: `ShopifyGateway` (real API) and `FakeGateway` (in-memory, used by tests). Any new read or write must be added to both.
- `shopify/queries.py` holds every GraphQL document (Admin API version set in `stores.json`).
- Add a test for every new rule or step under `tests/`, using `make_product()` / `make_ctx()` from `tests/conftest.py`.
