"""补齐最近五个交易日的东方财富人气榜，并为已归档榜单补缺失的行情。"""

import argparse
from datetime import date, datetime, timedelta

from app.database import SessionLocal, init_db
from app.services.eastmoney_fetcher import SH_TZ, bar_is_settled, probe_market_now
from app.services.popularity_service import quote_coverage, recent_sessions, repair_popularity_quotes, sync_popularity_on
from app.services.prompt_api import finish_task, start_task
from app.services.trading_calendar import calendar_status, get_trading_days
from scripts.data_audit import Busy, update_lock


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat, help="只修复指定交易日，格式 YYYY-MM-DD")
    args = parser.parse_args()
    try:
        with update_lock(hold=True):
            init_db()
            with SessionLocal() as db:
                market_now = probe_market_now()
                now = market_now or datetime.now(SH_TZ)
                cutoff = now.date()
                if not bar_is_settled(cutoff, now):
                    cutoff -= timedelta(days=1)
                calendar = get_trading_days(db, need_through=cutoff) or []
                if args.date:
                    if (args.date > cutoff
                            or not (args.date in calendar or quote_coverage(db, args.date)["total"])):
                        parser.error("指定日期必须是已收盘的交易日，且在交易日历或人气榜归档中")
                    days = [args.date]
                else:
                    days = recent_sessions(db, cutoff)
                    if (market_now and cutoff == market_now.date() and cutoff.weekday() < 5
                            and calendar_status(calendar, cutoff)["is_trading_day"] is not False
                            and cutoff not in days):
                        days.append(cutoff)
                if not days:
                    print("没有可确认的交易日，请先同步市场数据")
                    return 1
                start_task("人气榜回填")
                try:
                    failed = False
                    for day in reversed(days[-5:]):
                        try:
                            count = sync_popularity_on(db, day, market_now=market_now)
                            repaired = repair_popularity_quotes(db, day, market_now=market_now)
                            coverage = quote_coverage(db, day)
                            total = coverage["total"]
                            print(f"{day}：{count} 只新归档，{repaired} 只补行情｜"
                                  f"涨跌幅 {coverage['pct_change']}/{total}，"
                                  f"成交额 {coverage['amount']}/{total}，换手率 {coverage['turnover_rate']}/{total}")
                        except Exception as exc:
                            db.rollback()
                            print(f"{day}：同步失败，{exc}")
                            failed = True
                    return int(failed)
                finally:
                    finish_task()
    except Busy:
        print("日更或补数正在运行，请稍后再试")
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
