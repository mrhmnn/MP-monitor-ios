"""AI cost/safety hardening from the 2026-11-28 audit.

Three separate hazards, one file, each test named after what it stops:

1. Haiku 5.5 thinks by default, and thinking tokens come out of max_tokens.
   The classifier sent max_tokens=150 and read response.content[0].text, so a
   plain model-string swap would truncate the JSON verdict and bury real
   targets PERMANENTLY as "unparseable AI response". The request shape is now
   per-model and the answer is read by block type.
2. An AI outage left every ambiguous listing unseen - correct - but each
   retry cost a detail-page fetch first and the pool was unbounded (306
   listings per run during the Oct-Nov pause, ~88k extra fetches a day at
   full cadence). A per-run cap and a circuit breaker bound it.
3. price_obs is read by nothing in the scan and was most of the 35 MB
   force-pushed every run.
"""

import os
import sqlite3
from types import SimpleNamespace

import pytest

import ai_classifier
import main
import scraper
import storage

from test_no_defect_gate import _isolate_db, _listing, scan  # noqa: F401 (fixture)


# --- 1. classifier request shape -----------------------------------------

class _FakeClient:
    """Records every messages.create call and replays canned responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        return self.responses.pop(0)


def _resp(blocks, stop="end_turn"):
    return SimpleNamespace(
        content=blocks,
        stop_reason=stop,
        usage=SimpleNamespace(input_tokens=3100, output_tokens=40),
    )


def _text(t):
    return SimpleNamespace(type="text", text=t)


def _thinking():
    return SimpleNamespace(type="thinking", thinking="", signature="sig")


JSON_OK = '{"relevant": true, "reason": "Cracked back glass"}'


@pytest.fixture
def client(monkeypatch):
    def install(responses):
        fake = _FakeClient(responses)
        monkeypatch.setattr(ai_classifier, "_get_client", lambda: fake)
        return fake
    return install


class TestRequestShapePerModel:
    def test_haiku_5_5_has_thinking_switched_off(self, client):
        fake = client([_resp([_text(JSON_OK)])])
        ai_classifier.classify_ambiguous_listing("iPhone 15", "claude-haiku-5-5")
        assert fake.calls[0]["extra_body"] == {"thinking": {"type": "disabled"}}

    def test_haiku_4_5_request_is_unchanged(self, client):
        fake = client([_resp([_text(JSON_OK)])])
        ai_classifier.classify_ambiguous_listing(
            "iPhone 15", "claude-haiku-4-5-20251001"
        )
        assert "extra_body" not in fake.calls[0]

    def test_the_old_150_token_cap_is_gone(self, client):
        fake = client([_resp([_text(JSON_OK)])])
        ai_classifier.classify_ambiguous_listing("iPhone 15", "claude-haiku-5-5")
        assert fake.calls[0]["max_tokens"] >= 400

    def test_an_explicit_override_wins(self, client):
        fake = client([_resp([_text(JSON_OK)])])
        ai_classifier.classify_ambiguous_listing(
            "iPhone 15", "claude-haiku-5-5",
            request_extras={"thinking": {"type": "adaptive"}},
        )
        assert fake.calls[0]["extra_body"] == {"thinking": {"type": "adaptive"}}
        # thinking counts against the cap, so an adaptive request gets room
        assert fake.calls[0]["max_tokens"] >= 2048


class TestAnswerIsReadByBlockType:
    def test_a_leading_thinking_block_is_skipped(self, client):
        """content[0] used to be assumed to be the answer."""
        client([_resp([_thinking(), _text(JSON_OK)])])
        v = ai_classifier.classify_ambiguous_listing("iPhone 15", "claude-haiku-5-5")
        assert v.relevant is True
        assert "Cracked back glass" in v.reason

    def test_truncation_with_no_text_is_retried_with_more_room(self, client):
        fake = client([
            _resp([_thinking()], stop="max_tokens"),
            _resp([_text(JSON_OK)]),
        ])
        v = ai_classifier.classify_ambiguous_listing("iPhone 15", "claude-haiku-5-5")
        assert v.relevant is True
        assert len(fake.calls) == 2
        assert fake.calls[1]["max_tokens"] == fake.calls[0]["max_tokens"] * 4

    def test_persistent_truncation_is_a_greppable_reject_not_a_crash(self, client):
        client([
            _resp([_thinking()], stop="max_tokens"),
            _resp([_thinking()], stop="max_tokens"),
        ])
        v = ai_classifier.classify_ambiguous_listing("iPhone 15", "claude-haiku-5-5")
        assert v.relevant is False
        assert v.reason.startswith("unparseable AI response")

    def test_a_normal_haiku_4_5_reply_still_parses(self, client):
        client([_resp([_text('{"relevant": false, "reason": "working phone"}')])])
        v = ai_classifier.classify_ambiguous_listing(
            "iPhone 15", "claude-haiku-4-5-20251001"
        )
        assert v.relevant is False
        assert v.reason == "working phone"


# --- 2. bounded AI retries -------------------------------------------------

def _ambiguous(i):
    return _listing(
        listing_id=f"m{i}",
        title="Apple iPhone 16 Pro - 128GB - Zwart",
        description="Nette staat, schade? geen.",
    )


@pytest.fixture
def many(scan, monkeypatch):  # noqa: F811
    """Run a scan over N ambiguous listings; count API calls and detail fetches."""
    counts = {"ai": 0, "details": 0}
    verdicts = {"fn": lambda n: ai_classifier.AiVerdict(False, "sealed, no defect stated")}

    def classify(*a, **kw):
        counts["ai"] += 1
        return verdicts["fn"](counts["ai"])

    def details(*a, **kw):
        counts["details"] += 1
        return scraper.ListingDetails()

    monkeypatch.setattr(ai_classifier, "classify_ambiguous_listing", classify)
    monkeypatch.setattr(scraper, "fetch_listing_details", details)

    def run(n, verdict_fn=None):
        if verdict_fn:
            verdicts["fn"] = verdict_fn
        scan["listings"] = [_ambiguous(i) for i in range(n)]
        main.run_scan_cycle(scan["config"])

    return SimpleNamespace(run=run, counts=counts, scan=scan)


def _down(n):
    return ai_classifier.AiVerdict(False, "classification error: 529")


class TestOutageIsBounded:
    def test_a_dead_api_stops_costing_fetches_after_the_breaker_trips(self, many):
        """The Oct-Nov shape: every call fails. 3 failures, then nothing more
        is fetched or sent - the other 197 listings simply wait."""
        many.run(200, _down)
        assert many.counts["ai"] == 3
        assert many.counts["details"] == 3
        # nothing was buried: all of them can retry next run
        assert storage.get_seen_record("m0") is None
        assert storage.get_seen_record("m199") is None

    def test_a_success_in_between_resets_the_breaker(self, many):
        """A flaky API is not a dead one: failures that are not consecutive
        must not stop the run."""
        def flaky(n):
            if n % 3:
                return ai_classifier.AiVerdict(False, "classification error: 529")
            return ai_classifier.AiVerdict(False, "no defect stated")

        many.run(30, flaky)
        assert many.counts["ai"] == 30

    def test_the_per_run_cap_defers_the_rest_unseen(self, many):
        many.scan["config"]["ai_max_calls_per_run"] = 10
        many.run(25)
        assert many.counts["ai"] == 10
        assert many.counts["details"] == 10
        assert storage.get_seen_record("m9") is not None     # judged
        assert storage.get_seen_record("m10") is None        # waiting, not buried

    def test_the_deferred_ones_are_judged_on_the_next_run(self, many):
        many.scan["config"]["ai_max_calls_per_run"] = 10
        many.run(25)
        many.run(25)
        assert many.counts["ai"] == 20       # 10 new ones judged; first 10 now seen
        assert storage.get_seen_record("m19") is not None

    def test_a_normal_run_is_not_throttled(self, many):
        many.run(16)
        assert many.counts["ai"] == 16

    def test_both_guards_can_be_switched_off(self, many):
        many.scan["config"]["ai_max_calls_per_run"] = 0
        many.scan["config"]["ai_circuit_breaker_failures"] = 0
        many.run(80, _down)
        assert many.counts["ai"] == 80


# --- 3. price_obs housekeeping ---------------------------------------------

@pytest.fixture
def db(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    _isolate_db(path, monkeypatch)
    return path


def _obs(db, days_old, n=1):
    with sqlite3.connect(db) as c:
        for _ in range(n):
            c.execute(
                "INSERT INTO price_obs (listing_id, ts_utc, ask_cents) "
                "VALUES ('x', datetime('now', ?), 100)",
                (f"-{days_old} days",),
            )


def _count(db):
    with sqlite3.connect(db) as c:
        return c.execute("SELECT count(*) FROM price_obs").fetchone()[0]


class TestPriceObsPrune:
    def test_old_rows_go_and_recent_rows_stay(self, db):
        _obs(db, 90, 5)
        _obs(db, 59, 3)
        _obs(db, 1, 2)
        assert storage.prune_price_obs(60, db) == 5
        assert _count(db) == 5

    def test_nothing_to_prune_is_a_noop(self, db):
        _obs(db, 3, 4)
        assert storage.prune_price_obs(60, db) == 0
        assert _count(db) == 4

    def test_the_file_shrinks_once_enough_space_is_free(self, db):
        _obs(db, 200, 60000)
        before = os.path.getsize(db)
        storage.prune_price_obs(60, db)
        assert os.path.getsize(db) < before / 2

    def test_the_scan_prunes_at_most_once_a_day(self, db, monkeypatch):
        clock = {"now": 2_000_000_000}
        monkeypatch.setattr(main.time, "time", lambda: clock["now"])
        cfg = {"price_obs_retention_days": 60}

        _obs(db, 90, 2)
        main.prune_old_data(cfg)
        assert _count(db) == 0

        _obs(db, 90, 2)
        clock["now"] += 3600                 # an hour later: too soon
        main.prune_old_data(cfg)
        assert _count(db) == 2

        clock["now"] += 24 * 3600            # a day later: due again
        main.prune_old_data(cfg)
        assert _count(db) == 0

    def test_retention_zero_disables_pruning(self, db):
        _obs(db, 400, 3)
        main.prune_old_data({"price_obs_retention_days": 0})
        assert _count(db) == 3
