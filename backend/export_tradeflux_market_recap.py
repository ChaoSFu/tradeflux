#!/usr/bin/env python3
"""TradeFlux market recap export.
Run from the TradeFlux backend directory, with its existing Python environment.
Default: local read-only DB export and local Fuyao parquet slices; no network.
Optional: --include-plan (own locked market plan, sanitized). Refresh archives separately.
"""
import argparse
import csv
import json
import sys
import tempfile
import zipfile
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SH = ZoneInfo("Asia/Shanghai")
LIGHT_TABLES = {
    "index_daily_snapshots": ("date", "index_code", "index_name", "open", "high", "low",
                              "close", "pct_change", "volume", "amount", "updated_at"),
    "market_breadth_daily": ("date", "deal_amount", "deal_amount_hsj", "up_count", "flat_count",
                             "down_count", "limit_up_count", "limit_down_count", "up_buckets",
                             "down_buckets", "updated_at"),
    "sector_index_daily": ("date", "sector_code", "open", "high", "low", "close", "pct_change",
                           "volume", "amount", "updated_at"),
}

# Explicit allowlist. No app_config, account, transaction journal or credentials.
# Scope-specific results are deliberately preserved without pretending to be full market.
DATE_TABLES = {
    "index_daily_snapshots": "date",
    "market_breadth_daily": "date",
    "market_effect_daily": "trade_date",
    "cohort_outcome_quotes": "trade_date",
    "daily_reviews": "date",
    "limit_up_daily_details": "trade_date",
    "broken_board_daily_details": "trade_date",
    "sector_index_daily": "date",
    "sector_daily_snapshots": "date",
    "stock_daily_snapshots": "date",
    "stock_suspension_days": "date",
    "leader_cycle_snapshots": "date",
    "market_popular_core_runs": "trade_date",
    "market_popular_core_daily": "trade_date",
    "leader_activation_events": "trade_date",
    "turnover_pool_daily": "date",
    "popularity_stock_daily": "date",
    "popularity_archive": "date",
    "popularity_stock_sector_daily": "trade_date",
    "stock_day_facts": "trade_date",
    "large_cap_market_daily": "trade_date",
    "large_cap_sync_batch": "trade_date",
}
# Current dimensions only; not point-in-time membership or historical ST labels.
DIMENSIONS = {
    "stocks": ("id", "code", "name", "market", "ipo_date", "is_st",
               "is_new_stock", "primary_sector_id", "primary_sector_name", "updated_at"),
    "sectors": ("id", "code", "name", "sector_type", "stock_count", "is_watched",
                "updated_at"),
    "stock_sector_relations": ("id", "stock_id", "sector_id", "is_leader", "is_core",
                               "is_compensation", "created_at"),
}
RADAR_EVENT_FIELDS = ("timestamp", "stock_code", "sector_id", "theme_id", "sector_phase",
                      "leader_type", "leader_rank", "setup_state", "structural_state",
                      "old_state", "new_state", "price", "prev_close", "recovery_high",
                      "pullback_low", "trigger_reasons", "block_reasons", "data_freshness",
                      "formula_version")
