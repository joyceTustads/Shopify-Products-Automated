# Shopify product listing audit

Audits every **ARCHIVED** product in each of your Shopify stores, writes a report per store, and
(only when you say so) fixes the product and sets it **ACTIVE**.

- **Dry run is the default.** A normal run only reads from Shopify and writes a report on your computer.
- Writes happen only with `--apply --store <slug>`, after you type the store's slug to approve that store's latest report.
- Tokens are read from environment variables (or a local `.env` file that git ignores). They are never printed or logged.
- The team can also use it as a web app (Google sign-in, daily schedule, approve in the browser). See [Deploy for the team](#deploy-for-the-team).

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

This section is for the command line. The web app connects stores with **Connect with Shopify** instead (see
[Deploy for the team](#deploy-for-the-team), step 5).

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

## Deploy for the team

The web app (`src/shopify_audit/web/`) uses the same checks, reports and apply code as the command line. Employees
sign in with their **@trustads.digital** Google account. Everything they do is in the app's **Audit log**.

What the team can do in the app:

- **Add, edit or disable a store.** Fields: name, slug, `*.myshopify.com` domain, Shopify connection (Connect with Shopify), vendor name,
  rules (start from a file in `config/rules/`, then edit them), banned-word languages, image-quality thresholds,
  brand detector, daily activation limit, daily run time and time zone.
- **Read reports.** Each store's reports show the summary first. Filter the products by *would activate*,
  *blocked* and *flagged*, and download the report as `.md` or `.json`.
- **Run a dry run.** Click **Run dry run now** at any time.
- **Approve and apply.** This applies the latest report's *would-activate* products, up to the daily limit.
- **Edit the banned-words list.** The list starts as a copy of `config/banned_words.txt`.

Every enabled store also gets a dry run each day at its run time:

- **approve mode** (the default): the report waits until someone approves it.
- **automatic mode**: the would-activate products are applied right after the dry run, up to the daily limit.
- Only the **admins** listed in `ADMIN_EMAILS` can switch a store to automatic or change its daily limit.

You need: a Google account for your @trustads.digital address that can create a Google Cloud project, a
[Render](https://render.com) account, and this repository on GitHub.

**Who can sign in:** any Google account whose email address is `@trustads.digital` and verified by Google.
trustads.digital doesn't have to be on Google Workspace. Someone without a Google account for their work
address creates one at [accounts.google.com/signup](https://accounts.google.com/signup): choose **Use my current
email address instead**, enter the @trustads.digital address, and type the code Google sends to that mailbox.

### 1. Create the Google sign-in (OAuth) client

1. Open the [Google Cloud Console](https://console.cloud.google.com/), signed in with your @trustads.digital account.
   Create a project, for example "Listing audit".
2. Go to **APIs & Services → OAuth consent screen**. Newer consoles call it **Google Auth Platform → Branding /
   Audience**.
   - App name: "Listing audit". Support email: yours.
   - **User type / Audience:** if trustads.digital is on Google Workspace, choose **Internal**. If not, choose
     **External**, then on the **Audience** page click **Publish app**. Google doesn't review apps that only ask
     for the basic scopes below. Or leave it in *Testing* and add each employee under **Test users**.
     Either way, the app itself only lets in verified @trustads.digital addresses.
   - Scopes: `openid`, `email`, `profile`. These are the defaults and nothing else is needed.
3. Go to **Credentials → Create credentials → OAuth client ID** (or **Clients → Create client**):
   - Application type: **Web application**.
   - **Authorized redirect URIs:** `https://listing-audit.onrender.com/auth/callback`. Use your service's real
     Render URL, and add your own domain too if you add one later. For a local test, also add
     `http://127.0.0.1:8000/auth/callback`.
4. Copy the **Client ID** and **Client secret** into your password manager.

### 2. Generate the encryption key

Store tokens and the Google Vision key are saved encrypted with this key. Run this on your computer, in the
project's `.venv`:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

Save the output in your password manager as `APP_ENCRYPTION_KEY`. **If this key is lost or changed, the saved
tokens can't be read any more.** You would then have to enter every store token and the Vision key again.

To change the key later, set `APP_ENCRYPTION_KEY=<new key>,<old key>`. The app can then read secrets saved with
either key. Re-save each store token so it's encrypted with the new key, then remove the old key.

### 3. Deploy on Render

1. Make sure the branch you want to run, normally `main`, is on GitHub.
2. In Render: **New → Blueprint**. Pick this repository. Render reads `render.yaml` and creates:
   - the web service **listing-audit**, built from the `Dockerfile`
   - a private Postgres database, **listing-audit-db**, that only your Render services can reach
3. Render asks for the secret values. Paste them in:

   | Variable | Value |
   |---|---|
   | `APP_ENCRYPTION_KEY` | the key from step 2 |
   | `GOOGLE_CLIENT_ID` | from step 1 |
   | `GOOGLE_CLIENT_SECRET` | from step 1 |
   | `ADMIN_EMAILS` | comma-separated, e.g. `joyce@trustads.digital,ops@trustads.digital` |

   These are set for you: `ALLOWED_EMAIL_DOMAIN=trustads.digital`, `SESSION_SECRET` (random) and `DATABASE_URL`
   (the database). Optionally add `GOOGLE_VISION_API_KEY` under **Environment**, or save the key on the app's
   **Settings** page later.
4. Click **Apply** and wait for the deploy to finish. Open `https://<your service>.onrender.com/healthz`. It should
   say `ok`.
5. If your service URL isn't `listing-audit.onrender.com`, update the redirect URI in Google (step 1.3) to match.
6. Note the service's **outgoing IP addresses** (**Connect → Outbound**). Each store's Shopify app needs them
   in its IP allowlist (see step 5).
7. Keep the service at **one instance**. The daily scheduler runs inside the app. Even with two instances, a store
   never runs two jobs at once (the second is recorded as *skipped_busy*), but the extra instance would only cause
   those skips.

To use SQLite on a Render disk instead of Postgres, see the comment at the end of `render.yaml`. In that case, check
after the first deploy that the app can write to `/data`. The image runs as a non-root user.

All the settings:

| Variable | Required | What it does |
|---|---|---|
| `APP_ENCRYPTION_KEY` | yes | Fernet key(s) that encrypt saved tokens |
| `SESSION_SECRET` | yes | signs the sign-in cookie |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET` | yes | the Google sign-in client |
| `ALLOWED_EMAIL_DOMAIN` | yes | only Google accounts with a verified email address at this domain can sign in |
| `ADMIN_EMAILS` | no | who may switch a store to automatic or change its daily limit |
| `DATABASE_URL` | no | default `sqlite:////data/app.db`; Postgres in production |
| `GOOGLE_VISION_API_KEY` | no | used only when no key is saved on the Settings page |
| `SESSION_HTTPS_ONLY` | no | default `true`; set `false` only for a local `http://` test |
| `APP_FIXTURES_DIR` | no | offline demo: every store uses this fixture store in memory |

The app won't start if a required variable is missing. It never prints secret values.

### 4. First sign-in

1. Open `https://<your service>.onrender.com` and click **Sign in with Google**.
2. Choose your @trustads.digital account. You land on **Stores**. If your address is in `ADMIN_EMAILS`, you see an
   **admin** badge next to it.
3. Anyone else signing in needs a Google account with a verified @trustads.digital address (see *Who can sign in*
   above). Other accounts are refused, and the refusal is logged with the reason.

### 5. Connect a store

Client stores belong to your clients' Shopify organizations, and Shopify only lets an app into such a store through
an approval. So each store gets its own small app in your Dev Dashboard, and the web app connects to the store
through it. You do this once per store. Shopify's tokens then renew automatically.

1. **Add the store in the web app:** **Stores → Add store**. Fill in:
   - **Shop domain:** the store's `*.myshopify.com` domain, as in your Dev Dashboard's **Stores → Collaborations**.
   - **Vendor name:** exactly the vendor its products must have.
   - **Rules:** pick a rules file to start from. You can edit the rules afterwards under **Rules**.
   - **Brand detector:** `google_vision` needs the Vision key on the **Settings** page. `stub` sends every image
     to review.
   - **Daily dry run** time and **time zone.** The daily limit counts per day in this time zone.

   Leave the Shopify app fields empty for now and save. New stores always start in **approve** mode.
2. **Open the store page.** The **Shopify connection** panel shows a setup checklist with this app's exact
   **App URL**, **Allowed redirection URL** and **scopes**. Copy them from there.
3. **Create the store's app** in the [Shopify Dev Dashboard](https://dev.shopify.com/dashboard):
   - **Create app**, for example "Listing audit – Nordic Wear".
   - In the app's version settings: set the **App URL** and the **Allowed redirection URL** from the checklist,
     turn **Embed app in Shopify admin** off, and add the **scopes** from the checklist. Release the version.
   - **Settings → IP allowlist → Manage:** add the web app's outgoing IP addresses and turn on **Enforce IP
     allowlist**. On Render, find them under the service's **Connect → Outbound** tab. For a test on your
     computer, add your public IP address. Since November 20, 2026, Shopify requires this for apps installed on
     stores outside your organization, and refuses API calls from other addresses.
   - **Distribution → Custom distribution:** enter the store's domain and click **Generate link**. The link works
     for 7 days.
   - Copy the app's **Client ID** and **Client secret** from its **Settings** page.
4. **Back in the web app:** open the store's **Edit** page and paste the **Client ID** and **Client secret**.
   After saving, the app only ever shows "ends in …" for the secret.
5. **Install and approve:** open the install link from step 3. Either the store owner or a collaborator with the
   **Manage and install apps and channels** permission can do this. Approve the app. Shopify sends you back to the
   web app, which shows **connected**. The approver doesn't need an account in the web app.

   If the app is already installed on the store, click **Connect with Shopify** on the store page instead.
6. Click **Run dry run now**. When it finishes, read the report. Use the filters to check what's *blocked* and
   *flagged*.
7. If it looks right, click **Approve and apply** and type the store slug to confirm. Here's what the app then
   does:
   - **Which products:** only *would-activate* products from that report, at most the daily limit.
   - **Re-check:** each product is checked again on fresh data right before writing.
   - **Writes:** each write is skipped if it's already done, and a failed write is never retried blindly.
8. **Automatic mode:** an admin can open **Mode**, read the warning and type the slug. From then on, the daily dry
   run is followed straight away by an apply, still never past the daily limit. Anyone can switch a store back to
   approve.

**Tokens and renewal.** Shopify's tokens for apps created since December 1, 2026 last one hour. The web app renews
them by itself, also during a long run. The renewal key expires after 90 days without use. Daily runs keep it fresh,
but if a store is disabled for longer, the store page asks you to **Connect with Shopify** again.

**A store that already has a token** from an older custom app: on its **Edit** page, open **Advanced: paste an
existing Admin API access token instead**.

### Day to day

- **Banned words:** search, add, remove or paste many lines, and test a text against the list. Changes apply from
  the next dry run. The command line keeps using `config/banned_words.txt`. Download the app's list from the
  same page if you want them to match.
- **Audit log:** shows who signed in, who changed a store, its rules or mode, who ran or approved what, and every
  automatic apply.
- **Removing someone's access:** an admin opens **People** and clicks **Block**. Their open session ends on their next
  click and they can't sign in again. **Do this when someone leaves:** a personal Google account made with a work
  address keeps working after the mailbox is closed, so blocking them here is what removes their access.
- **Restarts:** if the app restarts during a job, that job is marked *interrupted*. Run a new dry run; writes
  are idempotent, so re-applying never duplicates anything.
- **Updates:** push to the deployed branch and Render redeploys. The database keeps stores, reports and the audit
  log.
- **Backups:** Render Postgres has daily backups on paid plans. Check them under the database's **Recovery** tab.

### Run the web app on your computer

```bash
pip install -r requirements-dev.txt && pip install -e . --no-deps
python -m shopify_audit.web          # http://127.0.0.1:8000
```

Put the variables in your git-ignored `.env`, with `SESSION_HTTPS_ONLY=false`. Add
`APP_FIXTURES_DIR=tests/fixtures/demo_store` to try everything against the offline demo store: nothing then
reaches Shopify, and applies only change memory.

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
  web/             the team web app: app.py (FastAPI), auth.py (Google sign-in), stores.py,
                   runner.py (jobs, per-store lock, apply + daily limit), scheduler.py,
                   banned_words.py, models.py (database), crypto.py, templates/, static/
tests/             pytest, fixtures only, network disabled
```
