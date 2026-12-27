"""同日已结算的人气股行情解析。页面、批量修复和导出使用同一套优先级。"""
from datetime import datetime

from ..models.large_cap import LargeCapMarketDaily, LargeCapSyncBatch
from ..models.market_effect import CohortOutcomeQuote
from ..models.stock import Stock, StockDailySnapshot, StockSuspensionDay
from ..models.stock_day_fact import StockDayFact
from . import prompt_api

QUOTE_FIELDS = {"amount": "TRADING_VOLUMES", "pct_change": "CHG", "turnover_rate": "TURNOVER_RATE"}


class DailyQuotes:
    def __init__(self, db, day, codes, archive_rows=()):
        self.rows = {r.stock_code: r for r in archive_rows}
        self.snapshots, self.facts, self.large, self.outcomes, self.suspended = {}, {}, {}, {}, set()
        if not codes:
            return
        self.suspended = {code for (code,) in db.query(Stock.code).join(
            StockSuspensionDay, StockSuspensionDay.stock_id == Stock.id
        ).filter(Stock.code.in_(codes), StockSuspensionDay.date == day)}
        self.snapshots = dict(db.query(Stock.code, StockDailySnapshot)
                              .join(Stock, StockDailySnapshot.stock_id == Stock.id)
                              .filter(Stock.code.in_(codes), StockDailySnapshot.date == day,
                                      StockDailySnapshot.is_settled.is_(True)))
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

    def resolve(self, code):
        """已验证的本地终值优先；原始榜单是兜底，来源按字段记录。"""
        values, sources = {}, {}
        for field in QUOTE_FIELDS:
            values[field] = None
            if code in self.suspended:
                continue
            for name, table in (("snapshot", self.snapshots), ("stock_day_fact", self.facts),
                                ("large_cap", self.large), ("cohort", self.outcomes), ("ranking", self.rows)):
                value = prompt_api.cn_number(getattr(table.get(code), field, None))
                if value is None:
                    continue
                if field == "amount" and name in ("stock_day_fact", "large_cap"):
                    value *= 1e8
                values[field] = value
                sources[field] = name
                break
        return values, sources


def store_missing_facts(db, day, quotes):
    existing = {r.stock_code: r for r in db.query(StockDayFact).filter(
        StockDayFact.trade_date == day, StockDayFact.stock_code.in_(quotes))} if quotes else {}
    for code, fields in quotes.items():
        fact = existing.get(code)
        if fact is None:
            fact = StockDayFact(trade_date=day, stock_code=code)
            db.add(fact)
        elif not fact.settled:
            # 一次局部收盘回填不能把旧盘中字段一并提升为终值。
            for c in StockDayFact.__table__.columns:
                if c.name not in ("id", "trade_date", "stock_code", "stock_name", "market", "is_st"):
                    setattr(fact, c.name, None)
        for field, value in fields.items():
            if getattr(fact, field, None) is None:
                setattr(fact, field, value / 1e8 if field == "amount" else value)
        fact.settled = True
        fact.fetched_at = datetime.now()
    if quotes:
        db.commit()
