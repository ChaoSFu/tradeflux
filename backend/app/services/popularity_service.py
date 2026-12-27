"""按交易日采集东方财富真实人气排名，只读本地快照生成页面数据。"""

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..models.market_index import IndexDailySnapshot, SectorIndexDaily
from ..models.popularity import PopularityArchive, PopularityStockDaily
from ..models.sector import Sector
from ..models.stock import Stock, StockDailySnapshot, StockSuspensionDay
from ..models.stock_day_fact import StockDayFact
from . import prompt_api
from .eastmoney_fetcher import SH_TZ, bar_is_settled
from .trading_calendar import get_trading_days
from .turnover_service import _classify_bias

TOP_LIMIT = 200
QUOTE_FIELDS = {"amount": "TRADING_VOLUMES", "pct_change": "CHG", "turnover_rate": "TURNOVER_RATE"}
QUOTE_LABELS = "涨跌幅", "成交额", "换手率"


def complete_rows(rows) -> bool:
    return (len(rows) == TOP_LIMIT and {r.rank for r in rows} == set(range(1, TOP_LIMIT + 1))
            and len({r.stock_code for r in rows}) == TOP_LIMIT
            and all(len(r.stock_code) == 6 and r.stock_code.isascii() and r.stock_code.isdigit() for r in rows))


def has_complete_archive(db: Session, day: date) -> bool:
    rows = db.query(PopularityStockDaily.rank, PopularityStockDaily.stock_code).filter_by(date=day).all()
    return complete_rows(rows)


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
        if rank is None or not rank.is_integer() or len(code) != 6 or not code.isascii() or not code.isdigit():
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
    if has_complete_archive(db, day):
        return 0
    if market_now is not None:
        now = market_now.astimezone(SH_TZ) if market_now.tzinfo else market_now
        if not bar_is_settled(day, now):
            raise prompt_api.PromptError(f"{day} 尚未收盘，跳过正式归档")
    rows = fetch_popularity_on(day, market_now=market_now)
    sectors = db.query(Sector).filter(Sector.is_watched.is_(True)).order_by(Sector.code).all()
    by_id = {s.id: s for s in sectors}
    by_name: dict[str, Sector] = {}
    for sector in sectors:
        by_name.setdefault(sector.name, sector)
    current_settled = _is_current_settled(day, market_now)
    # 当前主板块与概念字段没有历史日期。历史榜单回填只保留已有归属，不能套用今日关系。
    primary = (dict(db.query(Stock.code, Stock.primary_sector_id)
                    .filter(Stock.code.in_([r["stock_code"] for r in rows]))) if current_settled else {})
    previous_sectors = {r.stock_code: (r.sector_code, r.sector_name)
                        for r in db.query(PopularityStockDaily).filter_by(date=day)}
    db.query(PopularityStockDaily).filter_by(date=day).delete(synchronize_session="fetch")
    for row in rows:
        # 与成交额概览一样，每股只计入一个已关注板块。新面孔复用同批榜单带回的题材信息。
        names = [*row.pop("concepts"), row.pop("industry")]
        sector = (by_id.get(primary.get(row["stock_code"])) or next(
            (by_name[name] for name in names if name in by_name), None)) if current_settled else None
        code, name = (sector.code, sector.name) if sector else previous_sectors.get(row["stock_code"], (None, None))
        db.add(PopularityStockDaily(date=day, sector_code=code, sector_name=name, **row))
    db.merge(PopularityArchive(date=day, captured_at=datetime.now(timezone.utc),
                               close_confirmed=current_settled, source="eastmoney"))
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(rows)


def quote_coverage(db: Session, day: date) -> dict:
    columns = [getattr(PopularityStockDaily, name) for name in QUOTE_FIELDS]
    counts = db.query(func.count(PopularityStockDaily.id), *(func.count(c) for c in columns)).filter(
        PopularityStockDaily.date == day).one()
    return dict(zip(("total", *QUOTE_FIELDS), counts))


def _local_quotes(db: Session, day: date, codes) -> tuple[dict, dict, set]:
    if not codes:
        return {}, {}, set()
    suspended = {code for (code,) in db.query(Stock.code).join(
        StockSuspensionDay, StockSuspensionDay.stock_id == Stock.id
    ).filter(Stock.code.in_(codes), StockSuspensionDay.date == day)}
    snapshots = dict(db.query(Stock.code, StockDailySnapshot)
                     .join(Stock, StockDailySnapshot.stock_id == Stock.id)
                     .filter(Stock.code.in_(codes), StockDailySnapshot.date == day,
                             StockDailySnapshot.is_settled.is_(True)))
    facts = {r.stock_code: r for r in db.query(StockDayFact).filter(
        StockDayFact.stock_code.in_(codes), StockDayFact.trade_date == day, StockDayFact.settled.is_(True))}
    return snapshots, facts, suspended


