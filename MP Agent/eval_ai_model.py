"""Run the classifier prompt on several models/request shapes, side by side.

Why this exists (2026-11-28): Haiku 5.5 is a 10x price cut, but it is not a
config edit - thinking is on by default, the tokenizer counts ~30% more, and
the old request shape (max_tokens=150, content[0].text) would truncate the
JSON verdict and bury real targets. The API key lives only in GitHub Secrets,
so this runs on the Actions runner via .github/workflows/ai-model-eval.yml.

It re-judges REAL recent listings (fetched live, same text the scan would
send) with every variant, and reports per variant:

  - failures: transient errors, unparseable replies, truncation
  - agreement with the model the scan actually used (stored verdict)
  - the specific listings where variants DISAGREE, with both reasons
  - tokens in/out and what the same traffic would cost per day

Never writes to the database and never sends Telegram. Costs real (small)
money: ~3 calls per listing.

Usage (from `MP Agent/`):
    python eval_ai_model.py --n 60
    python eval_ai_model.py --n 30 --variants haiku45,haiku55
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import sqlite3
import time
from pathlib import Path

import yaml

import ai_classifier
import main
import models
import scraper

logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
log = logging.getLogger("eval")

# name -> (model, request_extras or None for the classifier's own default)
VARIANTS = {
    "haiku45": ("claude-haiku-4-5-20251001", None),
    "haiku55": ("claude-haiku-5-5", None),  # thinking disabled (the default)
    "haiku55_low": (
        "claude-haiku-5-5",
        {"thinking": {"type": "adaptive"}, "output_config": {"effort": "low"}},
    ),
}

from eval_gold import GOLD  # noqa: E402

# $ per million tokens (in, out)
PRICE = {"claude-haiku-4-5-20251001": (1.00, 5.00), "claude-haiku-5-5": (0.10, 0.50)}


def sample_rows(db: str, days: int, n: int, seed: int) -> list[tuple]:
    """Half AI-accepted, half AI-rejected, from the last `days` days."""
    conn = sqlite3.connect(db)
    base = (
        "SELECT listing_id, title, url, matched, reason FROM seen_listings "
        "WHERE first_seen_utc > datetime('now', ?) AND {cond} "
        "ORDER BY random()"
    )
    acc = conn.execute(
        base.format(cond="matched = 1 AND reason LIKE 'AI review:%'"), (f"-{days} days",)
    ).fetchall()
    rej = conn.execute(
        base.format(cond="matched = 0 AND reason LIKE 'AI review (%'"), (f"-{days} days",)
    ).fetchall()
    conn.close()
    rnd = random.Random(seed)
    rnd.shuffle(acc)
    rnd.shuffle(rej)
    half = n // 2
    return acc[:half] + rej[: n - min(half, len(acc))]


def gather(rows, config) -> list[dict]:
    """Fetch the live text for each sampled listing, skipping ones that are gone."""
    ua = config["user_agent"]
    high = set(config.get("high_value_models", []))
    out = []
    skipped = 0
    for lid, title, url, matched, reason in rows:
        det = None
        for attempt in (1, 2):
            try:
                if scraper.fetch_listing_status(url, ua).gone:
                    break
                det = scraper.fetch_listing_details(url, ua)
                break
            except Exception as exc:  # noqa: BLE001
                # Marktplaats 403s the shared runner IP in bursts: wait it
                # out once instead of silently shrinking the sample (a
                # 120-listing request once came back as 27).
                log.warning("fetch %s attempt %d: %s", lid, attempt, exc)
                if attempt == 1:
                    time.sleep(10)
                else:
                    skipped += 1
        if det is None:
            time.sleep(2.0)
            continue
        text = f"{title}\n{det.description}" if det.description else title
        out.append({
            "id": lid, "title": title, "url": url, "text": text,
            "prod_relevant": bool(matched), "prod_reason": reason,
            "high_value": models.parse_model(title) in high,
            "images": (
                getattr(det, "image_urls", None)
                if main._POINTS_AT_PHOTOS_RE.search(text) else None
            ),
        })
        time.sleep(2.0)
    print(f"{skipped} listing(s) skipped after fetch errors")
    return out


class _Meter:
    """Wraps the client to capture usage and latency per call."""

    def __init__(self, real):
        self.real = real
        self.in_tok = self.out_tok = 0
        self.seconds = 0.0
        self.calls = 0
        self.messages = self

    def create(self, **kw):
        t = time.time()
        resp = self.real.messages.create(**kw)
        self.seconds += time.time() - t
        self.calls += 1
        u = getattr(resp, "usage", None)
        if u:
            self.in_tok += getattr(u, "input_tokens", 0) or 0
            self.out_tok += getattr(u, "output_tokens", 0) or 0
        return resp


def run_variant(name, cases, config):
    model, extras = VARIANTS[name]
    real = ai_classifier._get_client()
    meter = _Meter(real)
    ai_classifier._client = meter
    verdicts = {}
    for c in cases:
        v = ai_classifier.classify_ambiguous_listing(
            c["text"], model, high_value=c["high_value"],
            image_urls=c["images"], max_images=config.get("ai_max_images", 3),
            request_extras=extras,
        )
        verdicts[c["id"]] = v
    ai_classifier._client = real
    return verdicts, meter


def run_gold(name, config):
    """Judge every GOLD case with one variant; return [(id, expected, verdict)]."""
    model, extras = VARIANTS[name]
    out = []
    for cid, expected, text in GOLD:
        v = ai_classifier.classify_ambiguous_listing(
            text, model, request_extras=extras
        )
        out.append((cid, expected, v))
    return out


def main_cli() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default="seen_listings.db")
    ap.add_argument("--days", type=int, default=14)
    ap.add_argument("--n", type=int, default=60)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--variants", default="haiku45,haiku55,haiku55_low")
    args = ap.parse_args()
    names = [v.strip() for v in args.variants.split(",")]

    config = yaml.safe_load(
        (Path(__file__).parent / "config.yaml").read_text(encoding="utf-8")
    )
    rows = sample_rows(args.db, args.days, args.n, args.seed)
    print(f"sampled {len(rows)} stored AI verdicts; fetching live text ...")
    cases = gather(rows, config)
    print(f"{len(cases)} still live\n")

    results = {}
    for name in names:
        print(f"running {name} ...", flush=True)
        try:
            results[name] = run_variant(name, cases, config)
        except Exception as exc:  # noqa: BLE001
            print(f"  VARIANT {name} CRASHED: {type(exc).__name__}: {exc}")

    lines = []
    out = lines.append
    out(f"## Classifier model eval - {len(cases)} live listings\n")
    out("| variant | errors | unparseable | agree w/ stored | relevant | avg in | avg out | s/call | $/1k calls |")
    out("|---|---|---|---|---|---|---|---|---|")
    for name, (verdicts, meter) in results.items():
        vs = [verdicts[c["id"]] for c in cases]
        err = sum(v.reason.startswith("classification error") for v in vs)
        unp = sum(v.reason.startswith("unparseable") for v in vs)
        agree = sum(verdicts[c["id"]].relevant == c["prod_relevant"] for c in cases)
        rel = sum(v.relevant for v in vs)
        n = max(meter.calls, 1)
        pin, pout = PRICE[VARIANTS[name][0]]
        cost = (meter.in_tok * pin + meter.out_tok * pout) / 1e6 / n * 1000
        out(
            f"| {name} | {err} | {unp} | {agree}/{len(cases)} | {rel} | "
            f"{meter.in_tok / n:.0f} | {meter.out_tok / n:.0f} | "
            f"{meter.seconds / n:.1f} | ${cost:.2f} |"
        )

    out("\n### Gold cases (hand-labelled; wrong = verdict differs from the label)\n")
    for name in names:
        try:
            gold = run_gold(name, config)
        except Exception as exc:  # noqa: BLE001
            out(f"- {name}: CRASHED {type(exc).__name__}: {exc}")
            continue
        wrong = [g for g in gold if g[2].relevant != g[1]]
        out(f"- **{name}: {len(gold) - len(wrong)}/{len(gold)} correct**")
        for cid, expected, v in wrong:
            out(f"  - WRONG `{cid}` expected {expected}, got {v.relevant}: {v.reason}")

    base = names[0]
    for name in names[1:]:
        if name not in results or base not in results:
            continue
        diffs = [
            c for c in cases
            if results[base][0][c["id"]].relevant != results[name][0][c["id"]].relevant
        ]
        out(f"\n### {name} vs {base}: {len(diffs)} disagreements\n")
        for c in diffs:
            a, b = results[base][0][c["id"]], results[name][0][c["id"]]
            out(f"- **{c['title'][:70]}** ({c['url']})")
            out(f"  - stored: {'ALERT' if c['prod_relevant'] else 'reject'}")
            out(f"  - {base}: {a.relevant} - {a.reason}")
            out(f"  - {name}: {b.relevant} - {b.reason}")

    text = "\n".join(lines)
    print("\n" + text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    Path("eval_results.json").write_text(
        json.dumps({
            n: {c["id"]: [v.relevant, v.reason] for c in cases for v in [r[0][c["id"]]]}
            for n, r in results.items()
        }, indent=1),
        encoding="utf-8",
    )


if __name__ == "__main__":
    main_cli()
