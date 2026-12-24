"""
交易日历（2026-08-28新增）。

在此之前，全仓库的"上一交易日/近N个交易日"都是**从已有数据反推**的：
  · limit_up_radar_service._trading_days —— 取 stock_daily_snapshots 里出现过的
    distinct 日期
  · daily_update.prev_trading_date      —— 取全体候选K线里 target_date 之前的最大日期
这两个推法在数据完整时是对的，但它们的前提是"我们那天跑过且写进去了"。漏跑一天、
或者某天全市场拉取失败，那一天就会从"交易日"里凭空消失，`近10个交易日`实际只覆盖
9 天——而且不会报错。这笔债在 docs/LIMIT_UP_SECTOR_RADAR.md 里记了很久。

fuyao 有现成接口：`GET /api/a-share/calendar/trading-days`，**无入参**，返回
近一年的固定窗口 `[今日-1年, 今日]`。

## 调用频率（用户 2026-08-28 明确要求"尽量低"）

缓存进 AppConfig，只在**问的日期超出缓存覆盖范围**时才去拉：
  · 问历史某天是不是交易日 → 永远命中缓存，0 请求
  · 盘中问"上一交易日"     → 命中缓存（昨天拉的那份就含昨天），0 请求
  · 跨到新的一天问"今天"   → 缓存不含今天，拉 1 次
所以稳态是**一天最多 1 次**，多数日子 0 次。

## 它不能成为新的单点

拉不到就用旧缓存；连缓存都没有就返回 None，让调用方退回原来从快照反推的老办法。
交易日历是"让判断更准"的增强，不是"没有它就跑不了"的依赖——这跟 dump 的定位一样。
"""
import json
from datetime import date, datetime, time, timedelta
from typing import List, Optional, Sequence

import httpx
from sqlalchemy.orm import Session

from ..models.app_config import AppConfig
from .fuyao_dump import FUYAO_BASE, _timeouts, get_api_key
from .eastmoney_fetcher import json_or_explain

CACHE_KEY = "trading_calendar:days"

# 行情从这一刻起才换成新的一天：09:15 集合竞价开始。之前行情还停在上一交易日收盘
# （scheduler 里 08:45 那次大市值重试补的就是上一交易日，同一个事实）。
# 取竞价开始而不是 09:25/09:30：这段时间数据源可能已经换成今天，按"上一交易日"写
# 就会拿今天的竞价数据盖掉昨天的存档，那是补不回来的；按今天写错了，09:26 和 15:30
# 的日更还会再覆盖一遍。
MARKET_DAY_STARTS = time(9, 15)


def fetch_trading_days(api_key: str, timeout: int = 20) -> List[date]:
    """近一年交易日序列。无入参，返回按日期升序。失败抛异常，由调用方兜底。"""
    with httpx.Client(timeout=_timeouts(timeout)) as c:
        resp = c.get(f"{FUYAO_BASE}/api/a-share/calendar/trading-days",
                     headers={"X-api-key": api_key})
    body = json_or_explain(resp, "fuyao 交易日历 ")
    if body.get("code") != 0:
        raise RuntimeError(f"交易日历 code={body.get('code')} {body.get('message')}")
    out: List[date] = []
    for it in ((body.get("data") or {}).get("item") or []):
        raw = str(it.get("date") or "")
        if len(raw) == 8 and raw.isdigit():
            out.append(date(int(raw[:4]), int(raw[4:6]), int(raw[6:8])))
    return sorted(set(out))


def _read_cache(db: Session) -> List[date]:
    row = db.query(AppConfig).filter(AppConfig.key == CACHE_KEY).first()
    if not row or not row.value:
        return []
    try:
        return sorted({date.fromisoformat(x) for x in (json.loads(row.value) or {}).get("days", [])})
    except Exception:  # noqa: BLE001
        return []


def _write_cache(db: Session, days: List[date]) -> None:
    val = json.dumps({"fetched_at": datetime.now().isoformat(timespec="seconds"),
                      "days": [d.isoformat() for d in days]}, ensure_ascii=False)
    row = db.query(AppConfig).filter(AppConfig.key == CACHE_KEY).first()
    if row:
        row.value = val
    else:
        db.add(AppConfig(key=CACHE_KEY, value=val))
    db.commit()


def get_trading_days(db: Session, need_through: Optional[date] = None,
                     log=None, *, cached_only: bool = False) -> Optional[List[date]]:
    """
    返回近一年交易日（升序）。**只在缓存覆盖不到 need_through 时才去拉**。
    拿不到且无缓存时返回 None —— 调用方据此退回原来从快照反推的老办法。
    """
    cached = _read_cache(db)
    if cached_only:
        return _with_index_days(db, cached, log) or None
    if cached and (need_through is None or cached[-1] >= need_through):
        return _with_index_days(db, cached, log)          # 零请求

    key = get_api_key()
    if not key:
        return _with_index_days(db, cached, log) or None
    try:
        days = fetch_trading_days(key)
        if days:
            _write_cache(db, days)
            if log:
                log.info(f"交易日历已更新：{len(days)} 个交易日（{days[0]} ~ {days[-1]}）")
            return _with_index_days(db, days, log)
    except Exception as e:  # noqa: BLE001
        if log:
            log.warning(f"交易日历拉取失败（{type(e).__name__}: {str(e)[:80]}），"
                        + ("沿用旧缓存" if cached else "退回从快照反推"))
    return _with_index_days(db, cached, log) or None


