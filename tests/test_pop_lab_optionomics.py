"""Public earnings IV pairs preserve provider/session provenance and missing data."""

from datetime import datetime, timezone
import unittest

from src.pop_lab_optionomics import DEFINITION, load_optionomics_history, parse_optionomics_history


NOW = datetime(2026, 12, 16, 15, tzinfo=timezone.utc)


def pair(reaction="2026-11-18", pre="November 17, 2026", expiry="November 30, 2026",
         strike="155.00", before="79.15", after="49.91", relative="-36.95", points="-29.25"):
    # This is the visible public page structure, not private JSON or an API.
    return f'''<div class="earnings-iv-row">
      <div class="earnings-iv-row__date"><time datetime="{reaction}">Reaction date</time>
        <span>From {pre} close</span><span>Expiry {expiry} · Strike ${strike}</span></div>
      <div class="earnings-iv-bars" aria-label="IV before {before}%, after {after}%"></div>
      <div class="earnings-iv-row__change"><strong>{relative}%</strong><span>{points} pp</span></div>
    </div>'''


def page(rows=None, *, missing=True, count="2 of 3 events compared", symbol="NVDA"):
    rows = rows if rows is not None else pair() + pair("2025-05-29", "May 28, 2025", "June 13, 2025",
        "135.00", "55.08", "41.80", "-24.12", "-13.29")
    return f'''<h1>{symbol} earnings moves</h1>
    <section id="iv-crush"><div class="tool-section-head"><div><h2>Earnings IV crush history</h2></div>
    <p>{count}</p></div>{rows}
    {'''<details class="earnings-iv-missing"><summary>1 event excluded</summary><ul><li>
      <span>February 26, 2026</span><span>IV pricing inputs differ from regular-session prices</span>
    </li></ul></details>''' if missing else ''}
    <details><summary>How the IV history is measured</summary><p>Each reading is the simple average
    of the two contracts’ archived IV values. These are end-of-day observations.</p></details></section>'''


