"""
backfill_daily_reviews.py
=========================
回填 DailyReview 中的历史强势股均涨幅：
  - strong_pool_avg_pct   : 当日强势股均涨幅 %

2026-12-08：原来还回填 profit_effect_groups（昨日涨停 / 震荡 / 走弱 / 破位龙头四组，按 `Stock.phase` 分），
前端早就不读了，日更也不再写，这里一起去掉。列和历史行没动。

数据来源：已存的 StockDailySnapshot 表（含 pct_change / phase）。

用法：
  cd backend
  source .venv/bin/activate
  python -m scripts.backfill_daily_reviews           # 回填所有 NULL 行
  python -m scripts.backfill_daily_reviews --force   # 强制覆盖全部行
  python -m scripts.backfill_daily_reviews --date 2025-05-01  # 只回填指定日期
"""

import argparse
import sys
from collections import defaultdict
from datetime import date
from typing import Optional

# ── path bootstrap ────────────────────────────────────────────────────────────
import os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.database import SessionLocal
from app.models.review import DailyReview
from app.models.stock import StockDailySnapshot


# ─────────────────────────────────────────────────────────────────────────────

def backfill_date(snaps: list) -> Optional[dict]:
    """
    回填单日。snaps 是当天全部 StockDailySnapshot。
    返回计算结果 dict，或 None（无数据）。
    """
    # 只保留当天 phase 不为 null 的快照（代表该股当日在强势股池中）。
    # phase 在这里只当「当天在不在池里」的标记用，不拿来分组
    pool_snaps = [s for s in snaps if s.phase is not None]
    if not pool_snaps:
        return None

    pcts = [s.pct_change for s in pool_snaps if s.pct_change is not None]
    return {"strong_pool_avg_pct": round(sum(pcts) / len(pcts), 2) if pcts else None}


def run(force: bool = False, only_date: Optional[date] = None):
    db = SessionLocal()
    try:
        # 确定要回填哪些 DailyReview 行
        q = db.query(DailyReview).order_by(DailyReview.date)
        if only_date:
            q = q.filter(DailyReview.date == only_date)
        elif not force:
            q = q.filter(DailyReview.strong_pool_avg_pct == None)  # noqa: E711

        reviews = q.all()
        if not reviews:
            print("没有需要回填的 DailyReview 行。")
            return

        print(f"共 {len(reviews)} 行需要回填...")

        min_date = reviews[0].date
        max_date = reviews[-1].date
        print(f"  加载 StockDailySnapshot [{min_date} → {max_date}]...")
        all_snaps = (
            db.query(StockDailySnapshot)
            .filter(
                StockDailySnapshot.date >= min_date,
                StockDailySnapshot.date <= max_date,
            )
            .all()
        )
        snaps_by_date: dict[date, list] = defaultdict(list)
        for s in all_snaps:
            snaps_by_date[s.date].append(s)

        # 逐行回填
        updated = 0
        skipped = 0
        for review in reviews:
            d = review.date
            if d not in snaps_by_date:
                print(f"  [SKIP] {d} — StockDailySnapshot 无数据")
                skipped += 1
                continue

            result = backfill_date(snaps_by_date[d])
            if result is None:
                print(f"  [SKIP] {d} — 强势股快照为空（phase 全 null）")
                skipped += 1
                continue

            review.strong_pool_avg_pct = result["strong_pool_avg_pct"]
            updated += 1
            avg = result["strong_pool_avg_pct"]
            print(f"  [OK]   {d}  均涨幅={'—' if avg is None else f'{avg:+.2f}%'}")

        db.commit()
        print(f"\n完成：回填 {updated} 行，跳过 {skipped} 行。")

    except Exception as e:
        db.rollback()
        raise e
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="回填 DailyReview 历史强势股均涨幅")
    parser.add_argument("--force",  action="store_true", help="强制覆盖全部行（默认只回填 NULL 行）")
    parser.add_argument("--date",   type=str, default=None, help="只回填指定日期，格式 YYYY-MM-DD")
    args = parser.parse_args()

    target = date.fromisoformat(args.date) if args.date else None
    run(force=args.force, only_date=target)