def _with_index_days(db: Session, days: List[date], log=None) -> List[date]:
    """
    用上证日线补日历漏掉的交易日，**只补不删**，也不往日历末尾之后延伸。

    2026-09 实测：fuyao 这个接口有一阵子漏了 09-04——那天明明开市（龙版传媒还涨停了），
    09-07 拉的缓存里就是没有它。缓存又只在跨天时才刷新，于是那几天所有按日历判「相邻」
    的地方（连板计数、龙头周期状态机）都在 09-04 两边断开：龙版 08-31~09-07 的 6 连板
    被数成 4 板，而且不止它一只。上证每个交易日都有一根日线，有 bar 就一定开市。
    """
    if not days:
        return days
    from ..models.market_index import IndexDailySnapshot
    idx = {d for (d,) in db.query(IndexDailySnapshot.date).filter(
        IndexDailySnapshot.index_code == "000001",
        IndexDailySnapshot.date >= days[0], IndexDailySnapshot.date <= days[-1])}
    extra = idx - set(days)
    if not extra:
        return days
    if log:
        log.warning(f"交易日历缺 {len(extra)} 个交易日"
                    f"（{'、'.join(d.isoformat() for d in sorted(extra)[:5])}），已用上证日线补上")
    return sorted(set(days) | extra)


def prev_trading_day(days: List[date], d: date) -> Optional[date]:
    """d 之前最近的一个交易日。days 需升序。"""
    prev = [x for x in days if x < d]
    return prev[-1] if prev else None


def last_weekday_before(d: date) -> date:
    """d 之前最近的一个工作日。只要求日历覆盖到它：盘中 d 本身不在日历里是常态，
    按 d 要求会让每次调用都去重拉一次日历（原在 pre_trade_check_service，2026-11-08 挪到这里）。"""
    x = d - timedelta(days=1)
    while x.weekday() >= 5:
        x -= timedelta(days=1)
    return x


def market_data_day(cal: Optional[Sequence[date]], now: datetime) -> Optional[date]:
    """
    此刻从行情源拿到的「当日」数据属于哪个交易日。

    now 应当是市场时间（eastmoney_fetcher.probe_market_now，腾讯字段30）。周末、节假日
    它停在最后一个交易日收盘后——2026-11-08（周日）实测返回 2026-11-06 16:14:48——所以
    多数时候 now.date() 本身就是答案，跟 daily_update 用「全体K线最大日期」修正 target_date
    是同一个信号（K线也是腾讯的）。日历兜住剩下的情形（主要是探测失败退回本机时钟）：
      · 09:15 之前：今天的行情还没开始，往前取
      · 日历说这天不是交易日（周末、节假日）：往前取最近的交易日
      · 日历还没覆盖到这天（盘中今天不在日历里是常态）：工作日按交易日算，周末往前退
    拿不到日历也能用（只按周末退）。日历里找不到更早的交易日返回 None。
    """
    d = now.date()
    if now.time() < MARKET_DAY_STARTS:
        d -= timedelta(days=1)
    days = sorted(cal) if cal else []
    last = days[-1] if days else None
    while last is None or d > last:
        if d.weekday() < 5:
            return d
        d -= timedelta(days=1)
    prior = [x for x in days if x <= d]
    return prior[-1] if prior else None


def is_trading_day(days: List[date], d: date) -> bool:
    return d in set(days)


def last_n_trading_days(days: List[date], upto: date, n: int) -> List[date]:
    """截至 upto（含）的最近 n 个交易日，升序。不足 n 个就有多少给多少。"""
    sel = [x for x in days if x <= upto]
    return sel[-n:] if n > 0 else []


def calendar_status(cal: Optional[List[date]], d: date) -> dict:
    """
    交易日历（fuyao）只到拉取当天、不含未来日：盘中 d 还没进日历是常态，**不等于「非交易日」**。
    但日历最后一天和 d 之间如果还夹着工作日，就是日历落后了——前一交易日可能算错，
    T-1 的事实不能再当成 T-1 用。

    返回 {"last": 日历最后一天, "behind": 是否落后, "is_trading_day": True / False / None（说不准）}。
    买入检查和数据体检共用这一份判断（原在 pre_trade_check_service，2026-09-12 挪到这里）。
    """
    weekday = d.weekday() < 5
    if not cal:
        return {"last": None, "behind": None, "is_trading_day": None if weekday else False}
    last = cal[-1]
    if d <= last:
        return {"last": last, "behind": False, "is_trading_day": d in set(cal)}
    gap = [last + timedelta(days=i) for i in range(1, (d - last).days)]
    return {"last": last, "behind": any(x.weekday() < 5 for x in gap),
            "is_trading_day": None if weekday else False}
