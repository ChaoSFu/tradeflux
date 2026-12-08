from pydantic import BaseModel
from datetime import date
from typing import Dict, List, Optional


# ─── Profit Effect ────────────────────────────────────────────────────────────

class ProfitEffectGroup(BaseModel):
    key: str           # "limit_up" | "oscillation" | "weakening" | "broken"
    label: str
    stock_count: int
    avg_pct: float
    up_count: int
    down_count: int
    flat_count: int = 0   # optional for backward-compat with stored JSON rows


class SectorProfitEffect(BaseModel):
    sector_code: str
    sector_name: str
    stock_count: int
    up_count: int
    down_count: int
    avg_pct: float
    sector_pct_today: float = 0.0   # 板块当日涨跌幅（东财板块指数）


class ProfitEffectResponse(BaseModel):
    date: date
    has_data: bool
    overall_avg_pct: float
    overall_up_count: int
    overall_down_count: int
    overall_flat_count: int
    overall_limit_up_count: int
    overall_limit_down_count: int
    groups: List[ProfitEffectGroup]
    sectors: List[SectorProfitEffect]
    # 板块维度的成员范围（2026-12-08）：all = 强势池全部；active = 「未出局」，去掉周期结束、修复失败。
    # **只影响 sectors**，上面的整体统计和分组照旧按全部强势池算
    sector_scope: str = "all"
    sector_scope_state_date: Optional[date] = None   # 按哪天收盘时的生命周期状态筛（上一交易日）
    sector_scope_excluded: Dict[str, int] = {}       # 筛掉的：{状态: 只数}
    sector_scope_unknown: int = 0                    # 状态判不出来、照样保留的只数
    excluded_codes: List[str] = []                   # 筛掉的代码：前端展开板块时同样不显示


class DragonLeader(BaseModel):
    stock_code: str
    stock_name: str
    sector_name: str
    leader_type: str   # overall | emotion | trend | compensation | mid_cap
    board_height: int
    leader_score: float
    risk_score: float


class WeakToStrongCandidate(BaseModel):
    stock_code: str
    stock_name: str
    sector_name: str
    confidence_score: float
    risk_level: str
    signal_type: str
    suggested_action: str
    explanation: str


class ActiveSector(BaseModel):
    sector_code: str
    sector_name: str
    phase: int
    phase_label: str
    emotion_score: float
    strong_stock_count: int
    board_height: int


class MarketStateResponse(BaseModel):
    date: date
    market_phase: str
    profit_effect_score: float          # 赚钱效应
    loss_effect_score: float            # 亏钱效应
    emotion_cycle: str
    emotional_temperature: float         # 0–100
    suggested_position_level: float      # %
    active_sectors: List[ActiveSector]
    dangerous_sectors: List[str]
    strong_sectors: List[str]
    dragon_leaders: List[DragonLeader]
    weak_to_strong_candidates: List[WeakToStrongCandidate]


class StrongPoolLimitPoint(BaseModel):
    """强势池某一天的涨停 / 跌停只数（DailyReview 落库值：那天池子里的票、那天的涨跌停标志）。

    顶栏「强势股涨跌停」那一格的历史序列。顶栏挂在每个页面上，所以单开这个只带三列的
    接口（30 天约 1KB），不去拉 /history（30 天 21KB，带着分组、温度那一堆用不上的）。
    """
    date: date
    limit_up_count: int
    limit_down_count: int


class MarketHistoryPoint(BaseModel):
    date: date
    profit_effect_score: float
    loss_effect_score: float
    strong_pool_avg_pct: Optional[float] = None   # 强势股真实均涨幅 %
    profit_effect_groups: Optional[List[ProfitEffectGroup]] = None  # 分组均涨幅
    emotional_temperature: float
    suggested_position_level: float
    market_phase: Optional[str] = None
