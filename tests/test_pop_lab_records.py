"""Exact compact records exercise genuine scanner candidates and stored contexts."""

from dataclasses import replace
from datetime import datetime, timedelta, tzinfo
import hashlib
import json
import math
import sqlite3
import struct
import unittest
from unittest.mock import patch

from src import pop_lab_jobs, pop_lab_records
from src.pop_lab_data import LoadedSymbol
from src.pop_lab_records import MAGIC, RecordCodec
from src.pop_lab_scan import scan_page
from tests.test_pop_lab_scan import BASE_SETTINGS, EXPIRY, VALUATION, quote


def original_json(candidate):
    return json.dumps(pop_lab_jobs._encode(candidate), separators=(",", ":"), allow_nan=False).encode()


class NumericRecordTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rows = tuple(quote(kind, float(strike), premium, premium+.01)
                         for kind in ("CALL", "PUT")
                         for strike in (90, 95, 100, 105, 110)
                         for premium in ((120-strike)*.1 if kind == "CALL" else (strike-80)*.1,))
        settings = {**BASE_SETTINGS, "min_pop": 1, "min_rr": 0, "max_risk": 100000,
                    "fee_per_contract": 0, "max_spread": 1, "strategy": "Automatic"}
        candidates, cursor = [], None
        while True:
            page = scan_page("XSP", 100., cls.rows, VALUATION, settings,
                             cursor=cursor, max_attempts=29)
            candidates.extend(page.candidates)
            if page.complete:
                break
            cursor = page.next_cursor
        cls.candidates = tuple(candidates)
        cls.source = LoadedSymbol("XSP", 100., cls.rows, (EXPIRY,), (), VALUATION,
                                  None, (), complete=True)
        cls.source_identity = hashlib.sha256(pop_lab_jobs._pack(cls.source)).hexdigest()
        cls.unit, cls.origin = ("XSP", EXPIRY.isoformat()), ("1"*32, "2"*64)

    def setUp(self):
        self.connection = sqlite3.connect(":memory:")
        self.addCleanup(self.connection.close)

    def codec(self, **changes):
        values = dict(source=self.source, unit=self.unit, origin=self.origin,
                      source_identity=self.source_identity, encode=pop_lab_jobs._encode,
                      decode=pop_lab_jobs._decode)
        values.update(changes)
        return RecordCodec(self.connection, **values)

    def test_complete_real_scanner_candidates_match_every_original_json_byte(self):
        codec = self.codec()
        self.assertGreater(len(self.candidates), 50)
        self.assertGreater(len({candidate.strategy for candidate in self.candidates}), 3)
        records = []
        for candidate in self.candidates:
            record = codec.pack(candidate)
            self.assertIsNotNone(record)
            self.assertTrue(record.startswith(MAGIC))
            self.assertEqual(codec.json(record), original_json(candidate))
            self.assertEqual(codec.unpack(record), candidate)
            records.append(record)
        self.connection.commit()
        restored = self.codec()
        with patch("src.pop_lab_math.analyze", side_effect=AssertionError("No model recomputation")):
            for candidate, record in zip(self.candidates, records):
                self.assertEqual(restored.json(record), original_json(candidate))
                self.assertEqual(restored.unpack(record), candidate)

    def test_all_numeric_fields_optional_masks_int_float_and_negative_zero_are_exact(self):
        candidate = self.candidates[0]
        codec = self.codec()
        number = math.nextafter(.123456789, 1.)
        analysis = replace(candidate.analysis,
            **{name: (-0.0 if index % 3 == 0 else number if index % 3 == 1 else None)
               for index, name in enumerate(pop_lab_records._ANALYSIS_NUMBERS)},
            legs_fingerprint=tuple((a, k, -0.0, 2) for a, k, _, _ in candidate.analysis.legs_fingerprint),
            breakevens=(-0.0, number, 7), short_strike_touch=(("PUT", -0.0, number),),
            stress_pop=(("IV changed", number), ("none", None)),
            net_greeks=(("delta", -0.0), ("gamma", None), ("rho", 2)))
        changed = replace(candidate, analysis=analysis,
                          **{name: -0.0 if index % 2 else number
                             for index, name in enumerate(pop_lab_records._CANDIDATE_NUMBERS)},
                          net_greeks={"rho": 1, "delta": -0.0, "gamma": None})
        for item in (changed, replace(changed, analysis=replace(analysis, max_loss=19, pop=0.0))):
            record = codec.pack(item)
            self.assertIsNotNone(record)
            self.assertEqual(codec.json(record), original_json(item))
            loaded = codec.unpack(record)
            self.assertEqual(struct.pack(">d", loaded.analysis.breakevens[0]), struct.pack(">d", -0.0))
            self.assertIs(type(loaded.analysis.legs_fingerprint[0][3]), int)
            self.assertIsNone(loaded.net_greeks["gamma"])

    def test_first_shape_is_encoded_once_and_warm_hot_writes_do_not_encode_json(self):
        candidate = self.candidates[0]
        calls = []
        def encode(value):
            calls.append(type(value))
            return pop_lab_jobs._encode(value)
        codec = self.codec(encode=encode)
        first = codec.pack(candidate)
        self.assertIsNotNone(first)
        self.assertEqual(calls, [type(candidate)])
        with patch.object(pop_lab_records.json, "dumps", side_effect=AssertionError("No JSON in warm pack")):
            for index in range(100):
                self.assertIsNotNone(codec.pack(replace(candidate, score=float(index),
                    analysis=replace(candidate.analysis, pop=index/100., reward_risk=None if index % 2 else 3.))))
        self.assertEqual(calls, [type(candidate)])

    def test_exact_frozen_quote_references_accept_copies_and_reject_different_bits_or_legs(self):
        candidate = self.candidates[0]
        codec = self.codec()
        copied = replace(candidate, quotes=tuple(replace(quote) for quote in candidate.quotes))
        self.assertEqual(codec.json(codec.pack(copied)), original_json(candidate))
        changes = (
            replace(candidate, quotes=(replace(candidate.quotes[0], strike=int(candidate.quotes[0].strike)), *candidate.quotes[1:])),
            replace(candidate, quotes=(replace(candidate.quotes[0], bid=99.), *candidate.quotes[1:])),
            replace(candidate, legs=(replace(candidate.legs[0], bid=99.), *candidate.legs[1:])),
            replace(candidate, legs=(replace(candidate.legs[0], quantity=1 << 80), *candidate.legs[1:])),
            replace(candidate, analysis=object()),
            replace(candidate, score=float("inf")),
            replace(candidate, net_greeks={"delta": True}),
            None,
        )
        for item in changes:
            with self.subTest(item=type(item)):
                self.assertIsNone(codec.pack(item))

    def test_nonnumeric_notes_order_dates_and_labels_are_retained(self):
        candidate = replace(self.candidates[0], reasons=("unicode π and quote \"",),
                            reliability_notes=("different source metadata",),
                            research_reasons=("not live",), research_only=True)
        candidate = replace(candidate, analysis=replace(candidate.analysis,
            model="distinct model: λ", exercise_warnings=("warning one", "warning two")))
        codec = self.codec()
        self.assertEqual(codec.json(codec.pack(candidate)), original_json(candidate))

    def test_metadata_and_first_result_rollback_together_without_a_result_limit(self):
        codec = self.codec()
        record = codec.pack(self.candidates[0])
        self.connection.execute("CREATE TABLE fixture_results(payload BLOB)")
        self.connection.execute("INSERT INTO fixture_results VALUES (?)", (record,))
        self.connection.rollback()
        self.assertIsNone(self.connection.execute("SELECT 1 FROM sqlite_master WHERE name='result_record_contexts'").fetchone())
        restored = self.codec()
        with self.assertRaises(ValueError):
            restored.unpack(record)
        # A new quantum may create the same context after the rollback.
        retried = restored.pack(self.candidates[0])
        self.connection.commit()
        self.assertEqual(restored.json(retried), original_json(self.candidates[0]))

    def test_missing_corrupt_trailing_overexpanded_and_foreign_records_fail_closed(self):
        codec = self.codec()
        record = codec.pack(self.candidates[0])
        self.connection.commit()
        for broken in (b"", b"unknown", record[:-1], record+b"tail",
                       record[:len(MAGIC)+40]+bytes([record[len(MAGIC)+40] ^ 1])+record[len(MAGIC)+41:]):
            with self.subTest(size=len(broken)), self.assertRaises(ValueError):
                self.codec().unpack(broken)
        for changes in (dict(source_identity="3"*64), dict(origin=("4"*32, self.origin[1])),
                        dict(origin=(self.origin[0], "5"*64))):
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.codec(**changes).unpack(record)
        raw = self.connection.execute("SELECT context FROM result_record_contexts").fetchone()[0]
        self.connection.execute("UPDATE result_record_contexts SET context=?", (raw+b" ",))
        with self.assertRaises(ValueError):
            self.codec().json(record)
        self.connection.execute("DELETE FROM result_record_contexts")
        with self.assertRaises(ValueError):
            self.codec().unpack(record)

    def test_source_float_sign_and_scalar_type_are_part_of_reference_identity(self):
        zero = replace(self.rows[0], theta=-0.0)
        source = replace(self.source, quote_rows=(zero, *self.rows[1:]))
        candidate = self.candidates[0]
        # Build one compatible candidate explicitly from the altered quote.
        position = next((index for index, quote in enumerate(candidate.quotes)
                         if quote == self.rows[0]), None)
        if position is None:
            candidate = next(item for item in self.candidates if self.rows[0] in item.quotes)
            position = candidate.quotes.index(self.rows[0])
        quotes, legs = list(candidate.quotes), list(candidate.legs)
        quotes[position] = zero
        legs[position] = zero.to_leg(legs[position].action, legs[position].quantity)
        changed = replace(candidate, quotes=tuple(quotes), legs=tuple(legs))
        codec = self.codec(source=source)
        self.assertEqual(codec.json(codec.pack(changed)), original_json(changed))
        quotes[position] = replace(zero, theta=0.0)
        self.assertIsNone(codec.pack(replace(changed, quotes=tuple(quotes))))

    def test_valid_same_unit_context_cannot_be_swapped_onto_another_numeric_body(self):
        codec = self.codec()
        first = codec.pack(self.candidates[0])
        second = codec.pack(replace(self.candidates[0], strategy="another exact metadata shape"))
        swapped = first[:len(MAGIC)]+second[len(MAGIC):len(MAGIC)+32]+first[len(MAGIC)+32:]
        with self.assertRaises(ValueError):
            codec.json(swapped)

    def test_reserved_numeric_template_keys_fall_back_before_writing_contexts(self):
        codec = self.codec()
        for marker in (pop_lab_records._NUMBER, pop_lab_records._QUOTES, pop_lab_records._LEGS):
            for greeks in ({marker: 1.}, {"delta": 1., marker: None}):
                with self.subTest(marker=marker, greeks=greeks):
                    self.assertIsNone(codec.pack(replace(self.candidates[0], net_greeks=greeks)))
        self.assertIsNone(self.connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='result_record_contexts'").fetchone())

    def test_leg_proofs_reuse_only_the_same_exact_immutable_leg_and_quote_objects(self):
        candidate, codec = self.candidates[0], self.codec()
        first = codec.pack(candidate)
        self.assertIsNotNone(first)
        with patch.object(pop_lab_records, "_same", side_effect=AssertionError("Proof already established")):
            self.assertEqual(codec.pack(candidate), first)
        for quote, leg in zip(candidate.quotes, candidate.legs):
            proof = codec._leg_proofs[id(leg), id(quote)]
            self.assertIs(proof[0], leg)
            self.assertIs(proof[1], quote)
        copied = replace(candidate, legs=tuple(replace(leg) for leg in candidate.legs))
        with patch.object(pop_lab_records, "_same", wraps=pop_lab_records._same) as compare:
            self.assertEqual(codec.pack(copied), first)
            self.assertGreater(compare.call_count, 0)
        copied = replace(candidate, quotes=tuple(replace(quote) for quote in candidate.quotes))
        with patch.object(pop_lab_records, "_same", wraps=pop_lab_records._same) as compare:
            self.assertEqual(codec.pack(copied), first)
            self.assertGreater(compare.call_count, 0)
        for bad_leg in (replace(candidate.legs[0], bid=math.nextafter(candidate.legs[0].bid, math.inf)),
                        replace(candidate.legs[0], strike=int(candidate.legs[0].strike)),
                        replace(candidate.legs[0], quantity=True)):
            self.assertIsNone(codec.pack(replace(candidate, legs=(bad_leg, *candidate.legs[1:]))))
        bad_quote = replace(candidate.quotes[0], strike=int(candidate.quotes[0].strike))
        self.assertIsNone(codec.pack(replace(candidate, quotes=(bad_quote, *candidate.quotes[1:]))))

    def test_mutable_timezone_source_uses_legacy_fallback_without_a_cached_proof(self):
        class MutableZone(tzinfo):
            minutes = 0
            def utcoffset(self, value):
                return timedelta(minutes=self.minutes)
            def dst(self, value):
                return timedelta(0)
        candidate = self.candidates[0]
        zone = MutableZone()
        mutable = replace(candidate.quotes[0], quote_time=datetime(2026, 12, 11, 15, tzinfo=zone))
        source_rows = list(self.rows)
        source_rows[source_rows.index(candidate.quotes[0])] = mutable
        source = replace(self.source, quote_rows=tuple(source_rows))
        changed = replace(candidate, quotes=(mutable, *candidate.quotes[1:]),
                          legs=(mutable.to_leg(candidate.legs[0].action, candidate.legs[0].quantity), *candidate.legs[1:]))
        codec = self.codec(source=source)
        self.assertIsNone(codec.pack(changed))
        self.assertFalse(codec._leg_proofs)
        zone.minutes = 15
        self.assertIsNone(codec.pack(changed))
        self.assertFalse(codec._leg_proofs)


if __name__ == "__main__":
    unittest.main()
