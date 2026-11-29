"""
main.py

One full scan cycle: fetch listings for every configured search query,
filter out already-seen ones, run them through the filter logic (and AI
for genuinely ambiguous cases), calculate distance for matches, and send
Telegram notifications for anything new and relevant.

Run this via cron every N hours - it's a single run-and-exit script, not a
long-running process. Example crontab entry for every 3 hours:

    0 */3 * * * cd /path/to/marktplaats_monitor && /usr/bin/python3 main.py >> run.log 2>&1
"""

import logging
import re
import time
from pathlib import Path

import yaml
from dotenv import load_dotenv

import storage
import scraper
import filters
import ai_classifier
import damage_detect
import distance
import market
import models
import telegram_notifier

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("main")

# Sellers who never name the damage and just point at the pictures. Only these
# listings get their photos sent to the classifier - everywhere else the text
# already says what is broken, and images are pure token cost (2026-08-20).
_POINTS_AT_PHOTOS_RE = re.compile(
    r"zie\s+(de\s+)?(foto|foto's|fotos|afbeelding|plaatjes|beelden)"
    r"|op\s+de\s+foto"
    r"|see\s+(the\s+)?photo",
    re.IGNORECASE,
)


def load_config() -> dict:
    config_path = Path(__file__).parent / "config.yaml"
    with open(config_path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


def _send_bargains(listings, config: dict) -> int:
    """Alert on working phones priced well under their model's market value.

    A second, independent deal source alongside the damage pipeline (added
    2026-07-23). A working iPhone 15 at EUR 250 against a EUR 405 market is
    a better flip than most damaged ones - no parts, no wait, no risk the
    damage turns out to be a board fault.

    Reuses the resale-sweep listings already in memory, so it costs no
    extra search requests. Only the handful that survive scoring cost a
    detail-page fetch. Returns the number of alerts sent; never raises.
    """
    sent = 0
    try:
        candidates = market.find_bargains(listings, config)
    except Exception as exc:  # noqa: BLE001
        logger.error("Bargain sweep failed: %s", exc)
        return 0

    for listing, score in candidates:
        # Reuse the normal noise gates. A bargain that's actually a shop
        # listing, a wanted ad or a wholesale lot is still junk - and the
        # price-anomaly angle makes those MORE likely to surface, since
        # that's exactly the shape of a too-good-to-be-true listing.
        verdict = filters.evaluate_listing(
            listing.title, listing.description_snippet, config,
            seller_has_website=listing.seller_has_website,
            priority_product=listing.priority_product,
            seller_is_verified=listing.seller_is_verified,
        )
        if verdict.reason.startswith((
            "seller has a business website", "paid promoted listing",
            "bulk lot", "looks like a business", "looks like a 'wanted",
            "title mentions LCD",
            # A cheap case is exactly the shape of a "90% under market"
            # bargain, and a shop's refurb listing of the same shape is
            # still a shop (2026-08-20).
            "accessory listing", "verified/business seller",
        )):
            logger.info(
                "Bargain skipped '%s': %s", listing.title, verdict.reason
            )
            market.mark_bargain_alerted(listing.listing_id)
            continue

        if listing.latitude is not None and listing.longitude is not None:
            dist = distance.get_driving_distance_from_coords(
                listing.latitude, listing.longitude,
                config["home_lat"], config["home_lon"],
            )
        else:
            dist = distance.get_driving_distance(
                listing.location_text or "Netherlands", config["home_location"]
            )
        max_km = config.get("max_distance_km")
        if max_km is not None and dist.distance_km is not None and dist.distance_km > max_km:
            # Mark it so the same out-of-range listing isn't re-scored and
            # re-geocoded on every one of the ~180 runs a day.
            market.mark_bargain_alerted(listing.listing_id)
            continue

        details = scraper.fetch_listing_details(listing.url, config["user_agent"])
        message = telegram_notifier.format_listing_message(
            title=listing.title,
            price_text=listing.price_text,
            url=listing.url,
            match_reason="Werkend toestel onder marktprijs (koopje-sweep)",
            distance_km=dist.distance_km,
            duration_minutes=dist.duration_minutes,
            posted_date=details.posted_date or listing.posted_date,
            city=listing.location_text,
            market_line=market.bargain_line(score, listing.price_cents),
            is_reserved=details.is_reserved,
            posted_iso=details.posted_iso,
        )
        # Marked BEFORE sending: a send that fails is logged loudly below,
        # but re-alerting the same listing every 8 minutes forever would be
        # far worse than losing one notification.
        market.mark_bargain_alerted(listing.listing_id)
        if telegram_notifier.send_listing(listing.image_url, message):
            sent += 1
            logger.info(
                "BARGAIN: '%s' - %.0f%% under market - %s",
                listing.title, score["headroom_pct"] * 100, listing.url,
            )
        else:
            logger.error(
                "ALERT LOST: bargain send failed for '%s' - %s",
                listing.title, listing.url,
            )
    return sent


def check_run_cadence(config: dict) -> None:
    """
    Warn when the external cron-job.org dispatcher stops firing.

    Added 2026-08-09 after the dispatcher went down at 17:49 UTC on 08-06 and
    nobody noticed for 2.5 days. Nothing broke loudly, because GitHub's own
    `schedule:` cron kept the workflow alive at ~18-24 runs/day instead of the
    dispatcher's ~200 - so Telegram alerts kept arriving, just 8x slower, and
    from a phone it looked completely normal. The 2026-07-28 health check
    cannot see this: it inspects what a run FETCHED, so a run that never
    happened is invisible to it. This is the only check that looks at time.

    (Note: the "GitHub's scheduler never fires" comment in scan.yml is out of
    date - it does fire now, roughly half the configured 7,37 * * * *. That
    fallback is exactly what made the outage silent.)
    """
    now = int(time.time())
    previous = storage.get_health_value("last_run_epoch")
    storage.set_health_value("last_run_epoch", now)

    if previous is None:
        return                          # first run on a fresh DB

    gap_minutes = (now - previous) / 60
    max_gap = config.get("alert_max_run_gap_minutes", 25)
    if gap_minutes <= max_gap:
        storage.set_health_value("slow_cadence_runs", 0)
        return

    # Require consecutive slow gaps, same reasoning as the fetch-health
    # hysteresis: a single skipped dispatcher fire is not an outage.
    streak = (storage.get_health_value("slow_cadence_runs") or 0) + 1
    storage.set_health_value("slow_cadence_runs", streak)
    required = config.get("alert_cadence_consecutive_runs", 3)
    if streak < required:
        logger.warning(
            "Slow cadence: %.0f min since last run (max %d) - run %d of %d "
            "before alerting", gap_minutes, max_gap, streak, required,
        )
        return

    # Cooldown: at fallback cadence this condition is true on EVERY run, so
    # without it the warning would fire ~24x a day and get muted immediately.
    cooldown_hours = config.get("alert_cadence_cooldown_hours", 12)
    last_alert = storage.get_health_value("cadence_alert_epoch") or 0
    if now - last_alert < cooldown_hours * 3600:
        return

    sent = telegram_notifier.send_message(
        "⚠️ <b>Scraper cadence dropped</b>\n"
        f"Last {streak} runs averaged over {gap_minutes:.0f} min apart "
        f"(expected ~7 min). The scan itself is fine - this is the external "
        f"<b>cron-job.org</b> dispatcher not firing, so the workflow is "
        f"coasting on GitHub's own ~hourly cron.\n\n"
        "Usual cause: the GitHub PAT it authenticates with expired. "
        "Check the job at cron-job.org and re-paste a fresh token.\n"
        "Alerts still arrive meanwhile, just far slower - good listings will "
        "be gone before you see them."
    )
    storage.set_health_value("cadence_alert_epoch", now)
    logger.warning(
        "Cadence warning (gap %.0f min, streak %d) - alert %s",
        gap_minutes, streak, "sent" if sent else "FAILED TO SEND",
    )


def check_ai_health(ai_calls: int, ai_failures: int, config: dict) -> None:
    """
    Warn when the Haiku classifier is unreachable run after run.

    Added 2026-10-03 after the audit found a FIVE-DAY outage nobody saw:
    seen_listings holds zero "AI review" rows for 09-20..09-24, against
    68-99 a day either side, and 229 on 09-25 when the backlog finally
    flushed. Alerts fell from ~30/day to 5-11/day for five days while the
    scrape itself stayed perfectly healthy (197-323 new listings a day).

    Neither existing check could see it. The 07-28 health check inspects
    what a run FETCHED, and fetching was fine. The 08-09 cadence watchdog
    inspects the gap between runs, and the runs were all happening on time.
    Every ambiguous listing was simply being deferred by the transient-error
    path in run_scan_cycle - correctly, since that is what let 09-25 recover
    the backlog instead of burying it - but silently, ~200 times a day.

    A run that attempted no AI calls says nothing either way, so it leaves
    the counter alone rather than resetting it: at this cadence most runs
    find no new listings at all, and treating those as healthy would wipe
    the streak before it ever reached the threshold.
    """
    if ai_calls == 0:
        return

    all_failed = ai_failures == ai_calls
    streak = storage.bump_health_counter("ai_failure_runs", all_failed)
    if not all_failed:
        return

    required = config.get("alert_ai_failure_consecutive_runs", 3)
    if streak < required:
        logger.warning(
            "AI classifier unreachable: %d of %d calls failed - run %d of %d "
            "before alerting; likely a transient API blip, no alert sent",
            ai_failures, ai_calls, streak, required,
        )
        return

    # Cooldown for the same reason the cadence watchdog has one: during a real
    # outage this condition is true on EVERY run, so an uncooled warning would
    # fire ~200 times a day and be muted within the hour - which is exactly
    # how the next outage goes unnoticed.
    cooldown_hours = config.get("alert_ai_cooldown_hours", 12)
    now = int(time.time())
    last_alert = storage.get_health_value("ai_alert_epoch") or 0
    if now - last_alert < cooldown_hours * 3600:
        return

    sent = telegram_notifier.send_message(
        "⚠️ <b>AI classifier down</b>\n"
        f"The last {streak} runs could not reach the Haiku API - every "
        "ambiguous listing is being deferred instead of judged.\n\n"
        "Scanning and keyword-match alerts still work, so alerts keep "
        "arriving, just far fewer: this is the half of recall that reads "
        "Dutch descriptions. Usual cause: the <b>ANTHROPIC_API_KEY</b> "
        "expired or the account is out of credit.\n"
        "Nothing is lost meanwhile - deferred listings are left unseen and "
        "get judged on the first run that works again."
    )
    storage.set_health_value("ai_alert_epoch", now)
    logger.warning(
        "AI outage warning (%d/%d calls failed, streak %d) - alert %s",
        ai_failures, ai_calls, streak, "sent" if sent else "FAILED TO SEND",
    )


def prune_old_data(config: dict) -> None:
    """Once a day, drop price_obs rows past their retention window.

    Gated by a scan_health timestamp so the ~288 runs a day do not each issue
    a DELETE. Best-effort: housekeeping must never break a scan.
    """
    retain = config.get("price_obs_retention_days", 60)
    if not retain:
        return
    now = int(time.time())
    last = storage.get_health_value("price_obs_pruned_epoch") or 0
    if now - last < 24 * 3600:
        return
    try:
        deleted = storage.prune_price_obs(retain)
        storage.set_health_value("price_obs_pruned_epoch", now)
        logger.info("Pruned %d price_obs rows older than %d days", deleted, retain)
    except Exception as exc:  # noqa: BLE001
        logger.warning("price_obs prune failed (harmless): %s", exc)


def run_scan_cycle(config: dict) -> None:
    storage.init_db()
    check_run_cadence(config)
    prune_old_data(config)

    total_fetched = 0
    total_new = 0
    failed_queries = 0
    ai_calls = 0
    ai_failures = 0
    ai_deferred = 0          # left unseen because of the per-run AI cap / breaker
    ai_max_calls = config.get("ai_max_calls_per_run", 60)
    ai_breaker = config.get("ai_circuit_breaker_failures", 3)
    ai_consecutive_failures = 0
    skipped_too_far = 0
    sent_matches = 0
    failed_sends = 0
    reappear_alerts_sent = 0

    for query in config["search_queries"]:
        try:
            listings = scraper.fetch_listings(
                query, config["base_search_url"], config["user_agent"]
            )
        except Exception as exc:  # noqa: BLE001
            logger.error("Failed to fetch listings for query '%s': %s", query, exc)
            failed_queries += 1
            continue

        total_fetched += len(listings)

        # Feed everything into the market-price tracker (buy-side data:
        # these are all damage queries). Best-effort, never raises.
        market.ingest_listings(listings, config)

        for listing in listings:
            seen_record = storage.get_seen_record(listing.listing_id)
            details = None  # one listing-page fetch, shared by AI review + match handling

            if seen_record is None:
                total_new += 1
                result = filters.evaluate_listing(
                    listing.title,
                    listing.description_snippet,
                    config,
                    seller_has_website=listing.seller_has_website,
                    priority_product=listing.priority_product,
                    seller_is_verified=listing.seller_is_verified,
                )

                accepted = result.accepted
                reason = result.reason

                # Ambiguous case ("mankement" without clear negation) - ask the AI
                if result.needs_ai_review:
                    # BOUNDED RETRY (2026-11-28 audit). A listing whose AI
                    # call fails is left unseen and comes back next run - but
                    # every attempt costs a detail-page fetch BEFORE the API
                    # call, and nothing capped the pool: during the Oct-Nov
                    # pause it reached 306 listings a run, which at full
                    # cadence is ~88,000 extra page fetches a day against an
                    # IP Marktplaats already 403s. Two guards, both leave the
                    # listing UNSEEN (so nothing is lost, only postponed):
                    #  - circuit breaker: N failures in a row this run means
                    #    the API is down; stop paying fetches for calls that
                    #    cannot succeed.
                    #  - per-run cap: a post-outage backlog drains over a few
                    #    runs instead of one giant one.
                    if (
                        (ai_breaker and ai_consecutive_failures >= ai_breaker)
                        or (ai_max_calls and ai_calls >= ai_max_calls)
                    ):
                        ai_deferred += 1
                        continue
                    # The search-results description is truncated at ~200
                    # chars - the listing page's server-rendered description
                    # is a bit longer/cleaner (though Marktplaats truncates
                    # that too for anonymous requests, see
                    # scraper.fetch_listing_details). Only fetched for the
                    # few AI-review cases per run, not every listing.
                    details = scraper.fetch_listing_details(listing.url, config["user_agent"])
                    ai_input = (
                        f"{listing.title}\n{details.description}"
                        if details.description else listing.combined_text
                    )
                    ai_calls += 1
                    # High-value models get a widened accept policy: on a
                    # €650-1050 phone an "expensive" repair is still worth
                    # it, and the phone can be flipped as-is with the defect
                    # disclosed. Without this, 17 Pro / 17 Pro Max / 16 Pro
                    # Max alerted zero times in four days (2026-07-27).
                    high_value = models.parse_model(listing.title) in set(
                        config.get("high_value_models", [])
                    )
                    # Photos cost ~588 tokens each and are pointless when the
                    # seller already named the damage. Attach them only when
                    # the listing tells the reader to go look at the pictures
                    # instead (2026-08-20).
                    points_at_photos = _POINTS_AT_PHOTOS_RE.search(ai_input) is not None
                    # The GALLERY, not the search-result thumbnail (2026-10-03
                    # audit). The LRP search API returns exactly ONE picture
                    # per item - measured live, 30 of 30 - so ai_max_images: 3
                    # had always been effectively 1, and on a "zie foto's"
                    # listing the classifier was judging the damage from the
                    # thumbnail alone. The VIP page carries every photo and is
                    # already fetched a few lines up for the AI input, so this
                    # costs no extra request. recheck_rejects.py has used the
                    # gallery since 08-19; the live scan was the weaker path.
                    # Falls back to the thumbnail when the detail fetch failed.
                    photos = (details.image_urls or listing.image_urls) if details else listing.image_urls
                    verdict = ai_classifier.classify_ambiguous_listing(
                        ai_input,
                        config["ai_model"],
                        high_value=high_value,
                        image_urls=photos if points_at_photos else None,
                        max_images=config.get("ai_max_images", 3),
                    )
                    # NO-DEFECT GATE (2026-08-20 #2, Milad: "used products
                    # giving me alerts"). Earlier the same day the AI was
                    # demoted to a describe-only role and EVERYTHING reaching
                    # review alerted - which handed him a stream of undamaged
                    # phones: "sealed refurbished phone, no defect stated",
                    # "used phone in near-new condition", "shop advertisement
                    # for a working used phone", "surface scratches on intact
                    # screen". Those are the verdicts where the AI is doing
                    # the one job the keyword filter cannot: reading a Dutch
                    # description and seeing there is no defect at all.
                    #
                    # So the verdict gates again - but its ROLE is unchanged
                    # for everything that passes: the alert still carries the
                    # AI's sentence describing the damage. What it may not do
                    # is silently swallow a real defect, which is why the
                    # prompt forbids cost/model-year reasoning and treats
                    # unspecified damage and "voor onderdelen" as relevant.
                    # Flip ai_gates_alerts to false to get the alert-either-way
                    # behaviour back in one line.
                    accepted = verdict.relevant or not config.get(
                        "ai_gates_alerts", True
                    )
                    reason = (
                        f"AI review: {verdict.reason}"
                        if verdict.relevant
                        else f"AI review (no clear target defect): {verdict.reason}"
                    )
                    if verdict.reason.startswith("classification error"):
                        # API failure, not a judgment (e.g. 529 overloaded).
                        # Don't mark seen: the next run (~8 min) will retry.
                        # Found in the 07-18 probe review: three listings were
                        # permanently buried as rejects this way, one of them
                        # a textbook target (cracks front + back).
                        ai_failures += 1
                        ai_consecutive_failures += 1
                        logger.warning(
                            "AI call failed for '%s' - leaving unseen to retry "
                            "next run", listing.title,
                        )
                        continue
                    ai_consecutive_failures = 0
                    logger.info(
                        "AI context for '%s': %s%s - %s",
                        listing.title,
                        "RELEVANT" if verdict.relevant else "no clear target defect",
                        # The COUNT, not just the fact (2026-10-03): "photos
                        # read" looked healthy for six weeks while only ever
                        # one photo was attached. A number makes the next
                        # regression of this kind visible in one grep.
                        " [%d photos read]" % min(
                            len(photos), config.get("ai_max_images", 3)
                        ) if points_at_photos else "",
                        verdict.reason,
                    )
                elif not accepted and not reason.startswith("not a target model"):
                    # Recall probe (logging only, replaces the lost
                    # damage_filter.py work): the broad damage detector
                    # disagreeing with a no-AI rejection is exactly the
                    # bucket where silent misses hide. Reviewed weekly;
                    # promotes terms into config.yaml when patterns emerge.
                    # Model-mismatch rejections are excluded (2026-07-15):
                    # damage_detect has zero model awareness, so every
                    # off-target listing (12/13/SE/XR/...) mentioning any
                    # damage word fired a false disagreement - live-checked
                    # 83% of all probe firings were this, drowning the
                    # small number of real candidate misses.
                    damaged, terms = damage_detect.is_damaged(
                        listing.title, listing.description_snippet
                    )
                    if damaged:
                        logger.info(
                            "DISAGREEMENT probe: rejected without AI (%s) but "
                            "damage_detect sees %s in '%s' - %s",
                            reason, terms, listing.title, listing.url,
                        )

                storage.mark_seen(
                    listing.listing_id, listing.title, listing.url, accepted, reason
                )
            else:
                # Already processed before. A listing off our radar for a
                # while and then back was probably relisted or bumped, and
                # used to be worth a second ping if it matched the first time.
                #
                # NARROWED HARD 2026-10-03 (Milad: "I don't like reappeared
                # after being online messages... if it's 1 day or 2 days after
                # its first appearance I want to see it, but make sure that
                # doesn't happen more than 1 time; also stop giving me all the
                # alerts at once, I kept getting 20 alerts of reappeared
                # models in a minute span").
                #
                # Three bounds now, each closing a different hole:
                #
                # 1. AGE. Only within reappear_max_age_days of FIRST sighting.
                #    The old rule had no upper bound, so a phone first seen in
                #    July could still re-ping in October. A relist is only
                #    interesting while the phone is still fresh enough that
                #    the sale plausibly just fell through.
                # 2. ONCE. A listing can produce at most one re-alert ever
                #    (reappear_alerted_utc). Nothing stopped a listing from
                #    bouncing in and out of the newest-30 window week after
                #    week, re-alerting every single time.
                # 3. PER-RUN CAP. At most reappear_max_alerts_per_run in one
                #    scan. This is the direct answer to the 20-in-a-minute
                #    burst. The cause is not provable from what survives -
                #    production logs age out in ~2 days and the DB never
                #    recorded when a re-alert fired - but the mechanism that
                #    fits is a seller bumping their whole inventory at once,
                #    putting all of their listings back in the window in the
                #    same run. A cap bounds it whatever the cause, the same
                #    way bargain_max_alerts_per_run does for the koopje sweep.
                #
                # Note the premise was always shakier than it looked: the
                # market subsystem's own closure check keeps finding these
                # listings still live, just pushed out of the window by volume
                # and surfacing again through a different query - so many
                # "reappearances" were never relists at all.
                reappeared = False
                if (
                    config.get("realert_on_reappear", True)
                    and seen_record["matched"]
                    and reappear_alerts_sent
                    < config.get("reappear_max_alerts_per_run", 2)
                ):
                    reappeared = storage.check_reappeared(
                        listing.listing_id,
                        config.get("reappear_gap_hours", 24),
                        max_age_days=config.get("reappear_max_age_days", 3),
                    )
                # Still touched regardless of any of the above: last_seen
                # drives the market tracker's staleness and closure queue,
                # which has nothing to do with whether we re-alert.
                storage.touch_last_seen(listing.listing_id)

                if not reappeared:
                    continue

                # Marked BEFORE the send, like the bargain sweep: a lost
                # notification is far better than this listing re-alerting on
                # every one of the ~200 runs a day.
                storage.mark_reappear_alerted(listing.listing_id)
                reappear_alerts_sent += 1
                accepted = True
                reason = "Opnieuw online - matchte al eerder"

            if not accepted:
                # INFO, not DEBUG: these lines are the first thing to grep
                # when a listing that should have alerted didn't. Bounded -
                # only new listings reach this point.
                logger.info("Rejected '%s': %s", listing.title, reason)
                continue

            logger.info("MATCH: '%s' - %s", listing.title, reason)

            # The search-result date can be a bump/repost date, not the true
            # original posting date - the listing page has the real one
            # (plus the reserved flag). Reuse the AI-review fetch if there
            # was one; only matches cost this extra request otherwise.
            if details is None:
                details = scraper.fetch_listing_details(listing.url, config["user_agent"])
            if details.posted_date:
                listing.posted_date = f"Sinds {details.posted_date}"

            if listing.latitude is not None and listing.longitude is not None:
                dist_result = distance.get_driving_distance_from_coords(
                    listing.latitude, listing.longitude,
                    config["home_lat"], config["home_lon"],
                )
            else:
                # Fallback for the rare listing missing exact coordinates
                dist_result = distance.get_driving_distance(
                    listing.location_text or "Netherlands", config["home_location"]
                )

            # Distance cutoff: alerts are only useful if the phone is
            # actually collectable. Listings with UNKNOWN distance still
            # go through (better a manual look at the city name than a
            # silently dropped match), but a known distance beyond the
            # radius is a hard skip.
            max_km = config.get("max_distance_km")
            if (
                max_km is not None
                and dist_result.distance_km is not None
                and dist_result.distance_km > max_km
            ):
                skipped_too_far += 1
                logger.info(
                    "Skipping '%s' - %.0f km away (max %d km)",
                    listing.title, dist_result.distance_km, max_km,
                )
                storage.set_outcome(
                    listing.listing_id,
                    "too_far",
                    f"too far - {dist_result.distance_km:.0f} km (max {max_km} km)",
                )
                continue

            # [MARKT] price context for the alert: what WERKEND phones of
            # this model actually go for, i.e. the resale side. Empty string
            # until enough data has accumulated - the alert omits the line.
            model_key = models.parse_model(listing.title)
            market_line = market.benchmark_line(model_key, config)
            # 💸 verdict line: this listing's asking price scored against
            # that resale value. Turns 30 identical-looking alerts a day
            # into a ranked list at a glance.
            deal = market.deal_line(
                model_key, listing.price_cents, listing.price_type, config
            )

            message = telegram_notifier.format_listing_message(
                title=listing.title,
                price_text=listing.price_text,
                url=listing.url,
                match_reason=reason,
                distance_km=dist_result.distance_km,
                duration_minutes=dist_result.duration_minutes,
                posted_date=listing.posted_date,
                city=listing.location_text,
                market_line=market_line,
                is_reserved=details.is_reserved if details else False,
                deal_line=deal,
                posted_iso=details.posted_iso if details else "",
            )
            # Sent IMMEDIATELY, not batched to the end of the scan
            # (changed 2026-07-23). Alerts used to be collected across all
            # ~35 queries and dispatched after the market bid-polling and
            # closure-check passes, which put 3-5 minutes between finding a
            # listing and Milad's phone buzzing - on a scan that runs every
            # ~8 minutes, and in a market where damaged phones now sell
            # 2.4x faster than two weeks ago. The batching existed only to
            # sort alerts by distance, but at ~30 alerts across ~180 runs a
            # day, over 90% of runs produce zero or one match, so the sort
            # was almost never doing anything - it was pure latency.
            if telegram_notifier.send_listing(listing.image_url, message):
                sent_matches += 1
                storage.set_outcome(listing.listing_id, "alerted")
            else:
                # The listing is already marked seen, so a failed send is a
                # permanently lost alert - make it impossible to miss.
                failed_sends += 1
                logger.error(
                    "ALERT LOST: Telegram send failed for '%s' - %s",
                    listing.title, listing.url,
                )
                storage.set_outcome(
                    listing.listing_id, "send_failed", "ALERT LOST - Telegram send failed"
                )

        time.sleep(config["request_delay_seconds"])

    # --- Market-price tracking (resale side + bids + closures) ---
    # Resale sweep: broad per-generation queries whose listings only feed
    # the price tracker (working phones = what a repaired flip sells for).
    # They deliberately do NOT go through the match/alert pipeline.
    bargains_sent = 0
    for query in config.get("market_queries", []):
        try:
            listings = scraper.fetch_listings(
                query, config["base_search_url"], config["user_agent"]
            )
            market.ingest_listings(listings, config)
            # Bargain sweep: these are WORKING phones. Any priced well
            # under their model's market value is a flip with no repair
            # cost at all - previously they fed statistics and were
            # discarded. Zero extra requests: same listings, already
            # fetched and parsed. See market.find_bargains for the guards.
            bargains_sent += _send_bargains(listings, config)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Market query '%s' failed: %s", query, exc)
        time.sleep(config["request_delay_seconds"])

    # Bid readings for open auction listings + sold/removed detection for
    # listings that dropped off the radar. Both capped per run and
    # best-effort - a pricing hiccup must never break the scan.
    market.poll_bids(config)
    market.check_closures(config)

    if ai_deferred:
        logger.info(
            "AI deferred %d listing(s) to a later run (cap %s calls/run, "
            "breaker after %s failures in a row)",
            ai_deferred, ai_max_calls, ai_breaker,
        )

    logger.info(
        "Scan complete. Fetched: %d | New: %d | Matched: %d | Bargains: %d | "
        "Too far: %d | AI calls: %d (%d failed) | Failed sends: %d | "
        "Total tracked: %d",
        total_fetched,
        total_new,
        sent_matches,
        bargains_sent,
        skipped_too_far,
        ai_calls,
        ai_failures,
        failed_sends,
        storage.count_seen(),
    )

    # Health check: a suspiciously low fetch count almost always means
    # something broke (site structure changed, requests started getting
    # blocked, etc.) rather than there genuinely being few listings today -
    # 22 queries returning next to nothing is not a normal day. This is the
    # exact failure mode that went unnoticed for hours the first time
    # around, so it gets flagged loudly instead of failing silently.
    check_ai_health(ai_calls, ai_failures, config)

    total_queries = len(config["search_queries"])
    min_expected = config.get("alert_min_total_fetched", 30)
    # PARTIAL breakage is the realistic failure mode, and the absolute
    # threshold above could never see it (fixed 2026-07-23). With ~35
    # queries returning up to 30 listings each, a healthy run fetches
    # 800-1100 - so "fewer than 30 total" only fires when essentially
    # everything is dead. Thirty of thirty-five queries could fail and
    # still clear it comfortably, silently gutting coverage for days.
    # That is the exact class of silent degradation this check exists for.
    failure_ratio = failed_queries / total_queries if total_queries else 0
    max_failure_ratio = config.get("alert_max_query_failure_ratio", 0.25)
    too_many_failed = failure_ratio > max_failure_ratio
    all_queries_failed = total_queries > 0 and failed_queries == total_queries

    unhealthy = total_fetched < min_expected or all_queries_failed or too_many_failed

    # Hysteresis (2026-07-28). Marktplaats rate-limits the shared GitHub
    # Actions IP for a couple of minutes at a time: on 07-28 two runs fetched
    # 0 across all 35 queries (403 on both the LRP API and the HTML fallback)
    # while the runs immediately before and after each fetched 793. A blocked
    # run costs nothing - dedup is keyed on listing_id, not on a time window,
    # so anything posted during the outage is still unseen and gets picked up
    # by the next run. Alerting on a self-healing 5-minute blip only teaches
    # him to swipe the warning away, which is exactly how a real outage gets
    # missed. Only sustained breakage is worth waking him for.
    streak = storage.bump_health_counter("unhealthy_runs", unhealthy)
    required = config.get("alert_health_consecutive_runs", 3)

    if unhealthy and streak < required:
        logger.warning(
            "Scan unhealthy (fetched %d, %d/%d queries failed) - run %d of %d "
            "before alerting; likely a transient block, no alert sent",
            total_fetched, failed_queries, total_queries, streak, required,
        )
    elif unhealthy:
        alert_lines = [
            "⚠️ <b>Scan health warning</b>",
            f"Only {total_fetched} listings fetched across {total_queries} queries "
            f"(expected at least {min_expected}).",
        ]
        if failed_queries:
            alert_lines.append(
                f"{failed_queries} of {total_queries} queries raised an error "
                f"({failure_ratio * 100:.0f}%)."
            )
        alert_lines.append(
            f"This is now {streak} consecutive failed runs, so it is not the "
            "usual short-lived rate-limit block. Marktplaats has probably "
            "changed something or is blocking the scraper. Worth checking "
            "manually."
        )
        alert_sent = telegram_notifier.send_message("\n".join(alert_lines))
        logger.warning(
            "Scan health warning (fetched %d, %d/%d queries failed, streak %d) - alert %s",
            total_fetched, failed_queries, total_queries, streak,
            "sent" if alert_sent else "FAILED TO SEND",
        )


if __name__ == "__main__":
    load_dotenv()  # loads .env into environment variables
    cfg = load_config()
    run_scan_cycle(cfg)
