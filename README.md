# Shopify product listing audit

Audits every **ARCHIVED** product in each of your Shopify stores, writes a report per store, and
(only when you say so) fixes the product and sets it **ACTIVE**.

- **Dry run is the default.** A normal run only reads from Shopify and writes a report on your computer.
- Writes happen only with `--apply --store <slug>`, after you type the store's slug to approve that store's latest report.
- Tokens are read from environment variables (or a local `.env` file that git ignores). They are never printed or logged.

## What it checks (in this order)

| Step | Check | If it fails |
|---|---|---|
| 1 | Content: title, description format (the `<li>` keys from your export), tags, options, variants, prices, required metafields (none by default). Banned words across all text fields, including plurals and verb forms, spacing, capitals and symbol tricks (`b@d`, `f e a t u r e`, `pr3mium`) | Blocked |
| 2 | Images: quality (resolution, sharpness, contrast) and brand/logo check via Google Cloud Vision | Branded or very low quality → blocked. Unclear brand → flagged for you |
| 3 | Vendor equals the store name exactly | Fixed automatically |
| 4 | Published on every online sales channel (Point of Sale excluded) | Fixed automatically |
| 5 | In the correct collection (`Jakker til menn`, `Home Accessories`, ...) | Added, or a manual collection is created. If a near-duplicate exists (`Mens Shirts` vs `Men's Shirts`), it's flagged instead |
| 6 | Each variant shows the image of its colour | Fixed if a matching image exists, otherwise flagged. A wrong image is never assigned |
| 7 | Handle = title in URL form (`Jakke med høy hals` → `jakke-med-hoy-hals`) | Fixed, plus a redirect from the old URL if the product was ever public. A collision is flagged (no `-1` numbering) |
| 8 | Set ACTIVE | Only if steps 1–7 have no flags |

*Blocked* means the product breaks a rule. *Flagged* means it needs your review. Either way, the product stays archived.

## Setup (once)

You need **Python 3.12 or newer** and **git**.

```bash
git clone https://github.com/joyceTustads/Shopify-Products-Automated.git
cd Shopify-Products-Automated
python -m venv .venv
# macOS / Linux:
source .venv/bin/activate
# Windows (PowerShell):
.venv\Scripts\Activate.ps1
pip install -r requirements-dev.txt
pip install -e . --no-deps
pytest            # all tests are offline; this should end with "passed"
```

## Open it in VS Code with Claude Code

1. **File → Open Folder…** and pick the `Shopify-Products-Automated` folder.
2. Install the recommended extensions when VS Code asks (Python, and Claude Code).
3. Select the interpreter: press `Ctrl+Shift+P` (`Cmd+Shift+P` on Mac), choose **Python: Select Interpreter**, and pick the `.venv` one.
4. Open a terminal with **Terminal → New Terminal**. The venv activates automatically. Run `pytest` to check everything works.
5. Open **Claude Code** from the sidebar (the Claude icon). It reads `CLAUDE.md` automatically, so it already knows the rules
   (dry run by default, never print tokens, no store calls in tests). Just ask in plain words, for example:
   - "Run a dry run for example-store and summarise the report."
   - "Add my store Nordic Wear to the config."
   - "Add 'ultra' to the banned words and run the tests."

## Configure your stores

`config/stores.json` lists the stores. It holds **names of environment variables**, never tokens:

```json
{
  "name": "Example Store",                         // exact vendor name products must have
  "slug": "example-store",                         // used with --store and for reports/<slug>/
  "shop_domain": "example-store.myshopify.com",
  "token_env": "SHOPIFY_TOKEN_EXAMPLE_STORE",      // env var that holds this store's token
  "rules_file": "rules/nb-clothing.json",          // format rules (from your export)
  "banned_word_languages": null,                   // null = check every language in the list
  "image_quality": { "good_min_side": 800, "good_min_sharpness": 100, "very_low_min_side": 300,
                     "very_low_sharpness": 15, "very_low_contrast": 8 },
  "brand_detector": { "type": "google_vision", "api_key_env": "GOOGLE_VISION_API_KEY",
                      "logo_branded_score": 0.6, "logo_unclear_score": 0.3, "brand_watchlist": [] }
}
```

The JSON file can't contain the `//` comments; they're only here to explain each field. Other files:

- `config/rules/nb-clothing.json`: the description `<li>` keys, option names per product type, how collections are named (`{name} til {gender}` for clothing, fixed names such as `Home Accessories` otherwise), gender words, plural endings and handle transliteration (`ø→o`, `å→a`, `æ→ae`). Add new product types here.
- `config/banned_words.txt`: one `LANGUAGE<TAB>term` per line, made from the "Banned words" section of `Banned words.xlsx`. The "Translations" section is not enforced. Edit this file to change the list.
- `config/reference/products_export.csv`: your Shopify export, used as the format reference. `shopify-audit derive-rules <export.csv>` prints the rules it finds.

