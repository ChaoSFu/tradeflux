from datetime import date, datetime, timedelta

import pytest

from app.models.market_index import IndexDailySnapshot, SectorIndexDaily
from app.models.popularity import (
    PopularityArchive, PopularityQuoteDaily, PopularityRequestDaily, PopularityStockDaily, PopularityStockSectorDaily,
)
from app.models.market_effect import CohortOutcomeQuote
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
    PopularityStockSectorDaily.__table__.create(db.get_bind())
    PopularityQuoteDaily.__table__.create(db.get_bind())
    PopularityRequestDaily.__table__.create(db.get_bind())
    CohortOutcomeQuote.__table__.create(db.get_bind(), checkfirst=True)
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
    concept = Sector(code="BK0002", name="机器人概念", sector_type="concept", is_watched=True)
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


def test_missing_previous_archive_keeps_history_unknown(db, monkeypatch):
    add_stock(db, TODAY, "000001", 3)
    add_stock(db, DAYS[-3], "000001", 5)
    complete(db, TODAY)
    complete(db, DAYS[-3])
    db.commit()
    data = service.get_popularity_overview(db, as_of=TODAY)
    stock = next(s for s in data["stocks"] if s["code"] == "000001")
    assert data["history_days"] == 2
    assert stock["rank_change"] is None and stock["is_new"] is None and stock["appearances_5d"] is None
    monkeypatch.setattr(service, "archive_date_state", lambda db, now=None: {
        "target": TODAY, "cutoff": TODAY, "calendar_behind": False})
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


def test_live_reuses_same_response_and_daily_update_data_without_more_requests(db, monkeypatch):
    import httpx
    from app.services.eastmoney_fetcher import _parse_core_recall_item
    from app.services import limit_up_detail_service as recall

    items = upstream_rows()
    by_rank = {int(row[f"GUBA_TOP_REAL_TIME{{{TODAY}}}"]): row for row in items}
    for rank in (1, 2, 3, 4, 5):
        for key in ("CHG", "TRADING_VOLUMES", "TURNOVER_RATE"):
            by_rank[rank].pop(f"{key}{{{TODAY}}}")
            by_rank[rank].pop(key, None)
    by_rank[1].update(CHG="0", TRADING_VOLUMES="3亿", TURNOVER_RATE="1.3")
    by_rank[2].update({"CHG": "9", f"CHG{{{DAYS[-2]}}}": "8", "TURNOVER_RATE": "9"})
    by_rank[3].update({"CHG": "12", f"CHG{{{TODAY}}}": "—"})
    parsed = _parse_core_recall_item({
        "SECURITY_CODE": "000004", "CHG": "8.6", "TURNOVER_RATE": "0",
        f"INTERVAL_CHG{{2026-11-01|{TODAY}|10|天}}": "12",
        f"INTERVAL_CHG{{2026-10-25|{DAYS[-2]}|20|天}}": "77",
        f"DURATION_LIMIT_UP{{2026-11-01|{TODAY}|10|天}}": "2",
        f"TRADING_VOLUMES{{{TODAY}}}": "2亿",
    })
    recalled = {}
    monkeypatch.setattr(recall, "fetch_core_recall_details", lambda: {"000004": parsed})
    assert recall.sync_core_recall_ex(db, TODAY, popularity_rows=recalled) == (1, None)
    assert recalled["000004"]["metrics"] == {"pct_change_10d": 12, "limit_up_days_10d": 2}

    calls = []

    def post(url, *, json, **kwargs):
        assert json["pageSize"] == 100
        page = json["pageNo"]
        calls.append(page)
        return httpx.Response(200, request=httpx.Request("POST", url), json={"data": {"result": {
            "total": 200, "dataList": items[(page - 1) * 100:page * 100]}}})

    monkeypatch.setattr(service.prompt_api.httpx, "post", post)
    now = datetime(2026, 12, 24, 11, tzinfo=service.SH_TZ)
    coverage = {}
    assert service.sync_live_popularity(
        db, TODAY, market_now=now, market_verified=True, coverage=coverage,
        quote_rows={"000003": {"data_date": TODAY, "pct_change": -3, "amount": 25},
                    "000005": {"data_date": DAYS[-2], "pct_change": 90}},
        recall_rows=recalled,
    ) == (200, None)
    assert calls == [1, 2]
    assert coverage["pct_change"] == 196 and coverage["reused_quotes"] == 2
    rows = service.get_dated_popularity(db, now=now)["stocks"]
    assert rows[0]["pct_change"] == 0 and rows[0]["amount"] == 3e8
    assert rows[1]["pct_change"] is None and rows[1]["turnover_rate"] is None
    assert rows[2]["pct_change"] == -3 and rows[2]["quote_sources"]["pct_change"] == "daily_update_quote"
    assert rows[3]["pct_change"] is None  # mixed response dates: don't trust undated CHG
    assert rows[3]["amount"] == 2e8 and rows[3]["quote_sources"]["amount"] == "core_recall"
    assert rows[3]["metrics"]["pct_change_10d"] == 12 and rows[3]["metrics"]["pct_change_20d"] is None
    assert rows[3]["metrics"]["limit_up_days_10d"] == 2 and rows[3]["metric_sources"]["pct_change_10d"] == "core_recall"
    assert rows[4]["pct_change"] is None
    assert service.get_popularity_overview(db, as_of=TODAY, allow_stale=False)["date"] is None
    assert calls == [1, 2]


