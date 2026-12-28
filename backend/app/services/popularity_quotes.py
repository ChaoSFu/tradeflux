"""同日已结算的人气股行情解析。页面、批量修复和导出使用同一套优先级。"""
from datetime import datetime, timezone

from ..models.large_cap import LargeCapMarketDaily, LargeCapSyncBatch
from ..models.market_effect import CohortOutcomeQuote
from ..models.popularity import PopularityQuoteDaily
from ..models.stock import Stock, StockDailySnapshot, StockSuspensionDay
from ..models.stock_day_fact import StockDayFact
from . import prompt_api

QUOTE_FIELDS = {"amount": "TRADING_VOLUMES", "pct_change": "CHG", "turnover_rate": "TURNOVER_RATE"}


class DailyQuotes:
    def __init__(self, db, day, codes, archive_rows=(), *, live=False, reused=None):
        self.rows = {r.stock_code: r for r in archive_rows}
        self.snapshots, self.facts, self.large, self.outcomes, self.partial, self.suspended = {}, {}, {}, {}, {}, set()
        self.live = live
        self.reused = reused or {}
        if not codes:
            return
        self.suspended = {code for (code,) in db.query(Stock.code).join(
            StockSuspensionDay, StockSuspensionDay.stock_id == Stock.id
        ).filter(Stock.code.in_(codes), StockSuspensionDay.date == day)}
        snapshots = db.query(Stock.code, StockDailySnapshot).join(
            Stock, StockDailySnapshot.stock_id == Stock.id
        ).filter(Stock.code.in_(codes), StockDailySnapshot.date == day)
        self.snapshots = dict(snapshots if live else snapshots.filter(StockDailySnapshot.is_settled.is_(True)))
        self.facts = {r.stock_code: r for r in db.query(StockDayFact).filter(
            StockDayFact.stock_code.in_(codes), StockDayFact.trade_date == day, StockDayFact.settled.is_(True))}
        self.large = {r.stock_code: r for r in db.query(LargeCapMarketDaily).join(
            LargeCapSyncBatch, LargeCapMarketDaily.batch_id == LargeCapSyncBatch.id
        ).filter(LargeCapMarketDaily.stock_code.in_(codes), LargeCapMarketDaily.trade_date == day,
                 LargeCapSyncBatch.trade_date == day, LargeCapSyncBatch.is_settled.is_(True),
                 LargeCapSyncBatch.is_complete.is_(True), LargeCapSyncBatch.applied.is_(True))}
        self.outcomes = dict(db.query(Stock.code, CohortOutcomeQuote).join(
            Stock, CohortOutcomeQuote.stock_id == Stock.id
        ).filter(Stock.code.in_(codes), CohortOutcomeQuote.trade_date == day, CohortOutcomeQuote.is_settled.is_(True)))
        self.partial = {r.stock_code: r for r in db.query(PopularityQuoteDaily).filter(
            PopularityQuoteDaily.trade_date == day, PopularityQuoteDaily.stock_code.in_(codes),
            PopularityQuoteDaily.is_settled.is_(True))}

    def resolve(self, code):
        """已验证的本地终值优先；原始榜单是兜底，来源按字段记录。"""
        values, sources = {}, {}
        sources_order = (("snapshot", self.snapshots), ("stock_day_fact", self.facts),
                         ("large_cap", self.large), ("cohort", self.outcomes), ("popularity_quote", self.partial))
        rank_source = ("live_ranking" if self.live else "ranking", self.rows)
        priority = (rank_source, *sources_order) if self.live else (*sources_order, rank_source)
        for field in QUOTE_FIELDS:
            values[field] = None
            if code in self.suspended:
                continue
            for name, table in priority:
                value = prompt_api.cn_number(getattr(table.get(code), field, None))
                if value is None:
                    continue
                if field == "amount" and name in ("stock_day_fact", "large_cap"):
                    value *= 1e8
                values[field] = value
                sources[field] = ("intraday_snapshot" if self.live and name == "snapshot"
                                  and not self.snapshots[code].is_settled else name)
                break
            if values[field] is None and self.live:
                cached = self.reused.get(code, {}).get("quotes", {}).get(field)
                if cached:
                    values[field], sources[field] = cached["value"], cached["source"]
        return values, sources


def store_missing_quotes(db, day, quotes):
    existing = {r.stock_code: r for r in db.query(PopularityQuoteDaily).filter(
        PopularityQuoteDaily.trade_date == day, PopularityQuoteDaily.stock_code.in_(quotes))} if quotes else {}
    now = datetime.now(timezone.utc)
    for code, fields in quotes.items():
        row = existing.get(code)
        if row is None:
            row = PopularityQuoteDaily(trade_date=day, stock_code=code)
            db.add(row)
        elif not row.is_settled:
            for field in QUOTE_FIELDS:
                setattr(row, field, None)
        for field, value in fields.items():
            if getattr(row, field, None) is None:
                setattr(row, field, value)
        row.is_settled, row.source, row.captured_at = True, "eastmoney_prompt", now
    if quotes:
        db.commit()
