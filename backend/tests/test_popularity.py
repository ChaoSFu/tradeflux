from datetime import date, datetime, timedelta

import pytest

from app.models.market_index import SectorIndexDaily
from app.models.popularity import PopularityArchive, PopularityStockDaily
from app.models.stock_day_fact import StockDayFact
from app.models.sector import Sector
from app.models.stock import Stock, StockDailySnapshot
from app.services import popularity_service as service
from app.services.trading_calendar import _write_cache


DAYS = [date(2026, 12, d) for d in (17, 18, 21, 22, 23, 24)]
TODAY = DAYS[-1]


@pytest.fixture(autouse=True)
def setup_popularity(db):
    PopularityStockDaily.__table__.create(db.get_bind())
    PopularityArchive.__table__.create(db.get_bind())
    _write_cache(db, DAYS)


def upstream_rows():
    return [{
        "SECURITY_CODE": f"{rank:06d}",
        "SECURITY_SHORT_NAME": f"股票{rank}",
        "MARKET_SHORT_NAME": "SZ",
        f"GUBA_TOP_REAL_TIME{{{TODAY}}}": str(rank),
        f"CHG{{{TODAY}}}": "2.0",
        f"TRADING_VOLUMES{{{TODAY}}}": "1.2亿",
        f"TURNOVER_RATE{{{TODAY}}}": "0",
        "CHG": "99.0",
        "INDUSTRY": "电网设备",
        "STYLE_CONCEPT": "【机器人概念】",
    } for rank in range(200, 0, -1)]


def test_sync_reuses_real_dated_ranks_and_local_sector_assignment(db, monkeypatch):
    industry = Sector(code="BK0001", name="电网设备", is_watched=True)
    concept = Sector(code="BK0002", name="机器人概念", is_watched=True)
    db.add_all([industry, concept])
    db.flush()
    db.add(Stock(code="000001", name="股票1", primary_sector_id=industry.id))
    db.commit()
    calls = []

    def search(keyword, **params):
        calls.append((keyword, params))
        return upstream_rows(), 200

    monkeypatch.setattr(service.prompt_api, "search_all", search)
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    assert service.sync_popularity_on(db, TODAY, market_now=closed) == 200
    assert service.sync_popularity_on(db, TODAY) == 0
    assert len(calls) == 1
    first, second = db.query(PopularityStockDaily).order_by(PopularityStockDaily.rank).limit(2).all()
    assert (first.rank, first.pct_change, first.amount, first.turnover_rate) == (1, 2.0, 120_000_000, 0)
    assert first.sector_code == industry.code and second.sector_code == concept.code


def test_wrong_date_or_incomplete_ranks_are_not_archived(db, monkeypatch):
    rows = upstream_rows()
    monkeypatch.setattr(service.prompt_api, "search_all", lambda *a, **kw: (rows, 200))
    with pytest.raises(service.prompt_api.PromptError):
        service.sync_popularity_on(db, DAYS[-2])
    rows[0][f"GUBA_TOP_REAL_TIME{{{TODAY}}}"] = "199"
    with pytest.raises(service.prompt_api.PromptError):
        service.sync_popularity_on(db, TODAY)
    assert db.query(PopularityStockDaily).count() == 0


def add_stock(db, day, code, rank, pct=2.0, amount=10.0):
    db.add(PopularityStockDaily(date=day, stock_code=code, stock_name=code, rank=rank,
                                sector_code="BK0001", sector_name="机器人概念",
                                amount=amount, pct_change=pct))


def complete(db, day, *, offset=1000):
    used = {row[0] for row in db.query(PopularityStockDaily.rank).filter_by(date=day)}
    for rank in set(range(1, 201)) - used:
        code = f"{offset + rank:06d}"
        db.add(PopularityStockDaily(date=day, stock_code=code, stock_name=code, rank=rank))


