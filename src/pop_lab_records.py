"""Exact numeric P.O.P result records over an authenticated frozen source unit.

The caller supplies its already verified source/valuation identity and persisted
result-origin identity.  Unsupported candidates return None; corrupt records
raise ValueError.  No probability, payoff, score or Greek is recalculated here.
"""

from __future__ import annotations

from dataclasses import fields
from datetime import date, datetime, timezone
import hashlib
import json
import math
import operator
import re
import struct
import zlib
from zoneinfo import ZoneInfo

from src.pop_lab_data import LoadedSymbol, OptionQuote
from src.pop_lab_math import Analysis, Leg
from src.pop_lab_scan import Candidate


MAGIC = b"POPRNB1\0"
_HEADER = struct.Struct(">32sI32s")
_LEG = struct.Struct(">IBq")
_FLOAT = struct.Struct(">d")
_CANDIDATE_NUMBERS = ("spot", "score", "atm_iv", "expected_move", "liquidity_score",
                      "reliability_score", "execution_score")
_ANALYSIS_NUMBERS = ("years_to_settlement", "spot", "contract_multiplier", "atm_iv",
                     "risk_free_rate", "dividend_yield", "entry_debit", "natural_debit",
                     "midpoint_debit", "max_profit", "max_loss", "pop", "pop_before_costs",
                     "expected_value", "reward_risk", "return_on_risk", "max_profit_probability",
                     "max_loss_probability", "expected_move", "fee_dollars", "slippage_dollars")
_CANDIDATE_FIELDS = ("symbol", "spot", "strategy", "expiry", "legs", "analysis", "score", "reasons",
                     "atm_iv", "expected_move", "liquidity_score", "quotes", "net_greeks", "earnings_date",
                     "is_index", "reliability_score", "reliability_notes", "execution_score",
                     "research_only", "research_reasons")
_ANALYSIS_FIELDS = ("strategy", "model", "valuation_time", "settlement_time", "legs_fingerprint",
                    "years_to_settlement", "spot", "contract_multiplier", "atm_iv", "risk_free_rate",
                    "dividend_yield", "entry_debit", "natural_debit", "midpoint_debit", "max_profit",
                    "max_loss", "breakevens", "pop", "pop_before_costs", "expected_value", "reward_risk",
                    "return_on_risk", "max_profit_probability", "max_loss_probability", "short_strike_touch",
                    "expected_move", "stress_pop", "fee_dollars", "slippage_dollars", "exercise_warnings",
                    "net_greeks")
_GET_CANDIDATE = operator.attrgetter(*_CANDIDATE_NUMBERS)
_GET_ANALYSIS = operator.attrgetter(*_ANALYSIS_NUMBERS)
_QUOTE_FIELDS = tuple(field.name for field in fields(OptionQuote))
_LEG_SOURCE = tuple((field.name, field.name) for field in fields(Leg)
                    if field.name not in {"action", "quantity"})
_SCHEMA_SUPPORTED = (tuple(field.name for field in fields(Candidate)) == _CANDIDATE_FIELDS
                     and tuple(field.name for field in fields(Analysis)) == _ANALYSIS_FIELDS
                     and all(name in _QUOTE_FIELDS for _, name in _LEG_SOURCE))
_NUMBER = "__pop_number__"
_QUOTES = "__pop_quotes__"
_LEGS = "__pop_legs__"
_RESERVED = frozenset({_NUMBER, _QUOTES, _LEGS})
_LEG_FIELDS = tuple(field.name for field in fields(Leg))


class _Unsupported(ValueError):
    pass


def _text_tuple(value):
    if type(value) is not tuple or any(type(part) is not str for part in value):
        raise _Unsupported
    return value


def _time_key(value, kind):
    if type(value) is not kind:
        raise _Unsupported
    return value.isoformat()


def _atom_key(value):
    kind = type(value)
    if value is None or kind in (str, int, bool):
        return kind.__name__, value
    if kind is float:
        return "float", _FLOAT.pack(value)
    if kind in (date, datetime):
        return kind.__name__, value.isoformat()
    if kind is tuple:
        return "tuple", tuple(_atom_key(part) for part in value)
    raise _Unsupported


