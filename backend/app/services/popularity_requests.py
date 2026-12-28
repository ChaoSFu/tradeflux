"""人气榜请求台账：沿用共享 transport，拦下的请求和实发分开统计。"""
from contextlib import contextmanager
from datetime import datetime, timezone

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models.popularity import PopularityRequestDaily as Request
from . import prompt_api
from .eastmoney_fetcher import SH_TZ

LIVE_DAILY_LIMIT = 8
LIVE_MIN_GAP_SECONDS = 300


def _same_day(stamp, now):
    if stamp is None:
        return False
    return (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).astimezone(SH_TZ).date() == now.astimezone(SH_TZ).date()


def _left(row, kind, now):
    if kind == "quotes":
        return max(0, 1 - (row.calls if row else 0))
    return max(0, (LIVE_DAILY_LIMIT if kind == "live" else 2)
               - (row.window_calls if row and _same_day(row.last_sent_at, now) else 0))


def live_block_reason(row, now):
    remaining = _left(row, "live", now)
    if remaining < 2:
        return "已用完盘中人气榜当日额度" if not remaining else "盘中剩余额度不足两页"
    if row and row.last_sent_at:
        last = row.last_sent_at
        if (now - (last if last.tzinfo else last.replace(tzinfo=timezone.utc))).total_seconds() < LIVE_MIN_GAP_SECONDS:
            return "距离上次盘中人气榜请求不足 5 分钟"
    return None


def request_status(db, day, kind):
    row = db.get(Request, (day, kind), populate_existing=True)
    now = datetime.now(timezone.utc)
    return {"calls": row.calls if row else 0, "remaining": _left(row, kind, now),
            "last_sent_at": row.last_sent_at if row else None, "status": row.status if row else None,
            "reason": row.reason if row else None,
            "blocked": live_block_reason(row, now) if kind == "live" else None}


def record_skip(db, day, kind, reason):
    with Session(bind=db.get_bind()) as ledger:
        row = ledger.get(Request, (day, kind))
        if row is None:
            row = Request(trade_date=day, kind=kind, calls=0, window_calls=0, status="skipped")
            ledger.add(row)
        # 已实发的结果保留，不因后续无须请求的重跑变成失败。
        if row.calls == 0:
            row.status, row.reason = "skipped", reason
        ledger.commit()


class _DailyCap(prompt_api.PromptBudgetExceeded):
    pass


@contextmanager
def track_requests(db, day, kind):
    """单独提交计数；不把榜单/行情事务一并提交。日更和回填还共用更新锁。"""
    sent = 0

    def update(status, reason=None, *, send=False, minimum=1):
        nonlocal sent
        now = datetime.now(timezone.utc)
        # 冲突只可能发生在首次建该日记录，重读后重新检查额度。
        for attempt in range(2):
            with Session(bind=db.get_bind()) as ledger:
                row = (ledger.query(Request).filter_by(trade_date=day, kind=kind)
                       .with_for_update().one_or_none())
                if send and kind == "live" and sent == 0 and (block := live_block_reason(row, now)):
                    raise _DailyCap(block)
                if send and _left(row, kind, now) < minimum:
                    raise _DailyCap("人气榜剩余分页额度不足" if kind in ("rank", "live")
                                    else "该交易日的人气补行情额度已用完")
                if row is None:
                    row = Request(trade_date=day, kind=kind, calls=0, window_calls=0)
                    ledger.add(row)
                if send:
                    row.window_calls = (row.window_calls if _same_day(row.last_sent_at, now) else 0) + 1
                    row.calls += 1
                    row.last_sent_at = now
                row.status, row.reason = status, reason
                try:
                    ledger.commit()
                except IntegrityError:
                    if attempt:
                        raise
                    continue
                if send:
                    sent += 1
                return

    def before_send():
        update("sent", send=True, minimum=2 if kind in ("rank", "live") and sent == 0 else 1)

    try:
        left = prompt_api.task_left()
        if left is not None and left < (2 if kind in ("rank", "live") else 1):
            raise prompt_api.PromptBudgetExceeded("选股任务剩余预算不足")
        with prompt_api.observe_send(before_send):
            yield
    except Exception as exc:
        if isinstance(exc, _DailyCap):
            raise  # 额度本身由持久化计数得出；保留上一趟实发的结果
        elif isinstance(exc, prompt_api.PromptBudgetExceeded):
            reason = "task_budget"
        elif isinstance(exc, prompt_api.PromptUnavailable):
            reason = "throttled"
        else:
            reason = type(exc).__name__
        update("failed" if sent else "skipped", reason)
        raise
    else:
        if sent:
            update("success")