SCOPE_NOTES = [
    "stock_daily_snapshots: tracked candidate stocks, NOT all A-shares; respect is_settled.",
    "stock_day_facts: on-demand coverage, NOT all A-shares; respect settled.",
    "large_cap_market_daily: since 2026-11-25 mainly market-cap >=300 yi CNY; use large_cap_sync_batch.universe_floor_yi for actual scope and batch status.",
    "market_breadth_daily: breadth aggregates include SH/SZ/BJ, deal_amount is SH/SZ; deal_amount_hsj includes BJ. Official amount may be delayed.",
    "Current dimension files are not historical snapshots; stock_sector_relations does not retain point-in-time membership.",
    "popularity_stock_daily: Eastmoney rank 1–200; amount in CNY, NULL means unknown. popularity_archive records capture provenance for new archives.",
    "Limit-up/broken-board details may be incomplete or intraday; inspect refreshed_at/source_trade_date, absence does NOT imply zero events.",
    "A full-market daily-K parquet archive may be stale; recent dump is at most about 10 trading sessions. Files remain separate; deduplicate by thscode/date_ms.",
    "Unadjusted price/volume can be affected by corporate actions. Do not infer exact previous close, adjusted returns or limit prices when missing.",
    "No full historical minute bars or comprehensive verified news feed exported. limit_reason/limit_content are attribution hints, not verified news.",
    "Units are source-specific: e.g. large_cap_market_daily/stock_day_facts and popular-core amount in 100m CNY; index_daily_snapshots/market_breadth_daily/stock_daily_snapshots/turnover_pool_daily amount in CNY.",
    "Index bars, breadth and cached market-effect/review rows have no per-field closing confirmation. Presence and updated_at are not proof of settlement.",
    "Timestamps without a timezone retain the database value. Board refresh and radar detection times use the application Shanghai-local convention.",
    "Derived popularity quote statistics use settled local quotes or a close-confirmed ranking archive. A complete unconfirmed archive can define a rank cohort but its raw quotes are not treated as closing values.",
    "turnover_pool_daily: archived screening selection, without a closing flag; raw pct_change can encode missing as zero. Use derived settled-quote sample for reliable returns.",
    "Popularity sector index return is separate from sample return; concept membership overlaps. Do not add counts or amounts across concepts.",
    "For yesterday's frozen sector follow-through: join previous-date member_codes/core_labels to today's popularity_cohort_outcome by sample_date + stock_code. Keep members even if still_ranked is false; unknown stays unknown.",
    "Mainline radar is a recomputation using current watched sectors and current stock-sector relations, not an archived intraday judgment.",
    "Buy-identification market/sector/leader transitions are not comprehensively archived; weak_to_strong_events contains only existing state-change detections.",
]


def jdefault(x):
    if isinstance(x, (date, datetime, time)):
        return x.isoformat()
    return str(x)


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=jdefault),
                    encoding="utf-8")


def cell(v):
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v, ensure_ascii=False, default=jdefault)
    if isinstance(v, (date, datetime, time)):
        return v.isoformat()
    return v


def date_coverage(counts, expected, target):
    ds = sorted(counts)
    target_rows = counts.get(target.isoformat(), 0)
    return {"status": ("present_not_verified" if target_rows else
                       "stale_or_no_target_rows" if ds else "empty"),
            "min_date": ds[0] if ds else None, "max_date": ds[-1] if ds else None,
            "target_rows": target_rows, "rows_by_date": dict(sorted(counts.items())),
            "missing_dates": [d for d in expected if d.isoformat() not in counts]}


def export_sql(conn, table, stmt, dst, date_col, target, expected=(), *, timestamp=False):
    count, per_date = 0, Counter()
    updates, settlement, target_members, source_dates = {}, Counter(), set(), Counter()
    with dst.open("w", encoding="utf-8", newline="") as f:
        result = conn.execute(stmt.execution_options(stream_results=True))
        try:
            keys = list(result.keys())
            writer = csv.writer(f)
            writer.writerow((["trade_date"] if timestamp else []) + keys)
            for row in result:
                prefix = []
                if date_col:
                    data = row._mapping
                    v = data[date_col]
                    if timestamp:
                        v = (v.astimezone(SH) if v.tzinfo else v).date()
                        if v not in expected:
                            continue
                        prefix = [v.isoformat()]
                    per_date[str(v)] += 1
                    if v == target or str(v) == target.isoformat():
                        if table in LIGHT_TABLES:
                            key = data.get("index_code") or data.get("sector_code")
                            if key and data.get("close") is not None:
                                target_members.add(key)
                        for field in ("updated_at", "created_at", "fetched_at", "refreshed_at",
                                      "captured_at", "confirmed_at", "timestamp"):
                            if data.get(field) is not None:
                                updates[field] = max(updates.get(field, ""), cell(data[field]))
                        for field in ("is_settled", "bar_settled", "settled", "close_confirmed"):
                            if field in data:
                                flag = data[field]
                                settlement[f"{field}:{'unknown' if flag is None else str(bool(flag)).lower()}"] += 1
                        if "source_trade_date" in data:
                            src = data["source_trade_date"]
                            source_dates["unknown" if src is None else
                                         "matches" if str(src) == target.isoformat() else "mismatch"] += 1
                writer.writerow(prefix + [cell(v) for v in row])
                count += 1
        finally:
            result.close()
    coverage = date_coverage(per_date, expected, target) if date_col else {
        "status": "ok_current_metadata" if count else "empty"}
    if table in ("index_daily_snapshots", "sector_index_daily"):
        coverage["target_distinct_codes_with_close"] = len(target_members)
        if table == "index_daily_snapshots":
            coverage["target_index_codes_with_close"] = sorted(target_members)
    return {"table": table, "file": dst.name, "rows": count, **coverage,
            "date_column": "trade_date" if timestamp else date_col,
            "columns": (["trade_date"] if timestamp else []) + keys,
            "target_latest_timestamps": updates, "target_settlement_flags": dict(settlement),
            "target_source_date_checks": dict(source_dates)}


