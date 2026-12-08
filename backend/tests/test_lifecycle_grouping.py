"""
老分组（`Stock.phase` 的 涨停 / 震荡 / 走弱 / 破位龙头）统一换成生命周期（2026-12-08）：
- 首页「弱转强候选」第一种模式改成「昨天已断板（按昨天的生命周期）+ 今天涨停」；
- 赚钱效应接口、历史接口不再带老四组。
"""
from datetime import date

import pytest

from app.models.review import DailyReview
from app.models.stock import Stock, StockDailySnapshot
from app.schemas.market_state import MarketHistoryPoint, ProfitEffectResponse
from app.services import leader_cycle_effect_service as lce
from app.services.market_state_service import get_market_history, get_profit_effect
from app.services.weak_to_strong_service import detect_weak_to_strong_candidates

D1, D2 = date(2026, 12, 7), date(2026, 12, 8)


def _stock(db, code, limit_up_today, phase_yday="normal"):
    st = Stock(code=code, name=f"股{code}", market="SH", in_strong_pool=True)
    db.add(st)
    db.flush()
    db.add(StockDailySnapshot(stock_id=st.id, date=D1, pct_change=1.0, close_price=10.0, phase=phase_yday))
    db.add(StockDailySnapshot(stock_id=st.id, date=D2, pct_change=10.0 if limit_up_today else 1.0,
                              close_price=11.0, is_limit_up=limit_up_today))
    return st


@pytest.fixture
def asked(monkeypatch):
    calls = []
    table = {D1: {"600001": "BROKEN", "600002": "FADED", "600003": "STREAKING",
                  "600004": "UNKNOWN", "600006": "CROSS_WEAKENING"}}

    def fake(db_, days):
        calls.append(list(days))
        return {d: table.get(d, {}) for d in days}

    monkeypatch.setattr(lce, "lifecycle_states_on", fake)
    return calls


def test_weak_to_strong_uses_yesterday_lifecycle(db, asked):
    _stock(db, "600001", True)                       # 昨天刚断板，今天涨停 → 78
    _stock(db, "600002", True)                       # 昨天周期结束，今天涨停 → 88（原「破位」那档）
    _stock(db, "600003", True)                       # 昨天还在连板中 → 不是弱转强
    _stock(db, "600004", True)                       # 昨天判不出 → 不算
    _stock(db, "600005", True, phase_yday="broken")  # 昨天不在高标池：老规则按 phase 会算，现在不算
    _stock(db, "600006", False)                      # 昨天成功后走弱，但今天没涨停
    db.commit()

    got = {c.stock_code: c for c in detect_weak_to_strong_candidates(db, as_of=D2)
           if c.signal_type == "weak_to_strong"}
    assert set(got) == {"600001", "600002"}
    assert got["600001"].confidence_score == 78.0 and "昨日刚断板" in got["600001"].explanation
    assert got["600002"].confidence_score == 88.0 and "昨日周期结束" in got["600002"].explanation
    assert asked == [[D1]], "只按昨天那一天重放一次"


def test_weak_to_strong_skips_replay_without_limit_up(db, asked):
    _stock(db, "600001", False)
    _stock(db, "600002", False)
    db.commit()
    assert [c for c in detect_weak_to_strong_candidates(db, as_of=D2) if c.signal_type == "weak_to_strong"] == []
    assert asked == [], "今天没人涨停就不用去算生命周期"


def test_old_phase_groups_gone_from_api(db):
    assert "groups" not in ProfitEffectResponse.model_fields
    assert "profit_effect_groups" not in MarketHistoryPoint.model_fields

    _stock(db, "600001", True)
    DailyReview.__table__.create(bind=db.get_bind(), checkfirst=True)  # conftest 的表清单里没有它
    # 历史行里还存着老四组也不影响读（列先留着）
    db.add(DailyReview(date=D2, profit_effect_score=1.0, loss_effect_score=1.0,
                       emotional_temperature=50.0, suggested_position_level=50.0,
                       profit_effect_groups=[{"key": "limit_up", "label": "昨日涨停龙头", "stock_count": 1,
                                              "avg_pct": 1.0, "up_count": 1, "down_count": 0}]))
    db.commit()
    assert "groups" not in get_profit_effect(db, min_stocks=1).model_dump()
    hist = get_market_history(db, days=5)
    assert len(hist) == 1 and "profit_effect_groups" not in hist[0].model_dump()
