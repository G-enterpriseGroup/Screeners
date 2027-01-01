"""Conservative correlated-credit proofs for existing condor rejection ranges.

Only an already established scalar rejection may be counted in bulk. Every
unsupported or uncertain case retains the original interval/scalar path.
"""
from bisect import bisect_right
from dataclasses import dataclass
import math

from src.pop_lab_scan import (_CondorBounds, _CondorRange, _condor_add,
    _condor_down, _condor_scale, _condor_subtract, _condor_up, _pair_at,
    _pair_rank, _priority_at)

_RR = "Reward/risk below selected minimum"


@dataclass(frozen=True, slots=True)
class _CreditRange(_CondorRange):
    adjusted_high: float


def _extended(node, adjusted):
    return _CreditRange(node.premium_low, node.premium_high, node.width_low,
        node.width_high, node.quote_max, node.short_min, node.strike_max,
        node.strict, adjusted)


def _term(quote, factor, long, put):
    price = quote.ask if long else quote.bid
    product = _condor_scale((quote.strike, quote.strike), factor)
    return (_condor_subtract if put else _condor_add)((price, price), product)


def _wing(quotes, factor, put):
    """Bound all ordered pairs using a prefix/suffix, never a pair table."""
    low, high, adjusted = math.inf, -math.inf, -math.inf
    ask_min, ask_max, term_min = math.inf, -math.inf, math.inf
    order = range(len(quotes)) if put else range(len(quotes)-1, -1, -1)
    for index in order:
        quote = quotes[index]
        if math.isfinite(ask_min):
            low = min(low, _condor_down(quote.bid-ask_max))
            high = max(high, _condor_up(quote.bid-ask_min))
            adjusted = max(adjusted, _condor_up(_term(quote, factor, False, put)[1]-term_min))
        ask_min, ask_max = min(ask_min, quote.ask), max(ask_max, quote.ask)
        term_min = min(term_min, _term(quote, factor, True, put)[0])
    return low, high, adjusted


