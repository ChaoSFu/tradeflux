#!/usr/bin/env python3
"""TradeFlux market recap export (schema checked against main 541cae78).
Run from the TradeFlux backend directory, with its existing Python environment.
Default: local read-only DB export and local Fuyao parquet slices; no network.
Optional: --include-plan (own locked market plan, sanitized), --fetch-recent
(existing Fuyao 10-day downloader; may use API quota and modify its local cache).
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
CHECKED_COMMIT = "541cae78f727b1adf15922065e285011922e6ef0"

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


def export_sql(conn, table, stmt, dst, date_col, target):
    count, per_date = 0, Counter()
    with dst.open("w", encoding="utf-8", newline="") as f:
        result = conn.execute(stmt.execution_options(stream_results=True))
        try:
            keys = list(result.keys())
            writer = csv.writer(f)
            writer.writerow(keys)
            for row in result:
                writer.writerow([cell(v) for v in row])
                count += 1
                if date_col:
                    v = row._mapping[date_col]
                    if v is not None:
                        per_date[str(v)] += 1
        finally:
            result.close()
    ds = sorted(per_date)
    if date_col:
        status = "ok" if per_date.get(target.isoformat()) else ("stale_or_no_target_rows" if count else "empty")
    else:
        status = "ok_current_metadata" if count else "empty"
    return {"table": table, "file": dst.name, "rows": count, "status": status,
            "date_column": date_col, "min_date": ds[0] if ds else None,
            "max_date": ds[-1] if ds else None,
            "target_rows": per_date.get(target.isoformat(), 0) if date_col else None,
            "rows_by_date": dict(sorted(per_date.items())), "columns": keys}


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


def export_popularity_details(db, days, dst, analyses):
    from app.services.popularity_service import get_previous_feedback

    specs = {
        "popularity_sector_daily": ["date", "mode", "code", "name", "index_code", "popularity_rank",
                                    "popularity", "count", "top20_count", "top50_count", "up_count",
                                    "flat_count", "down_count", "avg_pct_change", "valid_count",
                                    "sector_pct", "total_amount", "migration_status", "reason", "lifecycle",
                                    "coverage_today", "coverage_previous", "rank_change", "weight_change",
                                    "count_change", "entered", "exited", "membership_added", "membership_removed",
                                    "membership_unknown", "core_labels", "core_strength"],
        "popularity_cohort_outcome": ["date", "sample_date", "stock_code", "rank", "pct_change",
                                     "source", "status", "still_ranked"],
        "popularity_effective_stocks": ["trade_date", "stock_code", "stock_name", "rank", "rank_change",
                                       "appearances_5d", "is_new", "pct_change", "amount", "turnover_rate",
                                       "pct_change_source", "amount_source", "turnover_rate_source",
                                       "suspended", "status"],
    }
    ledgers = {key: [] for key in specs}
    for d in days:
        overview = analyses[d]
        for mode, view in overview.get("sector_views", {}).items():
            for g in [*view["groups"], *view["departed"], *view["comparisons_only"]]:
                comparison = g["migration"] or {}
                ledgers["popularity_sector_daily"].append({**g, **comparison, "date": d, "mode": mode,
                                                           "migration_status": comparison.get("status")})
        for s in overview["stocks"]:
            sources = s["quote_sources"]
            status = ("suspended" if s["suspended"] else "ok" if len(sources) == 3
                      else "partial" if sources else "no_valid_quotes")
            ledgers["popularity_effective_stocks"].append({
                **s, "trade_date": d, "stock_code": s["code"], "stock_name": s["name"], "status": status,
                **{f"{k}_source": v for k, v in sources.items()},
            })
        ledgers["popularity_cohort_outcome"].extend(get_previous_feedback(db, d, details=True)["rows"])
    for key, fields in specs.items():
        file = dst / f"{key}.csv"
        with file.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(fields)
            writer.writerows([cell(row.get(k)) for k in fields] for row in ledgers[key])
        yield {"file": file.name, "table": key, "rows": len(ledgers[key]), "status": "derived",
               "date_column": fields[0], "columns": fields}


def sanitize_plan(row, target, previous):
    p = row.get("payload") or {}
    if isinstance(p, str):
        p = json.loads(p)
    rec = p.get("recap") or {}
    fields = ("market_posture", "market_evidence", "evidence_note", "invalidation",
              "sector_picks", "scenarios", "key_points", "flat_plan")
    chosen = {k: rec.get(k) for k in fields}
    # Exclude risk budget, positions, stops, trade journal and private account identifiers.
    plans = [{k: plan.get(k) for k in ("stock_code", "stock_name", "sector_name", "leader_code", "reason")}
             for plan in (p.get("plans") or [])]
    dt = row.get("locked_at")
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    if dt and dt.tzinfo:
        dt = dt.astimezone(SH).replace(tzinfo=None)
    calendar_match = row["recap_date"] == previous
    return {
        "recap_date": row["recap_date"], "version": row["version"], "locked_at": dt,
        "stored_target_trade_date": row.get("target_trade_date"),
        "target_is_provisional": row.get("target_is_provisional"),
        "calendar_target_trade_date": target if calendar_match else None,
        "pre_open": bool(dt and dt < datetime.combine(target, time(9, 30))) if calendar_match else None,
        "market_judgment": chosen, "focus_candidates": plans, "data_status": row.get("data_status"),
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
                    help="Target trading date YYYY-MM-DD; defaults to the latest closed session with a local Shanghai index daily bar")
    ap.add_argument("--sessions", type=int, default=70, help="History trading sessions including target")
    ap.add_argument("--out", type=Path, default=Path("exports"), help="ZIP output directory")
    ap.add_argument("--include-plan", action="store_true", help="Include only own previous locked market plan fields")
    ap.add_argument("--fetch-recent", action="store_true", help="Use existing Fuyao API/cache to get 10-day dump; may consume quota")
    ap.add_argument("--skip-parquet", action="store_true", help="Skip full-market local parquet")
    args = ap.parse_args(argv)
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
    from sqlalchemy import create_engine, inspect, MetaData, Table, select, or_, text
    from sqlalchemy.orm import Session
    from app.config import settings

    engine = create_engine(settings.DATABASE_URL, echo=False, pool_pre_ping=True)
    args.out.mkdir(parents=True, exist_ok=True)
    stamp = today.strftime("%Y%m%d_%H%M%S")
    manifest = {"schema_checked_commit": CHECKED_COMMIT,
                "exported_at_shanghai": today, "tables": [], "parquet": [], "notes": SCOPE_NOTES,
                "call_external_api_requested": bool(args.fetch_recent)}
    with tempfile.TemporaryDirectory(prefix="tradeflux_recap_") as tmp:
        tmp = Path(tmp)
        with engine.connect() as conn:
            with conn.begin():
                # PostgreSQL actually enforces read-only; SQLite blocks data changes on this connection.
                if engine.dialect.name == "postgresql":
                    conn.execute(text("SET TRANSACTION READ ONLY"))
                elif engine.dialect.name == "sqlite":
                    conn.execute(text("PRAGMA query_only=ON"))
                existing = set(inspect(conn).get_table_names())
                md = MetaData()
                def tbl(name):
                    return Table(name, md, autoload_with=conn, resolve_fks=False)
                idx = tbl("index_daily_snapshots")
                days = list(conn.execute(select(idx.c.date).where(
                    idx.c.index_code == "000001", idx.c.date <= (args.date or cutoff),
                    idx.c.close.is_not(None)).distinct().order_by(idx.c.date.desc())
                    .limit(args.sessions)).scalars())
                days = [date.fromisoformat(d) if isinstance(d, str) else d for d in days]
                if args.date is None and days:
                    args.date = days[0]
                    print(f"自动选择最近有本地上证指数日线的已收盘交易日：{args.date}")
                if not days or days[0] != args.date:
                    latest = days[0].isoformat() if days else "none"
                    raise SystemExit(f"No target-day Shanghai index data; last available <= {args.date or cutoff}: {latest}. "
                                     "Check the completed daily update or specify an actual trading date.")
                outzip = args.out / f"tradeflux_market_recap_{args.date.isoformat()}_{stamp}.zip"
                manifest["target_date"] = args.date
                start, previous = days[-1], days[1] if len(days) > 1 else None
                manifest.update({"start_date": start, "previous_trade_date": previous,
                                 "requested_sessions": args.sessions, "available_sessions": len(days),
                                 "trading_dates": list(reversed(days))})
                print(f"Export {start} through {args.date}: {len(days)} index trading sessions.")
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
                                stmt = select(*selected).where(t.c[date_col] >= start, t.c[date_col] <= args.date).order_by(t.c[date_col])
                            else:
                                cols = [t.c[c] for c in DIMENSIONS[name] if c in t.c]
                                stmt = select(*cols)
                            info = export_sql(conn, name, stmt, dst, date_col, args.date)
                        manifest["tables"].append(info)
                        print(f"  {name}: {info['rows']} rows ({info['status']})")
                    except Exception as exc:
                        dst.unlink(missing_ok=True)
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
                        ordered_days = sorted(days)
                        with Session(bind=conn, join_transaction_mode="create_savepoint") as db:
                            analyses = {d: get_popularity_overview(db, as_of=d, allow_stale=False)
                                        for d in ordered_days}
                            stats = [export_popularity_summary(db, ordered_days, dst, analyses)]
                            stats.extend(export_popularity_details(db, ordered_days, tmp, analyses))
                        manifest["tables"].extend(stats)
                    except Exception as exc:
                        for filename in ("popularity_summary_daily.csv", "popularity_sector_daily.csv",
                                         "popularity_cohort_outcome.csv", "popularity_effective_stocks.csv"):
                            (tmp / filename).unlink(missing_ok=True)
                        manifest["tables"].append({"table": "popularity_summary_daily", "status": "error",
                                                   "error_type": type(exc).__name__})
                if args.include_plan and "recap_locked_versions" in existing and previous:
                    try:
                        with conn.begin_nested():
                            t = tbl("recap_locked_versions")
                            fields = ("recap_date", "version", "locked_at", "target_trade_date",
                                      "target_is_provisional", "payload", "data_status")
                            q = select(*(t.c[k] for k in fields)).where(
                                t.c.owner == settings.ADMIN_USERNAME,
                                or_(t.c.recap_date == previous, t.c.target_trade_date == args.date)
                            ).order_by(t.c.recap_date, t.c.version)
                            rows = [sanitize_plan(dict(r), args.date, previous) for r in conn.execute(q).mappings()]
                            write_json(tmp / "locked_market_plan.json", {
                                "status": "ok" if rows else "missing",
                                "note": "Use latest calendar-matched pre_open version; later versions cannot prove pre-market judgment.",
                                "versions": rows})
                        manifest["locked_plan"] = {"status": "ok" if rows else "missing", "rows": len(rows)}
                    except Exception as exc:
                        manifest["locked_plan"] = {"status": "error", "error_type": type(exc).__name__}
                else:
                    manifest["locked_plan"] = {"status": "not_requested_or_unavailable"}
                # No database writes; outer context commits only a read-only transaction.
        engine.dispose()

        if not args.skip_parquet:
            sources = [(root / "data/fuyao/daily-k.parquet", "fuyao_full_archive_slice.parquet"),
                       (Path(tempfile.gettempdir()) / "tradeflux_fuyao_dump/daily-k-10d.parquet",
                        "fuyao_recent_10d_slice.parquet")]
            if args.fetch_recent:
                try:
                    from app.services.fuyao_dump import get_api_key, daily_k_dump
                    key = get_api_key()
                    if key:
                        with daily_k_dump(key, need_through=args.date) as src:
                            if src is not None:
                                info = extract_parquet(Path(src), tmp / "fuyao_recent_10d_slice.parquet", start, args.date)
                                manifest["parquet"].append(info)
                                sources = sources[:1]
                    else:
                        manifest["fetch_recent"] = {"status": "missing_api_key"}
                except Exception as exc:
                    (tmp / "fuyao_recent_10d_slice.parquet").unlink(missing_ok=True)
                    manifest["fetch_recent"] = {"status": "error", "error_type": type(exc).__name__}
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
