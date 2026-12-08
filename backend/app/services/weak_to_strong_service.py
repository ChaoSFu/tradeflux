"""
Weak-to-Strong Engine — detects stocks transitioning from weakness to strength.

Detection patterns（按信号强度排序）:
  weak_to_strong        : 昨天已断板（生命周期不是连板中），今日涨停（最强信号）
  broken_board_recovery : 近5日内炸板，随后今日涨停复板
  rebound_acceleration  : 连续下跌≥3日后，今日涨幅>3%且强于前日

Each signal carries:
  - confidence_score  (0–100)
  - risk_level        (low | medium | high)
  - explanation       (plain text)
  - suggested_action  (observe | watchlist | low_position_trial | hold | reduce | avoid)

IMPORTANT: suggested_action intentionally never generates "must buy" language.

2026-08-23: 独立的 /signals 页面 + Signal 表 + 每日写入步骤已下线（无板块/龙头/
大盘闸门、状态机确认，被更严谨的 /weak-to-strong-radar 取代，两者长期同时存在
容易让用户看到两套结论不一致的"弱转强"判断）。detect_weak_to_strong_candidates
本身保留——首页 Dashboard 的"弱转强候选"预览卡片（market_state_service.py）仍
在实时调用它，不经过任何数据库表。broken_board_recovery/rebound_acceleration
这两种模式（炸板修复/反弹加速）目前雷达状态机没有对应概念，未来做 Setup Type
EMOTION 分型（见 docs/WEAK_TO_STRONG_RADAR.md 第10节"情绪龙头断板反抽"）时，
这里的判定逻辑值得参考。
"""
from sqlalchemy.orm import Session
from datetime import date
from typing import Dict, List, Optional
from ..models.stock import Stock, StockDailySnapshot
from ..schemas.market_state import WeakToStrongCandidate
from .pre_trade_rules import LIFECYCLE_ZH

# 2026-12-08：「昨日走弱 / 破位」换成昨天的生命周期状态（原来按 `Stock.phase`，只是收盘价在哪条
# 均线下面的单日快照）。置信分沿用原来两档，不新造分数：修复失败 / 周期结束 = 原「破位」那档，其余 = 原「走弱」那档。
# 昨天是连板中、判不出状态（UNKNOWN / NO_CYCLE）、或者昨天还不在高标池的，都不算。
_WEAK_STATE_CONF = {
    "CROSS_FAILED": 88.0, "FADED": 88.0,
    "BROKEN": 78.0, "REPAIRING": 78.0, "CROSS_WEAKENING": 78.0,
}


def _last_n_snapshots(stock: Stock, n: int) -> list[StockDailySnapshot]:
    snaps = sorted(stock.daily_snapshots, key=lambda s: s.date)
    return snaps[-n:] if len(snaps) >= n else snaps


def _detect_weak_to_strong(stock: Stock, prev_states: Dict[date, Dict[str, str]]) -> Optional[dict]:
    """
    昨天已断板（生命周期是 刚断板 / 修复中 / 成功后走弱 / 修复失败 / 周期结束），今日涨停。
    prev_states：{日期: {代码: 生命周期状态}}，按昨天那根快照的日期取。
    """
    snaps = _last_n_snapshots(stock, 3)
    if len(snaps) < 2:
        return None
    yesterday = snaps[-2]
    today = snaps[-1]
    if not today.is_limit_up:
        return None
    prev_state = prev_states.get(yesterday.date, {}).get(stock.code)
    conf = _WEAK_STATE_CONF.get(prev_state or "")
    if conf is None:
        return None

    return {
        "signal_type": "weak_to_strong",
        "confidence_score": conf,
        "risk_level": "medium",
        "explanation": (
            f"{stock.name} 昨日{LIFECYCLE_ZH.get(prev_state, prev_state)}，今日强势涨停，"
            f"多方力量快速修复，弱转强信号明确。"
        ),
        "suggested_action": "low_position_trial",
    }