def _combined_quote(snapshot, fact) -> dict:
    values = {}
    for field in QUOTE_FIELDS:
        value = getattr(snapshot, field, None)
        if value is None:
            value = getattr(fact, field, None)
            if field == "amount" and value is not None:
                value *= 1e8
        values[field] = value
    return values


def repair_popularity_quotes(db: Session, day: date, *, market_now: datetime | None = None,
                             max_requests: int | None = None) -> int:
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

    snapshots, facts, suspended = _local_quotes(db, day, [r.stock_code for r in rows])
    for row in rows:
        if row.stock_code not in suspended:
            fill(row, _combined_quote(snapshots.get(row.stock_code), facts.get(row.stock_code)))
    if updated:
        db.commit()

    remaining = [row for row in rows if missing(row) and row.stock_code not in suspended]
    current_settled = _is_current_settled(day, market_now)
    for start in range(0, len(remaining), prompt_api.CODES_PER_QUERY):
        if max_requests is not None and start // prompt_api.CODES_PER_QUERY >= max_requests:
            break
        chunk = {row.stock_code: row for row in remaining[start:start + prompt_api.CODES_PER_QUERY]}
        keyword = prompt_api.codes_keyword(list(chunk), _quote_keyword(day))
        items, _ = prompt_api.search_all(keyword, page_size=100, max_pages=1)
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
        (StockDailySnapshot.date, db.query(StockDailySnapshot.date).filter(StockDailySnapshot.is_settled.is_(True))),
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


def _effect(changes: list[float], total: int, suspended: int = 0) -> dict:
    n = len(changes)
    up, down = sum(p > 0 for p in changes), sum(p < 0 for p in changes)
    return {"total": total, "valid": n, "suspended": suspended, "up": up, "down": down,
            "flat": n - up - down, "avg": round(sum(changes) / n, 2) if n else None,
            "median": round(median(changes), 2) if n else None,
            "up_pct": round(100 * up / n, 1) if n else None}


def target_archive_day(db: Session, now: datetime | None = None) -> date | None:
    now = now or datetime.now(SH_TZ)
    if now.tzinfo is not None:
        now = now.astimezone(SH_TZ)
    # 与收盘后日更/体检同一口径；不猜没有日历/快照支持的交易日。
    cutoff = now.date() if (now.hour, now.minute) >= (15, 30) else now.date() - timedelta(days=1)
    return next(iter(recent_sessions(db, cutoff, 1)), None)