def export_popularity_summary(db, days, dst, analyses=None):
    """复用页面口径，但缺失日期绝不拿旧榜代替；只读、不发外部请求。"""
    from app.services.popularity_service import get_popularity_overview

    fields = ["date", "cohort", "sample_date", "status", "total", "valid", "suspended", "missing",
              "up", "flat", "down", "avg", "median", "up_pct", "loss_over_5_pct",
              "new_count", "exit_count", "close_confirmed", "core_premium"]
    with dst.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        for d in days:
            day = analyses[d] if analyses is not None else get_popularity_overview(
                db, as_of=d, include_stocks=False, allow_stale=False)
            for cohort in ("top200", "top50", "top20", "previous"):
                previous = day.get("target_feedback") or {}
                result = previous.get("effect") if cohort == "previous" else day.get("effects", {}).get(cohort)
                status = ("missing_archive" if result is None else "no_valid_quotes" if not result["valid"]
                          else "partial" if result["missing"] else "ok")
                writer.writerow({"date": d, "cohort": cohort, "status": status,
                                 "sample_date": (previous.get("sample_date") if cohort == "previous" else d),
                                 "new_count": day.get("new_count"), "exit_count": day.get("exit_count"),
                                 "close_confirmed": day.get("close_confirmed"),
                                 "core_premium": day.get("core_premium"), **(result or {})})
    return {"table": "popularity_summary_daily", "file": dst.name, "rows": len(days) * 4,
            "status": "derived", "date_column": "date", "columns": fields}


def export_popularity_details(db, days, dst, analyses, *, feedback_included=False):
    from app.services.popularity_service import get_previous_feedback

    specs = {
        "popularity_sector_daily": ["date", "mode", "code", "name", "index_code", "popularity_rank",
                                    "popularity", "count", "top20_count", "top50_count", "up_count",
                                    "flat_count", "down_count", "avg_pct_change", "valid_count",
                                    "sector_pct", "total_amount", "migration_status", "reason", "lifecycle",
                                    "coverage_today", "coverage_previous", "rank_change", "weight_change",
                                    "count_change", "entered", "exited", "membership_added", "membership_removed",
                                    "membership_unknown", "core_labels", "core_strength", "row_kind",
                                    "member_codes", "entered_codes", "exited_codes", "trend", "new_count",
                                    "is_watched", "archive_source", "close_confirmed"],
        "popularity_cohort_outcome": ["date", "sample_date", "stock_code", "rank", "pct_change",
                                     "source", "status", "still_ranked"],
        "popularity_effective_stocks": ["trade_date", "stock_code", "stock_name", "rank", "rank_change",
                                       "appearances_5d", "is_new", "pct_change", "amount", "turnover_rate",
                                       "pct_change_source", "amount_source", "turnover_rate_source",
                                       "suspended", "status", "metrics", "sector_code", "sector_name"],
    }
    ledgers = {key: [] for key in specs}
    for d in days:
        overview = analyses[d]
        for mode, view in overview.get("sector_views", {}).items():
            for kind in ("groups", "departed", "comparisons_only"):
                for g in view[kind]:
                    comparison = g["migration"] or {}
                    ledgers["popularity_sector_daily"].append({
                        **g, **comparison, "date": d, "mode": mode, "row_kind": kind,
                        "migration_status": comparison.get("status"),
                        "archive_source": overview.get("archive_source"),
                        "close_confirmed": overview.get("close_confirmed")})
        for s in overview["stocks"]:
            sources = s["quote_sources"]
            status = ("suspended" if s["suspended"] else "ok" if len(sources) == 3
                      else "partial" if sources else "no_valid_quotes")
            ledgers["popularity_effective_stocks"].append({
                **s, "trade_date": d, "stock_code": s["code"], "stock_name": s["name"], "status": status,
                **{f"{k}_source": v for k, v in sources.items()},
            })
        feedback = (overview["target_feedback"] if feedback_included else get_previous_feedback(db, d, details=True))
        ledgers["popularity_cohort_outcome"].extend(feedback["rows"])
    for key, fields in specs.items():
        file = dst / f"{key}.csv"
        with file.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(fields)
            writer.writerows([cell(row.get(k)) for k in fields] for row in ledgers[key])
        counts = Counter(row[fields[0]].isoformat() for row in ledgers[key])
        yield {"file": file.name, "table": key, "rows": len(ledgers[key]),
               **date_coverage(counts, days, days[-1]), "date_column": fields[0], "columns": fields}


