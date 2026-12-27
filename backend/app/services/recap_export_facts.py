"""Local-only recap aggregates. Read archived samples; never refresh or fill data."""
from collections import defaultdict
from datetime import datetime, time
from zoneinfo import ZoneInfo

from sqlalchemy import and_

from ..models.leader_cycle import LeaderCycleSnapshot
from ..models.limit_up_detail import BrokenBoardDailyDetail, LimitUpDailyDetail
from ..models.market_effect import CohortOutcomeQuote
from ..models.market_index import MarketBreadthDaily
from ..models.review import DailyReview
from ..models.stock import Stock, StockDailySnapshot
from ..models.turnover_pool import TurnoverPoolDaily
from .leader_cycle_effect_service import POOL_SCOPE
from .limit_moves_analysis_service import _Row, advance_ladder_from_snapshots
from .market_effect_service import _Outcome, cohort_filters, cohort_outcome_from_facts
from .market_recap_service import seal_rate_of
from .popularity_service import _effect

SH = ZoneInfo("Asia/Shanghai")
BREADTH_FIELDS = ("deal_amount", "deal_amount_hsj", "up_count", "flat_count", "down_count",
                  "limit_up_count", "limit_down_count", "up_buckets", "down_buckets")


def median_interval(row):
    """Order statistics of interval-censored breadth, not a bucket midpoint.

    Limit stocks are separate from the ten buckets and may have different limits.
    Open-ended bounds are serialized as null, with an explicit status.
    """
    keys = ("up_count", "down_count", "flat_count", "limit_up_count", "limit_down_count")
    vals = [row.get(k) for k in keys]
    u, d = row.get("up_buckets"), row.get("down_buckets")
    status = {"status": "missing_or_inconsistent_buckets", "lower_pct": None, "upper_pct": None}

    def valid(n):
        return type(n) is int and n >= 0

    if (not all(map(valid, vals)) or not all(isinstance(a, list) and len(a) == 10
            and all(map(valid, a)) for a in (u, d))):
        return status
    up, down, flat, lu, ld = vals
    n = up + down + flat
    if not n or sum(u) + lu != up or sum(d) + ld != down:
        return status
    inf = float("inf")
    intervals = [(0, 0, flat), (0, inf, lu), (-inf, 0, ld)]
    intervals += [(i, i + 1 if i < 9 else inf, x) for i, x in enumerate(u)]
    intervals += [(-i - 1 if i < 9 else -inf, -i, x) for i, x in enumerate(d)]

    def bound(i):
        endpoints = sorted((r[i], r[2]) for r in intervals if r[2])
        wanted = ((n + 1) // 2, (n + 2) // 2)
        result = []
        total = 0
        for end, count in endpoints:
            total += count
            while len(result) < 2 and total >= wanted[len(result)]:
                result.append(end)
        return sum(result) / 2

    lower, upper = bound(0), bound(1)
    return {"status": "bounded" if lower != -inf and upper != inf else "open_ended",
            "lower_pct": None if lower == -inf else lower,
            "upper_pct": None if upper == inf else upper, "sample_count": n}


def _settled_market_samples(db, days, previous):
    # Single projected scan for ladder, yesterday cohorts and tracked coverage.
    # No full ORM load or repeated scans per cohort/day.
    s = StockDailySnapshot
    filters = cohort_filters()
    members = defaultdict(lambda: defaultdict(dict))
    all_rows, outcome = defaultdict(dict), defaultdict(dict)
    dates = set(days) | set(previous.values())
    for d, sid, lu, board, pct, *flags in db.query(
            s.date, s.stock_id, s.is_limit_up, s.board_count, s.pct_change,
            *filters.values()).filter(s.date.in_(dates), s.is_settled.is_(True)).yield_per(2000):
        if lu is not None:
            all_rows[d][sid] = _Row(lu, False, board)
        if pct is not None:
            outcome[d][sid] = _Outcome(pct, lu, board, "snapshot")
        for kind, flag in zip(filters, flags):
            if flag:
                members[d][kind][sid] = board
    q = CohortOutcomeQuote
    for d, sid, pct, lu in db.query(q.trade_date, q.stock_id, q.pct_change, q.is_limit_up).filter(
            q.trade_date.in_(days), q.is_settled.is_(True), q.pct_change.is_not(None)).yield_per(2000):
        outcome[d].setdefault(sid, _Outcome(pct, lu, None, "quote"))
    result = {}
    for d in days:
        prev = previous.get(d)
        have_prior = bool(all_rows.get(prev))
        result[d] = {
            "sample_date": prev, "previous_settled_track_count": len(all_rows.get(prev, {})),
            "settled_track_count": len(all_rows.get(d, {})),
            "observed_tracked_limit_height": max((r.board_count for r in all_rows.get(d, {}).values()
                                                  if r.is_limit_up and r.board_count), default=None),
            "advance_ladder": advance_ladder_from_snapshots(d, prev, all_rows[prev], all_rows[d])
            if have_prior else None,
            "previous_cohorts": {k: cohort_outcome_from_facts(k, members[prev][k], outcome[d])
                                 for k in filters} if have_prior else None,
        }
    return result


def _board_details(db, model, days):
    confirmed, total = defaultdict(int), defaultdict(int)
    for d, src, dt in db.query(model.trade_date, model.source_trade_date, model.refreshed_at).filter(
            model.trade_date.in_(days)):
        total[d] += 1
        if isinstance(dt, datetime):
            local = dt.astimezone(SH) if dt.tzinfo else dt
            if src == d and local.date() >= d and (local.date() > d or local.time() >= time(15)):
                confirmed[d] += 1
    return confirmed, total


def market_environment(db, days, previous):
    breadth = {b.date: b for b in db.query(MarketBreadthDaily).filter(MarketBreadthDaily.date.in_(days))}
    reviews = {r.date: r for r in db.query(DailyReview).filter(DailyReview.date.in_(days))}
    tracked = _settled_market_samples(db, days, previous)
    lu, lu_total = _board_details(db, LimitUpDailyDetail, days)
    broken, broken_total = _board_details(db, BrokenBoardDailyDetail, days)
    s, l, t = StockDailySnapshot, LeaderCycleSnapshot, TurnoverPoolDaily
    high, turnover = defaultdict(list), defaultdict(list)
    for d, pct in db.query(l.date, s.pct_change).outerjoin(s, and_(
            s.stock_id == l.stock_id, s.date == l.date, s.is_settled.is_(True))).filter(
            l.date.in_(days)):
        high[d].append(pct)
    for d, pct in db.query(t.date, s.pct_change).outerjoin(Stock, Stock.code == t.stock_code).outerjoin(s, and_(
            s.stock_id == Stock.id, s.date == t.date, s.is_settled.is_(True))).filter(t.date.in_(days)):
        turnover[d].append(pct)

    def sample(values):
        return _effect([p for p in values if p is not None], len(values)) if values else None

    rows = []
    for d in days:
        b, r = breadth.get(d), reviews.get(d)
        facts = {k: getattr(b, k) if b else None for k in BREADTH_FIELDS}
        _, seal = seal_rate_of(lu[d], broken[d]) if (lu[d] == lu_total[d] and
                                                    broken[d] == broken_total[d]) else (None, None)
        rows.append({"date": d, "breadth": facts, "breadth_last_updated_at": b.updated_at if b else None,
                     "median_interval": median_interval(facts),
                     "board_details": {"dated_post_close_limit_up_rows": lu[d] or None,
                                       "dated_post_close_broken_rows": broken[d] or None,
                                       "raw_limit_up_rows": lu_total[d] or None,
                                       "raw_broken_rows": broken_total[d] or None,
                                       "observed_break_ratio": round(1 - seal, 3) if seal is not None else None},
                     "tracked_pool": tracked[d],
                     "strong_pool_archive": {"avg_pct_change": r.strong_pool_avg_pct,
                                             "updated_at": r.updated_at} if r else None,
                     "high_board_pool_settled_quotes": sample(high.get(d)),
                     "turnover_pool_settled_quotes": sample(turnover.get(d))})
    return {"scope": {"breadth": "market_breadth_daily; no per-field closing flag or venue coverage",
                      "board_details": "dated post-close observations; pool completeness is not guaranteed",
                      "tracked_pool": "stock_daily_snapshots and cohort_outcome_quotes; settled only, not full-market",
                      "strong_pool_archive": "daily_reviews; no separate closing flag",
                      "high_board_pool": POOL_SCOPE,
                      "turnover_pool": "archived turnover_pool_daily membership is not independently close-confirmed; returns use settled snapshots only"},
            "rows": rows}