def get_popularity_overview(db: Session, *, as_of: date | None = None, now: datetime | None = None,
                            include_stocks: bool = True, allow_stale: bool = True) -> dict:
    target = as_of or target_archive_day(db, now)
    day = None
    # 完整旧榜优先于部分新榜；没有任何完整榜时不把截断快照当作 Top200。
    if target is not None and not allow_stale:
        day = target if has_complete_archive(db, target) else None
    elif target is not None:
        m = PopularityStockDaily
        candidates = (db.query(m.date).filter(m.date <= target).group_by(m.date)
                      .having(func.count() == TOP_LIMIT, func.count(func.distinct(m.rank)) == TOP_LIMIT,
                              func.min(m.rank) == 1, func.max(m.rank) == TOP_LIMIT,
                              func.count(func.distinct(m.stock_code)) == TOP_LIMIT).order_by(m.date.desc()))
        day = next((d for (d,) in candidates if has_complete_archive(db, d)), None)
    if day is None:
        return {"date": None, "target_date": target, "history_days": 0, "stocks": [], "sector_groups": []}
    sessions = recent_sessions(db, day)
    prev_day = sessions[-2] if len(sessions) > 1 else None
    rows = (db.query(PopularityStockDaily).filter(PopularityStockDaily.date.in_(sessions))
            .order_by(PopularityStockDaily.date, PopularityStockDaily.rank).all())
    by_day = defaultdict(list)
    for r in rows:
        by_day[r.date].append(r)
    complete_days = {d for d, group in by_day.items() if complete_rows(group)}
    history_days = len(complete_days)
    previous = {r.stock_code: r.rank for r in by_day[prev_day]} if prev_day in complete_days else None
    appearances = Counter(r.stock_code for r in rows if r.date in complete_days)
    current = [r for r in rows if r.date == day]
    codes = {r.stock_code for r in current} | set(previous or {})
    snapshots, facts, suspended = _local_quotes(db, day, codes)
    archive = db.get(PopularityArchive, day)
    index_pcts = dict(db.query(SectorIndexDaily.sector_code, SectorIndexDaily.pct_change).filter(
        SectorIndexDaily.date == day,
        SectorIndexDaily.sector_code.in_({r.sector_code for r in current if r.sector_code}),
    ))
    stocks = []
    groups = defaultdict(list)
    for r in current:
        prev_rank = (previous or {}).get(r.stock_code)
        snap = snapshots.get(r.stock_code)
        fact = facts.get(r.stock_code)
        quotes = _combined_quote(snap, fact)
        for field in QUOTE_FIELDS:
            if r.stock_code in suspended:
                quotes[field] = None
            elif quotes[field] is None:
                quotes[field] = getattr(r, field)
        metrics = {key: getattr(snap, attr, None) for key, attr in (
            ("today_board_count", "board_count"), ("limit_up_days_10d", "limit_up_days_10d"),
            ("limit_up_days_20d", "limit_up_days_20d"), ("pct_change_10d", "pct_change_10d"),
            ("pct_change_20d", "pct_change_20d"), ("pct_change_60d", "pct_change_60d"),
            ("leader_score", "leader_score"), ("risk_score", "risk_score"),
        )}
        for key in ("pct_change_10d", "pct_change_20d", "pct_change_60d"):
            if metrics[key] is None:
                metrics[key] = getattr(fact, key, None)
        s = {"code": r.stock_code, "name": r.stock_name, "rank": r.rank,
             **quotes, "suspended": r.stock_code in suspended, "metrics": metrics,
             "market": r.market, "sector_code": r.sector_code, "sector_name": r.sector_name,
             "rank_change": prev_rank - r.rank if prev_rank is not None else None,
             "appearances_5d": appearances[r.stock_code] if history_days == 5 else None,
             "is_new": prev_rank is None if previous is not None else None}
        stocks.append(s)
        groups[(r.sector_code, r.sector_name) if r.sector_code and r.sector_name
               else ("unclassified", "未分类")].append(s)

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
            "valid_count": len(changes),
            "bias": _classify_bias(avg, up / len(changes), down / len(changes))
            if len(changes) >= 3 and len(changes) >= 0.8 * len(members) else "mixed",
            "popularity": sum(TOP_LIMIT + 1 - s["rank"] for s in members),
            "top50_count": sum(s["rank"] <= 50 for s in members),
        })
    sector_groups.sort(key=lambda g: (g["code"] == "unclassified", -g["popularity"], g["name"], g["code"]))
    for i, group in enumerate(sector_groups, 1):
        group["popularity_rank"] = i if group["code"] != "unclassified" else None
    coverage = {"total": len(stocks), **{
        field: sum(s[field] is not None for s in stocks) for field in QUOTE_FIELDS
    }}
    effects = {}
    current_by_code = {s["code"]: s for s in stocks}
    for n in (200, 50, 20):
        sample = stocks[:n]
        effects[f"top{n}"] = _effect([s["pct_change"] for s in sample if s["pct_change"] is not None],
                                    len(sample), sum(s["suspended"] for s in sample))
    effects["previous"] = None
    if previous is not None:
        values = []
        for code in previous:
            if code in suspended:
                continue
            value = (current_by_code[code]["pct_change"] if code in current_by_code
                     else _combined_quote(snapshots.get(code), facts.get(code))["pct_change"])
            if value is not None:
                values.append(value)
        effects["previous"] = _effect(values, len(previous), len(suspended & set(previous)))
    return {"date": day.isoformat(), "target_date": target.isoformat() if target else None,
            "previous_date": prev_day.isoformat() if prev_day else None,
            "close_confirmed": archive.close_confirmed if archive else None,
            "history_days": history_days, "stocks": stocks if include_stocks else [],
            "sector_groups": sector_groups, "quote_coverage": coverage, "effects": effects,
            "total_amount": sum(s["amount"] or 0 for s in stocks) if coverage["amount"] else None,
            "classified_count": sum(bool(s["sector_code"] and s["sector_name"]) for s in stocks),
            "new_count": sum(s["is_new"] is True for s in stocks) if previous is not None else None,
            "exit_count": len(previous.keys() - current_by_code.keys()) if previous is not None else None}