def test_undated_live_fields_need_verified_intraday_clock_and_dated_rank(monkeypatch):
    items = upstream_rows()
    rank_one = items[-1]
    rank_one["CHG"] = rank_one.pop(f"CHG{{{TODAY}}}")
    monkeypatch.setattr(service.prompt_api, "search_all", lambda *a, **kw: (items, 200))
    now = datetime(2026, 12, 24, 11, tzinfo=service.SH_TZ)
    assert service.fetch_popularity_on(TODAY, live=True)[0]["pct_change"] is None
    assert service.fetch_popularity_on(TODAY, live=True, market_now=now - timedelta(days=1))[0]["pct_change"] is None
    assert service.fetch_popularity_on(TODAY, live=True, market_now=now)[0]["pct_change"] == 2
    rank_one[f"GUBA_TOP_REAL_TIME{{{DAYS[-2]}}}"] = rank_one.pop(f"GUBA_TOP_REAL_TIME{{{TODAY}}}")
    with pytest.raises(service.prompt_api.PromptError):
        service.fetch_popularity_on(TODAY, live=True, market_now=now)


def test_repair_only_missing_fields_preserves_rank_and_retries_only_missing_codes(db, monkeypatch):
    stock = Stock(code="000001", name="甲")
    db.add(stock)
    db.flush()
    db.add(StockDailySnapshot(stock_id=stock.id, date=TODAY, is_settled=True,
                              pct_change=-1, amount=50, turnover_rate=0))
    add_stock(db, TODAY, "000001", 2, pct=3, amount=None)
    add_stock(db, TODAY, "000002", 1, pct=None, amount=None)
    complete(db, TODAY)
    db.flush()
    for row in db.query(PopularityStockDaily).filter(PopularityStockDaily.rank > 2):
        row.pct_change, row.amount, row.turnover_rate = 1, 100, 1
    db.commit()
    calls = []

    def fetch(keyword, **kwargs):
        calls.append(keyword)
        return [{"SECURITY_CODE": "000002", "CHG": "7", "TRADING_VOLUMES": "2亿", "TURNOVER_RATE": "5"}], 1

    monkeypatch.setattr(service.prompt_api, "search_all", fetch)
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    assert service.repair_popularity_quotes(db, TODAY, market_now=closed) == 1
    assert service.repair_popularity_quotes(db, TODAY, market_now=closed) == 0
    assert len(calls) == 1 and "000002" in calls[0] and "000001" not in calls[0]
    first, second = service.get_popularity_overview(db, as_of=TODAY)["stocks"][:2]
    assert (first["code"], first["rank"], first["pct_change"], first["amount"]) == ("000002", 1, 7, 2e8)
    assert (second["code"], second["rank"], second["pct_change"], second["amount"], second["turnover_rate"]) == (
        "000001", 2, -1, 50, 0)
    assert db.query(PopularityStockDaily).filter_by(stock_code="000002").one().pct_change is None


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
        "missing": 199, "loss_over_5_pct": 0,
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
    assert service.target_archive_day(db, thursday + timedelta(days=2)) is None
    assert service.archive_date_state(db, thursday + timedelta(days=2))["calendar_behind"]
    _write_cache(db, DAYS + [date(2026, 12, 25)])
    assert service.target_archive_day(db, thursday + timedelta(days=2)) == date(2026, 12, 25)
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
    assert summary[0]["status"] == "no_valid_quotes" and summary[0]["total"] == "200"
    assert summary[4]["status"] == "missing_archive" and summary[4]["total"] == ""


