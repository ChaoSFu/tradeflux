import csv
import io
import json
import os
import subprocess
from datetime import date, datetime, time, timedelta
from pathlib import Path
from time import perf_counter
from zipfile import ZipFile

import httpx
import pytest
import requests
import sqlalchemy
from sqlalchemy import JSON, event

import export_tradeflux_market_recap as cli
from app.config import settings
from app.models.leader_cycle import LeaderCycleSnapshot
from app.models.limit_up_detail import BrokenBoardDailyDetail, LimitUpDailyDetail
from app.models.market_effect import CohortOutcomeQuote
from app.models.market_index import IndexDailySnapshot, MarketBreadthDaily, SectorIndexDaily
from app.models.market_recap import RecapLockedVersion
from app.models.popularity import (
    PopularityArchive, PopularityQuoteDaily, PopularityStockDaily, PopularityStockSectorDaily,
)
from app.models.review import DailyReview
from app.models.sector import Sector, StockSectorRelation
from app.models.stock import Stock, StockDailySnapshot
from app.models.turnover_pool import TurnoverPoolDaily
from app.models.weak_to_strong_radar import WeakToStrongEvent
from app.services.recap_export_facts import median_interval
from app.services.trading_calendar import _write_cache


def test_median_interval_covers_even_center_and_limit_stocks():
    inputs = {"up_count": 3, "flat_count": 0, "down_count": 1, "limit_up_count": 1,
              "limit_down_count": 0, "up_buckets": [0, 1, 1] + [0] * 7,
              "down_buckets": [1] + [0] * 9}
    # Either median observation could be at a separate limit. Do not assume it is +10%.
    assert median_interval(inputs) == {"status": "bounded", "lower_pct": 0.5,
                                       "upper_pct": 2.5, "sample_count": 4}
    assert median_interval({**inputs, "up_count": 0})["status"] == "missing_or_inconsistent_buckets"
    assert median_interval({**inputs, "up_count": 5, "limit_up_count": 3})["upper_pct"] is None
    assert median_interval({**inputs, "up_buckets": None})["lower_pct"] is None


def test_plan_strictly_pre_auction_and_nested_allowlist():
    prev, target = date(2026, 12, 24), date(2026, 12, 25)
    plan = {"recap_date": prev, "target_trade_date": target, "version": 1,
            "locked_at": datetime.combine(target, time(9, 14, 59)),
            "payload": {"recap": {"scenarios": {"A": {"trigger": "放量", "owner": "private"}},
                                 "market_evidence": [{"key": "x", "label": "宽度", "value": {"token": "secret"}}]},
                        "plans": [{"stock_code": "000001", "watch_trigger": "回封", "risk_budget": 1}],
                        "positions": ["private"]}}
    clean = cli.sanitize_plan(plan, target, prev)
    assert clean["focus_candidates"] == [{"stock_code": "000001", "watch_trigger": "回封"}]
    assert clean["market_judgment"]["scenarios"]["A"] == {"trigger": "放量"}
    assert clean["market_judgment"]["market_evidence"] == [{"key": "x", "label": "宽度"}]
    assert cli.sanitize_plan({**plan, "locked_at": datetime.combine(target, time(9, 15))}, target, prev) is None
    assert cli.sanitize_plan({**plan, "target_trade_date": prev}, target, prev) is None


def test_export_never_fetches_even_if_legacy_flag_is_passed(capsys):
    with pytest.raises(SystemExit, match="2"):
        cli.main(["--fetch-recent", "--skip-parquet"])
    assert "Update local archives separately" in capsys.readouterr().err