def _same(left, right):
    if left is right:
        return True
    if type(left) is not type(right):
        return False
    if type(left) is float:
        return _FLOAT.pack(left) == _FLOAT.pack(right)
    if type(left) in (date, datetime):
        return left.isoformat() == right.isoformat()
    return left == right


def _immutable_atom(value):
    kind = type(value)
    return (value is None or kind in (str, int, float, bool, date)
            or kind is datetime and (value.tzinfo is None or type(value.tzinfo) in (timezone, ZoneInfo)))


def _immutable_quote(quote):
    return all(_immutable_atom(value) or type(value) is tuple
               and all(_immutable_atom(part) for part in value)
               for value in (getattr(quote, name) for name in _QUOTE_FIELDS))


def _shape(candidate):
    if type(candidate) is not Candidate:
        raise _Unsupported
    analysis = candidate.analysis
    if (not _SCHEMA_SUPPORTED or type(candidate) is not Candidate or type(analysis) is not Analysis
            or type(candidate.quotes) is not tuple or type(candidate.legs) is not tuple
            or not candidate.legs or len(candidate.legs) != len(candidate.quotes)
            or type(candidate.net_greeks) is not dict
            or any(type(name) is not str for name in candidate.net_greeks)
            or any(name in _RESERVED for name in candidate.net_greeks)
            or type(candidate.is_index) is not bool or type(candidate.research_only) is not bool):
        raise _Unsupported
    for value, width in ((analysis.legs_fingerprint, 4), (analysis.short_strike_touch, 3),
                         (analysis.stress_pop, 2), (analysis.net_greeks, 2)):
        if type(value) is not tuple or any(type(part) is not tuple or len(part) != width for part in value):
            raise _Unsupported
    if type(analysis.breakevens) is not tuple:
        raise _Unsupported
    fingerprint = tuple((part[0], part[1]) for part in analysis.legs_fingerprint)
    labels = tuple(tuple(part[0] for part in value) for value in
                   (analysis.short_strike_touch, analysis.stress_pop, analysis.net_greeks))
    if any(type(text) is not str for pair in fingerprint for text in pair):
        raise _Unsupported
    if any(type(text) is not str for group in labels for text in group):
        raise _Unsupported
    if any(type(value) is not str for value in (candidate.symbol, candidate.strategy, analysis.strategy, analysis.model)):
        raise _Unsupported
    return (candidate.symbol, candidate.strategy, _time_key(candidate.expiry, date),
            None if candidate.earnings_date is None else _time_key(candidate.earnings_date, date),
            candidate.is_index, candidate.research_only, _text_tuple(candidate.reasons),
            _text_tuple(candidate.reliability_notes), _text_tuple(candidate.research_reasons),
            analysis.strategy, analysis.model, _time_key(analysis.valuation_time, datetime),
            _time_key(analysis.settlement_time, datetime), _text_tuple(analysis.exercise_warnings),
            fingerprint, len(analysis.breakevens), labels, tuple(candidate.net_greeks), len(candidate.legs))


def _numbers(candidate):
    analysis = candidate.analysis
    values = [*_GET_CANDIDATE(candidate), *_GET_ANALYSIS(analysis)]
    for part in analysis.legs_fingerprint:
        values.extend(part[2:])
    values.extend(analysis.breakevens)
    for part in analysis.short_strike_touch:
        values.extend(part[1:])
    values.extend(part[1] for part in analysis.stress_pop)
    values.extend(part[1] for part in analysis.net_greeks)
    values.extend(candidate.net_greeks.values())
    return values


def _number_paths(candidate):
    base = ("fields",)
    analysis = (*base, "analysis", "fields")
    paths = [(*base, name) for name in _CANDIDATE_NUMBERS]
    paths.extend((*analysis, name) for name in _ANALYSIS_NUMBERS)
    for index, part in enumerate(candidate.analysis.legs_fingerprint):
        paths.extend((*analysis, "legs_fingerprint", "tuple", index, "tuple", slot) for slot in (2, 3))
    paths.extend((*analysis, "breakevens", "tuple", index)
                 for index in range(len(candidate.analysis.breakevens)))
    for index, part in enumerate(candidate.analysis.short_strike_touch):
        paths.extend((*analysis, "short_strike_touch", "tuple", index, "tuple", slot) for slot in (1, 2))
    for name in ("stress_pop", "net_greeks"):
        paths.extend((*analysis, name, "tuple", index, "tuple", 1)
                     for index in range(len(getattr(candidate.analysis, name))))
    paths.extend((*base, "net_greeks", name) for name in candidate.net_greeks)
    return paths