def test_concepts_and_combined_single_batch_with_missing_today(db, monkeypatch):
    from app.services.pool_config_service import normalize_popularity_prompt, POPULARITY_DEFAULT

    db.add(Sector(code="BK0002", name="机器人概念", sector_type="concept", is_watched=True))
    complete(db, DAYS[-2])
    db.commit()
    calls = []

    def search(keyword, **kw):
        calls.append((keyword, kw))
        if "人气排名前200" in keyword:
            rows = upstream_rows()
            rows[-1]["STYLE_CONCEPT"] = "【机器人概念】【未收录题材】"
            return rows, 200
        assert "001001" in keyword and kw["max_pages"] == 1
        return [{"SECURITY_CODE": "001001", f"CHG{{{TODAY}}}": "-8"}], 1

    monkeypatch.setattr(service.prompt_api, "search_all", search)
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    assert service.repair_popularity_quotes(db, TODAY, market_now=closed, max_requests=9) == 1
    feedback = service.get_popularity_overview(db, as_of=TODAY, allow_stale=False)
    assert feedback["date"] is None and feedback["target_feedback"]["effect"]["loss_over_5_pct"] == 100
    assert service.sync_popularity_on(db, TODAY, market_now=closed) == 200
    data = service.get_popularity_overview(db, as_of=TODAY)
    groups = data["sector_views"]["concept"]["groups"]
    assert data["effects"]["top200"]["total"] == 200 and sum(g["count"] for g in groups) == 201
    unknown = next(g for g in groups if g["name"] == "未收录题材")
    assert unknown["index_code"] is None and unknown["migration"]["status"] == "unavailable" and not unknown["core_labels"]
    assert len(calls) == 2
    assert normalize_popularity_prompt(POPULARITY_DEFAULT.replace("；所属行业", "")).endswith("所属概念")
    with pytest.raises(ValueError):
        normalize_popularity_prompt(POPULARITY_DEFAULT + "；非ST")


def test_today_and_yesterday_share_one_batch_and_reuse_identical_repair(db, monkeypatch):
    add_stock(db, DAYS[-2], "000001", 1, pct=None)
    add_stock(db, TODAY, "000002", 1, pct=None, amount=None)
    complete(db, DAYS[-2])
    complete(db, TODAY, offset=2000)
    db.flush()
    for row in db.query(PopularityStockDaily).filter(
        PopularityStockDaily.date == TODAY, PopularityStockDaily.rank > 1
    ):
        row.pct_change, row.amount, row.turnover_rate = 1, 1e8, 1
    db.add_all([StockDayFact(trade_date=TODAY, stock_code=f"{1000 + i:06d}", settled=True, pct_change=1)
                for i in range(2, 201)])
    db.commit()
    calls = []

    def search(keyword, **params):
        calls.append(keyword)
        assert params["max_pages"] == 1 and "000001或000002" in keyword
        return [{"SECURITY_CODE": code, "CHG": chg, "TRADING_VOLUMES": "1亿", "TURNOVER_RATE": "0"}
                for code, chg in [("000001", "-7"), ("000002", "3")]], 2

    monkeypatch.setattr(service.prompt_api, "search_all", search)
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    assert service.repair_popularity_quotes(db, TODAY, market_now=closed, max_requests=0) == 0
    assert service.repair_popularity_quotes(db, TODAY, market_now=closed) == 2
    assert service.repair_popularity_quotes(db, TODAY, market_now=closed) == 0 and len(calls) == 1
    data = service.get_popularity_overview(db, as_of=TODAY)
    assert data["target_feedback"]["effect"]["valid"] == 200
    assert data["target_feedback"]["effect"]["loss_over_5_pct"] == 0.5
    assert data["stocks"][0]["quote_sources"]["pct_change"] == "popularity_quote"