class CondorRangeBounds(_CondorBounds):
    """The original range API with additional sufficient RR-failure proofs.

    For real wing credits P,C, widths U,V and point cost F, a passing positive
    ratio requires P+C >= alpha*max(U,V)+F, after the conservative allowances
    below. Splitting V<=U and V>U preserves the credit/width correlation.
    """

    def __init__(self, unit, settings):
        super().__init__(unit, settings)
        self.correlated = self.whole_rr = False
        if not self.enabled or self.minimum <= 1e-8:
            return
        if (any(q.kind != "PUT" for q in self.puts) or any(q.kind != "CALL" for q in self.calls)
                or any(a.strike >= b.strike for rows in (self.puts, self.calls) for a, b in zip(rows, rows[1:]))):
            return
        # A passing finite scalar ratio x below R has tolerance at most this
        # outward bound (x>=R already passes the weaker necessary condition).
        # 64 full ulps also cover the rounded addition/division at that edge.
        tolerance = max(1e-9, _condor_up(self.minimum*1e-10))
        lower = _condor_down(self.minimum-_condor_up(tolerance+64*math.ulp(max(1., self.minimum))))
        if not math.isfinite(lower) or lower <= 0:
            return
        self.alpha = _condor_down(lower/_condor_up(1+lower))
        if not 0 < self.alpha < 1:
            return
        magnitude = max(1., self.fees, self.slippage,
            *(max(q.strike, q.bid, q.ask) for q in (*self.puts, *self.calls)))
        if not math.isfinite(4096*magnitude):
            return
        # With S>=every quote/strike/cost, the computed base is below 802*S
        # and four subsequent leg additions stay below 1202*S. Premium sum()
        # has <=32 rounded operations below 8*S; propagate that error by100.
        # The remaining absolute error is bounded by
        # 3*ulp(1024*S)+4*(100*ulp(2*S)+ulp(128*S)+ulp(2048*S)), which is
        # smaller than512*ulp(4096*S). Full ulps and outward sums also cover
        # sequential older sum(), cancellation and subnormal operands.
        self.premium_error = _condor_up(32*math.ulp(8*magnitude))
        dollar_error = _condor_up(_condor_up(100*self.premium_error)+512*math.ulp(4096*magnitude))
        self.error = _condor_up(dollar_error/100)
        self.cost = _condor_down(_condor_down(self.fees/100)+_condor_down(self.slippage/100))
        width = min(_condor_down(b.strike-a.strike) for rows in (self.puts, self.calls) for a, b in zip(rows, rows[1:]))
        self.risk_positive = _condor_down(_condor_down((1-self.alpha)*width)*100) > 0
        if not self.risk_positive or not all(map(math.isfinite, (self.error, self.cost))):
            return
        self.adjusted_nodes = {}
        def tree(low, high):
            if high-low == 1:
                value = _term(self.calls[low], self.alpha, True, False)[0]
            else:
                middle = (low+high)//2
                value = min(tree(low, middle), tree(middle, high))
            self.adjusted_nodes[(low, high)] = value
            return value
        tree(0, len(self.calls))
        suffix, best = [], math.inf
        for quote in reversed(self.calls):
            best = min(best, _term(quote, self.alpha, True, False)[0])
            suffix.append(best)
        suffix.reverse()
        def group(low, high):
            if high-low == 1:
                value = _condor_up(_term(self.calls[low], self.alpha, False, False)[1]-suffix[low+1])
            else:
                middle = (low+high)//2
                value = max(group(low, middle), group(middle, high))
            self.group_nodes[(low, high)] = _extended(self.group_nodes[(low, high)], value)
            return value
        group(0, len(self.calls)-1)
        self.correlated = True
        beta = _condor_down(self.alpha/2)
        put, call = _wing(self.puts, beta, True), _wing(self.calls, beta, False)
        credit_low = _condor_down(_condor_down(put[0]+call[0])-self.premium_error)
        residual = _condor_up(_condor_up(_condor_up(put[2]+call[2])-self.cost)+self.error)
        # max(U,V)>=(U+V)/2, so this bounds the complete Cartesian product.
        self.whole_rr = credit_low > 0 and residual < 0 and self.puts[-1].strike <= self.calls[0].strike

    def _call_range(self, short, low, high):
        node = super()._call_range(short, low, high)
        if not self.correlated:
            return node
        adjusted = _condor_up(_term(self.calls[short], self.alpha, False, False)[1]-self.adjusted_nodes[(low, high)])
        return _extended(node, adjusted)

    def _reason(self, put, node):
        original = super()._reason(put, node)
        if original is not None or not self.correlated or not isinstance(node, _CreditRange):
            return original
        long, short, width = put
        if not node.strict or not long.strike < short.strike < node.short_min:
            return None
        premium = _condor_add(_condor_subtract((long.ask,)*2, (short.bid,)*2),
                              (node.premium_low, node.premium_high))
        if _condor_up(premium[1]+self.premium_error) >= 0:
            return None
        credit = _condor_subtract((short.bid,)*2, (long.ask,)*2)[1]
        narrow = (_condor_up(_condor_up(credit-node.premium_low)-_condor_down(self.alpha*width[0]))
                  if node.width_low <= width[1] else -math.inf)
        wide = (_condor_up(credit+node.adjusted_high) if node.width_high > width[0] else -math.inf)
        residual = _condor_up(_condor_up(max(narrow, wide)-self.cost)+self.error)
        return _RR if residual < 0 else None

    def take(self, unit, ordinal, budget, prioritized):
        if not self.whole_rr:
            return super().take(unit, ordinal, budget, prioritized)
        prefix, excluded = unit["priority"], unit["priority_excluded"]
        if prioritized and ordinal < len(prefix):
            return (0, 0, 0)
        rank = _priority_at(ordinal, prefix, excluded) if prioritized else ordinal
        total = len(self.puts)*(len(self.puts)-1)//2*self.call_count
        limit = min(total, rank+budget)
        if prioritized:
            index = bisect_right(excluded, rank)
            if index < len(excluded):
                limit = min(limit, excluded[index])
        if self.puts[-1].strike == self.calls[0].strike:
            put_rank, call_rank = divmod(rank, self.call_count)
            low, high = _pair_at(len(self.puts), put_rank)
            if self.puts[high].strike == self.calls[0].strike:
                if call_rank < self.starts[1]:
                    return super().take(unit, ordinal, budget, prioritized)
                limit = min(limit, (put_rank+1)*self.call_count)
            else:
                limit = min(limit, _pair_rank(len(self.puts), low, len(self.puts)-1)*self.call_count)
        count = max(0, limit-rank)
        return count, count, 0
