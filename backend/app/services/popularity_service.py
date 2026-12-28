"""按交易日采集东方财富真实人气排名，只读本地快照生成页面数据。"""

import json
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from statistics import median

from sqlalchemy import func
from sqlalchemy.orm import Session

from ..models.app_config import AppConfig
from ..models.market_index import IndexDailySnapshot
from ..models.popularity import PopularityArchive, PopularityStockDaily, PopularityStockSectorDaily
from ..models.sector import Sector
from ..models.stock import Stock, StockDailySnapshot
from . import prompt_api
from .eastmoney_fetcher import SH_TZ, bar_is_settled
from .pool_config_service import POPULARITY_DEFAULT, popularity_prompt
from .popularity_quotes import DailyQuotes, QUOTE_FIELDS, store_missing_quotes
from .popularity_requests import LIVE_DAILY_LIMIT, record_skip, request_status, track_requests
from .popularity_sectors import sector_views
from .trading_calendar import get_trading_days

TOP_LIMIT = 200
QUOTE_LABELS = "涨跌幅", "成交额", "换手率"
LIVE_KEY = "popularity:live_snapshot"
LIVE_START = time(9, 25)  # 09:26 scheduled daily update runs after the opening auction.


def complete_rows(rows) -> bool:
    return (len(rows) == TOP_LIMIT and {r.rank for r in rows} == set(range(1, TOP_LIMIT + 1))
            and len({r.stock_code for r in rows}) == TOP_LIMIT
            and all(len(r.stock_code) == 6 and r.stock_code.isascii() and r.stock_code.isdigit() for r in rows))


def has_complete_archive(db: Session, day: date) -> bool:
    rows = db.query(PopularityStockDaily.rank, PopularityStockDaily.stock_code).filter_by(date=day).all()
    return complete_rows(rows)


def _quote_values(item: dict, day: date, allow_undated: bool) -> dict:
    values = {}
    for name, key in QUOTE_FIELDS.items():
        dated = prompt_api._dated(item, key, day)
        value = prompt_api.cn_number(dated)
        has_dated_column = any(col.startswith(key) and "{" in col for col in item)
        if value is None and allow_undated and not has_dated_column:
            # 最新交易日的选股结果可能只发无日期列。历史仍只认带日期的数据。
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


