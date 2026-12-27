"""按交易日采集东方财富真实人气排名，只读本地快照生成页面数据。"""

from collections import Counter, defaultdict
from datetime import date, datetime

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..models.market_index import IndexDailySnapshot, SectorIndexDaily
from ..models.popularity import PopularityStockDaily
from ..models.sector import Sector
from ..models.stock import Stock, StockDailySnapshot
from . import prompt_api
from .eastmoney_fetcher import SH_TZ, bar_is_settled
from .trading_calendar import get_trading_days
from .turnover_service import _classify_bias

TOP_LIMIT = 200
QUOTE_FIELDS = {"amount": "TRADING_VOLUMES", "pct_change": "CHG", "turnover_rate": "TURNOVER_RATE"}
QUOTE_LABELS = "涨跌幅", "成交额", "换手率"


def _quote_values(item: dict, day: date, current_settled: bool) -> dict:
    values = {}
    for name, key in QUOTE_FIELDS.items():
        dated = prompt_api._dated(item, key, day)
        value = prompt_api.cn_number(dated)
        if value is None and current_settled:
            # 最新交易日的选股结果可能只发无日期列。跨日历史仍只认带日期的数据。
            value = prompt_api.cn_number(item.get(key))
        values[name] = value
    return values


def _is_current_settled(day: date, market_now: datetime | None) -> bool:
    if market_now is None:
        return False
    now = market_now.astimezone(SH_TZ) if market_now.tzinfo else market_now
    return day == now.date() and bar_is_settled(day, now)


def _quote_keyword(day: date) -> str:
    ds = prompt_api.date_phrase(day)
    return "；".join(ds + label for label in QUOTE_LABELS)


def fetch_popularity_on(day: date, *, market_now: datetime | None = None) -> list[dict]:
    ds = prompt_api.date_phrase(day)
    keyword = f"{ds}人气排名前{TOP_LIMIT}；{_quote_keyword(day)}；所属行业；所属概念"
    items, total = prompt_api.search_all(keyword, page_size=100, max_pages=2)
    current_settled = _is_current_settled(day, market_now)
    rows = []
    for item in items:
        rank = prompt_api.cn_number(item.get(f"GUBA_TOP_REAL_TIME{{{day}}}"))
        code = str(item.get("SECURITY_CODE") or "").strip()
        if rank is None or not rank.is_integer() or len(code) != 6 or not code.isdigit():
            raise prompt_api.PromptError(f"{day} 人气名次或股票代码缺失，整批跳过")
        rows.append({
            "stock_code": code,
            "stock_name": str(item.get("SECURITY_SHORT_NAME") or code).strip() or code,
            "market": item.get("MARKET_SHORT_NAME"),
            "rank": int(rank),
            **_quote_values(item, day, current_settled),
            "industry": str(item.get("INDUSTRY") or "").strip(),
            "concepts": prompt_api._style_concepts(item.get("STYLE_CONCEPT")) or [],
        })
    if (total != TOP_LIMIT or sorted(r["rank"] for r in rows) != list(range(1, TOP_LIMIT + 1))
            or len({r["stock_code"] for r in rows}) != TOP_LIMIT):
        raise prompt_api.PromptError(f"{day} 人气榜没有完整的前 {TOP_LIMIT} 名，整批跳过")
    return sorted(rows, key=lambda row: row["rank"])


def sync_popularity_on(db: Session, day: date, *, market_now: datetime | None = None) -> int:
    """同日完整快照仅采集一次。拉取和校验完成后才写入。"""
    if db.query(PopularityStockDaily.id).filter_by(date=day).first() is not None:
        return 0
    rows = fetch_popularity_on(day, market_now=market_now)
    sectors = db.query(Sector).filter(Sector.is_watched.is_(True)).order_by(Sector.code).all()
    by_id = {s.id: s for s in sectors}
    by_name: dict[str, Sector] = {}
    for sector in sectors:
        by_name.setdefault(sector.name, sector)
    primary = dict(db.query(Stock.code, Stock.primary_sector_id)
                   .filter(Stock.code.in_([r["stock_code"] for r in rows])))
    for row in rows:
        # 与成交额概览一样，每股只计入一个已关注板块。新面孔复用同批榜单带回的题材信息。
        names = [*row.pop("concepts"), row.pop("industry")]
        sector = by_id.get(primary.get(row["stock_code"])) or next(
            (by_name[name] for name in names if name in by_name), None)
        db.add(PopularityStockDaily(date=day, sector_code=sector.code if sector else None,
                                    sector_name=sector.name if sector else None, **row))
    db.commit()
    return len(rows)


def quote_coverage(db: Session, day: date) -> dict:
    columns = [getattr(PopularityStockDaily, name) for name in QUOTE_FIELDS]
    counts = db.query(func.count(PopularityStockDaily.id), *(func.count(c) for c in columns)).filter(
        PopularityStockDaily.date == day).one()
    return dict(zip(("total", *QUOTE_FIELDS), counts))


