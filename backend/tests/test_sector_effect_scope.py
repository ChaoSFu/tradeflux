"""
强势股概览·板块赚钱 / 亏钱效应的「未出局」范围（2026-12-08）：
去掉周期结束、修复失败；按上一交易日的状态筛（今天大跌转修复失败的不剔）；今天新进的按今天；
判不出来的保留；只影响板块维度，整体统计不变。
"""
from collections import Counter
from datetime import date

import pytest

from app.models.leader_cycle import LeaderCycleSnapshot
from app.models.sector import Sector, StockSectorRelation
from app.models.stock import Stock, StockDailySnapshot
from app.services import leader_cycle_effect_service as lce
from app.services.market_state_service import get_profit_effect

D1, D2 = date(2026, 12, 7), date(2026, 12, 8)


def _stock(db, code, pcts, sectors):
    st = Stock(code=code, name=f"股{code}", market="SH", in_strong_pool=True)
    db.add(st)
    db.flush()
    for d, p in zip((D1, D2), pcts):
        db.add(StockDailySnapshot(stock_id=st.id, date=d, pct_change=p, close_price=10.0))
    for sec in sectors:
        db.add(StockSectorRelation(stock_id=st.id, sector_id=sec.id))
    return st


@pytest.fixture
def pool(db, monkeypatch):
    a = Sector(code="BK0001", name="板块A", is_watched=True, pct_change_30d=1.0)
    b = Sector(code="BK0002", name="板块B", is_watched=True, pct_change_30d=-1.0)
    db.add_all([a, b])
    db.flush()
    _stock(db, "600001", (1, 5.0), [a])            # 昨天连板中
    _stock(db, "600002", (1, 3.0), [a, b])         # 昨天周期结束 → 筛掉
    _stock(db, "600003", (1, -9.19), [a, b])       # 昨天刚断板，今天大跌转修复失败 → 不剔
    _stock(db, "600004", (None, 10.0), [a])        # 今天新进（昨天不在高标池），今天连板中
    _stock(db, "600005", (1, 2.0), [a, b])         # 状态判不出来 → 保留
    _stock(db, "600006", (1, -4.0), [b])           # 今天新进，今天就是修复失败 → 筛掉
    db.commit()
    states = {
        D1: {"600001": "STREAKING", "600002": "FADED", "600003": "BROKEN"},
        D2: {"600001": "STREAKING", "600002": "FADED", "600003": "CROSS_FAILED",
             "600004": "STREAKING", "600006": "CROSS_FAILED"},
    }
    asked = []

    def fake(db_, days):
        asked.append(list(days))
        return {d: states.get(d, {}) for d in days}

    monkeypatch.setattr(lce, "lifecycle_states_on", fake)
    return asked


def _by_name(r):
    return {s.sector_name: s for s in r.sectors}


def test_all_scope_unchanged(db, pool):
    r = get_profit_effect(db, min_stocks=1)
    assert r.sector_scope == "all" and r.excluded_codes == [] and r.sector_scope_state_date is None
    assert _by_name(r)["板块A"].stock_count == 5
    assert _by_name(r)["板块B"].stock_count == 4
    assert pool == [], "全部范围不该去算生命周期"


def test_active_scope_uses_yesterday_state(db, pool):
    r = get_profit_effect(db, min_stocks=1, sector_scope="active")
    assert r.sector_scope == "active" and r.sector_scope_state_date == D1
    # 600002 昨天周期结束、600006 今天新进就是修复失败 → 去掉；600003 昨天刚断板，今天跌了也留着
    assert r.excluded_codes == ["600002", "600006"]
    assert r.sector_scope_excluded == {"FADED": 1, "CROSS_FAILED": 1}
    assert r.sector_scope_unknown == 1                  # 600005
    a = _by_name(r)["板块A"]
    assert a.stock_count == 4                            # 600001 / 600003 / 600004 / 600005
    assert a.avg_pct == round((5.0 - 9.19 + 10.0 + 2.0) / 4, 2)
    assert a.down_count == 1, "今天大跌的那只还在亏钱一侧"
    b = _by_name(r)["板块B"]
    assert b.stock_count == 2 and b.avg_pct == round((-9.19 + 2.0) / 2, 2)


def test_active_scope_applies_min_stocks_after_filter(db, pool):
    r = get_profit_effect(db, min_stocks=3, sector_scope="active")
    names = _by_name(r)
    assert "板块A" in names
    assert "板块B" not in names, "筛完只剩 2 只，够不上最少 3 只"


def test_active_scope_keeps_overall_stats(db, pool):
    full = get_profit_effect(db, min_stocks=1)
    act = get_profit_effect(db, min_stocks=1, sector_scope="active")
    for k in ("overall_avg_pct", "overall_up_count", "overall_down_count", "overall_flat_count"):
        assert getattr(full, k) == getattr(act, k), k
    assert [g.stock_count for g in full.groups] == [g.stock_count for g in act.groups]


# ── lifecycle_states_on 跟赚钱效应页用的是同一套 replay ─────────────────────

DAYS = [date(2026, 9, i) for i in (1, 2, 3, 4)]


def _mk_cycle(db, code, days, closes, breaks=None):
    st = Stock(code=code, name=f"股{code}", market="SH", in_strong_pool=True, board_count_60d=5)
    db.add(st)
    db.flush()
    for i, day in enumerate(days):
        db.add(StockDailySnapshot(stock_id=st.id, date=day, close_price=closes[i], is_settled=True))
        b = (breaks or {}).get(day)
        db.add(LeaderCycleSnapshot(
            stock_id=st.id, stock_code=code, date=day, board_count_60d=5,
            cycle_start_date=DAYS[0], cycle_peak_date=DAYS[0], peak_board_count=5,
            latest_close=closes[i], data_fresh=True, bar_settled=True,
            break_date=b, days_since_break=((day - b).days if b else None)))


def test_states_on_matches_effect_state_counts(db):
    from app.services.trading_calendar import _write_cache
    _write_cache(db, DAYS)
    _mk_cycle(db, "600001", DAYS, [10, 11, 10, 10], breaks={DAYS[2]: DAYS[2], DAYS[3]: DAYS[2]})
    _mk_cycle(db, "600002", DAYS, [10, 11, 12, 13])
    _mk_cycle(db, "600003", DAYS[:2], [10, 11])          # 09-02 之后掉出高标池
    db.commit()
    got = lce.lifecycle_states_on(db, DAYS)
    series = {p["trade_date"]: p["counts"] for p in lce.compute_effect(db, DAYS[-1])["state_counts"]["series"]}
    for d in DAYS:
        assert dict(Counter(got[d].values())) == series[d.isoformat()], d
    assert "600003" not in got[DAYS[3]], "掉出高标池的票不再按旧状态算"
    assert lce.lifecycle_states_on(db, []) == {}