def _canonical(value):
    return json.dumps(value, separators=(",", ":"), allow_nan=False).encode()


class RecordCodec:
    """One verified frozen unit; metadata and first result share the caller's transaction.

    ``origin`` is the persisted result-origin (generation, signature), including
    the original Quick identity on an unchanged-result Deep continuation.
    ``source_identity`` must be the caller-verified source/valuation digest.
    Callbacks are the owning jobs module's existing tagged ``_encode/_decode``.
    """

    def __init__(self, connection, *, source, unit, origin, source_identity, encode, decode):
        if (type(source) is not LoadedSymbol or type(unit) is not tuple or len(unit) != 2
                or source.symbol != unit[0] or any(type(part) is not str for part in unit)
                or type(origin) is not tuple or len(origin) != 2
                or any(type(part) is not str for part in origin)
                or not re.fullmatch(r"[a-f0-9]{32}", origin[0])
                or not re.fullmatch(r"[a-f0-9]{64}", origin[1])
                or not isinstance(source_identity, str) or not re.fullmatch(r"[a-f0-9]{64}", source_identity)
                or type(source.quote_rows) is not tuple):
            raise ValueError("Invalid numeric result source or origin")
        if date.fromisoformat(unit[1]).isoformat() != unit[1]:
            raise ValueError("Invalid numeric result expiration")
        self.connection, self.source, self.unit, self.origin = connection, source, unit, origin
        self.source_identity, self.encode, self.decode = source_identity, encode, decode
        self._shapes, self._contexts, self._structs = {}, {}, {}
        self._quote_objects, self._quote_keys = {}, {}
        self._leg_proofs, self._quote_immutability = {}, {}
        self._encoded_quotes, self._encoded_legs = {}, {}
        self._table_exists = None
        for index, quote in enumerate(source.quote_rows):
            if type(quote) is not OptionQuote:
                raise ValueError("Invalid numeric result frozen quote")
            self._quote_objects[id(quote)] = quote, index
            try:
                self._quote_keys.setdefault(tuple(_atom_key(getattr(quote, name)) for name in _QUOTE_FIELDS), index)
            except _Unsupported:
                raise ValueError("Unsupported numeric result frozen quote") from None

    def _table(self, write=False):
        if self._table_exists is None:
            self._table_exists = self.connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='result_record_contexts'").fetchone() is not None
        if not self._table_exists and write:
            if not self.connection.in_transaction:
                self.connection.execute("BEGIN")
            self.connection.execute("CREATE TABLE result_record_contexts(identity TEXT PRIMARY KEY,context BLOB NOT NULL)")
            self._table_exists = True
        return self._table_exists

    def _quote_index(self, quote):
        known = self._quote_objects.get(id(quote))
        if known is not None and known[0] is quote:
            return known[1]
        if type(quote) is not OptionQuote:
            raise _Unsupported
        key = tuple(_atom_key(getattr(quote, name)) for name in _QUOTE_FIELDS)
        index = self._quote_keys.get(key)
        if index is None:
            raise _Unsupported
        self._quote_objects[id(quote)] = quote, index
        return index

    def _leg_data(self, candidate):
        records = []
        for quote, leg in zip(candidate.quotes, candidate.legs):
            proof_key = id(leg), id(quote)
            previous = self._leg_proofs.get(proof_key)
            if previous is not None and previous[0] is leg and previous[1] is quote:
                records.append(previous[2])
                continue
            if (type(leg) is not Leg or leg.action not in {"BUY", "SELL"}
                    or type(leg.action) is not str or type(leg.quantity) is not int
                    or not -(1 << 63) <= leg.quantity < (1 << 63)):
                raise _Unsupported
            index = self._quote_index(quote)
            original = self.source.quote_rows[index]
            if (original.issues or original.bid is None or original.ask is None or original.multiplier is None
                    or original.symbol != self.unit[0] or original.expiration.isoformat() != self.unit[1]
                    or any(not _same(getattr(leg, name), getattr(original, source_name))
                           for name, source_name in _LEG_SOURCE)):
                raise _Unsupported
            immutable = self._quote_immutability.get(id(quote))
            if immutable is None or immutable[0] is not quote:
                immutable = quote, _immutable_quote(quote)
                self._quote_immutability[id(quote)] = immutable
            if not immutable[1] or not all(_immutable_atom(getattr(leg, name)) for name in _LEG_FIELDS):
                raise _Unsupported
            packed = _LEG.pack(index, int(leg.action == "SELL"), leg.quantity)
            # Strong references make identity reuse impossible within this quantum.
            self._leg_proofs[proof_key] = leg, quote, packed
            records.append(packed)
        return b"".join(records)

    def _context(self, candidate, shape, number_count):
        if not self.connection.in_transaction:
            self._table_exists = None
            self._shapes.clear()
            self._contexts.clear()
        identity = self._shapes.get(shape)
        if identity is not None:
            return identity
        template = self.encode(candidate)
        for index, path in enumerate(_number_paths(candidate)):
            parent = template
            for part in path[:-1]:
                parent = parent[part]
            parent[path[-1]] = {_NUMBER: index}
        template["fields"]["quotes"] = {_QUOTES: True}
        template["fields"]["legs"] = {_LEGS: True}
        value = dict(version=1, generation=self.origin[0], signature=self.origin[1],
                     symbol=self.unit[0], expiry=self.unit[1], source=self.source_identity,
                     numbers=number_count, legs=len(candidate.legs), template=template)
        raw = _canonical(value)
        identity = hashlib.sha256(raw).hexdigest()
        self._table(write=True)
        existing = self.connection.execute("SELECT context FROM result_record_contexts WHERE identity=?", (identity,)).fetchone()
        if existing is not None and existing[0] != raw:
            raise ValueError("Numeric result context identity collision")
        self.connection.execute("INSERT OR IGNORE INTO result_record_contexts VALUES (?,?)", (identity, raw))
        self._shapes[shape] = identity
        self._contexts[identity] = value
        return identity

    def pack(self, candidate):
        """Return exact numeric bytes, or None for an unsupported source/shape."""
        try:
            shape = _shape(candidate)
            if (candidate.symbol, candidate.expiry.isoformat()) != self.unit:
                return None
            legs = self._leg_data(candidate)
            values = _numbers(candidate)
            mask, stored, formats = bytearray((len(values)+3)//4), [], []
            for index, value in enumerate(values):
                kind = type(value)
                if value is None:
                    continue
                if kind is float and math.isfinite(value):
                    code, form = 1, "d"
                elif kind is int and -(1 << 63) <= value < (1 << 63):
                    code, form = 2, "q"
                else:
                    raise _Unsupported
                mask[index//4] |= code << (2*(index % 4))
                stored.append(value)
                formats.append(form)
            format_key = "".join(formats)
            prepared = self._structs.get(format_key)
            if prepared is None:
                prepared = self._structs[format_key] = struct.Struct(">"+format_key)
            body = legs+mask+prepared.pack(*stored)
            identity = self._context(candidate, shape, len(values))
            context = bytes.fromhex(identity)
            return MAGIC+_HEADER.pack(context, len(body), hashlib.sha256(context+body).digest())+zlib.compress(body, 1)
        except (_Unsupported, OverflowError, struct.error):
            return None

    def _load_context(self, identity):
        value = self._contexts.get(identity)
        if value is None:
            row = (self.connection.execute("SELECT context FROM result_record_contexts WHERE identity=?", (identity,)).fetchone()
                   if self._table() else None)
            if row is None or type(row[0]) is not bytes or hashlib.sha256(row[0]).hexdigest() != identity:
                raise ValueError("Numeric result context missing or corrupt")
            try:
                value = json.loads(row[0])
            except (ValueError, TypeError):
                raise ValueError("Numeric result context malformed") from None
            if (type(value) is not dict or set(value) != {"version", "generation", "signature", "symbol", "expiry", "source", "numbers", "legs", "template"}
                    or type(value["version"]) is not int or value["version"] != 1
                    or (value["generation"], value["signature"]) != self.origin
                    or (value["symbol"], value["expiry"]) != self.unit or value["source"] != self.source_identity
                    or type(value["numbers"]) is not int or value["numbers"] < 1
                    or type(value["legs"]) is not int or value["legs"] < 1):
                raise ValueError("Numeric result context does not match frozen source or origin")
            self._contexts[identity] = value
        return value

    def _read(self, record):
        if type(record) is not bytes or not record.startswith(MAGIC) or len(record) <= len(MAGIC)+_HEADER.size:
            raise ValueError("Invalid numeric result record")
        identity, size, digest = _HEADER.unpack_from(record, len(MAGIC))
        value = self._load_context(identity.hex())
        # Every stored numeric field is at most eight bytes; no aggregate row cap.
        maximum = value["legs"]*_LEG.size+(value["numbers"]+3)//4+8*value["numbers"]
        minimum = value["legs"]*_LEG.size+(value["numbers"]+3)//4
        if not minimum <= size <= maximum:
            raise ValueError("Invalid numeric result size")
        try:
            decoder = zlib.decompressobj()
            body = decoder.decompress(record[len(MAGIC)+_HEADER.size:], size+1)
            if (len(body) != size or not decoder.eof or decoder.unused_data or decoder.unconsumed_tail
                    or hashlib.sha256(identity+body).digest() != digest):
                raise ValueError
            quotes, legs = [], []
            offset = 0
            for _ in range(value["legs"]):
                index, action, quantity = _LEG.unpack_from(body, offset)
                if index >= len(self.source.quote_rows) or action not in (0, 1):
                    raise ValueError
                quote = self.source.quote_rows[index]
                if quote.symbol != self.unit[0] or quote.expiration.isoformat() != self.unit[1]:
                    raise ValueError
                quotes.append(quote)
                legs.append(quote.to_leg("SELL" if action else "BUY", quantity))
                offset += _LEG.size
            mask = body[offset:offset+(value["numbers"]+3)//4]
            offset += len(mask)
            if value["numbers"] % 4 and mask[-1] >> (2*(value["numbers"] % 4)):
                raise ValueError
            numbers = []
            for index in range(value["numbers"]):
                code = mask[index//4] >> (2*(index % 4)) & 3
                if code == 0:
                    numbers.append(None)
                elif code in (1, 2):
                    number = struct.unpack_from(">d" if code == 1 else ">q", body, offset)[0]
                    if code == 1 and not math.isfinite(number):
                        raise ValueError
                    numbers.append(number)
                    offset += 8
                else:
                    raise ValueError
            if offset != len(body):
                raise ValueError
            return value["template"], numbers, tuple(quotes), tuple(legs)
        except (ValueError, TypeError, KeyError, struct.error, zlib.error):
            raise ValueError("Numeric result failed integrity validation") from None

    def _materialize(self, record):
        template, numbers, quotes, legs = self._read(record)
        used = []
        def fill(value):
            if type(value) is list:
                return [fill(part) for part in value]
            if type(value) is not dict:
                return value
            if set(value) == {_NUMBER}:
                index = value[_NUMBER]
                if type(index) is not int or not 0 <= index < len(numbers):
                    raise ValueError("Invalid numeric result field reference")
                used.append(index)
                return numbers[index]
            if value == {_QUOTES: True}:
                return {"tuple": [self.encode(quote) for quote in quotes]}
            if value == {_LEGS: True}:
                return {"tuple": [self.encode(leg) for leg in legs]}
            return {key: fill(part) for key, part in value.items()}
        result = fill(template)
        if sorted(used) != list(range(len(numbers))):
            raise ValueError("Numeric result field references are incomplete")
        return result

    def unpack(self, record):
        try:
            candidate = self.decode(self._materialize(record))
            _shape(candidate)
            if (candidate.symbol, candidate.expiry.isoformat()) != self.unit:
                raise ValueError
            return candidate
        except (KeyError, TypeError, _Unsupported):
            raise ValueError("Invalid numeric result candidate metadata") from None

    def json(self, record):
        """The original compact tagged JSON bytes, reconstructed only on read."""
        return _canonical(self._materialize(record))