## Create a per-store token

Create one token per store. Use a custom app in the Shopify admin:

1. In the Shopify admin, go to **Settings → Apps and sales channels → Develop apps**. If you're asked, allow custom app development. If Shopify sends you to the Dev Dashboard instead, create the app there.
2. Choose **Create an app** and name it, for example "Listing audit".
3. Under **Configuration → Admin API integration**, tick these scopes:
   `read_products`, `write_products`, `read_publications`, `write_publications`,
   `read_online_store_navigation`, `write_online_store_navigation` (the last two are for URL redirects).
   For dry runs only, the `read_` scopes are enough.
4. **Install app**, then reveal the **Admin API access token** (it starts with `shpat_`). Shopify shows it only once.
5. Store the token on your computer only, by doing one of these:
   - Copy `.env.example` to `.env` and put `SHOPIFY_TOKEN_EXAMPLE_STORE=shpat_...` in it. `.env` is git-ignored.
   - Set it in the terminal:
     - macOS/Linux: `export SHOPIFY_TOKEN_EXAMPLE_STORE=shpat_...`
     - Windows PowerShell: `$env:SHOPIFY_TOKEN_EXAMPLE_STORE="shpat_..."`

**Google Cloud Vision key (brand check):** in Google Cloud Console, create a project and turn on billing. Then enable **Cloud Vision API**, go to **APIs & Services → Credentials → Create credentials → API key**, and restrict the key to the Cloud Vision API. Put it in `.env` as `GOOGLE_VISION_API_KEY=...`. Each image uses two Vision features (logo and web detection). Google's free tier covers the first 1,000 units of each feature per month; check their current pricing after that.

Without a Vision key you can set `"brand_detector": {"type": "stub"}`. Every image then comes back as UNCLEAR, so nothing activates until you review it.

## Run a dry run

```bash
shopify-audit audit                          # every store
shopify-audit audit --store example-store    # one store
```

This writes `reports/<store>/<YYYY-MM-DD>.md` (for reading) and `.json` (machine-readable). The top of the report shows the counts of products that were **audited**, **would activate**, are **blocked**, and are **flagged**. After that comes one section per product, with every step's result, every proposed change, and every flag with its reason (and confidence for image decisions).

To try it without any store, run the offline demo: `shopify-audit audit --fixtures tests/fixtures/demo_store`

## Apply

```bash
shopify-audit audit --apply --store example-store
```

- It applies one store only, using that store's latest dry-run report. Use `--report path.json` to pick a different report. Reports older than 7 days are refused.
- It shows what will change and asks you to **type the store slug** to approve.
- It only touches products that were *would activate* in the report. Each product is re-checked right before writing. If it no longer passes, or its planned changes are different, it's skipped and you're told to run a new dry run.
- Every write is checked first and is skipped if it's already done. Running it again never duplicates collections, redirects or channel publications.
- On an API error, the write is **not** retried. The tool re-reads the product to see whether the write landed. If it can't confirm, it stops that product and leaves it archived.
- The results are written to `reports/<store>/<date>-apply.md` and `.json`.

## Other commands

```bash
shopify-audit check-text "Super s0ft og k0mfortabel"   # which banned words a text hits
shopify-audit image-metrics photo1.jpg photo2.jpg     # quality numbers, to tune thresholds
shopify-audit derive-rules export.csv                 # format rules found in a Shopify export
```

Tune the image thresholds on your own photos. Run `image-metrics` on a few images you consider good and a few you'd reject, then set `good_min_sharpness` and `very_low_sharpness` between them.

## Project layout

```
config/            stores.json, rules/, banned_words.txt, reference export
src/shopify_audit/
  cli.py           command line
  config.py        loads and validates stores.json and rules
  tokens.py        env-var secrets, .env loading, masking
  models.py        Product, StepResult, Flag, Change ...
  export_reference.py  reads the Shopify export with pandas
  shopify/         client.py (GraphQL + retries), queries.py, gateway.py (real store + in-memory fake)
  checks/          content, banned_words, image_quality, image_brand, images, vendor, channels,
                   collections, variants, handle, redirects
  pipeline.py      runs steps 1-8
  apply.py         --apply: read-before-write, idempotent, no blind retries
  reporting.py     Markdown + JSON reports
tests/             pytest, fixtures only, network disabled
```
