"""按日期补人气榜；--check 可自动选最近已收盘交易日，只读本地。"""

import argparse
from datetime import date, datetime, timedelta

from app.database import SessionLocal, init_db
from app.services.eastmoney_fetcher import SH_TZ, probe_market_now
from app.services.popularity_requests import request_status
from app.services.popularity_service import (
    archive_date_state, has_complete_archive, pending_quote_fields, quote_coverage, repair_popularity_quotes,
    sync_popularity_on,
)
from app.services.prompt_api import PromptError, finish_task, rate_limit_status, start_task
from app.services.trading_calendar import get_trading_days
from scripts.data_audit import Busy, update_lock


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", action="append", type=date.fromisoformat,
                        help="写入时必填；多日需逐一重复传入，最多 5 天")
    parser.add_argument("--check", action="store_true", help="只检查归档、行情和额度；不传日期则自动选择")
    args = parser.parse_args(argv)
    days = sorted(set(args.date or []), reverse=True)
    if not args.check and not days:
        parser.error("实际补榜必须指定 --date YYYY-MM-DD；只检查最近收盘日请用 --check")
    if len(days) > 5:
        parser.error("一次最多指定 5 个交易日")
    try:
        with update_lock(hold=not args.check):
            if not args.check:
                init_db()
            with SessionLocal() as db:
                now = datetime.now(SH_TZ)
                cutoff = now.date() if now.hour >= 15 else now.date() - timedelta(days=1)
                automatic = not days
                if automatic:
                    state = archive_date_state(db, now, close_at=(15, 0))
                    selected = state["target"] or state["latest_local"]
                    if selected is None:
                        parser.error("本地没有可确认的已收盘交易日")
                    if state["target"] is None:
                        print(f"本地日历滞后，无法确认是否有更新的交易日；检查最近本地交易日 {selected}", flush=True)
                    else:
                        print(f"自动选择最近已收盘交易日 {selected}", flush=True)
                    days = [selected]
                calendar = set() if automatic else set(get_trading_days(db, cached_only=True) or [])
                plan = {}
                for day in days:
                    coverage = quote_coverage(db, day)
                    if day > cutoff or (not automatic and day not in calendar and not coverage["total"]):
                        parser.error(f"{day} 不是本地可确认的已收盘交易日，请先核对交易日历")
                    complete = has_complete_archive(db, day)
                    rank = request_status(db, day, "rank")
                    quotes = request_status(db, day, "quotes")
                    rank_max = 2 if not complete and rank["remaining"] >= 2 else 0
                    quote_max = int(bool(quotes["remaining"] and (rank_max or pending_quote_fields(db, day))))
                    plan[day] = (rank_max, quote_max)
                    print(f"{day}｜{'榜单完整' if complete else '缺完整榜'}｜涨幅 {coverage['pct_change']}/{coverage['total']}｜"
                          f"榜单已发 {rank['calls']} 次，补行情已发 {quotes['calls']} 次；"
                          f"预计最多再发 {rank_max} 页榜单 + {quote_max} 批行情（无缺口不发）", flush=True)
                print(f"本次选股请求上限预计 {sum(sum(v) for v in plan.values())} 次", flush=True)
                cooling = rate_limit_status()["cooldown_until"]
                if cooling:
                    print(f"选股接口冷却至 {cooling}；本次不发请求")
                    return 0 if args.check else 3
                if args.check or not any(sum(v) for v in plan.values()):
                    return 0 if args.check or all(has_complete_archive(db, d) for d in days) else 1

                # 只为最新日的无日期行情和概念采集确认探市场时间；历史查询严格认带日期字段。
                market_now = probe_market_now() if now.date() in days else None
                start_task("人气榜回填")
                try:
                    for day, (rank_max, quote_max) in plan.items():
                        count = sync_popularity_on(db, day, market_now=market_now) if rank_max else 0
                        repaired = repair_popularity_quotes(db, day, market_now=market_now) if quote_max else 0
                        print(f"{day}：{count} 只新归档，{repaired} 只补行情")
                except PromptError as exc:
                    db.rollback()
                    print(f"本轮已停，不连续重试：{exc}")
                    return 1
                finally:
                    finish_task()
    except Busy:
        print("日更或补数正在运行，请稍后再试")
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