def test_rank_feedback_and_sector_effect_use_the_correct_sessions(db):
    add_stock(db, TODAY, "000001", 1)
    add_stock(db, TODAY, "000002", 200, pct=-1.0)
    add_stock(db, TODAY, "000003", 10, pct=None, amount=None)
    add_stock(db, DAYS[-2], "000001", 11)
    for day in DAYS[1:-2]:
        add_stock(db, day, "000001", 3)
    add_stock(db, DAYS[0], "000002", 3)
    for day in DAYS[1:]:
        complete(db, day)
    db.add(SectorIndexDaily(sector_code="BK0001", date=DAYS[-2], pct_change=8.0))
    db.commit()

    data = service.get_popularity_overview(db, as_of=TODAY)
    first, third, second = [s for s in data["stocks"] if s["code"] in {"000001", "000002", "000003"}]
    assert data["history_days"] == 5
    assert (first["rank_change"], first["is_new"], first["appearances_5d"]) == (10, False, 5)
    assert (second["rank_change"], second["is_new"], second["appearances_5d"]) == (None, True, 1)
    assert third["pct_change"] is None
    group = data["sector_groups"][0]
    assert group["popularity"] == 200 + 191 + 1 and group["top50_count"] == 2
    assert group["sector_pct"] is None
    assert (group["avg_pct_change"], group["up_count"], group["flat_count"], group["down_count"]) == (0.5, 1, 0, 1)
    db.add(SectorIndexDaily(sector_code="BK0001", date=TODAY, pct_change=0.0))
    db.commit()
    assert service.get_popularity_overview(db, as_of=TODAY)["sector_groups"][0]["sector_pct"] == 0.0


def test_missing_previous_archive_keeps_history_unknown(db):
    add_stock(db, TODAY, "000001", 3)
    add_stock(db, DAYS[-3], "000001", 5)
    complete(db, TODAY)
    complete(db, DAYS[-3])
    db.commit()
    data = service.get_popularity_overview(db, as_of=TODAY)
    stock = next(s for s in data["stocks"] if s["code"] == "000001")
    assert data["history_days"] == 2
    assert stock["rank_change"] is None and stock["is_new"] is None and stock["appearances_5d"] is None
    assert service.get_popularity_stock(db, "000001")["rank"] == 3


def test_undated_quotes_require_confirmed_latest_close(db, monkeypatch):
    rows = upstream_rows()
    for row in rows:
        row["TRADING_VOLUMES"] = row.pop(f"TRADING_VOLUMES{{{TODAY}}}")
        row["TURNOVER_RATE"] = row.pop(f"TURNOVER_RATE{{{TODAY}}}")
        row["CHG"] = row.pop(f"CHG{{{TODAY}}}")
    monkeypatch.setattr(service.prompt_api, "search_all", lambda *a, **kw: (rows, 200))
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    for now in (None, closed.replace(hour=14), closed + timedelta(days=1)):
        assert service.fetch_popularity_on(TODAY, market_now=now)[0]["pct_change"] is None
    assert service.sync_popularity_on(db, TODAY, market_now=closed) == 200
    assert service.quote_coverage(db, TODAY) == {"total": 200, "amount": 200, "pct_change": 200, "turnover_rate": 200}


def test_repair_only_missing_fields_preserves_rank_and_retries_only_missing_codes(db, monkeypatch):
    stock = Stock(code="000001", name="甲")
    db.add(stock)
    db.flush()
    db.add(StockDailySnapshot(stock_id=stock.id, date=TODAY, is_settled=True,
                              pct_change=-1, amount=50, turnover_rate=0))
    add_stock(db, TODAY, "000001", 2, pct=3, amount=None)
    add_stock(db, TODAY, "000002", 1, pct=None, amount=None)
    db.commit()
    calls = []

    def fetch(keyword, **kwargs):
        calls.append(keyword)
        return [{"SECURITY_CODE": "000002", "CHG": "7", "TRADING_VOLUMES": "2亿", "TURNOVER_RATE": "5"}], 1

    monkeypatch.setattr(service.prompt_api, "search_all", fetch)
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    assert service.repair_popularity_quotes(db, TODAY, market_now=closed) == 2
    assert service.repair_popularity_quotes(db, TODAY, market_now=closed) == 0
    assert len(calls) == 1 and "000002" in calls[0] and "000001" not in calls[0]
    first, second = db.query(PopularityStockDaily).order_by(PopularityStockDaily.rank).all()
    assert (first.stock_code, first.rank, first.pct_change, first.amount) == ("000002", 1, 7, 2e8)
    assert (second.stock_code, second.rank, second.pct_change, second.amount, second.turnover_rate) == (
        "000001", 2, 3, 50, 0)


def test_fixed_yesterday_sample_uses_exit_quotes_and_never_future_data(db):
    yesterday = DAYS[-2]
    add_stock(db, yesterday, "000001", 1)
    add_stock(db, TODAY, "000002", 1, pct=-3.0)
    complete(db, yesterday)
    complete(db, TODAY, offset=2000)
    db.add_all([
        StockDayFact(trade_date=TODAY, stock_code="000001", settled=True, pct_change=6, amount=1.5),
        StockDayFact(trade_date=TODAY, stock_code="000002", settled=True, amount=2),
        StockDayFact(trade_date=TODAY, stock_code="001002", settled=False, pct_change=98),
        StockDayFact(trade_date=TODAY + timedelta(days=1), stock_code="001003", settled=True, pct_change=99),
    ])
    db.commit()
    data = service.get_popularity_overview(db, as_of=TODAY)
    assert data["effects"]["previous"] == {
        "total": 200, "valid": 1, "suspended": 0, "up": 1, "down": 0, "flat": 0,
        "avg": 6, "median": 6, "up_pct": 100,
    }
    assert data["effects"]["top20"]["avg"] == -3 and data["new_count"] == 200
    assert data["exit_count"] == 200 and data["total_amount"] == 2e8