def _pick_strings(data, keys):
    return {k: data[k] for k in keys if isinstance(data, dict) and isinstance(data.get(k), str)}


SCENARIO_FIELDS = {
    "A": ("trigger", "attributes", "sector_confirm", "watch_stocks", "weak_resonance", "overheat"),
    "B": ("reseal", "strong_peers", "successor", "keep_watching"),
    "C": ("logic_invalid", "pause", "drop_stocks", "independent"),
    "N": ("new_core", "same_mainline", "regroup", "evidence", "verify_by"),
}


def sanitize_plan(row, target, previous):
    dt = row.get("locked_at")
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt and dt.tzinfo:
        dt = dt.astimezone(SH).replace(tzinfo=None)
    if (row["recap_date"] != previous or row.get("target_trade_date") not in (None, target)
            or not dt or not datetime.combine(previous, time(15)) <= dt < datetime.combine(target, time(9, 15))):
        return None
    p = row.get("payload") or {}
    if isinstance(p, str):
        p = json.loads(p)
    rec = p.get("recap") or {}
    chosen = _pick_strings(rec, ("market_posture", "evidence_note"))
    for k in ("invalidation", "key_points"):
        chosen[k] = [x for x in (rec.get(k) or []) if isinstance(x, str)]
    chosen["flat_plan"] = rec.get("flat_plan") is True
    for k, allowed in (("market_evidence", ("key", "label", "value")),
                       ("sector_picks", ("code", "name", "tier", "state_label"))):
        chosen[k] = [fields for x in (rec.get(k) or []) if (fields := _pick_strings(x, allowed))]
    def scenario(data):
        return {k: fields for k, keys in SCENARIO_FIELDS.items()
                if (fields := _pick_strings(data.get(k), keys))}
    scenarios = rec.get("scenarios") or {}
    chosen["scenarios"] = scenario(scenarios)
    chosen["scenarios"]["by_leader"] = {
        code: scenario(data) for code, data in (scenarios.get("by_leader") or {}).items()
        if len(code) == 6 and code.isascii() and code.isdigit() and isinstance(data, dict)}
    # Exclude risk budget, positions, stops, trade journal and private account identifiers.
    plans = [_pick_strings(plan, ("stock_code", "stock_name", "sector_name", "leader_code", "reason",
                                  "watch_trigger", "entry_trigger", "invalidation", "observe_until"))
             for plan in (p.get("plans") or []) if isinstance(plan, dict) and plan.get("stock_code")]
    return {
        "recap_date": row["recap_date"], "version": row["version"], "locked_at": dt,
        "stored_target_trade_date": row.get("target_trade_date"),
        "target_is_provisional": row.get("target_is_provisional"),
        "calendar_target_trade_date": target, "pre_open": True,
        "market_judgment": chosen, "focus_candidates": plans,
    }


