"""补齐最近五个交易日的东方财富人气榜。已有快照直接跳过。"""

import argparse
from datetime import datetime, timedelta

from app.database import SessionLocal, init_db
from app.services.eastmoney_fetcher import SH_TZ, bar_is_settled, probe_market_now
from app.services.popularity_service import recent_sessions, sync_popularity_on
from app.services.prompt_api import finish_task, start_task
from app.services.trading_calendar import calendar_status, get_trading_days
from scripts.data_audit import Busy, update_lock


def main() -> int:
    argparse.ArgumentParser(description=__doc__).parse_args()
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
                days = recent_sessions(db, cutoff)
                if (market_now and cutoff == market_now.date() and cutoff.weekday() < 5
                        and calendar_status(calendar, cutoff)["is_trading_day"] is not False
                        and cutoff not in days):
                    days.append(cutoff)
                if not days:
                    print("没有可确认的交易日，请先同步市场数据")
                    return 1
                start_task("人气榜回填", limit=10)
                try:
                    failed = False
                    for day in reversed(days[-5:]):
                        try:
                            count = sync_popularity_on(db, day)
                            print(f"{day}：{count} 只写入" if count else f"{day}：已归档")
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
