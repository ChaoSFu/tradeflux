"""
涨停板块雷达接口（2026-08-25新增）。

2026-11-30 旧版「涨停板块雷达」页面下线，它的「刷新」按钮（后台同步明细 + 重算本页分数）一起删了。
现在只剩「涨跌停分析」整合页要的两个只读接口；明细、召回名单由日更同步。
"""
from datetime import date
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from ..database import get_db
from ..schemas.limit_up_radar import GroupMode, LimitUpRadarResponse, RadarSector
from ..services import limit_up_radar_service as radar
from ..services.limit_up_detail_fetcher import SOURCE_NAME
from ..services.limit_up_detail_service import get_last_refreshed, get_latest_detail_date

router = APIRouter(prefix="/limit-up-radar", tags=["limit-up-radar"])


def _resolve_date(db: Session, trade_date: Optional[date]) -> date:
    """不传日期时用库里最新有明细的交易日；一条都没有时退回今天（页面会显示空态）。"""
    if trade_date:
        return trade_date
    return get_latest_detail_date(db) or date.today()


@router.get("", response_model=LimitUpRadarResponse)
def get_limit_up_radar(
    trade_date: Optional[date] = Query(None, alias="date", description="交易日，默认取库里最新一天"),
    include_core: bool = Query(True, description="是否补全板块核心（今日未涨停但历史强势）"),
    include_stock_lists: bool = Query(
        True,
        description="是否返回板块内的三张明细表（今日涨停/炸板/核心锚）。"
                    "false=只要汇总——实测完整载荷 670KB/1.3s，只要汇总时降一个量级。"
                    "明细走 /limit-up-radar/sectors/{sector_id}，一次一个板块"),
    group_mode: GroupMode = Query("all_watched_sectors", description="板块归组方式"),
    core_10d_min: int = Query(radar.DEFAULT_CORE_10D_MIN, ge=1, le=10),
    core_20d_min: int = Query(radar.DEFAULT_CORE_20D_MIN, ge=1, le=20),
    core_60d_min: int = Query(radar.DEFAULT_CORE_60D_MIN, ge=1, le=60),
    core_max_board_min: int = Query(radar.DEFAULT_CORE_MAX_BOARD_MIN, ge=1, le=20),
    max_core_per_sector: int = Query(radar.DEFAULT_MAX_CORE_PER_SECTOR, ge=1, le=50,
                                     description='每板块核心锚展示上限（不影响召回，core_count 仍是真实总数）'),
    min_limit_up: int = Query(radar.DEFAULT_MIN_LIMIT_UP, ge=0, le=50,
                             description='板块最少涨停只数'),
    min_board_height: int = Query(radar.DEFAULT_MIN_BOARD_HEIGHT, ge=0, le=20,
                                  description='板块最低连板高度（与上面是AND关系）'),
    min_limit_up_alone: int = Query(radar.DEFAULT_MIN_LIMIT_UP_ALONE, ge=0, le=50,
                                    description='涨停只数单独达到该值即可入选（与上面那组是OR关系）；0=关闭'),
    sector_sort: str = Query(
        radar.DEFAULT_SECTOR_SORT,
        pattern="^(board_height|broken_streak_height|continuation_count|today_limit_up_count)$",
        description="板块排序主键：最高连板(默认)/最高断板/连板个数/涨停个数，"
                    "各自的次级键见 SECTOR_SORT_KEYS"),
    db: Session = Depends(get_db),
):
    """涨停板块雷达：按板块聚合当日涨停结构 + 板块核心锚。纯读库，不打外部接口。"""
    target = _resolve_date(db, trade_date)
    result = radar.build_radar(
        db, target,
        include_core=include_core, group_mode=group_mode,
        include_stock_lists=include_stock_lists,
        core_10d_min=core_10d_min, core_20d_min=core_20d_min,
        core_60d_min=core_60d_min, core_max_board_min=core_max_board_min,
        max_core_per_sector=max_core_per_sector,
        min_limit_up=min_limit_up, min_board_height=min_board_height,
        min_limit_up_alone=min_limit_up_alone, sector_sort=sector_sort,
    )
    refreshed = get_last_refreshed(db, target)
    result["refreshed_at"] = refreshed.isoformat() if refreshed else None
    result["source"] = SOURCE_NAME if refreshed else None
    return result


@router.get("/sectors/{sector_id}", response_model=RadarSector)
def get_limit_up_radar_sector(
    sector_id: int,
    trade_date: Optional[date] = Query(None, alias="date"),
    include_core: bool = Query(True),
    group_mode: GroupMode = Query("all_watched_sectors"),
    db: Session = Depends(get_db),
):
    """
    **单个板块的完整明细**（今日涨停 / 炸板 / 核心锚）。

    列表接口带 `include_stock_lists=false` 只取汇总，用户点开某一行时再来这里取那
    一个板块——原来是为了一次点开，把 40 个板块的明细全拉过来（670KB / 1.3s）。

    这里刻意**不加过滤门槛**：点开的板块可能本来就没进列表（比如从别处跳过来），
    没理由因为它涨停数不够就说"找不到"。
    """
    target = _resolve_date(db, trade_date)
    result = radar.build_radar(
        db, target, include_core=include_core, group_mode=group_mode,
        min_limit_up=0, min_board_height=0, min_limit_up_alone=0,
        max_sectors=10_000,
    )
    for card in result.get("sectors") or []:
        if card.get("sector_id") == sector_id:
            return card
    raise HTTPException(status_code=404,
                        detail=f"板块 {sector_id} 在 {target} 没有涨停股")