def test_full_recap_is_read_only_and_keeps_point_in_time_boundaries(db, monkeypatch, tmp_path):
    bind = db.get_bind()
    for model in (DailyReview, PopularityStockDaily, PopularityArchive, PopularityQuoteDaily,
                  PopularityStockSectorDaily):
        model.__table__.create(bind)
    with monkeypatch.context() as patch:
        for col in (MarketBreadthDaily.__table__.c.up_buckets, MarketBreadthDaily.__table__.c.down_buckets):
            patch.setattr(col, "type", JSON())
        MarketBreadthDaily.__table__.create(bind)

    day = date(2026, 12, 25)
    sessions = [day - timedelta(days=i) for i in range(100, -1, -1)
                if (day - timedelta(days=i)).weekday() < 5][-66:]
    prior = sessions[-2]
    _write_cache(db, sessions)
    stocks = [Stock(code=f"{i:06d}", name=f"股票{i}") for i in range(1, 49)]
    sectors = [Sector(code=f"BK{i:04d}", name=f"板块{i}", is_watched=True) for i in range(1, 9)]
    db.add_all(stocks + sectors)
    db.flush()
    db.add_all([StockSectorRelation(stock_id=s.id, sector_id=sectors[i % 8].id) for i, s in enumerate(stocks)])
    for i, d in enumerate(sessions):
        if d != day:  # a calendar-confirmed session without a Shanghai index close
            db.add(IndexDailySnapshot(date=d, index_code="000001", close=3000 + i))
        for sector in sectors:
            db.add(SectorIndexDaily(date=d, sector_code=sector.code, close=100 + i,
                                    pct_change=1, amount=1e8))
        db.add_all([StockDailySnapshot(date=d, stock_id=s.id, close_price=10, pct_change=-6 if j == 0 else 2,
                                      is_settled=d != day or j == 0, is_limit_up=(j == 1 and d == prior),
                                      board_count=1 if (d == prior and j == 1) else 0)
                    for j, s in enumerate(stocks)])
        db.add(MarketBreadthDaily(date=d, up_count=2, down_count=1, flat_count=0, limit_up_count=0,
                                  limit_down_count=0, up_buckets=[2] + [0] * 9, down_buckets=[1] + [0] * 9))
    for d in sessions[-21:]:
        db.add(PopularityArchive(date=d, source="test", captured_at=datetime.combine(d, time(16)),
                                 close_confirmed=d != day))
        db.add_all([PopularityStockDaily(date=d, rank=i, stock_code=f"{i if d != day else i+1:06d}",
                                         stock_name=f"股{i}", sector_code=sectors[(i - 1) % 8].code,
                                         sector_name=sectors[(i - 1) % 8].name, pct_change=99)
                    for i in range(1, 201)])
    db.add_all([
        CohortOutcomeQuote(trade_date=day, stock_id=stocks[1].id, pct_change=-8, is_settled=True),
        LimitUpDailyDetail(trade_date=day, stock_id=stocks[0].id, stock_code=stocks[0].code,
                           source_trade_date=day, refreshed_at=datetime.combine(day, time(16))),
        BrokenBoardDailyDetail(trade_date=day, stock_id=stocks[1].id, stock_code=stocks[1].code,
                               source_trade_date=day, refreshed_at=datetime.combine(day, time(14))),
        WeakToStrongEvent(timestamp=datetime.combine(day, time(10)), stock_code=stocks[0].code,
                          new_state="ready", trigger_reasons='["回封"]'),
        WeakToStrongEvent(timestamp=datetime.combine(day + timedelta(days=1), time(10)),
                          stock_code=stocks[0].code, new_state="ready"),
        DailyReview(date=day, strong_pool_avg_pct=0.6),
        TurnoverPoolDaily(date=day, stock_code=stocks[0].code, stock_name="甲", rank=1, amount=1e8, pct_change=9),
        LeaderCycleSnapshot(date=day, stock_id=stocks[0].id, stock_code=stocks[0].code, bar_settled=True),
        RecapLockedVersion(owner=settings.ADMIN_USERNAME, recap_date=prior, target_trade_date=day,
                           version=1, locked_at=datetime.combine(day, time(9)), payload={"recap": {"flat_plan": True}}),
    ])
    db.commit()
    monkeypatch.setattr(sqlalchemy, "create_engine", lambda *a, **kw: bind)
    monkeypatch.setattr(bind, "dispose", lambda: None)
    monkeypatch.chdir(Path(cli.__file__).parent)
    network_attempts = []

    def no_network(*a, **kw):
        network_attempts.append(1)
        raise AssertionError("offline export must not access the network")

    monkeypatch.setattr(httpx.Client, "send", no_network)
    monkeypatch.setattr(requests.Session, "send", no_network)
    now = datetime.combine(day, time(17), tzinfo=cli.SH)
    statements = []

    def capture(*args):
        statements.append(args[2].lstrip().split()[0].upper())

    def run(main, dst, options=()):
        statements.clear()
        t = perf_counter()
        main(["--sessions", "20", "--skip-parquet", "--out", str(dst), *options], now=now)
        file, = dst.glob("*.zip")
        return file, {"selects": statements.count("SELECT"), "statements": len(statements),
                      "seconds": round(perf_counter() - t, 3), "bytes": file.stat().st_size}

    event.listen(bind, "before_cursor_execute", capture)
    try:
        baseline_ref = os.getenv("TRADEFLUX_RECAP_COMPARE_REF")
        if baseline_ref:
            namespace = {"__name__": "recap_baseline"}
            src = subprocess.check_output(["git", "show", f"{baseline_ref}:backend/export_tradeflux_market_recap.py"])
            exec(compile(src, "baseline_recap.py", "exec"), namespace)
            # Equal-date comparison: the old CLI cannot export the newest missing-index target.
            _, old_stats = run(namespace["main"], tmp_path / "old", ("--date", prior.isoformat()))
            _, same_date_stats = run(cli.main, tmp_path / "same_date", ("--date", prior.isoformat()))
            print("RECAP BENCHMARK", old_stats, same_date_stats)
        bundle, _ = run(cli.main, tmp_path / "default")
        plan_bundle, _ = run(cli.main, tmp_path / "plan", ("--include-plan",))
        assert not set(statements) & {"INSERT", "UPDATE", "DELETE", "CREATE", "ALTER", "DROP"}
        assert network_attempts == []
    finally:
        event.remove(bind, "before_cursor_execute", capture)

    with ZipFile(bundle) as z:
        manifest = json.loads(z.read("export_manifest.json"))
        assert manifest["target_date"] == day.isoformat()
        assert manifest["previous_trade_date"] == prior.isoformat()
        assert manifest["calendar"]["missing_shanghai_close_dates"] == [day.isoformat()]
        assert len(manifest["trading_dates"]) == 20 and len(manifest["light_history_trading_dates"]) == 65
        assert "locked_market_plan.json" not in z.namelist()
        raw = lambda name: list(csv.DictReader(io.StringIO(z.read(name).decode())))
        assert len({r["date"] for r in raw("sector_index_daily_history_65d.csv")}) == 65
        assert len({r["date"] for r in raw("stock_daily_snapshots.csv")}) == 20
        assert [r["trade_date"] for r in raw("weak_to_strong_events.csv")] == [day.isoformat()]
        mainline = json.loads(z.read("sector_mainline_target.json"))
        assert mainline["status"] == "stale" and mainline["state_date"] == prior.isoformat()
        assert mainline["result"]["sectors"][0]["archive_facts"]["index_amount_cny"] == 1e8
        assert len(mainline["result"]["sectors"][0]["gates"]) == 4
        env = json.loads(z.read("market_environment_daily.json"))["rows"][-1]
        assert env["median_interval"]["status"] == "bounded"
        assert env["board_details"]["observed_break_ratio"] is None
        assert env["tracked_pool"]["advance_ladder"]["rows"][0]["unknown_count"] == 1
        cohort = env["tracked_pool"]["previous_cohorts"]["limit_up"]
        assert cohort["median_pct_change"] == -8 and cohort["broken_ratio"] is None
        assert env["turnover_pool_settled_quotes"]["avg"] == -6
        sector = next(r for r in raw("popularity_sector_daily.csv") if
                      r["date"] == prior.isoformat() and r["mode"] == "primary" and r["code"] == sectors[0].code)
        assert stocks[0].code in json.loads(sector["member_codes"]) and len(json.loads(sector["trend"])) == 5
        exited = next(r for r in raw("popularity_cohort_outcome.csv") if r["date"] == day.isoformat()
                      and r["stock_code"] == stocks[0].code)
        assert exited["still_ranked"] == "False" and float(exited["pct_change"]) == -6
        unconfirmed = next(r for r in raw("popularity_effective_stocks.csv") if
                           r["trade_date"] == day.isoformat() and r["stock_code"] == "000100")
        assert unconfirmed["pct_change"] == ""
    with ZipFile(plan_bundle) as z:
        assert json.loads(z.read("locked_market_plan.json"))["versions"][0]["market_judgment"]["flat_plan"]