def test_pool_prompt_config_saves_valid_template_without_request(db, monkeypatch):
    from fastapi import HTTPException
    from app.routers.admin import PoolPromptUpdate, update_pool_prompts
    from app.services.pool_config_service import POPULARITY_DEFAULT

    seen = []

    def search(keyword, **kwargs):
        seen.append(keyword)
        return upstream_rows(), 200

    monkeypatch.setattr(service.prompt_api, "search_all", search)
    with pytest.raises(HTTPException) as err:
        update_pool_prompts(PoolPromptUpdate(popularity_pool_keyword="人气前100"), db, "admin")
    assert err.value.status_code == 422
    template = POPULARITY_DEFAULT.replace("；所属行业", "")
    saved = update_pool_prompts(PoolPromptUpdate(popularity_pool_keyword=template), db, "admin")
    assert saved["is_popularity_custom"] and not seen
    service.sync_popularity_on(db, TODAY)
    assert seen[0].startswith("2026年12月24日人气排名前200") and "所属行业" not in seen[0]
    saved = update_pool_prompts(PoolPromptUpdate(popularity_pool_keyword=""), db, "admin")
    assert not saved["is_popularity_custom"] and len(seen) == 1


def test_migration_does_not_treat_changed_membership_as_exit(db):
    yesterday = DAYS[-2]
    complete(db, yesterday)
    complete(db, TODAY, offset=1000)
    db.flush()
    for row in db.query(PopularityStockDaily).filter(PopularityStockDaily.date.in_([yesterday, TODAY])):
        group = "BK0002" if row.date == TODAY and row.rank == 1 else "BK0001"
        db.add(PopularityStockSectorDaily(trade_date=row.date, stock_code=row.stock_code, membership_key=group,
                                         sector_code=group, sector_name=group, sector_type="concept",
                                         is_primary=False, is_watched=True, source="ranking",
                                         captured_at=datetime(2026, 12, 24)))
    db.commit()
    data = service.get_popularity_overview(db, as_of=TODAY)
    g = next(g for g in data["sector_views"]["concept"]["groups"] if g["code"] == "BK0001")
    assert g["count"] == 199 and g["migration"]["status"] == "confirmed"
    assert g["migration"]["membership_removed"] == 1 and g["migration"]["exited"] == 0
    assert [point["count"] for point in g["trend"][-2:]] == [200, 199]


def test_repair_honors_shared_cooldown_and_task_budget(db, monkeypatch, tmp_path):
    from datetime import timezone

    api = service.prompt_api
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    complete(db, DAYS[-2])
    db.commit()
    monkeypatch.setattr(api, "LOCK_PATH", str(tmp_path / "prompt.lock"))
    monkeypatch.setattr(api, "_local_cooldown", datetime.now(timezone.utc).timestamp() + 1800)
    monkeypatch.setattr(api.httpx, "post", lambda *a, **kw: pytest.fail("不允许发外部请求"))
    api.start_task("人气补数", limit=1)
    try:
        with pytest.raises(api.PromptUnavailable, match="冷却"):
            service.repair_popularity_quotes(db, TODAY, market_now=closed)
        assert api.task_left() == 1
    finally:
        api.finish_task()
    api.start_task("人气补数", limit=0)
    try:
        with pytest.raises(api.PromptBudgetExceeded, match="预算不足"):
            service.repair_popularity_quotes(db, TODAY, market_now=closed)
    finally:
        api.finish_task()