def extract_parquet(src, dst, start, end):
    """Stream rows by day; never decode a whole 10-year archive."""
    if not src.exists():
        return {"file": dst.name, "status": "missing_local_file", "rows": 0}
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.parquet as pq

    pf = pq.ParquetFile(src, buffer_size=8 << 20, pre_buffer=False)
    columns = [c for c in ("thscode", "currency", "interval", "adjusted", "date_ms",
                           "open_price", "high_price", "low_price", "close_price",
                           "volume", "turnover") if c in pf.schema_arrow.names]
    if not {"thscode", "date_ms", "close_price"}.issubset(columns):
        raise ValueError("Required parquet fields unavailable")
    lo_ms = int(datetime.combine(start, time.min, tzinfo=SH).timestamp() * 1000)
    hi_ms = int(datetime.combine(end + timedelta(days=1), time.min, tzinfo=SH).timestamp() * 1000)
    writer = None
    counts = Counter()
    n = 0
    try:
        for batch in pf.iter_batches(batch_size=65536, columns=columns, use_threads=False):
            ms = batch.column(batch.schema.get_field_index("date_ms"))
            filt = pc.and_(pc.greater_equal(ms, lo_ms), pc.less(ms, hi_ms))
            b = batch.filter(filt)
            if not b.num_rows:
                continue
            if writer is None:
                writer = pq.ParquetWriter(dst, b.schema, compression="zstd")
            writer.write_table(pa.Table.from_batches([b]))
            n += b.num_rows
            for v in pc.value_counts(b.column(b.schema.get_field_index("date_ms"))).to_pylist():
                d = datetime.fromtimestamp(v["values"] / 1000, tz=SH).date().isoformat()
                counts[d] += v["counts"]
    finally:
        if writer is not None:
            writer.close()
    days = sorted(counts)
    return {"file": dst.name, "status": "ok" if counts.get(end.isoformat()) else ("stale_or_no_target_rows" if n else "no_rows_in_window"),
            "rows": n, "min_date": days[0] if days else None, "max_date": days[-1] if days else None,
            "target_rows": counts.get(end.isoformat(), 0), "rows_by_date": dict(sorted(counts.items())),
            "columns": columns}


