# Marktplaats iPhone Monitor

Scans Marktplaats for iPhone 14–17 listings with cheap-to-fix damage
(screen, back cover, charging port, battery, camera lens glass), filters
out noise (business sellers, "wanted to buy" ads, iCloud-locked phones,
water damage, etc.), and pings your phone via Telegram with the ones worth
looking at — including driving distance/time from Veenendaal and a
`[MARKT]` price-context line once enough market data has accumulated.

## How it runs in production

GitHub Actions (`.github/workflows/scan.yml`), triggered by an external
cron-job.org dispatcher (GitHub's own scheduler proved unreliable). State
(the SQLite seen/market database) lives on the repo's `data` branch — the
workflow restores it before each scan and force-pushes the updated
snapshot after. Nothing needs to run on a local machine except the
optional `vault_sync.py` (writes market prices into the Obsidian vault).

## How listings are fetched

`scraper.py` uses Marktplaats' internal LRP search API
(`/lrp/api/search`) as the primary strategy — it's the only path that
honors true date-desc sorting, so every query returns the genuinely
newest 30 listings. HTML parsing (`__NEXT_DATA__` blob, then CSS
selectors) exists strictly as a fallback. Listing detail pages are
fetched only for matches/AI-review cases (`fetch_listing_details`:
description, true posting date, reserved flag) and for market bid/closure
polling (`fetch_listing_status`).

Note (2026-07-13): Marktplaats truncates listing descriptions server-side
at ~230 chars for anonymous requests — the full text is not available
without a login. Filters and the AI classifier are tuned around that.

## Decision pipeline (filters.py + ai_classifier.py)

1. Target model (14–17) named in the title? No → reject.
2. Business/shop signals, buyer ads, paid placements, and Marktplaats'
   own verified-seller badge (`reject_verified_sellers`) → reject.
3. Accessories — a case, screenprotector, cable — → reject, on the title
   only: the accessory word leads the title, is followed by "voor", or
   carries a case-type word ("Clear Case", "metalen hoes"). A case merely
   *included* with a phone ("incl. hoesje") is not an accessory listing,
   and Marktplaats' own `cases_and_covers` category is deliberately NOT
   used — it is full of miscategorized real phones (checked live 08-20).
4. Hard excludes (iCloud lock, water damage, motherboard...) → reject.
5. Primary damage keyword → accept (unless the title says "lees
   beschrijving" → AI confirms first).
6. Ambiguous damage term surviving negation-phrase stripping → Haiku
   judges it (model: see `ai_model` in config.yaml).
7. No keyword at all but broad damage words survive negation stripping →
   Haiku judges it too.

The Haiku verdict has two jobs, and the second is the bigger one: it
**describes** the damage in the alert Milad reads, and it **rejects
listings with no defect at all** — sealed/refurbished/near-new phones
and shop ads that the keyword filter cannot tell from a damaged phone
(`ai_gates_alerts`, set false to alert either way). It is deliberately
not allowed to reject on repair cost: the prompt forbids cost and
model-year reasoning, and treats unspecified damage and "voor
onderdelen" as relevant.

Every decision (accept/reject + reason) is logged at INFO and stored in
the `reason` column of `seen_listings` — diagnosing "why didn't I get an
alert for X" is one SQL query against the data branch snapshot:

```bash
git fetch origin data
git show "origin/data:MP Agent/seen_listings.db" > /tmp/seen.db
sqlite3 /tmp/seen.db "SELECT matched, reason FROM seen_listings WHERE listing_id='m...'"
```

## Setup (local run)

1. `pip install -r requirements.txt`
2. `cp .env.example .env` and fill in `ANTHROPIC_API_KEY`,
   `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` (BotFather → new bot; chat id
   via `https://api.telegram.org/bot<TOKEN>/getUpdates`). Distance uses
   free Nominatim + OSRM — no Maps API key needed.
3. `python main.py` for a manual scan; `python scraper.py` to sanity-check
   extraction alone.

## Tests

```bash
python -m pytest tests/ -q
```

Unit tests over the filter/parsing logic (no network) — run automatically
on push by `.github/workflows/test.yml`. Every historical missed-listing
bug gets a regression test named after the listing that exposed it.

## Tuning the filters

All keyword lists live in `config.yaml` — no code changes needed. Two
things to remember when adding queries: Marktplaats search has **no
stemming** (a "beschadigd" query never matches "beschadigt"), and each
query only returns the newest 30, so high-volume damage words need their
own per-model variants.

## Market-price tracking (market.py + pricebench.py)

All scanned listings plus the broad resale-sweep queries feed
`market_listings` (one row per listing: asking price, highest bid, status)
and `price_obs` (every ask/bid *change*) in the same database: asking
prices, bids (polled from listing pages), and a sold-price proxy (listing
gone within 7 days with at least one bid). `pricebench.py --summary`
reports `market_listings`; a weekly workflow posts it to Telegram (Sat
16:00 NL) and the weekly review updates the vault note.

`price_obs` is read by no report - it is raw history for ad-hoc analysis
(price-cut sizes, bid/ask ratios). `main.py` prunes it once a day to
`price_obs_retention_days` (60), because it was most of the database that
gets force-pushed to the `data` branch on every run.

## AI cost and failure guards

A failed classifier call leaves its listing **unseen** so it retries next
run - but each retry first costs a detail-page fetch, and during the
Oct-Nov pause that pool reached 306 listings per run. Two bounds in
`config.yaml`, both of which only *postpone* (deferred listings stay
unseen, nothing is buried):

- `ai_max_calls_per_run` (60) - a post-outage backlog drains over a few
  runs instead of one giant one. Normal runs make 0-20 calls.
- `ai_circuit_breaker_failures` (3) - after N failures in a row the run
  stops fetching pages for calls that cannot succeed.

`ai_classifier.py` builds the request per model: on the Haiku 5 line
thinking is switched off (it is on by default there and would eat
`max_tokens`), the answer is read by block type rather than `content[0]`,
and a reply with no text is retried once with a 4x token cap. Token use
is logged per call (`AI usage [model]: in= out= stop=`).

## Comparing classifier models (eval_ai_model.py)

`ai_model` is not a one-line change: tokenizers and thinking defaults
differ per model. The API key lives only in GitHub Secrets, so the eval
runs there - **Actions -> AI Model Eval -> Run workflow**. It re-judges
real recent listings (live text, same photos rule as the scan) with each
variant and reports failures, agreement with the stored verdicts, token
use and cost per 1,000 calls, plus a list of every disagreement. It also
runs `eval_gold.py`: hand-labelled cases in both directions (things that
must alert, things that must stay rejected) so a prompt edit can be
checked before and after in one run. It never writes the database or
sends Telegram.

## Quiet restart after an outage (prime_seen.py)

When the AI classifier is down, main.py leaves AI-review listings
**unseen** so they retry next run. Right for a blip, costly across a long
outage: the unseen-but-still-live pool (~300 listings on 2026-11-23, with
the Anthropic credit balance empty) all gets classified in the first
healthy run and alerts at once, for listings that are by then days old.

`prime_seen.py` absorbs that pool first - it writes a seen row with
`matched = 0`, `outcome = 'primed'` for every currently visible listing
that has none, makes no AI call, and cannot notify (it does not import
the notifier). `matched = 0` also blocks the reappear re-alert path, and
the koopje dedup is marked in `market_listings` too, so neither channel
leaks. Price ingest still runs, so the price history keeps no hole.

```bash
python prime_seen.py --dry-run               # count, change nothing
python prime_seen.py --older-than-hours 24   # bury the stale pile only
python prime_seen.py                         # bury everything visible
```

A primed listing is silenced **permanently**, so `--older-than-hours`
is the safer posture: it keeps today's listings alertable, and a listing
whose post date won't parse is treated as fresh rather than buried on a
guess.

Age comes from the search feed's date field, which is **not** a
timestamp - it is `Vandaag` / `Gisteren` / `Eergisteren` / `8 jun '26`
(measured 2026-11-23; the code handles all four). So age has day resolution, `--older-than-hours 24` means
"yesterday and older", and because that date can be a paid bump rather
than the original posting, a bumped listing reads as fresh. Every run
also logs the unseen pool broken down by age, which is the number to
look at before choosing a cutoff. Run it via the `Prime Seen Listings` workflow (manual dispatch,
no secrets passed in) **before** restoring credits or the dispatcher
cadence - afterwards, the burst has already been sent.

## What's NOT built yet (by design)

- **Profit/repair-cost estimates**: removed. Swappie payout line went
  2026-07-10, Foneday repair costs went 2026-07-12 (replaced supplier,
  not yet wired in). Both live in git history.
- **Phase 2 profitability filter**: waiting on real flip data + the new
  parts supplier.
- **Playwright/browser automation**: only if plain HTTP stops working.

## Project structure

```
MP Agent/
├── config.yaml           # all tunable settings (queries, keywords, thresholds)
├── .env                  # secrets (never committed)
├── main.py               # orchestration - one scan cycle, run on a schedule
├── scraper.py            # LRP API + listing-page fetching/parsing
├── filters.py            # keyword/exclusion/business/buyer-ad decision logic
├── ai_classifier.py      # Haiku classification for ambiguous cases
├── damage_detect.py      # broad damage detector (recall probe, not a gate)
├── distance.py           # Nominatim + OSRM driving distance (free, no key)
├── telegram_notifier.py  # alert formatting + sending
├── storage.py            # SQLite: seen-dedup, geocode cache, market tables
├── market.py             # market-price tracking (bids, closures, benchmarks)
├── pricebench.py         # CLI price reports (+ Telegram / Obsidian output)
├── prime_seen.py         # quiet restart: bury the unseen pile after an outage
├── recheck_rejects.py    # re-run the CURRENT prompt over old AI rejections
├── eval_ai_model.py      # side-by-side classifier model/prompt eval (Actions)
├── eval_gold.py          # hand-labelled regression cases for the eval
├── models.py             # iPhone model-name parsing (shared)
├── vault_sync.py         # local-only: data branch -> Obsidian vault note
└── tests/                # pytest unit tests (filters, parsing, formatting)
```