def _detect_broken_board_recovery(stock: Stock) -> Optional[dict]:
    """
    炸板后复板：近5日内有炸板，今日重新涨停。
    放宽为7日窗口，核心要求今日必须涨停（而非仅"涨幅>5%"）。
    """
    snaps = _last_n_snapshots(stock, 7)
    if len(snaps) < 3:
        return None
    today = snaps[-1]
    if not today.is_limit_up:
        return None
    prev = snaps[:-1]
    # 找到最近一次炸板
    broken_idx = next(
        (len(prev) - 1 - i for i, s in enumerate(reversed(prev)) if s.is_broken_board),
        None,
    )
    if broken_idx is None:
        return None
    days_since_broken = len(prev) - broken_idx
    conf = min(85.0, 55.0 + (7 - days_since_broken) * 5)
    return {
        "signal_type": "broken_board_recovery",
        "confidence_score": round(conf, 1),
        "risk_level": "medium",
        "explanation": (
            f"{stock.name} 炸板后第 {days_since_broken} 日复板涨停，"
            f"强势修复信号，注意板块联动情况。"
        ),
        "suggested_action": "watchlist",
    }


def _detect_rebound_acceleration(stock: Stock) -> Optional[dict]:
    """
    连续下跌后反弹加速：连跌≥3日 + 今日涨幅>3% 且强于前日。
    扩展至10日窗口，提升触发概率。
    """
    snaps = _last_n_snapshots(stock, 10)
    if len(snaps) < 5:
        return None
    today = snaps[-1]
    pct_today = today.pct_change or 0.0
    pct_prev = (snaps[-2].pct_change or 0.0) if len(snaps) >= 2 else 0.0

    # 从昨日往前数连续下跌天数
    consec_down = 0
    for s in reversed(snaps[:-1]):
        if (s.pct_change or 0) < 0:
            consec_down += 1
        else:
            break

    if consec_down < 3:
        return None
    if pct_today <= 3.0 or pct_today <= pct_prev:
        return None

    conf = min(75.0, 45.0 + consec_down * 5 + pct_today * 2)
    return {
        "signal_type": "rebound_acceleration",
        "confidence_score": round(conf, 1),
        "risk_level": "low",
        "explanation": (
            f"{stock.name} 经历 {consec_down} 日连续下跌后今日反弹 {pct_today:.1f}%"
            f"（强于前日 {pct_prev:.1f}%），关注量能是否持续放大。"
        ),
        "suggested_action": "low_position_trial",
    }


def detect_weak_to_strong_candidates(
    db: Session, as_of: date | None = None
) -> List[WeakToStrongCandidate]:
    if as_of is None:
        as_of = date.today()

    strong_stocks = db.query(Stock).filter(Stock.in_strong_pool == True).all()  # noqa: E712
    if not strong_stocks:
        return []

    # 昨天的生命周期：只有今天有涨停的票才可能命中第一种模式，没有就不去重放状态机
    prev_days = set()
    for stock in strong_stocks:
        snaps = _last_n_snapshots(stock, 2)
        if len(snaps) == 2 and snaps[-1].is_limit_up:
            prev_days.add(snaps[-2].date)
    prev_states: Dict[date, Dict[str, str]] = {}
    if prev_days:
        from .leader_cycle_effect_service import lifecycle_states_on
        prev_states = lifecycle_states_on(db, sorted(prev_days))

    candidates: list[WeakToStrongCandidate] = []
    for stock in strong_stocks:
        # 主板块：直接读落库值（与仪表盘/龙头等模块一致）
        sector_name = stock.primary_sector_name or "Unknown"

        # 按优先级检测，取最强信号
        detected = (
            _detect_weak_to_strong(stock, prev_states)
            or _detect_broken_board_recovery(stock)
            or _detect_rebound_acceleration(stock)
        )
        if detected:
            candidates.append(
                WeakToStrongCandidate(
                    stock_code=stock.code,
                    stock_name=stock.name,
                    sector_name=sector_name,
                    confidence_score=detected["confidence_score"],
                    risk_level=detected["risk_level"],
                    signal_type=detected["signal_type"],
                    suggested_action=detected["suggested_action"],
                    explanation=detected["explanation"],
                )
            )

    candidates.sort(key=lambda c: c.confidence_score, reverse=True)
    return candidates[:10]
