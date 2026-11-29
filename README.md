# TribunalPulse

NCLT Docket & Order Tracker (MVP). Scrapes the National Company Law Tribunal
order-date-wise listing, extracts structured data with Azure OpenAI (Azure AI
Foundry), and dispatches branded alerts to Telegram.

## Architecture

```
NCLT listing HTML
   -> scraper.py        (raw rows: title, case_no, bench, order_date, pdf_url)
   -> llm_parser.py     (Azure OpenAI structured JSON)
   -> telegram_bot.py   (branded MarkdownV2 alert)
   -> main.py           (orchestration, dedupe, seen store)
```

| File | Responsibility |
| --- | --- |
| `config.py` | Env loading/validation + brand constants |
| `utils.py` | Logging, banner, seen-orders store, retry wrapper |
| `scraper.py` | NCLT order-date-wise fetch + table parsing |
| `llm_parser.py` | Azure OpenAI extraction + fallback records |
| `telegram_bot.py` | python-telegram-bot async dispatch |
| `main.py` | Daily pipeline + error isolation + exit codes |

## Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env    # then fill in your Azure + Telegram values
```

## Recommended model

Use a low-cost, high-efficiency Azure OpenAI deployment for extraction:

- **Primary:** `gpt-4.1-mini` (best accuracy/cost balance)
- **Budget:** `gpt-4.1-nano` or `gpt-4o-mini`

Avoid frontier/reasoning models; they are overkill and costlier for this task.

## Local testing (before automation)

```bash
# 1. Scraper only (no LLM, no Telegram)
python scraper.py --date 2026-09-07 --bench "New Delhi Bench Court-II"

# 1b. Scraper offline (parse a saved page, no network)
python scraper.py --html-file tests/sample_nclt_listing.html

# 1c. List and cache every available bench (stored in data/benches.json)
python scraper.py --bench

# 1d. Refresh the cached bench list from NCLT
python scraper.py --bench --refresh-benches

# 1e. Omit --bench for an arrow-key selector + confirmation before fetching
python scraper.py --date 2026-09-07

# 1f. Skip the confirmation prompt (scripting / non-interactive)
python scraper.py --date 2026-09-07 --bench "New Delhi Bench Court-II" --yes

# 2. LLM only
python llm_parser.py --case-no "CP/12/2024" --title "Alpha Infra Pvt Ltd"

# 3. Telegram only (branded sample alert)
python telegram_bot.py --test

# 4. Full pipeline, no side effects
DRY_RUN=true python main.py --once

# 5. Live single run
python main.py --once

# 6. Idempotency check: run again, expect zero new alerts
python main.py --once
```

## Scraper CLI options (`scraper.py`)

| Flag | Purpose |
| --- | --- |
| `--bench` (no value) | List all NCLT benches and cache them in `data/benches.json` |
| `--bench NAME` | Filter by a specific bench |
| `--refresh-benches` | Re-fetch the cached bench list from NCLT |
| `--date YYYY-MM-DD` | Order date to query (defaults to today) |
| `--from YYYY-MM-DD` | Start date for a range query |
| `--to YYYY-MM-DD` | End date for a range query |
| `--html-file PATH` | Parse a saved listing offline (no network) |
| `--no-details` | Skip case-details enrichment (faster) |
| `--yes` / `-y` | Skip the confirmation prompt |
| `--log-level LEVEL` | Logging level |

When `--bench` is omitted on a TTY, TribunalPulse shows an arrow-key menu
(Up/Down to move, Enter to select, `q` to cancel), then a summary of what will
be fetched, and only starts scraping after you confirm. The bench list is cached
locally because it rarely changes.

### Date semantics

The NCLT form has separate **Start Date** and **End Date** fields. TribunalPulse
sends both:

- `--date D` (or `NCLT_ORDER_DATE`) sets `start_date = end_date = D` — a single
  day. This is the default and avoids re-scanning history.
- `--from A --to B` sets `start_date = A`, `end_date = B` — a range. Either bound
  defaults to the other if omitted.
- `NCLT_START_DATE` / `NCLT_END_DATE` provide the same range via the environment.

For a recurring job, a common pattern is a small trailing window (e.g.
`--from <yesterday> --to <today>`) so late uploads are caught; the seen-orders
store prevents duplicate alerts.

## CLI options (`main.py`)

| Flag | Purpose |
| --- | --- |
| `--once` | Single pass (default, cron-friendly) |
| `--dry-run` | Format/log alerts without sending |
| `--date YYYY-MM-DD` | Override order date |
| `--from YYYY-MM-DD` | Start date for a range query |
| `--to YYYY-MM-DD` | End date for a range query |
| `--bench NAME` | Override bench |
| `--no-llm` | Skip Azure OpenAI, emit raw records |
| `--no-details` | Skip case-details enrichment (faster; no order PDF links) |
| `--limit N` | Cap number of new orders processed |
| `--log-level LEVEL` | Override log level |

## Exit codes

- `0` success (including NCLT source unavailable - retry next run)
- `1` configuration error
- `2` fatal/unhandled error

## Automation (later)

Run once daily via cron:

```cron
0 8 * * * cd /path/to/TribunalPulse-mvp && .venv/bin/python main.py --once >> data/logs/cron.log 2>&1
```

## How the NCLT captcha is handled

The `/order-date-wise` search page shows a simple numeric captcha, but it is a
**client-side only** control:

- `Captcha()` generates the code in JavaScript and writes it into the page.
- `ValidCaptcha()` compares the typed value locally, then **base64-encodes**
  (`btoa`) the `bench`, `start_date` and `end_date` values before submitting.
- The server never receives or verifies the captcha - it only expects the
  base64-encoded filter values.

`scraper.py` replicates that encoding (`_uses_btoa_encoding` + `_b64`) and
follows the result pagination (`?page=1`, `?page=2`, ...), so it works headless
with plain `requests` - no browser, OCR or vision model required. This is why a
direct request without encoding returns "Please use the search form."

Note: the result rows link to a `case-details` page, which itself requires the
session established by the search flow. `scraper.py` follows that flow and
enriches each order with the case-details data (`NCLT_FETCH_DETAILS=true`,
default): case status, next listing date, filing number, petitioners,
respondents, advocates, and the **real order PDF** (`gen_pdf.php?filepath=...`)
from the Listing History section. That PDF link is used as the alert's
"Open order document" target.

Disable enrichment with `--no-details` or `NCLT_FETCH_DETAILS=false` for a
faster run that only uses the listing row.