def main(argv=None, *, now=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--date", type=date.fromisoformat,
                    help="Target trading date YYYY-MM-DD; defaults to the latest locally known closed session")
    ap.add_argument("--sessions", type=int, default=20, help="Detail trading sessions including target")
    ap.add_argument("--out", type=Path, default=Path("exports"), help="ZIP output directory")
    ap.add_argument("--include-plan", action="store_true", help="Include only own previous locked market plan fields")
    ap.add_argument("--fetch-recent", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--skip-parquet", action="store_true", help="Skip full-market local parquet")
    args = ap.parse_args(argv)
    if args.fetch_recent:
        ap.error("--fetch-recent is no longer supported by the offline exporter. Update local archives separately.")
    if not 2 <= args.sessions <= 180:
        ap.error("--sessions must be between 2 and 180")
    today = (now or datetime.now(SH)).astimezone(SH)
    cutoff = today.date() if today.time() >= time(15, 0) else today.date() - timedelta(days=1)
    if args.date and args.date > cutoff:
        ap.error("Target date has not closed yet.")
    root = Path.cwd()
    if not (root / "app" / "config.py").is_file():
        ap.error("Run this script from TradeFlux/backend (where app/config.py and .env are).")
    sys.path.insert(0, str(root))
    from sqlalchemy import create_engine, inspect, MetaData, Table, select, text
    from sqlalchemy.orm import Session
    from app.config import settings

    engine = create_engine(settings.DATABASE_URL, echo=False, pool_pre_ping=True)
    args.out.mkdir(parents=True, exist_ok=True)
    stamp = today.strftime("%Y%m%d_%H%M%S")
    manifest = {"export_version": 2, "closing_cutoff_date": cutoff,
                "exported_at_shanghai": today, "tables": [], "parquet": [], "notes": SCOPE_NOTES,
                "call_external_api_requested": False}
    with tempfile.TemporaryDirectory(prefix="tradeflux_recap_") as tmp:
        tmp = Path(tmp)
        with engine.connect() as conn:
            with conn.begin():
                # PostgreSQL actually enforces read-only; SQLite blocks data changes on this connection.
                if engine.dialect.name == "postgresql":
                    conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
                elif engine.dialect.name == "sqlite":
                    conn.execute(text("PRAGMA query_only=ON"))
                existing = set(inspect(conn).get_table_names())
                md = MetaData()
                def tbl(name):
                    return Table(name, md, autoload_with=conn, resolve_fks=False)
                def add_section(name, dependencies, export):
                    missing = sorted(set(dependencies) - existing)
                    dst = tmp / f"{name}.json"
                    info = {"table": name}
                    if missing:
                        info.update(status="missing_dependency", dependencies=missing)
                    else:
                        try:
                            with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                                payload, meta = export(db)
                                write_json(dst, payload)
                            info.update(file=dst.name, **meta)
                        except Exception as exc:
                            dst.unlink(missing_ok=True)
                            info.update(status="error", error_type=type(exc).__name__)
                    manifest["tables"].append(info)

                index_days, cached = set(), []
                if "index_daily_snapshots" in existing:
                    idx = tbl("index_daily_snapshots")
                    index_days = {date.fromisoformat(d) if isinstance(d, str) else d for d in
                                  conn.execute(select(idx.c.date).where(
                                      idx.c.index_code == "000001", idx.c.date <= (args.date or cutoff),
                                      idx.c.close > 0)).scalars()}
                if "app_config" in existing:
                    from app.services.trading_calendar import _read_cache
                    with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                        cached = _read_cache(db)
                calendar = sorted({d for d in cached if d <= (args.date or cutoff)} | index_days)
                auto = args.date is None
                if auto and calendar:
                    args.date = calendar[-1]
                    print(f"自动选择最近已知收盘交易日：{args.date}"
                          f"（{'本地交易日历' if args.date in cached else '本地上证日线'}）")
                if not args.date or args.date not in calendar:
                    raise SystemExit(f"No local evidence of a closed trading session for {args.date or cutoff}.")
                days = calendar[-args.sessions:]
                light_days = calendar[-65:]
                boundary = args.date
                if auto:
                    boundary = cutoff
                    while boundary.weekday() >= 5:
                        boundary -= timedelta(days=1)
                coverage_behind = args.date < boundary and (not cached or cached[-1] < boundary)
                if coverage_behind:
                    print(f"本地日历覆盖可能滞后：无法确认 {args.date} 后到 {boundary} 是否还有交易日。")
                # Outside authoritative cached coverage, a gap between two observed bars
                # may hide an unrecorded session. Do not label a cohort as T-1 there.
                previous = {d: p for p, d in zip(calendar, calendar[1:])
                            if (cached and cached[0] <= p < d <= cached[-1])
                            or all((p + timedelta(days=i)).weekday() >= 5
                                   for i in range(1, (d - p).days))}
                outzip = args.out / f"tradeflux_market_recap_{args.date.isoformat()}_{stamp}.zip"
                manifest["target_date"] = args.date
                start, prev = days[0], previous.get(args.date)
                manifest.update({"start_date": start, "previous_trade_date": prev,
                                 "requested_sessions": args.sessions, "available_sessions": len(days),
                                 "trading_dates": days, "light_history_trading_dates": light_days,
                                 "calendar": {"selection": "auto" if auto else "explicit",
                                              "target_evidence": "cached_calendar" if args.date in cached else "local_index",
                                              "cached_first": cached[0] if cached else None,
                                              "cached_last": cached[-1] if cached else None,
                                              "latest_weekday_to_verify": boundary,
                                              "possibly_behind": coverage_behind,
                                              "missing_shanghai_close_dates": [d for d in light_days if d not in index_days],
                                              "outside_cached_dates": [d for d in light_days
                                                                       if not cached or not cached[0] <= d <= cached[-1]],
                                              "unverified_previous_dates": [d for d in days if d not in previous]}})
                print(f"Export {start} through {args.date}: {len(days)} detail trading sessions.")
                for name, date_col in list(DATE_TABLES.items()) + [(n, None) for n in DIMENSIONS]:
                    dst = tmp / ("popularity_sector_membership.csv" if name == "popularity_stock_sector_daily" else f"{name}.csv")
                    if name not in existing:
                        manifest["tables"].append({"table": name, "status": "missing_table", "rows": 0})
                        continue
                    try:
                        # Isolate failure of any optional/legacy table so remaining tables still export.
                        with conn.begin_nested():
                            t = tbl(name)
                            if date_col:
                                if date_col not in t.c:
                                    raise ValueError("expected date column missing")
                                # Debug errors/warnings may contain request details; exclude them from the bundle.
                                selected = [c for c in t.c if not (name == "large_cap_sync_batch" and c.name in ("error", "warnings"))]
                                stmt = select(*selected).where(t.c[date_col].in_(days)).order_by(t.c[date_col])
                            else:
                                cols = [t.c[c] for c in DIMENSIONS[name] if c in t.c]
                                stmt = select(*cols)
                            info = export_sql(conn, name, stmt, dst, date_col, args.date, days)
                            if name in LIGHT_TABLES:
                                light = tmp / f"{name}_history_65d.csv"
                                light_stmt = select(*(t.c[k] for k in LIGHT_TABLES[name] if k in t.c)).where(
                                    t.c[date_col].in_(light_days)).order_by(t.c[date_col])
                                light_info = export_sql(conn, name, light_stmt, light, date_col, args.date, light_days)
                        manifest["tables"].append(info)
                        if name in LIGHT_TABLES:
                            manifest["tables"].append({**light_info, "window": "light_history"})
                        print(f"  {name}: {info['rows']} rows ({info['status']})")
                    except Exception as exc:
                        dst.unlink(missing_ok=True)
                        if name in LIGHT_TABLES:
                            (tmp / f"{name}_history_65d.csv").unlink(missing_ok=True)
                        # Do not write raw exception strings; they may include connection metadata.
                        manifest["tables"].append({"table": name, "status": "error", "error_type": type(exc).__name__})
                        print(f"  {name}: {type(exc).__name__}, skipped")
                required = {"popularity_stock_daily", "popularity_archive", "popularity_stock_sector_daily", "app_config",
                            "stocks", "stock_daily_snapshots", "stock_day_facts", "stock_suspension_days",
                            "sector_index_daily", "large_cap_market_daily", "large_cap_sync_batch", "cohort_outcome_quotes",
                            "popularity_quote_daily"}
                if required <= existing:
                    dst = tmp / "popularity_summary_daily.csv"
                    try:
                        from app.services.popularity_service import get_popularity_overview
                        with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                            analyses = {d: get_popularity_overview(
                                db, as_of=d, allow_stale=False, feedback_details=True, calendar=calendar,
                                previous_dates=previous, settled_quotes_only=True) for d in days}
                            stats = [export_popularity_summary(db, days, dst, analyses)]
                            stats.extend(export_popularity_details(db, days, tmp, analyses, feedback_included=True))
                        manifest["tables"].extend(stats)
                    except Exception as exc:
                        for filename in ("popularity_summary_daily.csv", "popularity_sector_daily.csv",
                                         "popularity_cohort_outcome.csv", "popularity_effective_stocks.csv"):
                            (tmp / filename).unlink(missing_ok=True)
                        manifest["tables"].append({"table": "popularity_summary_daily", "status": "error",
                                                   "error_type": type(exc).__name__})
                else:
                    manifest["tables"].append({"table": "popularity_derived", "status": "missing_dependency",
                                               "dependencies": sorted(required - existing)})

                def environment(db):
                    from app.services.recap_export_facts import market_environment
                    payload = market_environment(db, days, previous)
                    target = payload["rows"][-1]
                    return payload, {"status": "derived_with_sample_coverage", "rows": len(days),
                                     "target_breadth_fields_present": [k for k, v in target["breadth"].items()
                                                                       if v is not None],
                                     "target_median_interval_status": target["median_interval"]["status"],
                                     "target_settled_tracked_count": target["tracked_pool"]["settled_track_count"],
                                     "target_previous_cohort_date": target["tracked_pool"]["sample_date"]}

                add_section("market_environment_daily", {"market_breadth_daily", "daily_reviews",
                            "cohort_outcome_quotes", "limit_up_daily_details", "broken_board_daily_details",
                            "leader_cycle_snapshots", "turnover_pool_daily", "stock_daily_snapshots", "stocks"},
                            environment)

                def mainline(db):
                    from app.services.sector_mainline_service import get_sector_mainline_state
                    result = get_sector_mainline_state(db, as_of=args.date, now=today, export_calendar=calendar)
                    state_date = result["state_date"]
                    state = ("missing" if not state_date else "stale" if state_date != args.date.isoformat()
                             else "target_day_recomputed")
                    meta = {"status": state, "state_date": state_date, "rows": len(result["sectors"])}
                    return {"target_date": args.date, **meta, "membership_scope": "current_watched_relations",
                            "source": "sector_mainline_service.get_sector_mainline_state",
                            "result": result}, meta

                add_section("sector_mainline_target", {"sectors", "stock_sector_relations",
                            "stock_daily_snapshots", "sector_index_daily", "index_daily_snapshots"}, mainline)

                def lifecycle(db):
                    from app.services.leader_cycle_effect_service import lifecycle_states_on, POOL_SCOPE
                    cal = [d for d in calendar if cached and cached[0] <= d <= cached[-1]]
                    states = lifecycle_states_on(db, [d for d in days if d in cal], calendar=cal)
                    counts = Counter(d.isoformat() for d, group in states.items() for _ in group)
                    meta = {"rows": sum(counts.values()), **date_coverage(counts, days, args.date)}
                    return {"calendar_covered": cal[-1] if cal else None, "scope": POOL_SCOPE,
                            "source": "leader_cycle_effect_service.lifecycle_states_on",
                            "state_note": "Replay may carry last valid state; use fact row bar_settled and activation events for same-day transitions.",
                            "states_by_date": {d.isoformat(): v for d, v in states.items()}}, meta

                add_section("leader_lifecycle_states", {"leader_cycle_snapshots", "stock_suspension_days"}, lifecycle)

                events = "weak_to_strong_events"
                if events in existing:
                    event_file = tmp / f"{events}.csv"
                    try:
                        with conn.begin_nested():
                            t = tbl(events)
                            stmt = select(*(t.c[k] for k in RADAR_EVENT_FIELDS if k in t.c)).where(
                                t.c.timestamp >= datetime.combine(start, time.min),
                                t.c.timestamp < datetime.combine(args.date + timedelta(days=1), time.min)
                            ).order_by(t.c.timestamp)
                            info = export_sql(conn, events, stmt, event_file, "timestamp", args.date, days, timestamp=True)
                        manifest["tables"].append({**info, "coverage_note": "Sparse detections; absence does not prove inactivity."})
                    except Exception as exc:
                        event_file.unlink(missing_ok=True)
                        manifest["tables"].append({"table": events, "status": "error", "error_type": type(exc).__name__})
                else:
                    manifest["tables"].append({"table": events, "status": "missing_table"})

                if args.include_plan and "recap_locked_versions" in existing and prev:
                    try:
                        with conn.begin_nested():
                            t = tbl("recap_locked_versions")
                            fields = ("recap_date", "version", "locked_at", "target_trade_date",
                                      "target_is_provisional", "payload")
                            q = select(*(t.c[k] for k in fields)).where(
                                t.c.owner == settings.ADMIN_USERNAME,
                                t.c.recap_date == prev,
                            ).order_by(t.c.recap_date, t.c.version)
                            rows = [plan for r in conn.execute(q).mappings()
                                    if (plan := sanitize_plan(dict(r), args.date, prev)) is not None]
                            write_json(tmp / "locked_market_plan.json", {
                                "status": "ok" if rows else "missing",
                                "note": "Only owner versions after previous close and strictly before 09:15 Shanghai (opening auction). Review free text before sharing.",
                                "versions": rows})
                        manifest["locked_plan"] = {"status": "ok" if rows else "missing", "rows": len(rows)}
                    except Exception as exc:
                        (tmp / "locked_market_plan.json").unlink(missing_ok=True)
                        manifest["locked_plan"] = {"status": "error", "error_type": type(exc).__name__}
                else:
                    manifest["locked_plan"] = {"status": "unavailable" if args.include_plan else "not_requested"}
                # No database writes; outer context commits only a read-only transaction.
        engine.dispose()

        if not args.skip_parquet:
            sources = [(root / "data/fuyao/daily-k.parquet", "fuyao_full_archive_slice.parquet"),
                       (Path(tempfile.gettempdir()) / "tradeflux_fuyao_dump/daily-k-10d.parquet",
                        "fuyao_recent_10d_slice.parquet")]
            for src, filename in sources:
                try:
                    info = extract_parquet(src, tmp / filename, start, args.date)
                    manifest["parquet"].append(info)
                    print(f"  {filename}: {info['rows']} rows ({info['status']})")
                except Exception as exc:
                    (tmp / filename).unlink(missing_ok=True)
                    manifest["parquet"].append({"file": filename, "status": "error", "error_type": type(exc).__name__})
        else:
            manifest["parquet"] = [{"status": "skipped_by_user"}]
        write_json(tmp / "export_manifest.json", manifest)
        # Create new file rather than overwriting an earlier bundle.
        with zipfile.ZipFile(outzip, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for p in sorted(tmp.iterdir()):
                if p.is_file():
                    z.write(p, p.name)
    print(f"ZIP: {outzip.resolve()} ({outzip.stat().st_size / 1048576:.2f} MiB)")
    print("Upload the ZIP, not .env or credentials. Check export_manifest.json for missing/stale data.")


if __name__ == "__main__":
    main()