def test_stock_rank_history_distinguishes_unranked_and_missing_archive(db, monkeypatch):
    add_stock(db, DAYS[-3], "000001", 10)
    complete(db, DAYS[-3])
    complete(db, DAYS[-2])
    add_stock(db, TODAY, "000001", 1)  # 部分榜单，不能当为已上榜或未上榜
    db.commit()
    monkeypatch.setattr(service, "archive_date_state", lambda db, now=None: {
        "target": TODAY, "cutoff": TODAY, "calendar_behind": False})
    data = service.get_popularity_stock(db, "000001")
    assert data["date"] == DAYS[-3] and data["rank"] == 10
    assert [p["status"] for p in data["trend"][-3:]] == ["ranked", "unranked", "missing"]
    assert data["windows"][20]["appearances"] == 1 and data["windows"][20]["covered"] == 2


def test_summary_endpoint_rejects_using_old_archive_as_target(db):
    from app.routers.popularity import popularity_summary

    complete(db, DAYS[-2])
    db.commit()
    assert popularity_summary(TODAY, db)["date"] is None
    assert popularity_summary(DAYS[-2], db)["effects"]["top200"]["total"] == 200


def test_archive_uses_two_pages_and_never_persists_failed_second_page(db, monkeypatch):
    import httpx
    rows = upstream_rows()
    calls = []
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    fail = True

    def post(url, *, json, **kwargs):
        page_no = json["pageNo"]
        calls.append(page_no)
        request = httpx.Request("POST", url)
        if fail and page_no == 2:
            return httpx.Response(502, request=request)
        return httpx.Response(200, request=request, json={"data": {"result": {
            "total": 200, "dataList": rows[(page_no - 1) * 100:page_no * 100]}}})

    monkeypatch.setattr(service.prompt_api.httpx, "post", post)
    with pytest.raises(service.prompt_api.PromptError, match="尚未收盘"):
        service.sync_popularity_on(db, TODAY, market_now=closed.replace(hour=14))
    assert calls == []
    with pytest.raises(service.prompt_api.PromptError, match="第 2 页失败"):
        service.sync_popularity_on(db, TODAY, market_now=closed)
    assert not service.has_complete_archive(db, TODAY)
    assert db.get(PopularityArchive, TODAY) is None
    # 同自然日已实发两页；不立刻重打。次日才允许一次新的两页查询。
    with pytest.raises(service.prompt_api.PromptBudgetExceeded, match="分页额度"):
        service.sync_popularity_on(db, TODAY, market_now=closed)
    from app.services import popularity_requests
    real_datetime = datetime

    class NextDay(datetime):
        @classmethod
        def now(cls, tz=None):
            return real_datetime.now(tz) + timedelta(days=1)

    monkeypatch.setattr(popularity_requests, "datetime", NextDay)
    fail = False
    assert service.sync_popularity_on(db, TODAY, market_now=closed) == 200
    assert service.sync_popularity_on(db, TODAY, market_now=closed) == 0
    assert calls == [1, 2, 1, 2]