def test_incomplete_today_preserves_old_data_until_full_repair(db, monkeypatch):
    complete(db, DAYS[-2])
    add_stock(db, TODAY, "000500", 1)
    db.commit()
    data = service.get_popularity_overview(db, as_of=TODAY)
    assert data["date"] == DAYS[-2].isoformat() and data["target_date"] == TODAY.isoformat()
    monkeypatch.setattr(service.prompt_api, "search_all", lambda *a, **kw: (upstream_rows()[:-1], 200))
    with pytest.raises(service.prompt_api.PromptError):
        service.sync_popularity_on(db, TODAY)
    assert db.query(PopularityStockDaily).filter_by(date=TODAY).one().stock_code == "000500"
    monkeypatch.setattr(service.prompt_api, "search_all", lambda *a, **kw: (upstream_rows(), 200))
    assert service.sync_popularity_on(db, TODAY) == 200
    assert service.has_complete_archive(db, TODAY)
    assert db.get(PopularityArchive, TODAY).close_confirmed is False
    assert all(r.sector_code is None for r in db.query(PopularityStockDaily).filter_by(date=TODAY))


def test_archive_target_respects_close_weekend_and_audit_counts_partial(db):
    from app.services.data_audit_service import run_check

    thursday = datetime(2026, 12, 24, 15, 20, tzinfo=service.SH_TZ)
    complete(db, DAYS[-2])
    add_stock(db, TODAY, "000001", 1)
    db.commit()
    assert service.target_archive_day(db, thursday) == DAYS[-2]
    assert service.target_archive_day(db, thursday + timedelta(minutes=20)) == TODAY
    assert service.target_archive_day(db, thursday + timedelta(days=2)) == TODAY
    check = run_check(db, "popularity", now=thursday + timedelta(minutes=20))
    assert check["status"] == "gap" and check["missing_dates"] == [TODAY.isoformat()]


def test_summary_export_keeps_missing_date_blank(db, tmp_path):
    import csv
    from export_tradeflux_market_recap import export_popularity_summary

    complete(db, DAYS[-2])
    add_stock(db, TODAY, "000001", 1)
    db.commit()
    path = tmp_path / "popularity_summary_daily.csv"
    assert export_popularity_summary(db, [DAYS[-2], TODAY], path)["rows"] == 8
    with path.open() as f:
        summary = list(csv.DictReader(f))
    assert summary[0]["status"] == "ok" and summary[0]["total"] == "200"
    assert summary[4]["status"] == "missing_archive" and summary[4]["total"] == ""


def test_summary_endpoint_rejects_using_old_archive_as_target(db):
    from app.routers.popularity import popularity_summary

    complete(db, DAYS[-2])
    db.commit()
    assert popularity_summary(TODAY, db)["date"] is None
    assert popularity_summary(DAYS[-2], db)["effects"]["top200"]["total"] == 200


def test_archive_uses_two_pages_and_never_persists_failed_second_page(db, monkeypatch):
    rows = upstream_rows()
    calls = []
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    fail = True

    def search(keyword, *, page_no, **kwargs):
        calls.append(page_no)
        if fail and page_no == 2:
            raise service.prompt_api.PromptError("模拟第 2 页失败")
        return {"total": 200, "dataList": rows[(page_no - 1) * 100:page_no * 100]}

    monkeypatch.setattr(service.prompt_api, "search", search)
    with pytest.raises(service.prompt_api.PromptError, match="尚未收盘"):
        service.sync_popularity_on(db, TODAY, market_now=closed.replace(hour=14))
    assert calls == []
    with pytest.raises(service.prompt_api.PromptError, match="第 2 页失败"):
        service.sync_popularity_on(db, TODAY, market_now=closed)
    assert not service.has_complete_archive(db, TODAY)
    assert db.get(PopularityArchive, TODAY) is None
    fail = False
    assert service.sync_popularity_on(db, TODAY, market_now=closed) == 200
    assert service.sync_popularity_on(db, TODAY, market_now=closed) == 0
    assert calls == [1, 2, 1, 2]