class OptionomicsHistoryTests(unittest.TestCase):
    def test_pairs_preserve_actual_sessions_contract_and_reported_precision(self):
        result = parse_optionomics_history(page(), " nvda ", now=NOW)
        self.assertEqual(result["symbol"], "NVDA")
        self.assertEqual(result["fetched_at"], NOW.isoformat())
        self.assertEqual(result["coverage"], {"reported_events": 3, "paired_events": 2, "excluded_events": 1,
            "first_reaction": "2025-05-29", "last_reaction": "2026-11-18", "daily_iv_available": False,
            "announcement_dates_available": False, "exact_quote_times_available": False})
        observed = result["events"][0]
        self.assertAlmostEqual(observed["pre_iv"], 0.7915, places=12)
        self.assertAlmostEqual(observed["post_iv"], 0.4991, places=12)
        self.assertEqual((observed["relative_change_pct"], observed["iv_change_pp"]), (-36.95, -29.25))
        self.assertEqual((observed["pre_session"], observed["post_session"], observed["expiry"], observed["strike"]),
                         ("2026-11-17", "2026-11-18", "2026-11-30", 155.0))
        self.assertEqual(observed["definition"], DEFINITION)
        self.assertTrue(observed["not_live"])
        self.assertEqual(observed["kind"], "CALL/PUT PAIR MEAN")

    def test_unknown_announcement_times_vendor_and_identifiers_remain_unknown(self):
        observed = parse_optionomics_history(page(), "NVDA", now=NOW)["events"][0]
        for key in ("event_date", "pre_quote_time", "post_quote_time", "underlying_price", "option_symbols"):
            self.assertIsNone(observed[key], key)
        self.assertEqual(observed["timing"], "UNKNOWN")
        self.assertIn("Reaction session", observed["event_date_basis"])
        self.assertIn("vendor unavailable", observed["quote_origin"])
        self.assertNotIn("iv_before_29_pct", observed)
        self.assertNotIn("iv_before_7_pct", observed)

    def test_missing_pair_stays_explicit_and_cannot_enter_paired_sample(self):
        rows = parse_optionomics_history(page(), "NVDA", now=NOW)["events"]
        missing = next(row for row in rows if row["status"] == "UNAVAILABLE")
        self.assertEqual(missing["reaction_date"], "2026-02-26")
        self.assertIn("pricing inputs", missing["reason"])
        for key in ("pre_iv", "post_iv", "relative_change_pct", "pre_session", "expiry", "strike"):
            self.assertIsNone(missing[key], key)

    def test_explicit_unavailable_reaction_date_preserves_valid_pairs(self):
        body = page().replace("February 26, 2026", "Reaction date unavailable")
        result = parse_optionomics_history(body, "NVDA", now=NOW)
        self.assertEqual(result["coverage"]["paired_events"], 2)
        self.assertIsNone(result["events"][-1]["reaction_date"])
        self.assertIsNone(result["events"][-1]["post_session"])
        self.assertEqual(result["events"][-1]["status"], "UNAVAILABLE")

    def test_increasing_and_unchanged_iv_are_retained(self):
        rows = pair(before="20.00", after="25.00", relative="25.00", points="5.00")
        result = parse_optionomics_history(page(rows, missing=False, count="1 of 1 events compared"), "NVDA", now=NOW)
        self.assertEqual(result["events"][0]["relative_change_pct"], 25.0)
        rows = pair(before="20.00", after="20.00", relative="0.00", points="0.00")
        result = parse_optionomics_history(page(rows, missing=False, count="1 of 1 events compared"), "NVDA", now=NOW)
        self.assertEqual(result["events"][0]["relative_change_pct"], 0.0)

    def test_empty_paired_coverage_is_not_fabricated(self):
        result = parse_optionomics_history(page("", count="0 of 1 events compared"), "NVDA", now=NOW)
        self.assertEqual(result["coverage"]["paired_events"], 0)
        self.assertIsNone(result["coverage"]["first_reaction"])

    def test_schema_cross_symbol_duplicates_and_count_mismatches_fail_closed(self):
        cases = (page(symbol="MSFT"), page(count="1 of 3 events compared"), page(missing=False),
                 page(pair() + pair()), page().replace("archived IV values", "unknown values"),
                 page().replace('aria-label="IV before', 'data-other="IV before'),
                 page().replace("-29.25 pp", "29.25 pp"))
        for body in cases:
            with self.subTest(body=body[:90]), self.assertRaises(ValueError):
                parse_optionomics_history(body, "NVDA", now=NOW)

    def test_future_and_incomplete_sessions_are_rejected_without_inventing_times(self):
        for clock in (datetime(2026, 11, 17, 22, tzinfo=timezone.utc),
                      datetime(2026, 11, 18, 20, 59, tzinfo=timezone.utc)):
            with self.subTest(clock=clock), self.assertRaisesRegex(ValueError, "not completed"):
                parse_optionomics_history(page(), "NVDA", now=clock)
        self.assertEqual(parse_optionomics_history(page(), "NVDA",
            now=datetime(2026, 11, 18, 21, tzinfo=timezone.utc))["events"][0]["post_quote_time"], None)

    def test_invalid_contract_clock_and_payload_are_rejected(self):
        for body in (page(pair(pre="November 18, 2026")), page(pair(expiry="November 17, 2026")),
                     page(pair(strike="0.00")), page(pair(before="0.00")), "x" * 5_000_001):
            with self.subTest(body=body[:60]), self.assertRaises(ValueError):
                parse_optionomics_history(body, "NVDA", now=NOW)
        with self.assertRaisesRegex(ValueError, "timezone"):
            parse_optionomics_history(page(), "NVDA", now=NOW.replace(tzinfo=None))

    def test_loader_makes_one_ordinary_public_read_and_validates_symbol_first(self):
        reads = []
        def fetch(url):
            reads.append(url)
            return page()
        result = load_optionomics_history(" nvda ", now=NOW, fetch=fetch)
        self.assertEqual(reads, ["https://www.optionomics.ai/earnings-moves/NVDA"])
        self.assertEqual(result["source_url"], reads[0])
        with self.assertRaises(ValueError):
            load_optionomics_history("../AAPL?secret=x", now=NOW, fetch=fetch)
        self.assertEqual(len(reads), 1)
        with self.assertRaisesRegex(RuntimeError, "source unavailable"):
            load_optionomics_history("NVDA", now=NOW,
                fetch=lambda url: (_ for _ in ()).throw(RuntimeError("source unavailable")))


if __name__ == "__main__":
    unittest.main()