def test_dated_overview_uses_live_top200_only_for_today_and_keeps_archives_separate(db, monkeypatch):
    import httpx
    from app.services import popularity_requests as ledger

    clock = datetime(2026, 12, 24, 10, tzinfo=service.SH_TZ)

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.astimezone(tz) if tz else clock.replace(tzinfo=None)

    monkeypatch.setattr(ledger, "datetime", FrozenClock)
    monkeypatch.setattr(service, "datetime", FrozenClock)
    complete(db, DAYS[-2])
    db.add(Sector(code="BK0001", name="机器人概念", sector_type="concept", is_watched=True))
    db.commit()
    rows, calls = upstream_rows(), []
    fail = False

    def post(url, *, json, **kwargs):
        page = json["pageNo"]
        calls.append(page)
        req = httpx.Request("POST", url)
        if fail and page == 2:
            return httpx.Response(502, request=req)
        return httpx.Response(200, request=req, json={"data": {"result": {
            "total": 200, "dataList": rows[(page - 1) * 100:page * 100]}}})

    monkeypatch.setattr(service.prompt_api.httpx, "post", post)
    pre = service.get_dated_popularity(db, now=clock.replace(hour=9, minute=24))
    assert pre["date"] == DAYS[-2].isoformat()
    pending = service.get_dated_popularity(db, now=clock)
    assert pending["date"] is None and pending["latest_date"] == TODAY
    assert pending["available_dates"][:2] == [TODAY, DAYS[-2]]
    assert calls == []

    assert service.sync_live_popularity(db, TODAY, market_now=clock) == (200, None)
    assert calls == [1, 2] and ledger.request_status(db, TODAY, "rank")["calls"] == 0
    assert not service.has_complete_archive(db, TODAY)
    assert service.get_popularity_overview(db, as_of=TODAY, allow_stale=False)["date"] is None
    overview = service.get_dated_popularity(db, now=clock)
    assert overview["date"] == TODAY.isoformat() and overview["dataset"] == "intraday"
    assert overview["stocks"][0]["pct_change"] == 2 and overview["stocks"][0]["quote_sources"]["pct_change"] == "live_ranking"
    assert overview["captured_at"] == clock and overview["live_requests"] == 2
    assert overview["sector_views"]["concept"]["classified"] == 200
    assert service.get_dated_popularity(db, DAYS[-2], now=clock)["dataset"] == "archive"
    assert service.get_dated_popularity(db, DAYS[-3], now=clock)["date"] is None
    assert service.sync_live_popularity(db, TODAY, market_now=clock)[0] == 0  # repeat click <5 min
    assert calls == [1, 2]

    clock += timedelta(minutes=5)
    fail = True
    rows[-1][f"CHG{{{TODAY}}}"] = "12"
    with pytest.raises(service.prompt_api.PromptError, match="第 2 页失败"):
        service.sync_live_popularity(db, TODAY, market_now=clock)
    assert calls == [1, 2, 1, 2]
    overview = service.get_dated_popularity(db, now=clock)
    assert overview["dataset"] == "intraday" and overview["live_status"] == "failed"
    assert overview["stocks"][0]["pct_change"] == 2
    assert ledger.request_status(db, TODAY, "live")["calls"] == 4

    clock = clock.replace(hour=15, minute=15)
    assert service.get_dated_popularity(db, now=clock)["waiting_close"]
    fail = False
    assert service.sync_popularity_on(db, TODAY, market_now=clock) == 200
    assert service.get_dated_popularity(db, now=clock)["dataset"] == "archive"
    assert calls == [1, 2, 1, 2, 1, 2]
    assert ledger.request_status(db, TODAY, "rank")["calls"] == 2
    assert service.get_dated_popularity(db, now=clock + timedelta(days=1, hours=2))["latest_date"] == TODAY


def test_live_quota_blocks_before_sending_if_two_pages_cannot_fit(db, monkeypatch):
    from app.services import popularity_requests as ledger

    now = datetime.now(service.SH_TZ)
    day = now.date()
    db.add(PopularityRequestDaily(trade_date=day, kind="live", calls=7, window_calls=7,
                                  last_sent_at=now - timedelta(minutes=10), status="failed"))
    db.commit()
    monkeypatch.setattr(service.prompt_api.httpx, "post", lambda *a, **kw: pytest.fail("not enough quota"))
    assert service.sync_live_popularity(db, day, market_now=now.replace(hour=10))[0] == 0
    assert ledger.request_status(db, day, "rank")["remaining"] == 2


@pytest.mark.parametrize("fails", [False, True])
def test_quote_budget_survives_rerun_and_never_touches_shared_facts(db, monkeypatch, fails):
    import httpx
    from app.services.popularity_requests import request_status

    complete(db, DAYS[-2])
    db.add(StockDayFact(trade_date=TODAY, stock_code="001001", settled=False, price=500, pct_change=90))
    db.commit()
    calls = []

    def post(url, *, json, **kwargs):
        calls.append(json)
        return httpx.Response(502 if fails else 200, request=httpx.Request("POST", url), json={"data": {"result": {
            "total": 1, "dataList": [{"SECURITY_CODE": "001001", f"CHG{{{TODAY}}}": "-8"}]}}})

    api = service.prompt_api
    monkeypatch.setattr(api.httpx, "post", post)
    closed = datetime(2026, 12, 24, 16, tzinfo=service.SH_TZ)
    if fails:
        with pytest.raises(api.PromptError):
            service.repair_popularity_quotes(db, TODAY, market_now=closed)
    else:
        assert service.repair_popularity_quotes(db, TODAY, market_now=closed) == 1
    from sqlalchemy.orm import Session
    with Session(bind=db.get_bind()) as rerun:
        assert service.repair_popularity_quotes(rerun, TODAY, market_now=closed) == 0
        status = request_status(rerun, TODAY, "quotes")
        assert status["calls"] == 1 and status["status"] == ("failed" if fails else "success")
    assert len(calls) == 1
    assert db.query(StockDayFact).count() == 1
    fact = db.query(StockDayFact).one()
    assert not fact.settled and fact.price == 500 and fact.pct_change == 90
    assert db.query(PopularityQuoteDaily).count() == int(not fails)