def fetch_popularity_on(day: date, *, market_now: datetime | None = None,
                        template: str = POPULARITY_DEFAULT, live: bool = False) -> list[dict]:
    ds = prompt_api.date_phrase(day)
    keyword = template.replace("{date}", ds)
    items, total = prompt_api.search_all(keyword, page_size=100, max_pages=2)
    now = (market_now.astimezone(SH_TZ) if market_now.tzinfo else market_now) if market_now else None
    live_now = live and now is not None and now.date() == day and LIVE_START <= now.time() < time(15)
    current_settled = _is_current_settled(day, market_now)
    daily_fields = tuple(f"{field}{{" for field in QUOTE_FIELDS.values())
    suffix = f"{{{day}}}"
    rows = []
    for item in items:
        rank = prompt_api.cn_number(item.get(f"GUBA_TOP_REAL_TIME{{{day}}}"))
        code = str(item.get("SECURITY_CODE") or "").strip()
        if rank is None or not rank.is_integer() or len(code) != 6 or not code.isascii() or not code.isdigit():
            raise prompt_api.PromptError(f"{day} 人气名次或股票代码缺失，整批跳过")
        # 排名明确属于今天且市场时钟可信，才兼容同一响应里的无日期实时列。
        # 如果任一行情字段显式带了别的日期，不推断其它无日期字段也属于今天。
        live_undated = live_now and all(key.endswith(suffix) for key in item if key.startswith(daily_fields))
        rows.append({
            "stock_code": code,
            "stock_name": str(item.get("SECURITY_SHORT_NAME") or code).strip() or code,
            "market": item.get("MARKET_SHORT_NAME"),
            "rank": int(rank),
            **_quote_values(item, day, current_settled or live_undated),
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
    template = popularity_prompt(db)
    with track_requests(db, day, "rank"):
        rows = fetch_popularity_on(day, market_now=market_now, template=template)
    captured_at = datetime.now(timezone.utc)
    current_settled = _is_current_settled(day, market_now)
    stocks, members = _snapshot_rows(db, day, rows, captured_at, current=current_settled)
    if current_settled:
        db.query(PopularityStockSectorDaily).filter_by(trade_date=day).delete(synchronize_session=False)
    db.query(PopularityStockDaily).filter_by(date=day).delete(synchronize_session="fetch")
    db.add_all([*stocks, *members])
    db.merge(PopularityArchive(date=day, captured_at=captured_at, close_confirmed=current_settled,
                               source="eastmoney_close" if current_settled else "eastmoney_dated"))
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise
    return len(stocks)


def _snapshot_rows(db, day, rows, captured_at, *, current):
    # Do not apply today's classifications when backfilling a historical date.
    previous_sectors = {r.stock_code: (r.sector_code, r.sector_name) for r in _rankings(db, day)}
    if not current:
        stocks = []
        for row in rows:
            code, name = previous_sectors.get(row["stock_code"], (None, None))
            stocks.append(PopularityStockDaily(date=day, sector_code=code, sector_name=name, **{
                k: v for k, v in row.items() if k not in ("concepts", "industry")}))
        return stocks, []
    sectors = db.query(Sector).order_by(Sector.is_watched.desc(), Sector.code).all()
    by_id = {s.id: s for s in sectors if s.is_watched}
    by_name: dict[str, Sector] = {}
    by_type = {}
    for sector in sectors:
        if sector.is_watched:
            by_name.setdefault(sector.name, sector)
        by_type.setdefault((sector.sector_type, sector.name), sector)
    primary = dict(db.query(Stock.code, Stock.primary_sector_id)
                   .filter(Stock.code.in_([r["stock_code"] for r in rows])))
    stocks, sector_rows = [], []
    for raw in rows:
        # 与成交额概览一样，每股只计入一个已关注板块。新面孔复用同批榜单带回的题材信息。
        row = dict(raw)
        concepts, industry = row.pop("concepts"), row.pop("industry")
        names = [*concepts, industry]
        sector = by_id.get(primary.get(row["stock_code"])) or next(
            (by_name[name] for name in names if name in by_name), None)
        code, name = (sector.code, sector.name) if sector else previous_sectors.get(row["stock_code"], (None, None))
        stocks.append(PopularityStockDaily(date=day, sector_code=code, sector_name=name, **row))
        members = {}
        for kind, labels in (("concept", concepts), ("industry", [industry])):
            for label in dict.fromkeys(n.strip() for n in labels if n and len(n.strip()) <= 150):
                if not label:
                    continue
                match = by_type.get((kind, label))
                key = match.code if match else f"unmatched:{kind}:{label}"
                members[key] = dict(sector_code=match.code if match else None, sector_name=label,
                                    sector_type=kind, is_primary=key == code,
                                    is_watched=bool(match and match.is_watched), source="ranking")
        if code and name and code not in members:
            members[code] = dict(sector_code=code, sector_name=name,
                                 sector_type=(sector.sector_type or "other") if sector else "other",
                                 is_primary=True, is_watched=True, source="local_primary")
        # 只标记接口确实给了的归属。没有相应行表示缺失，不代表股票没有题材。
        for key, info in members.items():
            sector_rows.append(PopularityStockSectorDaily(trade_date=day, stock_code=row["stock_code"],
                               membership_key=key, captured_at=captured_at, **info))
    return stocks, sector_rows


def sync_live_popularity(db: Session, day: date, *, market_now: datetime,
                         market_verified: bool = False, quote_rows=None, recall_rows=None,
                         coverage=None) -> tuple[int, str | None]:
    """写最新一份临时榜，绝不写入正式榜表。两页齐全后才替换。"""
    now = market_now.astimezone(SH_TZ) if market_now.tzinfo else market_now
    if now.date() != day or now.time() < LIVE_START or bar_is_settled(day, now):
        return 0, "不在当日盘中时段"
    if has_complete_archive(db, day):
        return 0, "已有完整归档"
    quota = request_status(db, day, "live")
    if quota["blocked"] or quota["remaining"] < 2:
        return 0, quota["blocked"] or "盘中人气榜剩余分页额度不足"
    template = popularity_prompt(db)
    with track_requests(db, day, "live"):
        rows = fetch_popularity_on(day, market_now=now if market_verified else None, template=template, live=True)
    reused = _live_reuse(rows, day, quote_rows or {}, recall_rows or {}, market_verified=market_verified)
    captured_at = datetime.now(timezone.utc)
    stocks, members = _snapshot_rows(db, day, rows, captured_at, current=True)

    def fields(row):
        return {c.name: getattr(row, c.name) for c in row.__table__.columns
                if c.name not in ("id", "date", "trade_date", "captured_at")}

    payload = {"date": day.isoformat(), "captured_at": captured_at.isoformat(),
               "stocks": [fields(s) for s in stocks], "members": [fields(m) for m in members], "reused": reused}
    config = db.query(AppConfig).filter_by(key=LIVE_KEY).first()
    value = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if config is None:
        db.add(AppConfig(key=LIVE_KEY, value=value))
    else:
        config.value = value
    db.commit()
    if coverage is not None:
        counts = Counter(k for r in rows for k in QUOTE_FIELDS if r[k] is not None)
        coverage.update({k: counts[k] for k in QUOTE_FIELDS},
                        reused_quotes=sum(bool(entry["quotes"]) for entry in reused.values()),
                        reused_metrics=sum(bool(entry["metrics"]) for entry in reused.values()))
    return len(stocks), None


def _live_reuse(rows, day, quote_rows, recall_rows, *, market_verified):
    """Only reuse same-session results already acquired by this update, never fetch."""
    out = {}
    for row in rows:
        code = row["stock_code"]
        existing = quote_rows.get(code, {})
        recall = recall_rows.get(code, {})
        quotes, metrics = {}, {}
        for source, facts in (("daily_update_quote", existing), ("core_recall", recall)):
            if facts.get("data_date") != day:
                continue
            for field in QUOTE_FIELDS:
                # These two current-value sources can include fields without dates.
                if not market_verified and field not in facts.get("dated_quotes", ()):
                    continue
                value = prompt_api.cn_number(facts.get(field))
                if row[field] is None and field not in quotes and value is not None:
                    quotes[field] = {"value": value, "source": source}
            for key, raw in facts.get("metrics", {}).items():
                value = prompt_api.cn_number(raw)
                if value is not None:
                    metrics.setdefault(key, value)
        if quotes or metrics:
            out[code] = {"quotes": quotes, "metrics": metrics}
    return out


def _read_live_popularity(db, as_of):
    row = db.query(AppConfig.value).filter_by(key=LIVE_KEY).scalar()
    if not row:
        return None
    try:
        payload = json.loads(row)
        if payload["date"] != as_of.isoformat():
            return None
        captured_at = datetime.fromisoformat(payload["captured_at"])
        stocks = [PopularityStockDaily(date=as_of, **s) for s in payload["stocks"]]
        if not complete_rows(stocks):
            return None
        return {"captured_at": captured_at, "stocks": stocks, "reused": payload.get("reused", {}),
                "members": [PopularityStockSectorDaily(trade_date=as_of, captured_at=captured_at, **m)
                            for m in payload["members"]]}
    except (ValueError, TypeError, KeyError):
        return None


def quote_coverage(db: Session, day: date) -> dict:
    rows = _rankings(db, day)
    quotes = DailyQuotes(db, day, [r.stock_code for r in rows], rows)
    counts = Counter()
    for r in rows:
        values, _ = quotes.resolve(r.stock_code)
        counts.update(k for k, value in values.items() if value is not None)
    return {"total": len(rows), **{k: counts[k] for k in QUOTE_FIELDS}}


def _rankings(db, day):
    return (db.query(PopularityStockDaily).filter_by(date=day)
            .order_by(PopularityStockDaily.rank).all()) if day else []


def pending_quote_fields(db: Session, day: date) -> dict[str, set[str]]:
    """纯读库；资源紧张时固定先补昨榜缺的涨幅。"""
    rows = _rankings(db, day)
    current = rows if complete_rows(rows) else []
    prev_day = _previous_day(db, day)
    previous = _rankings(db, prev_day)
    previous = previous if complete_rows(previous) else []
    codes = {r.stock_code for r in [*current, *previous]}
    quotes = DailyQuotes(db, day, codes, current)
    needs = {}
    for r in previous:
        code = r.stock_code
        if code not in quotes.suspended and quotes.resolve(code)[0]["pct_change"] is None:
            needs[code] = {"pct_change"}
    for r in current:
        code = r.stock_code
        if code in quotes.suspended:
            continue
        missing = {k for k, v in quotes.resolve(code)[0].items() if v is None}
        if missing:
            needs.setdefault(code, set()).update(missing)
    return needs


def repair_popularity_quotes(db: Session, day: date, *, market_now: datetime | None = None,
                             max_requests: int = 1) -> int:
    """今日与昨榜共用一批；不改原始榜单，局部终值不进入共享日事实。"""
    if request_status(db, day, "quotes")["remaining"] == 0:
        return 0
    if market_now is not None:
        market_now = market_now.astimezone(SH_TZ) if market_now.tzinfo else market_now
        if not bar_is_settled(day, market_now):
            return 0
    needs = pending_quote_fields(db, day)
    chunk = list(needs)[:prompt_api.CODES_PER_QUERY]
    if not chunk:
        record_skip(db, day, "quotes", "no_gap")
        return 0
    if max_requests <= 0:
        record_skip(db, day, "quotes", "task_budget")
        return 0
    current_settled = _is_current_settled(day, market_now)
    keyword = prompt_api.codes_keyword(chunk, _quote_keyword(day))
    with track_requests(db, day, "quotes"):
        items, _ = prompt_api.search_all(keyword, page_size=100, max_pages=1)
        out = {}
        for item in items:
            code = str(item.get("SECURITY_CODE") or "").strip()
            if code in needs and code in chunk:
                values = {k: v for k, v in _quote_values(item, day, current_settled).items()
                          if v is not None and k in needs[code]}
                if values:
                    out[code] = values
        store_missing_quotes(db, day, out)
    return len(out)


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


def _previous_day(db, day):
    sessions = recent_sessions(db, day - timedelta(days=1), 1)
    return sessions[-1] if sessions else None


def get_previous_feedback(db, day, *, details=False, previous_dates=None, settled_only=False,
                          live_rows=None, live_reused=None):
    """与当日榜单有无无关：仅前一交易日完整榜单能定义固定样本。"""
    prev_day = _previous_day(db, day) if previous_dates is None else previous_dates.get(day)
    previous = _rankings(db, prev_day)
    out = {"date": day, "sample_date": prev_day, "effect": None, "rows": []}
    if not complete_rows(previous):
        return out
    today = _rankings(db, day) if live_rows is None else live_rows
    today = today if complete_rows(today) else []
    current = {r.stock_code for r in today}
    archive = db.get(PopularityArchive, day) if settled_only and today else None
    quotes = DailyQuotes(db, day, [r.stock_code for r in previous],
                        today if not settled_only or (archive and archive.close_confirmed) else (),
                        live=live_rows is not None, reused=live_reused)
    values, suspended = [], 0
    for r in previous:
        value, source = quotes.resolve(r.stock_code)
        pct = value["pct_change"]
        stopped = r.stock_code in quotes.suspended
        suspended += stopped
        if pct is not None:
            values.append(pct)
        if details:
            out["rows"].append({"date": day, "sample_date": prev_day, "stock_code": r.stock_code,
                                "rank": r.rank, "pct_change": pct, "source": source.get("pct_change"),
                                "status": "suspended" if stopped else "valid" if pct is not None else "missing",
                                "still_ranked": (r.stock_code in current) if today else None})
    out["effect"] = _effect(values, len(previous), suspended)
    return out


def get_popularity_stock(db: Session, code: str) -> dict | None:
    state = archive_date_state(db)
    target = state["target"] or state["cutoff"]
    sessions = recent_sessions(db, target, 20)
    by_day = defaultdict(list)
    for r in db.query(PopularityStockDaily).filter(PopularityStockDaily.date.in_(sessions)):
        by_day[r.date].append(r)
    complete = {d for d, rows in by_day.items() if complete_rows(rows)}
    ranked = {d: next((r for r in by_day[d] if r.stock_code == code), None) for d in complete}
    candidates = (db.query(PopularityStockDaily).filter_by(stock_code=code)
                  .filter(PopularityStockDaily.date <= target).order_by(PopularityStockDaily.date.desc()))
    row = next((r for r in candidates if r.date in complete or (
        r.date not in sessions and has_complete_archive(db, r.date))), None)
    if row is None:
        return None
    prior = _previous_day(db, row.date)
    prev_rank = next((r.rank for r in _rankings(db, prior) if r.stock_code == code), None) if (
        prior and (prior in complete or (prior not in sessions and has_complete_archive(db, prior)))) else None
    values, _ = DailyQuotes(db, row.date, [code], [row]).resolve(code)
    return {"date": row.date, "code": row.stock_code, "name": row.stock_name,
            "rank": row.rank, "sector_name": row.sector_name, **values,
            "calendar_behind": state["calendar_behind"],
            "rank_change": prev_rank - row.rank if prev_rank is not None else None,
            "windows": {n: {"sessions": len(sessions[-n:]), "covered": sum(d in complete for d in sessions[-n:]),
                            "appearances": sum(ranked.get(d) is not None for d in sessions[-n:])} for n in (5, 20)},
            "trend": [{"date": d, "rank": ranked[d].rank if ranked.get(d) else None,
                       "status": "ranked" if ranked.get(d) else "unranked" if d in complete else "missing"}
                      for d in sessions]}


def _effect(changes: list[float], total: int, suspended: int = 0) -> dict:
    n = len(changes)
    up, down = sum(p > 0 for p in changes), sum(p < 0 for p in changes)
    return {"total": total, "valid": n, "suspended": suspended, "up": up, "down": down,
            "missing": total - n - suspended,
            "flat": n - up - down, "avg": round(sum(changes) / n, 2) if n else None,
            "median": round(median(changes), 2) if n else None,
            "up_pct": round(100 * up / n, 1) if n else None,
            "loss_over_5_pct": round(100 * sum(p < -5 for p in changes) / n, 1) if n else None}


def archive_date_state(db: Session, now: datetime | None = None, *, close_at=(15, 30)):
    now = now or datetime.now(SH_TZ)
    if now.tzinfo is not None:
        now = now.astimezone(SH_TZ)
    # 与收盘后日更/体检同一口径；不猜没有日历/快照支持的交易日。
    cutoff = now.date() if (now.hour, now.minute) >= close_at else now.date() - timedelta(days=1)
    calendar = get_trading_days(db, cached_only=True) or []
    latest = next(iter(recent_sessions(db, cutoff, 1)), None)
    # 周末应核对至最近工作日，节假日只有日历覆盖后才能断定。
    boundary = cutoff
    while boundary.weekday() >= 5:
        boundary -= timedelta(days=1)
    behind = not calendar or calendar[-1] < boundary
    confirmed = not behind or (latest is not None and latest >= boundary)
    return {"target": latest if confirmed else None, "latest_local": latest,
            "cutoff": cutoff, "calendar_behind": behind}


def target_archive_day(db: Session, now: datetime | None = None) -> date | None:
    return archive_date_state(db, now)["target"]


def get_dated_popularity(db: Session, as_of: date | None = None, *, now: datetime | None = None):
    """Page only: select the latest locally known session; reading never triggers a fetch."""
    now = now or datetime.now(SH_TZ)
    if now.tzinfo:
        now = now.astimezone(SH_TZ)
    today = now.date()
    live = _read_live_popularity(db, today) if as_of is None or as_of == today else None
    sessions = recent_sessions(db, today, 10)
    today_started = now.time() >= LIVE_START and (
        live is not None or (bool(sessions) and sessions[-1] == today)
        or db.query(StockDailySnapshot.id).filter_by(date=today).first() is not None)
    latest = today if today_started else max((d for d in sessions if d < today), default=None)
    selected = as_of or latest
    m = PopularityStockDaily
    dates = {d for (d,) in db.query(m.date).filter(
        m.date <= (latest or today)).group_by(m.date).having(
        func.count() == TOP_LIMIT, func.count(func.distinct(m.rank)) == TOP_LIMIT,
        func.count(func.distinct(m.stock_code)) == TOP_LIMIT,
        func.min(m.rank) == 1, func.max(m.rank) == TOP_LIMIT)}
    if latest:
        dates.add(latest)
    if not selected or (latest is not None and selected > latest) or selected > today:
        return {"date": None, "target_date": selected, "latest_date": latest,
                "available_dates": sorted(dates, reverse=True), "history_days": 0, "stocks": [], "sector_groups": []}
    allow_live = bool(selected == today and today_started)
    data = get_popularity_overview(db, as_of=selected, allow_stale=False,
                                   calendar=sessions if allow_live else None,
                                   live=live if allow_live else None)
    if allow_live and data.get("dataset") != "archive":
        quota = request_status(db, today, "live")
        archive_request = request_status(db, today, "rank") if bar_is_settled(today, now) else None
        try:
            cooldown = prompt_api.rate_limit_status()["cooldown_until"]
        except (OSError, ValueError, OverflowError):
            cooldown = None
        data.update(live_requests=quota["calls"], live_request_limit=LIVE_DAILY_LIMIT, live_cooldown_until=cooldown,
                    live_status=quota["status"], live_blocked=quota["blocked"],
                    live_reason=quota["reason"], archive_status=(archive_request or {}).get("status"),
                    archive_reason=(archive_request or {}).get("reason"),
                    waiting_close=bar_is_settled(today, now))
    return {**data, "latest_date": latest, "available_dates": sorted(dates, reverse=True)}


def get_popularity_overview(db: Session, *, as_of: date | None = None, now: datetime | None = None,
                            include_stocks: bool = True, allow_stale: bool = True,
                            feedback_details: bool = False, calendar=None, previous_dates=None,
                            settled_quotes_only: bool = False, live=None) -> dict:
    state = archive_date_state(db, now) if as_of is None else {"target": as_of, "cutoff": as_of, "calendar_behind": False}
    target = state["target"]
    limit = target or state["cutoff"]
    day = None
    # 完整旧榜优先于部分新榜；没有任何完整榜时不把截断快照当作 Top200。
    if target is not None and not allow_stale:
        day = target if has_complete_archive(db, target) else None
    elif allow_stale:
        m = PopularityStockDaily
        candidates = (db.query(m.date).filter(m.date <= limit).group_by(m.date)
                      .having(func.count() == TOP_LIMIT, func.count(func.distinct(m.rank)) == TOP_LIMIT,
                              func.min(m.rank) == 1, func.max(m.rank) == TOP_LIMIT,
                              func.count(func.distinct(m.stock_code)) == TOP_LIMIT).order_by(m.date.desc()))
        day = next((d for (d,) in candidates if has_complete_archive(db, d)), None)
    # Exact-date archive always wins. This temporary overlay never enters archive lookups or exports.
    preview = live if day is None and not allow_stale and target else None
    if preview:
        day = target
    feedback = get_previous_feedback(db, target, details=feedback_details, previous_dates=previous_dates,
                                     settled_only=settled_quotes_only,
                                     live_rows=preview["stocks"] if preview else None,
                                     live_reused=preview.get("reused") if preview else None) if target else None
    status = {"target_date": target.isoformat() if target else None, "calendar_behind": state["calendar_behind"],
              "target_feedback": feedback}
    if day is None:
        return {"date": None, **status, "history_days": 0, "stocks": [], "sector_groups": []}
    history = recent_sessions(db, day, 10) if calendar is None else [d for d in calendar if d <= day][-10:]
    if preview:
        history = sorted(set(history) | {day})[-10:]
    sessions = history[-5:]
    prev_day = sessions[-2] if len(sessions) > 1 else None
    if previous_dates is not None:
        prev_day = previous_dates.get(day)
    rows = (db.query(PopularityStockDaily).filter(PopularityStockDaily.date.in_(sessions))
            .order_by(PopularityStockDaily.date, PopularityStockDaily.rank).all())
    by_day = defaultdict(list)
    for r in rows:
        by_day[r.date].append(r)
    if preview:
        by_day[day] = preview["stocks"]
    complete_days = {d for d, group in by_day.items() if complete_rows(group)}
    history_days = len(complete_days)
    previous = {r.stock_code: r.rank for r in by_day[prev_day]} if prev_day in complete_days else None
    appearances = Counter(r.stock_code for d in complete_days for r in by_day[d])
    current = by_day[day]
    archive = None if preview else db.get(PopularityArchive, day)
    daily = DailyQuotes(db, day, [r.stock_code for r in current],
                        current if not settled_quotes_only or (archive and archive.close_confirmed) else (),
                        live=bool(preview), reused=preview.get("reused") if preview else None)
    stocks = []
    for r in current:
        prev_rank = (previous or {}).get(r.stock_code)
        snap = daily.snapshots.get(r.stock_code)
        fact = daily.facts.get(r.stock_code)
        quotes, sources = daily.resolve(r.stock_code)
        metrics = {key: getattr(snap, attr, None) for key, attr in (
            ("today_board_count", "board_count"), ("limit_up_days_10d", "limit_up_days_10d"),
            ("limit_up_days_20d", "limit_up_days_20d"), ("pct_change_10d", "pct_change_10d"),
            ("pct_change_20d", "pct_change_20d"), ("pct_change_60d", "pct_change_60d"),
            ("leader_score", "leader_score"), ("risk_score", "risk_score"),
        )}
        for key in ("pct_change_10d", "pct_change_20d", "pct_change_60d"):
            if metrics[key] is None:
                metrics[key] = getattr(fact, key, None)
        metric_sources = {}
        if preview:
            for key, value in preview.get("reused", {}).get(r.stock_code, {}).get("metrics", {}).items():
                if key in metrics and metrics[key] is None:
                    metrics[key] = value
                    metric_sources[key] = "core_recall"
        s = {"code": r.stock_code, "name": r.stock_name, "rank": r.rank,
             **quotes, "quote_sources": sources, "suspended": r.stock_code in daily.suspended, "metrics": metrics,
             **({"metric_sources": metric_sources} if metric_sources else {}),
             "market": r.market, "sector_code": r.sector_code, "sector_name": r.sector_name,
             "rank_change": prev_rank - r.rank if prev_rank is not None else None,
             "appearances_5d": appearances[r.stock_code] if history_days == 5 else None,
             "is_new": prev_rank is None if previous is not None else None}
        stocks.append(s)
    views = sector_views(db, day, sessions, by_day, complete_days, stocks, history,
                         include_migration_codes=feedback_details, verify_previous=previous_dates is not None,
                         previous_date=prev_day, live_members=preview["members"] if preview else None)
    coverage = {"total": len(stocks), **{
        field: sum(s[field] is not None for s in stocks) for field in QUOTE_FIELDS
    }}
    effects = {}
    current_by_code = {s["code"]: s for s in stocks}
    for n in (200, 50, 20):
        sample = stocks[:n]
        effects[f"top{n}"] = _effect([s["pct_change"] for s in sample if s["pct_change"] is not None],
                                    len(sample), sum(s["suspended"] for s in sample))
    effects["previous"] = (feedback if target == day else get_previous_feedback(db, day))["effect"]
    top20, top200 = effects["top20"], effects["top200"]
    premium = round(top20["avg"] - top200["avg"], 2) if all(
        s["valid"] >= 0.8 * s["total"] and s["avg"] is not None for s in (top20, top200)) else None
    recap_moves = {}
    for mode, view in views.items():
        confirmed = [g for g in view["groups"] if g["migration"]["status"] == "confirmed"]
        def names(groups):
            return [{"name": g["name"], "weight_change": g["migration"]["weight_change"]} for g in groups[:3]]

        recap_moves[mode] = {
            "emerging": names([g for g in confirmed if g["migration"]["lifecycle"] == "emerging"]),
            "gone": names(view["departed"]),
            "rising": names(sorted((g for g in confirmed if g["migration"]["lifecycle"] == "continuing"
                                    and g["migration"]["weight_change"] > 0),
                                   key=lambda g: -g["migration"]["weight_change"])),
            "falling": names(sorted((g for g in confirmed if g["migration"]["lifecycle"] == "continuing"
                                     and g["migration"]["weight_change"] < 0),
                                    key=lambda g: g["migration"]["weight_change"])),
        }
    return {"date": day.isoformat(), **status,
            "dataset": "intraday" if preview else "archive",
            "captured_at": preview["captured_at"] if preview else archive.captured_at if archive else None,
            "previous_date": prev_day.isoformat() if prev_day else None,
            "close_confirmed": archive.close_confirmed if archive else None,
            "history_days": history_days, "stocks": stocks if include_stocks else [],
            "archive_source": archive.source if archive else None,
            "sector_groups": views["primary"]["groups"], "sector_views": views, "quote_coverage": coverage,
            "sector_moves": recap_moves,
            "effects": effects, "core_premium": premium,
            "total_amount": sum(s["amount"] or 0 for s in stocks) if coverage["amount"] else None,
            "classified_count": sum(bool(s["sector_code"] and s["sector_name"]) for s in stocks),
            "new_count": sum(s["is_new"] is True for s in stocks) if previous is not None else None,
            "exit_count": len(previous.keys() - current_by_code.keys()) if previous is not None else None}