def repair_popularity_quotes(db: Session, day: date, *, market_now: datetime | None = None) -> int:
    """保留原榜单，先复用同日已结算行情，再批量补仍缺的字段。"""
    rows = db.query(PopularityStockDaily).filter(
        PopularityStockDaily.date == day,
        or_(*(getattr(PopularityStockDaily, name).is_(None) for name in QUOTE_FIELDS)),
    ).order_by(PopularityStockDaily.rank).all()
    if not rows:
        return 0

    def missing(row):
        return any(getattr(row, name) is None for name in QUOTE_FIELDS)

    updated = set()

    def fill(row, values):
        for name, value in values.items():
            if value is not None and getattr(row, name) is None:
                setattr(row, name, value)
                updated.add(row.stock_code)

    snapshots = {code: snap for code, snap in db.query(Stock.code, StockDailySnapshot)
                 .join(Stock, StockDailySnapshot.stock_id == Stock.id)
                 .filter(Stock.code.in_([r.stock_code for r in rows]), StockDailySnapshot.date == day,
                         StockDailySnapshot.is_settled.is_(True))}
    for row in rows:
        snap = snapshots.get(row.stock_code)
        if snap is not None:
            fill(row, {name: getattr(snap, name) for name in QUOTE_FIELDS})
    if updated:
        db.commit()

    remaining = [row for row in rows if missing(row)]
    current_settled = _is_current_settled(day, market_now)
    for start in range(0, len(remaining), prompt_api.CODES_PER_QUERY):
        chunk = {row.stock_code: row for row in remaining[start:start + prompt_api.CODES_PER_QUERY]}
        keyword = prompt_api.codes_keyword(list(chunk), _quote_keyword(day))
        items, _ = prompt_api.search_all(keyword, page_size=100, max_pages=2)
        for item in items:
            row = chunk.get(str(item.get("SECURITY_CODE") or "").strip())
            if row is not None:
                fill(row, _quote_values(item, day, current_settled))
        db.commit()
    return len(updated)


def recent_sessions(db: Session, day: date, count: int = 5) -> list[date]:
    """交易日历优先，指数和个股快照为日历末端补上有实际行情的交易日。"""
    days = {d for d in (get_trading_days(db, cached_only=True) or []) if d <= day}
    after = min(sorted(days)[-count:], default=date.min)
    for col, query in (
        (IndexDailySnapshot.date, db.query(IndexDailySnapshot.date).filter_by(index_code="000001")),
        (StockDailySnapshot.date, db.query(StockDailySnapshot.date)),
        (PopularityStockDaily.date, db.query(PopularityStockDaily.date)),
    ):
        query = query.filter(col <= day, col >= after)
        days.update(d for (d,) in query.distinct().order_by(col.desc()).limit(count))
    return sorted(days)[-count:]


def get_popularity_stock(db: Session, code: str) -> dict | None:
    row = db.scalars(select(PopularityStockDaily)
                     .where(PopularityStockDaily.stock_code == code)
                     .order_by(PopularityStockDaily.date.desc()).limit(1)).first()
    if row is None:
        return None
    return {"date": row.date, "code": row.stock_code, "name": row.stock_name,
            "rank": row.rank, "sector_name": row.sector_name, "amount": row.amount,
            "pct_change": row.pct_change, "turnover_rate": row.turnover_rate}


def get_popularity_overview(db: Session) -> dict:
    day = db.query(func.max(PopularityStockDaily.date)).scalar()
    if day is None:
        return {"date": None, "history_days": 0, "stocks": [], "sector_groups": []}
    sessions = recent_sessions(db, day)
    prev_day = sessions[-2] if len(sessions) > 1 else None
    rows = (db.query(PopularityStockDaily).filter(PopularityStockDaily.date.in_(sessions))
            .order_by(PopularityStockDaily.date, PopularityStockDaily.rank).all())
    history_days = len({r.date for r in rows})
    previous = {r.stock_code: r.rank for r in rows if r.date == prev_day}
    appearances = Counter(r.stock_code for r in rows)
    current = [r for r in rows if r.date == day]
    index_pcts = dict(db.query(SectorIndexDaily.sector_code, SectorIndexDaily.pct_change).filter(
        SectorIndexDaily.date == day,
        SectorIndexDaily.sector_code.in_({r.sector_code for r in current if r.sector_code}),
    ))
    stocks = []
    groups = defaultdict(list)
    for r in current:
        prev_rank = previous.get(r.stock_code)
        s = {"code": r.stock_code, "name": r.stock_name, "rank": r.rank,
             "amount": r.amount, "pct_change": r.pct_change, "turnover_rate": r.turnover_rate,
             "market": r.market, "sector_code": r.sector_code, "sector_name": r.sector_name,
             "rank_change": prev_rank - r.rank if prev_rank is not None else None,
             "appearances_5d": appearances[r.stock_code] if history_days == 5 else None,
             "is_new": prev_rank is None if previous else None}
        stocks.append(s)
        if r.sector_code and r.sector_name:
            groups[(r.sector_code, r.sector_name)].append(s)

    sector_groups = []
    for (code, name), members in groups.items():
        changes = [s["pct_change"] for s in members if s["pct_change"] is not None]
        amounts = [s["amount"] for s in members if s["amount"] is not None]
        up, down = sum(p > 0 for p in changes), sum(p < 0 for p in changes)
        avg = sum(changes) / len(changes) if changes else None
        sector_groups.append({
            "code": code, "name": name, "count": len(members), "sector_pct": index_pcts.get(code),
            "avg_pct_change": round(avg, 2) if avg is not None else None,
            "up_count": up, "down_count": down, "flat_count": len(changes) - up - down,
            "total_amount": sum(amounts) if amounts else None,
            "new_count": sum(s["is_new"] is True for s in members),
            "bias": _classify_bias(avg, up / len(changes), down / len(changes)) if changes else "mixed",
            "popularity": sum(TOP_LIMIT + 1 - s["rank"] for s in members),
            "top50_count": sum(s["rank"] <= 50 for s in members),
        })
    sector_groups.sort(key=lambda g: (-g["popularity"], g["name"]))
    for i, group in enumerate(sector_groups, 1):
        group["popularity_rank"] = i
    coverage = {"total": len(stocks), **{
        field: sum(s[field] is not None for s in stocks) for field in QUOTE_FIELDS
    }}
    return {"date": day.isoformat(), "history_days": history_days, "stocks": stocks,
            "sector_groups": sector_groups, "quote_coverage": coverage}