def test_confirmed_and_partial_sector_changes_do_not_infer_membership(db):
    yesterday = DAYS[-2]
    complete(db, yesterday)
    complete(db, TODAY, offset=1000)
    db.flush()
    for row in db.query(PopularityStockDaily):
        row.sector_code = ("BK0001" if row.date == yesterday else "BK0002") if row.rank == 1 else "BK0003"
        row.sector_name = row.sector_code
    db.commit()
    view = service.get_popularity_overview(db, as_of=TODAY)["sector_views"]["primary"]
    emerging = next(g for g in view["groups"] if g["code"] == "BK0002")
    assert emerging["migration"]["lifecycle"] == "emerging" and not emerging["migration"]["entered"]
    assert emerging["migration"]["membership_added"] == 1
    assert view["departed"][0]["migration"]["lifecycle"] == "gone"
    assert view["departed"][0]["migration"]["membership_removed"] == 1
    unknown = db.query(PopularityStockDaily).filter_by(date=TODAY, rank=2).one()
    unknown.sector_code = unknown.sector_name = None
    db.commit()
    view = service.get_popularity_overview(db, as_of=TODAY)["sector_views"]["primary"]
    assert view["classified"] == 199 and not view["departed"]
    assert next(g for g in view["groups"] if g["code"] == "BK0003")["migration"]["status"] == "partial"
    assert next(g for g in view["groups"] if g["code"] == "BK0003")["migration"]["membership_unknown"] == 1


def test_export_effective_quotes_mirror_overview_without_network(db, tmp_path, monkeypatch):
    import csv
    from export_tradeflux_market_recap import export_popularity_details
    from app.services.popularity_quotes import store_missing_quotes

    add_stock(db, TODAY, "000001", 1, pct=None, amount=None)
    complete(db, TODAY)
    db.commit()
    store_missing_quotes(db, TODAY, {"000001": {"pct_change": 3.25, "amount": 2e8}})
    monkeypatch.setattr(service.prompt_api.httpx, "post", lambda *a, **kw: pytest.fail("导出不允许联网"))
    overview = service.get_popularity_overview(db, as_of=TODAY)
    assert len(list(export_popularity_details(db, [TODAY], tmp_path, {TODAY: overview}))) == 3
    with (tmp_path / "popularity_effective_stocks.csv").open() as f:
        row = next(csv.DictReader(f))
    assert float(row["pct_change"]) == overview["stocks"][0]["pct_change"] == 3.25
    assert row["pct_change_source"] == "popularity_quote" and row["status"] == "partial"


def test_backfill_check_is_read_only(db, monkeypatch, capsys):
    from contextlib import nullcontext
    from scripts import backfill_popularity

    complete(db, TODAY)
    db.commit()
    monkeypatch.setattr(backfill_popularity, "SessionLocal", lambda: nullcontext(db))
    monkeypatch.setattr(backfill_popularity, "update_lock", lambda hold: nullcontext())
    monkeypatch.setattr(backfill_popularity, "init_db", lambda: pytest.fail("--check 不改库"))
    monkeypatch.setattr(backfill_popularity, "probe_market_now", lambda: pytest.fail("--check 不探行情"))
    monkeypatch.setattr(service.prompt_api.httpx, "post", lambda *a, **kw: pytest.fail("--check 不发请求"))
    assert backfill_popularity.main(["--date", TODAY.isoformat(), "--check"]) == 0
    assert "榜单完整" in capsys.readouterr().out and db.query(PopularityRequestDaily).count() == 0


@pytest.mark.parametrize("hour,minute,expected", [(14, 59, DAYS[-2]), (15, 0, TODAY)])
def test_backfill_check_defaults_to_latest_session_even_if_rank_missing(db, monkeypatch, capsys, hour, minute, expected):
    from contextlib import nullcontext
    from scripts import backfill_popularity

    now = datetime.combine(TODAY, datetime.min.time(), tzinfo=service.SH_TZ).replace(hour=hour, minute=minute)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now

    complete(db, DAYS[-2])
    db.commit()
    monkeypatch.setattr(backfill_popularity, "datetime", FrozenDatetime)
    monkeypatch.setattr(backfill_popularity, "SessionLocal", lambda: nullcontext(db))
    monkeypatch.setattr(backfill_popularity, "update_lock", lambda hold: nullcontext())
    monkeypatch.setattr(backfill_popularity, "init_db", lambda: pytest.fail("不应写库"))
    monkeypatch.setattr(backfill_popularity, "probe_market_now", lambda: pytest.fail("不应探测行情"))
    monkeypatch.setattr(service.prompt_api.httpx, "post", lambda *a, **kw: pytest.fail("不应发请求"))
    assert backfill_popularity.main(["--check"]) == 0
    output = capsys.readouterr().out
    assert f"自动选择最近已收盘交易日 {expected}" in output
    assert ("缺完整榜" if expected == TODAY else "榜单完整") in output
    with pytest.raises(SystemExit, match="2"):
        backfill_popularity.main([])


@pytest.mark.parametrize("hour,minute,offset,expected", [
    (14, 59, 0, DAYS[-2]), (15, 0, 0, TODAY), (10, 0, 2, TODAY),
])
def test_recap_export_auto_uses_latest_local_index_day(db, monkeypatch, tmp_path, hour, minute, offset, expected):
    import json
    import zipfile
    from pathlib import Path
    import sqlalchemy
    import export_tradeflux_market_recap as exports

    for day in DAYS[-3:]:
        db.add(IndexDailySnapshot(index_code="000001", date=day, close=3000.0))
    db.add(IndexDailySnapshot(index_code="000001", date=TODAY + timedelta(days=1), close=None))
    db.commit()
    engine = db.get_bind()
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda *args, **kwargs: engine)
    monkeypatch.setattr(engine, "dispose", lambda: None)
    monkeypatch.chdir(Path(exports.__file__).parent)
    now = datetime(TODAY.year, TODAY.month, TODAY.day, hour, minute, tzinfo=exports.SH) + timedelta(days=offset)
    exports.main(["--sessions", "2", "--skip-parquet", "--out", str(tmp_path)], now=now)
    bundle, = tmp_path.glob("*.zip")
    with zipfile.ZipFile(bundle) as z:
        manifest = json.loads(z.read("export_manifest.json"))
    assert manifest["target_date"] == expected.isoformat() and expected.isoformat() in bundle.name


def test_relative_strength_requires_exact_settled_window(db):
    from app.services.popularity_sectors import _relative_moves

    stock = Stock(code="000001", name="甲")
    db.add(stock)
    db.flush()
    for d in DAYS[-5:]:
        db.add(StockDailySnapshot(stock_id=stock.id, date=d, pct_change=2, is_settled=d != TODAY))
        db.add(SectorIndexDaily(sector_code="BK0001", date=d, pct_change=1))
    db.commit()
    ret, sector = _relative_moves(db, TODAY, DAYS[-5:], {"BK0001"}, {"000001"})
    assert ret == {} and sector["BK0001"][5] == pytest.approx(100 * (1.01 ** 5 - 1))
    db.query(StockDailySnapshot).filter_by(date=TODAY).one().is_settled = True
    db.commit()
    ret, sector = _relative_moves(db, TODAY, DAYS[-5:], {"BK0001"}, {"000001"})
    assert ret["000001"][5] - sector["BK0001"][5] == pytest.approx(100 * (1.02 ** 5 - 1.01 ** 5))
    assert 10 not in ret["000001"]
