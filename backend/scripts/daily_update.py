"""
每日复盘数据更新脚本。

用法：
    cd backend && .venv/bin/python scripts/daily_update.py
    cd backend && .venv/bin/python scripts/daily_update.py --date 2026-05-26  # 补录指定日期
    cd backend && .venv/bin/python scripts/daily_update.py --skip-boards  # 跳过板块同步

流程：
    1. 从东方财富拉取主板股票列表（含今日涨跌幅）
    2. 确定候选股：当前强势池 + 今日高涨幅股（潜在新入池）
    3. 并发拉取候选股 60 日 K 线
    4. 计算窗口统计指标
    5. 与 ScreeningCriteria 对比 → 更新 in_strong_pool
    6. 写入今日 StockDailySnapshot
    7. 更新板块统计 → 刷新板块阶段
    8. 生成并写入今日 DailyReview（市场状态快照）
    9. 输出统计摘要
"""
import sys
import os
import argparse
import time
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ---------------------------------------------------------------------------
# 结构化步骤日志
# ---------------------------------------------------------------------------

class _SkipW2SRefresh(Exception):
    """盘前主动跳过 W2S 候选状态刷新的哨兵，不是错误。见调用处注释。"""


class StepLogger:
    """
    记录每日更新各步骤的耗时和关键指标，运行结束后输出汇总表。
    同时写入 logs/daily_update_YYYY-MM-DD.log 文件，便于事后排查。
    """

    def __init__(self, run_date: date):
        self.run_date = run_date
        self.started_at = datetime.now()
        self.steps: list[dict] = []          # 已完成步骤
        self._step_start: Optional[float] = None
        self._current_name: str = ""
        # 收尾任务分段计时（见 lap()）
        self.laps: list[tuple[str, float]] = []
        self._lap_mark: Optional[float] = None

        # 确保 logs/ 目录存在
        log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
        os.makedirs(log_dir, exist_ok=True)
        self.log_path = os.path.join(log_dir, f"daily_update_{run_date}.log")
        self._file = open(self.log_path, "a", encoding="utf-8")
        self._log(f"\n{'='*60}")
        self._log(f"  TradeFlux 每日更新  {run_date}  启动于 {self.started_at.strftime('%H:%M:%S')}")
        self._log(f"{'='*60}")

    def _log(self, msg: str):
        """同时输出到 stdout（被 admin 端捕获）和日志文件。"""
        print(msg)
        self._file.write(msg + "\n")
        self._file.flush()

    def begin(self, name: str):
        """开始计时一个步骤。"""
        self._current_name = name
        self._step_start = time.time()
        self._log(f"\n[{name}]")

    def end(self, ok: bool = True, detail: str = ""):
        """结束当前步骤，记录耗时和状态。"""
        elapsed = time.time() - (self._step_start or time.time())
        status = "✅" if ok else "❌"
        self.steps.append({
            "name": self._current_name,
            "ok": ok,
            "elapsed": elapsed,
            "detail": detail,
        })
        suffix = f"  {detail}" if detail else ""
        self._log(f"  {status} 完成  耗时 {elapsed:.1f}s{suffix}")
        self._lap_mark = time.time()   # 收尾分段从最后一个步骤结束处起算

    def error(self, msg: str):
        """标记当前步骤失败。"""
        self.end(ok=False, detail=msg)

    def info(self, msg: str):
        """步骤内的详情日志。"""
        self._log(f"  {msg}")

    def warning(self, msg: str):
        """
        步骤内的警告：出了问题但已被兜底，步骤本身不算失败。

        2026-08-26 加这个方法是被真事故逼出来的：三处 except 分支里写了
        log.warning()，而 StepLogger 当时只有 info/error——**错误处理器自己抛了
        AttributeError**，把一个本该被兜底的 fuyao dump 下载中断，升级成了整个
        「拉取K线数据」步骤失败、当天日更直接中止。
        兜底路径写错比没有兜底更糟：它会把小故障放大成大故障，而且平时测不出来。
        """
        self._log(f"  ⚠️  {msg}")

    def lap(self, name: str):
        """
        收尾任务分段计时：在每一段结束处调一次，记录距上一段（或最后一个步骤结束）
        的耗时。

        用 lap 而不是 `with log.tail(...)` 包住，是因为收尾这几块各自带 try/except，
        包一层要把整块重新缩进——改动大、还容易改错；lap 只加一行，完全不碰控制流，
        任何一段抛异常也只是那一段不计时，不会影响别的。
        """
        now = time.time()
        base = self._lap_mark if self._lap_mark is not None else now
        self.laps.append((name, now - base))
        self._lap_mark = now

    def summary(self):
        """输出最终汇总表。"""
        total = time.time() - self.started_at.timestamp()
        self._log(f"\n{'─'*60}")
        self._log(f"  {'步骤':<20} {'状态':^4} {'耗时':>7}  关键指标")
        self._log(f"{'─'*60}")
        for s in self.steps:
            status = "✅" if s["ok"] else "❌"
            name = s["name"][:20]
            elapsed = f"{s['elapsed']:.1f}s"
            self._log(f"  {name:<20} {status:^4} {elapsed:>7}  {s['detail']}")
        # 收尾任务（重点监管/大盘趋势/成交额概览/涨停雷达/区间涨幅/弱转强）都没被
        # begin/end 包起来，不进 steps。2026-08-31 那次实跑表内合计 9.5s、总耗时
        # 94.0s——**九成的时间在表外**，看表的人会以为日更只花了十秒。
        # 与其挨个补 step（改动大、还容易漏），不如把差额显式列出来：说不清细分，
        # 至少要说清"这里还有一段时间我没细分"，而不是让它凭空消失。
        tracked = sum(s["elapsed"] for s in self.steps)
        rest = total - tracked
        if rest > 1.0:
            self._log(f"  {'收尾任务':<20} {'—':^4} {f'{rest:.1f}s':>7}  分段如下")
            for name, el in sorted(self.laps, key=lambda x: -x[1]):
                self._log(f"    └ {name:<18} {'':^4} {f'{el:.1f}s':>7}")
            # lap 没盖住的零头（import、commit、日志本身）也要露出来，
            # 否则分段合计对不上总数时又要重新猜一遍
            unlapped = rest - sum(el for _, el in self.laps)
            if unlapped > 0.5:
                self._log(f"    └ {'其余(提交/杂项)':<18} {'':^4} {f'{unlapped:.1f}s':>7}")
        self._log(f"{'─'*60}")
        try:
            from app.services import api_call_counter
            for ln in api_call_counter.lines():
                self._log(ln)
            self._log(api_call_counter.json_line("日更"))      # scripts/api_health.py 统计用
            from app.services import prompt_api
            t = prompt_api.task_status()
            if t:
                self._log(f"  选股 prompt：本次{t['label']}用 {t['used']}/{t['limit']} 次"
                          + (f"；⚠️ {len(t['refused'])} 问超出上限没发出：{'；'.join(t['refused'][:5])}"
                             if t["refused"] else "")
                          + (f"；⚠️ {t['tripped']}后熔断，{t['skipped']} 问没发出（走了兜底）"
                             if t.get("tripped") else ""))
        except Exception:  # noqa: BLE001 —— 计数只是看板，不能拦住日志收尾
            pass
        self._log(f"  总耗时: {total:.1f}s  完成于 {datetime.now().strftime('%H:%M:%S')}")
        self._log(f"{'='*60}\n")
        self._file.close()

from sqlalchemy import or_
from app.database import SessionLocal, init_db
from app.models.stock import Stock, StockDailySnapshot
from app.models.sector import Sector, StockSectorRelation, SectorDailySnapshot
from app.models.review import DailyReview
from app.services.eastmoney_fetcher import (
    StockBasicInfo, KLineBar,
    fetch_main_board_stocks, fetch_klines_batch, get_limit_pct, get_actual_limit_pct,
    fetch_strong_pool_codes, fetch_stock_bk_codes, fetch_limit_move_codes,
    fetch_turnover_top_stocks, fetch_stock_quotes_batch, kline_bar_from_quote,
    bar_is_settled, probe_market_now, market_label, market_int, SH_TZ,
    kline_bar_from_prompt_row,
)
from app.services.fuyao_dump import (
    get_api_key as get_fuyao_key, daily_k_dump, load_bars,
    dump_cache_info, dump_last_access, thscode_suffix,
    reset_dump_availability, dump_unavailable_reason,
)
from app.services.snapshot_history import insert_history_bars
from app.services.prompt_api import PromptError
from app.services.market_effect_service import (
    refresh_recent, cohort_member_ids, save_outcome_quotes,
    _prev_trading_date as _effect_prev_trading_date,
)
from app.services.fuyao_archive import (
    ARCHIVE_PATH, archive_max_date, archive_mark_tried, archive_tried, read_archive_bars,
)
from app.services.screening_service import (
    StockWindowStats,
    compute_window_stats, get_active_criteria, derive_limit_close_price,
)
from app.services.sector_phase_service import refresh_sector_phases

# K线批量拉取并发。原来 db_group 用 30、full_group 用 15，30 对单一数据源偏高
# （生产日志出现过成片 JSONDecodeError）。修掉"全体按最大缺口拉"之后每只股票
# 的 payload 从 ~52天 降到 2-3 天，不再需要靠高并发抢时间，统一降到 12。
_KLINE_WORKERS = 12

# fuyao dump 拿不到时的逐只 K 线（2026-11-27，用户：被封的主要是取 K 线的接口）。11-26 生产计数：dump 正常时
# 一趟日更逐只 K 线只剩 1~2 只；dump 一挂，原来是 150~200 只按 12 并发全部逐只拉、再加一轮重试——正是会被
# 封的那种打法。现在 dump 没接上的先分清「只差当日那根」（交给 prompt，一次 100 只）和「真缺历史」（按日期问
# prompt），两样都补不上的才逐只拉：低并发、有只数上限，超出的这趟就不补，日志和界面上写明。
_KLINE_FALLBACK_WORKERS = 3
_KLINE_FALLBACK_DELAY = 0.3
_KLINE_FALLBACK_CAP = 30
# 按日期问 prompt 补历史：缺得比这多的（多半是长期停牌）一只票一个 K 线请求就能拿全，不值得每天问一次
_PROMPT_GAP_MAX_DAYS = 5
# 补历史缺口之后这趟日更还要问的 prompt（当日那根另算，按只数现算）：掉出池补结算 1、核心召回约 3、
# 流通市值补问 1、成交额前列补问 1——补历史只能用剩下的，不能把后面必需的挤掉
_PROMPT_RESERVE_AFTER_GAPS = 6




# ---------------------------------------------------------------------------
# 板块关联补全（针对无关联的涨跌停股票）
# ---------------------------------------------------------------------------


def _sync_missing_sector_relations(db, limit_move_stocks: list, log=None) -> int:
    """
    对今日涨跌停但 stock_sector_relations 为空的股票，并发补建板块关联。

    数据来源：东财 emweb F10 接口（CoreConception）。
    只关联 is_watched=True 的板块，动态噪声板块自动过滤。
    """
    import httpx
    from concurrent.futures import ThreadPoolExecutor, as_completed

    if not limit_move_stocks:
        return 0

    # 批量查出有关联的 stock_id（避免 N+1）
    stock_ids = [s.id for s in limit_move_stocks]
    has_rel_ids = {
        row[0]
        for row in db.query(StockSectorRelation.stock_id)
        .filter(StockSectorRelation.stock_id.in_(stock_ids))
        .distinct()
        .all()
    }
    stocks_no_rel = [s for s in limit_move_stocks if s.id not in has_rel_ids]

    if not stocks_no_rel:
        return 0

    if log:
        log.info(f"  {len(stocks_no_rel)} 只无关联股，并发从东财F10补建板块关联...")

    # 预加载所有 watched 板块的 code→Sector 映射
    sector_map: dict = {
        s.code: s
        for s in db.query(Sector).filter(Sector.is_watched == True).all()  # noqa
    }

    # 并发拉取各股的板块归属（共享连接池，避免每只股票各开一条新连接）
    max_workers = 10

    def fetch_one(stock, client) -> tuple:
        return stock, fetch_stock_bk_codes(stock.code, client)

    results: list[tuple] = []
    with httpx.Client(
        limits=httpx.Limits(max_connections=max_workers, max_keepalive_connections=max_workers),
    ) as shared_client:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(fetch_one, s, shared_client): s
                for s in stocks_no_rel
            }
            for future in as_completed(futures):
                try:
                    results.append(future.result())
                except Exception:
                    pass

    # 写入关联（单线程操作 DB，跳过已存在的）
    # 先批量读出已有关联，避免重复插入触发 uq_stock_sector 约束
    existing_rel_keys = {
        (r.stock_id, r.sector_id)
        for r in db.query(StockSectorRelation.stock_id, StockSectorRelation.sector_id)
        .filter(StockSectorRelation.stock_id.in_([s.id for s, _ in results]))
        .all()
    }
    total_created = 0
    for stock, bk_codes in results:
        created = 0
        for bk_code in bk_codes:
            sector = sector_map.get(bk_code)
            if not sector:
                continue
            if (stock.id, sector.id) in existing_rel_keys:
                continue
            db.add(StockSectorRelation(stock_id=stock.id, sector_id=sector.id))
            existing_rel_keys.add((stock.id, sector.id))
            created += 1
        if created:
            total_created += created
            if log:
                log.info(f"    {stock.code} {stock.name}: 补建 {created} 条板块关联")

    db.commit()
    return total_created




# ---------------------------------------------------------------------------
# DB 历史快照 → KLineBar 重建（避免重复拉取 60 日 K 线）
# ---------------------------------------------------------------------------

# 当 DB 快照数量达到此阈值时，使用 DB 重建路径；否则走全量拉取路径
_MIN_SNAPSHOTS_FOR_DB_REBUILD = 60


# 快照 → KLineBar 的转换 2026-11-27 挪到 app/services/snapshot_history.snapshots_to_klinebars（涨停雷达刷新
# 按钮也要用库里历史重建 K 线，不再逐只拉 65 天）。这里保留原名，别的脚本和测试照旧从这里 import
from app.services.snapshot_history import snapshots_to_klinebars as _snapshots_to_klinebars  # noqa: E402


def _build_klines_from_db(
    candidates: List[StockBasicInfo],
    db,
    target_date,
) -> tuple[dict, List[StockBasicInfo], List[StockBasicInfo]]:
    """
    将候选股分为两组：
      - db_group：DB 已有 ≥60 条快照，从历史快照重建 KLineBar，只需 API 拉今日一根
      - full_group：DB 快照不足，需 API 拉完整 65 日

    返回：
      (db_klines_map, db_group, full_group)
      db_klines_map — {code: [KLineBar, ...]}（含今日占位 KLineBar，today_bar 待替换）
    """
    from sqlalchemy import func as sqlfunc

    codes = [c.code for c in candidates]

    # 查每只股票在 DB 里非今日历史快照数量 & 批量获取最近 65 条快照
    stock_id_map: dict[str, int] = {
        row[0]: row[1]
        for row in db.query(Stock.code, Stock.id).filter(Stock.code.in_(codes)).all()
    }

    # 快照数量统计（排除 target_date，只看历史）
    snap_counts: dict[int, int] = {}
    if stock_id_map:
        rows = (
            db.query(StockDailySnapshot.stock_id, sqlfunc.count())
            .filter(
                StockDailySnapshot.stock_id.in_(list(stock_id_map.values())),
                StockDailySnapshot.date < target_date,
                StockDailySnapshot.close_price.isnot(None),  # 只有存过 close_price 的才算有效历史
            )
            .group_by(StockDailySnapshot.stock_id)
            .all()
        )
        snap_counts = {sid: cnt for sid, cnt in rows}

    # 批量拉最近 65 条历史快照（date < target_date）
    valid_stock_ids = [
        sid for sid in stock_id_map.values()
        if snap_counts.get(sid, 0) >= _MIN_SNAPSHOTS_FOR_DB_REBUILD
    ]

    # {stock_id: [snap, ...]} 按日期升序，最多取 65 条
    snaps_by_stock: dict[int, list] = {}
    if valid_stock_ids:
        from sqlalchemy import and_
        # 用窗口函数方式：每个 stock_id 取最近 65 条
        subq = (
            db.query(StockDailySnapshot)
            .filter(
                StockDailySnapshot.stock_id.in_(valid_stock_ids),
                StockDailySnapshot.date < target_date,
                # close_price 为空的快照必须排除（2026-08-25修复我自己在 cefb9f4
                # 引入的回归）：上面统计"有效历史条数"时已经过滤了 close_price 为
                # 空的行，但这里真正取65条窗口时没有同样过滤——cefb9f4 开始，当日
                # K线过期又没有涨跌停权威可反推时会留下一行 close_price=NULL 的快照，
                # 它会被取进窗口、在 _snapshots_to_klinebars 里降级成 close=0.0，
                # 于是窗口中间凭空出现一根0元K线，把 MA5/MA60 和次日的涨跌停反推
                # （依赖 prev_close>0）一起带偏。跳过这一天让窗口留个缺口，比塞一根
                # 0元假bar安全得多。
                StockDailySnapshot.close_price.isnot(None),
            )
            .order_by(StockDailySnapshot.stock_id, StockDailySnapshot.date.desc())
            .all()
        )
        for snap in subq:
            lst = snaps_by_stock.setdefault(snap.stock_id, [])
            if len(lst) < 65:
                lst.append(snap)
        # 每组反转为升序
        for sid in snaps_by_stock:
            snaps_by_stock[sid].reverse()

    db_group: List[StockBasicInfo] = []
    full_group: List[StockBasicInfo] = []
    db_klines_map: dict[str, List[KLineBar]] = {}

    for info in candidates:
        sid = stock_id_map.get(info.code)
        snaps = snaps_by_stock.get(sid, []) if sid else []
        if len(snaps) >= _MIN_SNAPSHOTS_FOR_DB_REBUILD:
            db_group.append(info)
            db_klines_map[info.code] = _snapshots_to_klinebars(snaps, info.code, info.is_st)
        else:
            full_group.append(info)

    return db_klines_map, db_group, full_group


# ---------------------------------------------------------------------------
# 候选股精算入库（评分 + 快照）
# ---------------------------------------------------------------------------

def _upsert_stock(
    db, info: StockBasicInfo, stats: StockWindowStats, in_pool: bool,
    derived_fresh: bool = True,
) -> Stock:
    """
    更新或创建 Stock 记录。

    derived_fresh=False 时（2026-08-25新增）只写"元数据"，不写"计算态"。
    区别在于数据来源：名称/市场/ST/是否新股/是否在强势池全部来自当次选股API或
    股票列表接口，跟K线拉没拉到无关，永远是新鲜的；而下面那一堆评分和滚动窗口
    指标全是 compute_window_stats() 基于K线窗口算出来的，窗口最后一根不是今天
    时它们描述的其实是"上一根bar那天"的状态，写进去就等于宣称这是今天的状态。
    这类字段还会被强势池、板块情绪、龙头识别、主线判断一路往上消费，比单纯一个
    显示错的涨幅影响面大得多。

    不写的结果是保留上一次可信计算值——这跟"用一个已知基于旧数据的值去覆盖"
    看似结果相近，实际差别很大：前者是"今天没算，沿用昨天的结论"，后者是"今天
    用昨天的数据重算了一遍并声称这是今天的结论"，后者在多日连续拉取失败时会
    越错越离谱，前者会稳定停在最后一次可信状态上。
    """
    stock = db.query(Stock).filter(Stock.code == info.code).first()
    if not stock:
        # name 必须在 flush 之前给上：stocks.name 是 NOT NULL，只带 code 就 flush
        # 会直接违反约束。正常流程走不到这里（新股在候选组装那一步已经建过 Stock
        # 存根），属于兜底分支，但留着一个必炸的兜底没有意义。
        stock = Stock(code=info.code, name=info.name)
        db.add(stock)
        db.flush()  # 确保 id 生成，防止同一 code 重复插入

    # ── 元数据：来自选股API/列表接口，与K线新鲜度无关，始终更新 ──────────────
    stock.name = info.name
    stock.market = market_label(info.code, info.market)
    stock.is_st = info.is_st
    stock.is_new_stock = stats.is_new_stock
    stock.in_strong_pool = in_pool
    # 移出强势池由选股API权威决定，跟K线无关，任何时候都要清空阶段
    if not in_pool:
        stock.phase = None

    if not derived_fresh:
        return stock

    # ── 计算态：全部依赖K线窗口，只有窗口真的算到今天才更新 ────────────────
    stock.emotion_score = stats.emotion_score
    stock.risk_score = stats.risk_score
    stock.leader_score = stats.leader_score
    stock.board_count_60d = stats.board_count_60d
    stock.board_down_count_60d = stats.board_down_count_60d
    stock.limit_up_days_60d = stats.limit_up_days_60d
    stock.limit_up_days_20d = stats.limit_up_days_20d
    stock.limit_up_days_10d = stats.limit_up_days_10d
    stock.pct_change_60d = round(stats.pct_change_60d, 2)
    stock.pct_change_20d = round(stats.pct_change_20d, 2)
    stock.pct_change_10d = round(stats.pct_change_10d, 2)
    stock.pct_change_5d = round(stats.pct_change_5d, 2) if stats.pct_change_5d is not None else None
    stock.top_10_pct_change_20d = (stats.pct_change_20d > 0 and stats.pct_change_20d > 30)  # 粗判
    # 阶段：仅对强势池股票标记，移出池时清空
    if in_pool:
        stock.phase = stats.phase
    return stock


def _upsert_snapshot(
    db, stock: Stock, stats: StockWindowStats, today: date,
    is_limit_up: bool | None = None, is_limit_down: bool | None = None,
    close_pct_fresh: bool = True, turnover_fresh: bool = True,
    derived_fresh: bool = True, settled: bool = True,
) -> None:
    """
    写入今日快照（存在则更新，不存在则新建）。
    is_limit_up / is_limit_down 传入非 None 时为权威值（来自涨跌停选股 API），
    覆盖本地 K 线反推结果；传入 None 时退回本地计算值。

    三个新鲜度开关分开传（2026-08-25，上一轮只有一个 price_data_fresh 是不够的）：

      close_pct_fresh — 收盘价/涨跌幅可信。当日K线拿到了，或者K线过期但选股API
        确认了涨跌停方向、用交易所规则精确反推出来了。
      turnover_fresh  — 换手率可信。**它和上面那个不是一回事**：用涨跌停规则只能
        反推出价格和涨幅，反推不出换手率，此前把这两者绑在同一个开关上，导致
        涨跌停反推成功的股票会顺手把旧K线那天的换手率也当成今天的写进去（外部
        评审发现的真实bug）。行情兜底那条路也有类似情况——新浪没有换手率字段，
        腾讯有，同一只股票分到哪一路是轮询决定的。
      derived_fresh   — 连板数/涨停天数/N日涨幅/阶段/三个评分可信。这些全部来自
        K线窗口统计，只有窗口真的算到今天才成立，理由同 _upsert_stock()。

    三个都为 False 且这一天本来还没有快照行时，直接不建行——"今天这只股票没有
    可信观测"就应该表现为没有记录，而不是一行日期是今天、字段全是默认值0的记录。
    下游 _refresh_sector_stats 用的是 `if sid in today_snap_map` 逐个判断，缺行会被
    自然跳过；建一行全0的反而会被当成"今天0连板"参与板高统计。
    这同时修掉了 cefb9f4 留下的另一个隐患：那版会建出 close_price=NULL 的快照行，
    次日DB重建窗口时被降级成一根0元K线（另见 _build_klines_from_db 的过滤）。
    """
    snap = (
        db.query(StockDailySnapshot)
        .filter(
            StockDailySnapshot.stock_id == stock.id,
            StockDailySnapshot.date == today,
        )
        .first()
    )
    if not snap:
        if not (close_pct_fresh or turnover_fresh or derived_fresh):
            return          # 今天这只股票没有任何可信观测，不建空行
        snap = StockDailySnapshot(stock_id=stock.id, date=today, is_settled=False)
        db.add(snap)

    if close_pct_fresh:
        snap.close_price = stats.today_close_price
        snap.pct_change = stats.today_pct_change
        snap.is_settled = settled
    elif settled and not snap.is_settled and snap.close_price is not None:
        # 收盘后这一跑没能拿到新数据，而行里存着的是**盘中**写的现价。
        # 旧代码在这里什么也不做，日志还写着"保留上次可信值"——那句话的前提
        # （上次写的是收盘价）在 UI 可随时手动触发的现实下根本不成立，盘中价
        # 就这样就地转正成了当日收盘价。宁可缺失，不要伪造：清掉。
        snap.close_price = None
        snap.pct_change = None
        snap.turnover_rate = None
    if turnover_fresh:
        snap.turnover_rate = stats.today_turnover
    # 成交量/成交额跟 close_price **同一个新鲜度判定**，不另起一套：量和价来自
    # 同一根 bar，价不可信时量也不可信。上面那段"盘中价就地转正成收盘价"的事故
    # 就是因为价和其它字段用了不同的新鲜度条件，这里不重蹈。
    if close_pct_fresh and stats.today_volume is not None:
        snap.volume = stats.today_volume
        snap.amount = stats.today_amount
        snap.volume_source = stats.today_volume_source
    elif settled and not snap.is_settled and snap.volume is not None:
        # 跟 close_price 一起清：留着盘中的半日成交量当全天量，比缺失更有害
        snap.volume = None
        snap.amount = None
        snap.volume_source = None
    # 涨跌停标志：选股API给了权威值就用权威值（跟K线新不新鲜无关，它是独立来源）；
    # 没有权威值时才用K线反推，而K线反推的前提是这根bar确实是今天的。
    if is_limit_up is not None:
        snap.is_limit_up = is_limit_up
    elif derived_fresh:
        snap.is_limit_up = stats.today_is_limit_up
    if is_limit_down is not None:
        snap.is_limit_down = is_limit_down
    elif derived_fresh:
        snap.is_limit_down = stats.today_is_limit_down

    if derived_fresh:
        snap.is_broken_board = stats.today_is_broken_board
        # 一字板仅在最终判定为涨停/跌停时成立（选股 API 可能覆盖 K 线的涨跌停判定）
        snap.is_one_word_limit_up = bool(stats.today_is_one_word_limit_up) and bool(snap.is_limit_up)
        snap.is_one_word_limit_down = bool(stats.today_is_one_word_limit_down) and bool(snap.is_limit_down)
        snap.board_count = stats.board_count_current
        snap.limit_down_count = stats.limit_down_count_current
        snap.board_count_60d = stats.board_count_60d
        snap.board_down_count_60d = stats.board_down_count_60d
        snap.limit_up_days_60d = stats.limit_up_days_60d
        snap.limit_up_days_20d = stats.limit_up_days_20d
        snap.limit_up_days_10d = stats.limit_up_days_10d
        snap.pct_change_60d = round(stats.pct_change_60d, 2)
        snap.pct_change_20d = round(stats.pct_change_20d, 2)
        snap.pct_change_10d = round(stats.pct_change_10d, 2)
        snap.pct_change_5d = round(stats.pct_change_5d, 2) if stats.pct_change_5d is not None else None
        snap.top_10_pct_change_20d = stats.pct_change_20d > 30  # 粗判阈值
        snap.phase = stats.phase                              # 落库当日阶段，供次日赚钱效应分组用
        snap.emotion_score = stats.emotion_score
        snap.risk_score = stats.risk_score
        snap.leader_score = stats.leader_score


# ---------------------------------------------------------------------------
# 板块统计更新
# ---------------------------------------------------------------------------


def _settle_dropped_out_snapshots(db, target_date: date, run_settled: bool,
                                  handled: set, fuyao_key: Optional[str],
                                  log, need_through: Optional[date] = None) -> int:
    """
    结算「盘中进过候选池、收盘前又掉出去」的那些股票的当日快照。

    2026-08-26 生产事故的**第二个**洞（第一个是盘中值就地转正，见 _upsert_snapshot）。
    形状是这样的：

      · 600984 盘中封涨停 → 选股API 把它当"涨停股票"返回 → 进候选池 → 写下
        close=5.43 这一行（盘中价，标 is_settled=False）
      · 收盘前炸板 → **不再是涨停股，选股API 不再返回它** → 收盘那一跑的候选池里
        根本没有它 → _upsert_snapshot 从头到尾没走到它身上
      · 那行盘中价就永久留在库里。不是"跑了但拉取失败"，是压根没跑它

    当天 229 条快照里有 45 条属于这种情况（候选池只有 184 只），而这些恰恰是
    **当天异动最剧烈**的股票——炸板、跌停、冲高回落，正是雷达最该看准的那批。

    只修当日观测字段（收盘价/涨跌幅/涨跌停标志），不重算窗口指标、不碰强势池
    成员和板块关联：这些股票已经掉出候选池，把它们塞回 candidates 会改变
    "候选池"的语义，影响下游一大片。拿不到数据就清空——跟 _upsert_snapshot
    同一条原则，宁可缺失不要伪造。

    只在已收盘的那一跑执行（盘中跑没有"终值"可言）。
    """
    if not run_settled:
        return 0

    stale = (
        db.query(StockDailySnapshot, Stock)
        .join(Stock, Stock.id == StockDailySnapshot.stock_id)
        .filter(StockDailySnapshot.date == target_date,
                StockDailySnapshot.is_settled.is_(False))
        .all()
    )
    todo = [(snap, stock) for snap, stock in stale if stock.code not in handled]
    if not todo:
        return 0

    log.info(f"  [掉出池补结算] {len(todo)} 只盘中进过池子、收盘前掉出去的股票，"
             f"当日快照还是盘中值，补拉K线结算")

    infos = [StockBasicInfo(code=st.code, name=st.name,
                            market=market_int(st.market, st.code),
                            is_st=st.is_st, pct_change=0.0, turnover_rate=0.0)
             for _, st in todo]

    # 先试 dump（全市场都在文件里，这几十只是零额外请求），不行再逐股拉
    bars_map: dict = {}
    if fuyao_key:
        try:
            with daily_k_dump(fuyao_key, need_through=need_through) as dump_path:
                if dump_path:
                    bars_map = load_bars(dump_path, {i.code: i.is_st for i in infos})
        except Exception as e:  # noqa: BLE001
            log.warning(f"    dump 不可用（{type(e).__name__}），退回逐股拉取")
    # 当日那根：先问选股 prompt（按代码一次 100 只），补不上的才逐只拉 K 线（2026-11-27 调换顺序：原来先按
    # 12 并发逐只拉、dump 一挂就是几十个 K 线请求），最后是行情兜底
    def _no_today(i) -> bool:
        return not any(b.date == target_date for b in (bars_map.get(i.code) or []))

    still_miss = [i for i in infos if _no_today(i)]
    if still_miss:
        p_rep, _ = _repair_today_bar_from_prompt(still_miss, bars_map, target_date, log, prefix="    ")
        if p_rep:
            log.info(f"    [掉出池补结算] 选股 prompt 补回 {p_rep}/{len(still_miss)} 只当日bar")
        still_miss = [i for i in still_miss if _no_today(i)]
    if still_miss:
        kl = still_miss[:_KLINE_FALLBACK_CAP]
        got = fetch_klines_batch(kl, days=3, max_workers=_KLINE_FALLBACK_WORKERS,
                                 delay_between=_KLINE_FALLBACK_DELAY, require_date=target_date)
        for c, bars in got.items():
            if any(b.date == target_date for b in bars):
                bars_map[c] = bars
        still_miss = [i for i in still_miss if _no_today(i)]
        log.info(f"    [掉出池补结算] 逐只K线 {len(kl)} 只（{_KLINE_FALLBACK_WORKERS} 并发），"
                 f"之后仍缺 {len(still_miss)} 只")
    # 再走一遍主链路那层行情兜底。少了它，2026-08-31 收盘后这条路是 0/42——
    # 全部清成 NULL，而主链路同一时刻拿到了 231/231。见 _repair_today_bar_from_quotes
    if still_miss:
        rep, rej = _repair_today_bar_from_quotes(still_miss, bars_map, target_date, log, prefix="    ")
        log.info(f"    [掉出池补结算] K线接口没给当日bar的 {len(still_miss)} 只，"
                 f"行情兜底补回 {rep} 只"
                 + (f"（另有 {rej} 只行情自身日期也不是{target_date}，已拒绝）" if rej else ""))

    fixed = cleared = 0
    for snap, stock in todo:
        bars = bars_map.get(stock.code) or []
        bar = bars[-1] if bars and bars[-1].date == target_date else None
        if bar:
            snap.close_price = bar.close_price
            snap.pct_change = bar.pct_change
            snap.is_limit_up = bar.is_limit_up
            snap.is_limit_down = bar.is_limit_down
            snap.is_broken_board = bar.is_broken_board
            snap.is_one_word_limit_up = bar.is_one_word_limit_up
            snap.is_one_word_limit_down = bar.is_one_word_limit_down
            if bar.turnover_rate is not None:
                snap.turnover_rate = bar.turnover_rate
            snap.is_settled = True
            fixed += 1
        else:
            snap.close_price = None
            snap.pct_change = None
            snap.turnover_rate = None
            cleared += 1
    db.commit()
    log.info(f"  [掉出池补结算] 结算 {fixed} 只，拿不到数据清空 {cleared} 只")
    return fixed



def _limit_api_verdict(n_codes: int, failed: bool, pre_open: bool) -> str:
    """
    涨跌停选股接口这一趟算什么（2026-11-26）：
      ok                有结果
      pre_open_zero     盘前如实答 0 只（问的是今天、集合竞价前本来就没有）——不算降级
      failed            请求失败——回退数据库、算降级
      empty_after_open  开盘后还答 0 只——不正常，回退数据库、算降级
    """
    if n_codes:
        return "ok"
    if failed:
        return "failed"
    return "pre_open_zero" if pre_open else "empty_after_open"


def _is_open_session(target_date: date, market_now, probed: bool, cal) -> bool:
    """
    target_date 是不是一个**已经开盘**的交易日（这时 K 线源缺当天那根不能当成休市）。
    市场时钟（腾讯字段 30）在非交易日停在上一交易日收盘后，所以「市场时钟就在 target_date、
    而且过了 09:15」本身就说明今天开盘了；探测失败退回本机时钟时，还要日历明确说是交易日。
    日历明确说休市的，一律不算。
    """
    from app.services.trading_calendar import MARKET_DAY_STARTS, calendar_status
    if market_now is None:
        return False
    now = market_now.astimezone(SH_TZ).replace(tzinfo=None) if market_now.tzinfo else market_now
    st = calendar_status(list(cal), target_date)["is_trading_day"] if cal else None
    if st is False:
        return False
    if now.date() != target_date or now.time() < MARKET_DAY_STARTS:
        return False
    return probed or st is True


def _prompt_row_bar(r: dict, info, d: date):
    """选股 prompt 的一行 → d 那天的 KLineBar，见 eastmoney_fetcher.kline_bar_from_prompt_row。"""
    return kline_bar_from_prompt_row(r, info.code, info.is_st, d)


def _repair_today_bar_from_prompt(infos, klines_map, target_date, log, prefix="  ", rows_out=None):
    """
    用选股 prompt 按代码把缺的**当日 bar** 补回 klines_map（2026-11-25：少打实时接口）。
    返回 (补回数, 数据日期对不上被拒数)。一次 100 只，开高低收、成交量（股）都有；
    数据日期取列名里的日期（OPEN_PRICE<140>{2026-11-25}），**不等于 target_date 一律拒**。
    停牌（零成交）、没拿到的留给后面的行情兜底。

    rows_out：给了就把问回来的行原样存进去（2026-11-27）。这一问的结果里本来就带流通市值，后面推流通股本
    直接用，同一批代码不再问第二遍。
    """
    if not infos:
        return 0, 0
    from app.services import prompt_api
    try:
        rows = prompt_api.fetch_codes([i.code for i in infos])
    except prompt_api.PromptError as e:
        log.info(f"{prefix}⚠️  选股 prompt 补当日bar失败（{e}），改走行情兜底")
        return 0, 0
    if rows_out is not None:
        rows_out.update(rows)
    repaired = rejected = 0
    for info in infos:
        r = rows.get(info.code)
        if not r:
            continue
        if r.get("data_date") != target_date:
            rejected += 1
            continue
        bar = _prompt_row_bar(r, info, target_date)
        if not bar:
            continue
        bars = [b for b in klines_map.get(info.code, []) if b.date != target_date]
        bars.append(bar)
        klines_map[info.code] = bars
        repaired += 1
    return repaired, rejected


def _fill_history_gaps_from_prompt(infos, hist_map, out_map, target_date, cal, reserve, log):
    """
    fuyao dump 没接上的股票（2026-11-27）：先分清「只差当日那根」和「真缺历史」，真缺的按日期问 prompt 补。

    · 只差当日那根（库里历史已经到上一个交易日）——原来照样逐只拉 2~3 天 K 线，只为拿当天那根。当天那根
      后面的「当日 bar 兜底」本来就先问 prompt（按代码一次 100 只），这里直接交给它。
    · 真缺历史、缺的不超过 _PROMPT_GAP_MAX_DAYS 天——按日期问「X年X月X日开盘价；…」，每天每 100 只一问，
      补齐的写进 out_map（跟 dump 补的一样，后面跟库里历史按日期并起来）。
    · 问之前看本次任务还剩几次：留够 reserve 给后面必需的查询，不够就不问，剩下的走逐只 K 线。

    哪天缺要靠交易日历；日历拿不到就分不清（节假日会被当成缺），全部退回逐只 K 线。
    返回 (仍要逐只拉 K 线的 infos, 只差当日那根的代码, 补上的历史 bar {代码: [bar…]})。
    """
    from bisect import bisect_right
    from app.services import prompt_api

    if not infos:
        return [], set(), {}
    if not cal:
        log.info(f"  dump 没接上 {len(infos)} 只，交易日历拿不到、分不清缺哪几天，全部走逐只 K 线")
        return list(infos), set(), {}

    cal = sorted(cal)
    only_today: set = set()
    need: dict = {}                       # {代码: [缺的交易日]}
    too_long: list = []
    by_code = {i.code: i for i in infos}
    for info in infos:
        hist = hist_map.get(info.code) or []
        if not hist:
            too_long.append(info)
            continue
        lo = bisect_right(cal, hist[-1].date)
        missing = [d for d in cal[lo:] if d < target_date]
        if not missing:
            only_today.add(info.code)
        elif len(missing) > _PROMPT_GAP_MAX_DAYS:
            too_long.append(info)
        else:
            need[info.code] = missing

    got: dict = {}                        # {代码: {日期: bar}}
    asked = 0
    stop_why = None
    for d in sorted({d for ds in need.values() for d in ds}):
        codes = [c for c, ds in need.items() if d in ds]
        for i in range(0, len(codes), prompt_api.CODES_PER_QUERY):
            left = prompt_api.task_left()
            if left is not None and left - reserve < 1:
                stop_why = f"本次 prompt 只剩 {left} 次、要留 {reserve} 次给后面必需的查询"
                break
            chunk = codes[i:i + prompt_api.CODES_PER_QUERY]
            try:
                rows = prompt_api.fetch_codes(chunk, fields=prompt_api.bar_fields_on(d), on=d)
            except prompt_api.PromptError as e:
                stop_why = f"选股 prompt 按日期问失败（{e}）"
                break
            finally:
                asked += 1
            for c in chunk:
                r = rows.get(c)
                bar = _prompt_row_bar(r, by_code[c], d) if r else None
                if bar:
                    got.setdefault(c, {})[d] = bar
        if stop_why:
            break

    filled: dict = {}
    rest: list = list(too_long)
    for c, ds in need.items():
        bars = got.get(c) or {}
        if bars:
            # 没补全的也先放进去：逐只 K 线拿到了会整份覆盖，拿不到（超了上限）至少少一个洞
            out_map[c] = [bars[d] for d in sorted(bars)]
        if len(bars) == len(ds):
            filled[c] = out_map[c]
            only_today.add(c)
        else:
            rest.append(by_code[c])

    parts = [f"只差当日那根 {len(only_today) - len(filled)} 只（当日bar交给选股 prompt）"]
    if need:
        days = sorted({len(v) for v in need.values()})
        parts.append(f"缺历史 {len(need)} 只（{days[0]}~{days[-1]} 天），按日期问 prompt 补齐 {len(filled)} 只"
                     f"（{asked} 次查询）")
    if too_long:
        parts.append(f"缺超过 {_PROMPT_GAP_MAX_DAYS} 天的 {len(too_long)} 只")
    log.info(f"  dump 没接上 {len(infos)} 只：" + "；".join(parts)
             + (f"；{stop_why}，没问完" if stop_why else ""))
    return rest, only_today, filled


def _repair_today_bar_from_quotes(infos, klines_map, target_date, log, prefix="  ", suspended=None):
    """
    用实时行情把缺失的**当日 bar** 补回 klines_map。返回 (补回数, 行情自身过期被拒数)。

    抽成公共函数是被一个真 bug 逼出来的：2026-08-31 收盘后那次实跑，主链路
    「行情兜底补回 231/231 只当日bar」，而 _settle_dropped_out_snapshots 那条路
    「结算 0 只，拿不到数据清空 42 只」——同一个市场事实（当日收盘bar），两套
    获取路径，补结算那条只调了 fetch_klines_batch、没有这一层行情兜底。dump 在
    盘后还没出当天数据（覆盖到上一交易日），逐股K线接口当天也常常还没更新，于是
    42 只股票的 close_price/pct_change/turnover_rate 被整片清成 NULL——而这些数据
    其实拿得到，只是没用主链路那个问法去要。

    这已经是本项目第 6 次踩「同一个市场事实有两套判定/获取函数」了，所以这次不是
    在补结算里再抄一遍，而是让两边都调这一个。

    kline_bar_from_quote 内部会校验行情自身的 trade_date 必须等于 target_date，
    过期行情直接拒掉——绝不能把盘中价当收盘价写进去。
    """
    if not infos:
        return 0, 0
    try:
        quotes = fetch_stock_quotes_batch([(i.code, i.market) for i in infos])
    except Exception as e:  # noqa: BLE001
        log.info(f"{prefix}⚠️  行情兜底整体失败（{type(e).__name__}: {e}），保持K线过期状态")
        return 0, 0
    repaired = rejected = 0
    for info in infos:
        q = quotes.get(info.code)
        if not q:
            continue
        bar = kline_bar_from_quote(q, info.code, info.is_st, target_date)
        if not bar:
            if q.trade_date != target_date:
                rejected += 1
            elif suspended is not None and q.volume is not None and q.volume <= 0:
                # 行情是今天的、一整天却没有成交：停牌。交给调用方记停牌日——只在收盘后
                # 那一跑记，盘前没有集合竞价成交的票也是 0
                suspended.add(info.code)
            continue
        bars = [b for b in klines_map.get(info.code, []) if b.date != target_date]
        bars.append(bar)
        klines_map[info.code] = bars
        repaired += 1
    return repaired, rejected


def _prefill_history_from_archive(db, infos, target_date: date, log, archive_path=None) -> int:
    """
    用 10 年存档给「库里历史不足、本来要逐股拉 65 天」的候选票补历史快照，返回补了
    多少行。补够 60 根的就能走 DB 重建，不用再打逐股接口（用户 2026-09-11 要求）。

    存档只到它生成的那天，之后的空当由 DB 重建组原有的两条路补：10 日 dump 接得上
    就用 dump，接不上就按每只票各自的缺口逐股拉（gap+2 天）——不会留下看不见的洞。

    存档是加速手段不是依赖：没有、读不了、里面没这只票，都静默退回逐股拉那条老路。
    写入走 insert_history_bars，跟 10 日 dump 补历史、full_dump heal 同一套规则。
    每只票对同一份存档只试一次（archive_tried），见 fuyao_archive 那段注释。
    """
    path = archive_path or ARCHIVE_PATH
    d = archive_max_date(path)
    if not infos or d is None:
        return 0
    tried = archive_tried(path)
    wanted = {i.code: bool(i.is_st) for i in infos if i.code not in tried}
    if not wanted:
        return 0
    sid_by_code = {c: sid for c, sid in
                   db.query(Stock.code, Stock.id).filter(Stock.code.in_(list(wanted)))}
    try:
        # 65 个交易日 ≈ 97 个自然日，再放 20 天：长假 + 第一根要丢掉（没有前收）
        bars_map = read_archive_bars(wanted, d - timedelta(days=65 * 3 // 2 + 20), path)
    except Exception as e:  # noqa: BLE001
        log.warning(f"存档补历史跳过（读存档失败：{type(e).__name__}: {e}）")
        return 0
    bars_map = {c: b[-65:] for c, b in bars_map.items()}     # 跟逐股全量拉的窗口一样长
    added, _ = insert_history_bars(db, bars_map, sid_by_code, target_date)
    archive_mark_tried(list(wanted), path)
    missing = [c for c in wanted if c not in bars_map]
    log.info(f"存档补历史：{len(bars_map)}/{len(wanted)} 只补 {added} 行（存档到 {d}）"
             + (f"；存档里没有 {'、'.join(missing[:5])}{' 等' if len(missing) > 5 else ''}"
                if missing else ""))
    return added


def _fetch_cohort_outcome_quotes(db, target_date: date, market_now, log) -> tuple:
    """
    昨日群体里、今天不在候选池的票，批量查一次当日行情存进 cohort_outcome_quotes。
    返回 (需要补的只数, 存下的只数, 行情自身日期不对被拒的只数)。

    只给市场效应算「今日反馈」用，**不写快照**（原因见 CohortOutcomeQuote）。
    行情走 kline_bar_from_quote：日期不是 target_date 的一律拒掉，停牌、过期都照实
    算缺失，不拿别的日子冒充今天。成员范围走 cohort_member_ids——跟统计同一个判定。
    """
    prev = _effect_prev_trading_date(db, target_date)
    if prev is None:
        return 0, 0, 0
    members = cohort_member_ids(db, prev)
    if not members:
        return 0, 0, 0
    have = {sid for (sid,) in db.query(StockDailySnapshot.stock_id).filter(
        StockDailySnapshot.date == target_date,
        StockDailySnapshot.stock_id.in_(list(members)),
        StockDailySnapshot.pct_change.isnot(None))}
    need = sorted(members - have)
    if not need:
        return 0, 0, 0
    stocks = db.query(Stock.id, Stock.code, Stock.market, Stock.is_st).filter(Stock.id.in_(need)).all()
    try:
        quotes = fetch_stock_quotes_batch([(code, market_int(mkt, code)) for _, code, mkt, _ in stocks])
    except Exception as e:  # noqa: BLE001
        log.warning(f"昨日群体行情补抓整体失败（{type(e).__name__}: {e}），今日反馈只含候选池里的票")
        return len(need), 0, 0
    rows, rejected = [], 0
    for sid, code, _, is_st in stocks:
        q = quotes.get(code)
        if not q:
            continue
        bar = kline_bar_from_quote(q, code, bool(is_st), target_date)
        if not bar:
            if q.trade_date != target_date:
                rejected += 1
            continue
        rows.append((sid, bar.close_price, bar.pct_change, bar.is_limit_up, bar.is_limit_down))
    saved = save_outcome_quotes(db, target_date, rows, bar_is_settled(target_date, market_now),
                                datetime.now(SH_TZ).replace(tzinfo=None))
    return len(need), saved, rejected


def _backfill_history_from_dump(db, target_date: date, fuyao_key, log,
                                need_through: Optional[date] = None) -> int:
    """
    用已下载的 dump 给**库里全部股票**补历史快照，零额外请求。

    治的是"放空造成缺口"这个根因。现在只有候选池内的股票每天写快照（今天 146 只
    /共 2417 只），一只票掉出池子就断档；等它回来，缺口往往 26~65 天，dump 的 10 天
    接不上，只能 65 天全量拉。2026-08-27 盘中实测：dump 命中 138/142，回落的 4 只
    **全部**是 26~65 天缺口——正是这一类。

    补齐之后缺口永远不超过 1 天，dump 必定接得上；`<60条快照` 的 full_group 也会在
    60 个交易日内自然消化，只剩真正的新股上市。

    三条约束：
    1. **只补 date < target_date 的历史日**，当日那一行永远归主流程写。这样对
       `_refresh_sector_stats`（只读 date == target_date）零影响——板块涨停数、
       情绪温度、建议仓位一个数都不会变。这是刻意的：口径变更不该搭这趟车。
    2. **已存在的行绝不覆盖**，跟 full_group 自举同一条规矩。主流程写的行带着
       选股API的权威涨跌停标记，dump 推算的不该盖掉它。
    3. **只写 K 线原始字段**（OHLC/收盘/涨跌幅/涨跌停标志），不写连板数、涨停天数、
       评分、阶段这些窗口统计——那些要完整窗口才算得准，这里没有。
    """
    if not fuyao_key:
        return 0
    stock_rows = db.query(Stock.id, Stock.code, Stock.is_st).all()
    if not stock_rows:
        return 0
    wanted = {r[1]: bool(r[2]) for r in stock_rows}
    sid_by_code = {r[1]: r[0] for r in stock_rows}

    try:
        with daily_k_dump(fuyao_key, need_through=need_through) as dump_path:
            if not dump_path:
                return 0
            bars_map = load_bars(dump_path, wanted)
    except Exception as e:  # noqa: BLE001
        log.warning(f"历史快照补全跳过（dump 不可用：{type(e).__name__}）")
        return 0
    if not bars_map:
        return 0

    # 写入规则（只写历史日 / 已有行绝不覆盖、原为空的量额除外 / 只写 K 线原始字段）
    # 统一在 snapshot_history.insert_history_bars——10 年存档补洞走的也是它，
    # 两边写出来的行必须一模一样
    added, backfilled_vol = insert_history_bars(db, bars_map, sid_by_code, target_date)
    if added:
        n_dates = len({b.date for bars in bars_map.values() for b in bars if b.date < target_date})
        log.info(f"历史快照补全：{added} 条（{len(bars_map)} 只股票 × {n_dates} 个交易日，"
                 f"用已下载的 dump，零额外请求）")
    if backfilled_vol:
        # 单独报：这是给**已有行**补新加的量能字段，跟"新建行"是两回事，
        # 混在一个数里看不出哪种在发生
        log.info(f"历史量能补齐：{backfilled_vol} 行已有快照补上成交量/成交额"
                 f"（仅原值为空的行，不覆盖已有值）")
    return added


def _refresh_sector_stats(db, target_date) -> None:
    """
    重新计算板块统计指标，使用直接 DB 联查替代懒加载，避免 N+1 查询。
    limit_up_count / limit_down_count 限定 target_date 当日快照，
    覆盖 stock_sector_relations 中的所有成员（不限于强势池）。
    """
    from sqlalchemy import func as sqlfunc

    # ── 一次性批量查询今日所有快照 ────────────────────────────────────────────
    # {stock_id: StockDailySnapshot}
    today_snap_map: dict = {
        snap.stock_id: snap
        for snap in db.query(StockDailySnapshot)
        .filter(StockDailySnapshot.date == target_date)
        .all()
    }

    # ── 一次性批量查询所有板块的成员关系 ─────────────────────────────────────
    # {sector_id: [stock_id, ...]}
    from collections import defaultdict
    sector_stock_map: dict = defaultdict(list)
    for rel in db.query(StockSectorRelation).all():
        sector_stock_map[rel.sector_id].append(rel.stock_id)

    # ── 按 stock_id 查强势股 ─────────────────────────────────────────────────
    strong_ids: set = {
        s.id for s in db.query(Stock.id).filter(Stock.in_strong_pool == True).all()  # noqa: E712
    }
    # 强势股完整对象（用于 leader_score / emotion_score 等字段）
    strong_map: dict = {
        s.id: s for s in db.query(Stock).filter(Stock.in_strong_pool == True).all()  # noqa: E712
    }

    sectors = db.query(Sector).all()
    for sector in sectors:
        stock_ids = sector_stock_map.get(sector.id, [])
        if not stock_ids:
            continue

        # 今日有快照的成员（非强势股也参与涨停/跌停统计）
        snaps_today = [today_snap_map[sid] for sid in stock_ids if sid in today_snap_map]

        # 板块内强势股（用于情绪/风险/板高等评分）
        strong_in_sector = [strong_map[sid] for sid in stock_ids if sid in strong_map]

        sector.strong_stock_count = len(strong_in_sector)
        sector.limit_up_count   = sum(1 for s in snaps_today if s.is_limit_up)
        sector.limit_down_count = sum(1 for s in snaps_today if s.is_limit_down)
        sector.one_word_up_count   = sum(1 for s in snaps_today if s.is_one_word_limit_up)
        sector.one_word_down_count = sum(1 for s in snaps_today if s.is_one_word_limit_down)
        sector.board_height = max(
            (today_snap_map[s.id].board_count for s in strong_in_sector if s.id in today_snap_map),
            default=0,
        )
        sector.emotion_score = (
            sum(s.emotion_score for s in strong_in_sector) / len(strong_in_sector)
            if strong_in_sector else 0.0
        )
        sector.risk_score = (
            sum(s.risk_score for s in strong_in_sector) / len(strong_in_sector)
            if strong_in_sector else 0.0
        )
        sector.continuity_score = min(100.0, sector.board_height * 15.0 + len(strong_in_sector) * 5.0)

        if strong_in_sector:
            leader = max(strong_in_sector, key=lambda s: s.leader_score)
            sector.leader_stock_id = leader.id

    db.commit()


# ---------------------------------------------------------------------------
# 板块排名 tag 写入
# ---------------------------------------------------------------------------

def _refresh_sector_ranks(db) -> None:
    """
    对 is_watched=True 的板块，计算7个维度的 dense rank（前5名，value>0）并落库。
    必须在 _refresh_sector_stats / refresh_sector_phases 之后调用。
    """
    sectors = db.query(Sector).filter(Sector.is_watched == True).all()  # noqa

    RANK_FIELDS = [
        ("rank_5d",     "pct_change_5d"),
        ("rank_10d",    "pct_change_10d"),
        ("rank_20d",    "pct_change_20d"),
        ("rank_60d",    "pct_change_60d"),
        ("rank_lu",     "limit_up_count"),
        ("rank_board",  "board_height"),
        ("rank_strong", "strong_stock_count"),
    ]

    # 先全部清空本轮 rank（防止旧数据残留）
    for s in sectors:
        for rank_key, _ in RANK_FIELDS:
            setattr(s, rank_key, None)

    for rank_key, field in RANK_FIELDS:
        eligible = [s for s in sectors if (getattr(s, field, 0) or 0) > 0]
        eligible.sort(key=lambda s: getattr(s, field) or 0, reverse=True)
        rank, prev_val, count = 1, None, 0
        for s in eligible:
            val = getattr(s, field) or 0
            if prev_val is not None and val != prev_val:
                rank = count + 1
                if rank > 5:
                    break
            if rank <= 5:
                setattr(s, rank_key, rank)
            prev_val = val
            count += 1

    db.commit()


# ---------------------------------------------------------------------------
# 每日 Review 快照
# ---------------------------------------------------------------------------

def _update_primary_sectors(db) -> None:
    """
    为所有强势股计算并落库主板块（primary_sector_id / primary_sector_name）。
    优先级：watched板块 → strong_stock_count 最多 → board_height 最高 → emotion_score 最高。
    必须在 _refresh_sector_stats / refresh_sector_phases 之后调用（保证统计数据当日最新）。
    """
    stocks = db.query(Stock).all()  # 全量：包含曾经入池的股票也要更新
    if not stocks:
        return

    stock_ids = [s.id for s in stocks]
    all_rels = (
        db.query(StockSectorRelation)
        .filter(StockSectorRelation.stock_id.in_(stock_ids))
        .all()
    )

    sector_id_set = {rel.sector_id for rel in all_rels}
    sector_map: dict[int, Sector] = {}
    if sector_id_set:
        sector_map = {
            s.id: s
            for s in db.query(Sector).filter(
                Sector.id.in_(sector_id_set),
                Sector.is_watched == True,  # noqa: E712
            ).all()
        }

    # stock_id → [sector_id, ...]（保留原始关联顺序）
    stock_rel_sids: dict[int, list[int]] = {}
    for rel in all_rels:
        stock_rel_sids.setdefault(rel.stock_id, []).append(rel.sector_id)

    updated = 0
    for stock in stocks:
        sids = stock_rel_sids.get(stock.id, [])
        watched = [sector_map[sid] for sid in sids if sid in sector_map]

        if not watched:
            if stock.primary_sector_id is not None or stock.primary_sector_name is not None:
                stock.primary_sector_id = None
                stock.primary_sector_name = None
                updated += 1
            continue

        # 优先级：股票数最多 → 连板高度最高 → 情绪分最高
        best = max(watched, key=lambda s: (s.strong_stock_count, s.board_height, s.emotion_score))

        if stock.primary_sector_id != best.id:
            stock.primary_sector_id = best.id
            stock.primary_sector_name = best.name
            updated += 1

    db.commit()
    print(f"  主板块已更新: {updated} 只股票")


def _save_daily_review(db, today: date) -> None:
    """将今日市场状态写入 DailyReview 表（用于情绪曲线历史及赚钱效应历史）"""
    from app.services.market_state_service import (
        _compute_profit_effect, _compute_loss_effect,
        _emotion_temperature, _classify_market_phase, _classify_emotion_cycle,
        _suggested_position, get_profit_effect,
    )
    from app.services.dragon_leader_service import identify_dragon_leaders

    # 只使用「已关注」板块（与 get_current_market_state 保持一致）
    sectors = db.query(Sector).filter(Sector.is_watched == True).all()  # noqa: E712
    profit = _compute_profit_effect(sectors)
    loss = _compute_loss_effect(sectors)
    temp = _emotion_temperature(profit, loss)
    phase = _classify_market_phase(temp)
    cycle = _classify_emotion_cycle(temp)
    position = _suggested_position(phase, loss)

    # ── 强势股今日快照（批量，统一用于均涨幅 + 涨跌停统计）─────────────────
    today_snaps = (
        db.query(StockDailySnapshot)
        .join(Stock, Stock.id == StockDailySnapshot.stock_id)
        .filter(
            StockDailySnapshot.date == today,
            Stock.in_strong_pool == True,  # noqa: E712
        )
        .all()
    )
    pcts = [s.pct_change for s in today_snaps if s.pct_change is not None]
    strong_pool_avg_pct = round(sum(pcts) / len(pcts), 2) if pcts else None

    def _cls(p: float) -> str:
        return "up" if p > 0.5 else ("down" if p < -0.5 else "flat")

    overall_up    = sum(1 for p in pcts if _cls(p) == "up")
    overall_down  = sum(1 for p in pcts if _cls(p) == "down")
    overall_lu    = sum(1 for s in today_snaps if s.is_limit_up)
    overall_ld    = sum(1 for s in today_snaps if s.is_limit_down)

    # ── 赚钱效应分组 & 板块快照 ──────────────────────────────────────────
    pe = get_profit_effect(db)
    # 2026-12-08：不再写 profit_effect_groups（昨日涨停 / 震荡 / 走弱 / 破位龙头四组，`Stock.phase` 口径，
    # 前端早就不读了）。列和历史行先留着，要删另说
    profit_sectors_json = None
    if pe.has_data:
        profit_sectors_json = [
            {
                "sector_code": s.sector_code, "sector_name": s.sector_name,
                "stock_count": s.stock_count, "avg_pct": s.avg_pct,
                "up_count": s.up_count, "down_count": s.down_count,
            }
            for s in pe.sectors
        ]

    # ── 活跃板块快照（phase >= 2）────────────────────────────────────────
    active_sectors_json = [
        {
            "code": s.code, "name": s.name,
            "phase": s.phase, "emotion_score": s.emotion_score,
            "strong_stock_count": s.strong_stock_count, "board_height": s.board_height,
        }
        for s in sorted(sectors, key=lambda x: x.emotion_score, reverse=True)
        if s.phase in (2, 3)
    ]

    # ── 板块强弱名单 ──────────────────────────────────────────────────────
    strong_sectors_list   = [s.name for s in sectors if s.phase in (2, 3)]
    dangerous_sectors_list = [s.name for s in sectors if s.phase in (5, 6)]

    # ── 龙头股快照 ────────────────────────────────────────────────────────
    leaders = identify_dragon_leaders(db)
    dragon_changes_json = [
        {
            "stock_code": l.stock_code, "stock_name": l.stock_name,
            "sector_name": l.sector_name, "leader_type": l.leader_type,
            "board_height": l.board_height, "leader_score": l.leader_score,
            "risk_score": l.risk_score,
        }
        for l in leaders
    ]

    # ── 写入 DailyReview ─────────────────────────────────────────────────
    db.query(DailyReview).filter(DailyReview.date == today).delete()
    review = DailyReview(
        date=today,
        market_phase=phase,
        profit_effect_score=round(profit, 1),
        loss_effect_score=round(loss, 1),
        strong_pool_avg_pct=strong_pool_avg_pct,
        overall_up_count=overall_up,
        overall_down_count=overall_down,
        overall_limit_up_count=overall_lu,
        overall_limit_down_count=overall_ld,
        emotional_temperature=round(temp, 1),
        suggested_position_level=round(position, 1),
        emotion_cycle=cycle,
        strong_sectors=strong_sectors_list,
        dangerous_sectors=dangerous_sectors_list,
        active_sectors=active_sectors_json,
        dragon_changes=dragon_changes_json,
        profit_effect_sectors=profit_sectors_json,
        market_summary=(
            f"[{today}] 自动生成 — 情绪温度 {round(temp, 1)}，"
            f"市场阶段 {phase}，强势股均涨幅 {strong_pool_avg_pct}%，"
            f"涨停 {overall_lu} 只"
        ),
    )
    db.add(review)
    db.commit()
    print(f"  DailyReview 已写入: 龙头 {len(dragon_changes_json)} 只，"
          f"活跃板块 {len(active_sectors_json)} 个，"
          f"板块快照 {len(profit_sectors_json or [])} 个")


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run_daily_update(target_date: date, skip_boards: bool = False) -> dict:
    """
    执行每日更新。返回汇总 dict：
      {"degraded": bool, "warnings": [str]}
    degraded=True 表示有数据源 API 降级（已回退 DB），界面应提示数据可能不完整/过时。
    抛异常的硬失败由调用方捕获，不在此返回。
    """
    log = StepLogger(target_date)
    # 外部接口调用按主机计数，结尾汇总打印（2026-11-25：一个接口不要过分调用，先得看得见）
    from app.services import api_call_counter
    api_call_counter.install()
    api_call_counter.reset()
    # 选股 prompt 一次日更 20 次以内（用户 2026-11-26 定）：超额的那一问不发，按「没拿到」走兜底
    from app.services import prompt_api as _prompt_api
    _prompt_api.start_task("日更")
    # 清掉上一轮的 dump 熔断标记：本轮 dump 有三个调用点，第一个撞上网络不可达
    # 之后另外两个直接跳过，不再对着同一个地址反复重连（2026-08-28 那次白等几分钟）
    reset_dump_availability()
    db = SessionLocal()
    api_warnings: list[str] = []   # API 降级告警（供界面提示，数据可能不完整或过时）

    def _result() -> dict:
        return {"degraded": bool(api_warnings), "warnings": list(api_warnings)}

    try:
        init_db()

        # ── 筛选条件加载 ─────────────────────────────────────────
        criteria = get_active_criteria(db)
        if not criteria:
            log.info("❌ 未找到生效的筛选条件，请先运行 scripts/init_screening.py")
            return _result()
        log.info(f"筛选条件: {criteria.name} | "
                 f"连板>={criteria.min_board_count_60d+1} | "
                 f"60日涨停>={criteria.min_limit_up_days_60d+1} | "
                 f"10日涨停>={criteria.min_limit_up_days_10d+1} | "
                 f"20日涨幅前{criteria.top_pct_rank_20d}%")

        # ── 第1步：确定候选股（通过东财选股 API）──────────────────
        log.begin("确定候选股")

        # 强势池 prompt 收窄迁移（2026-09-03）。幂等，每次跑都调一次：
        # 只覆盖认得出的旧默认值，用户真正自定义过的一个字都不动。
        # 必须在读 prompt 之前——这一跑就要用新口径选股。
        try:
            from app.services.pool_config_service import migrate_strong_pool_keyword
            _mig = migrate_strong_pool_keyword(db)
            if _mig["action"] == "migrated":
                log.info(f"强势池 prompt 已迁移到收窄口径（原值已存 "
                         f"strong_pool_keyword_migrated_from，可回滚）")
            elif _mig["action"] == "skipped":
                # 认不出的自定义值必须报出来——静默跳过等于让用户以为新口径生效了
                log.warning(f"检测到未知的自定义强势池 prompt，**未覆盖**，"
                            f"收窄口径不会生效：{_mig['old']}")
        except Exception as e:  # noqa: BLE001
            log.info(f"强势池 prompt 迁移检查失败（不影响主流程）: {e}")
            db.rollback()

        # 读取可编辑的选股 API prompt（界面可改；未设置则用默认常量）
        from app.services.pool_config_service import get_pool_keywords
        _kw = get_pool_keywords(db)
        strong_kw, limit_kw, turnover_kw = _kw["strong_pool_keyword"], _kw["limit_move_keyword"], _kw["turnover_pool_keyword"]
        log.info(f"强势池 prompt（{'自定义' if _kw['is_strong_custom'] else '默认'}）: {strong_kw}")
        log.info(f"涨跌停 prompt（{'自定义' if _kw['is_limit_custom'] else '默认'}）: {limit_kw}")

        # ── 市场时间探测（整轮只问一次）─────────────────────────────────────────
        # 2026-11-26 挪到第 1 步之前：要先知道是不是盘前（09:15 前），才分得清「涨跌停接口如实答 0 只」
        # 和「接口挂了」。时间取自腾讯行情字段30（市场自己的时间戳），不用本机时钟。
        market_now = probe_market_now()
        _market_probed = market_now is not None
        if market_now is None:
            market_now = datetime.now(SH_TZ)
            log.warning(f"市场时间探测失败，退回本机时钟 {market_now:%H:%M:%S}（"
                        f"若本机时区/时间不准，可能把盘中价误判为收盘价）")
        # 盘前 = 市场时钟（探测失败时本机时钟）还没走到 target_date 的 09:15
        from app.services.trading_calendar import MARKET_DAY_STARTS as _MDS
        _mn0 = market_now.astimezone(SH_TZ).replace(tzinfo=None) if market_now.tzinfo else market_now
        _pre_open = not (_mn0.date() == target_date and _mn0.time() >= _MDS)

        # 并发调三个东财选股 API（with_names=True 顺带带回股票名，省去全市场拉取）
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=3) as ex:
            fut_strong   = ex.submit(fetch_strong_pool_codes, keyword=strong_kw, with_names=True)
            fut_limit    = ex.submit(fetch_limit_move_codes, keyword=limit_kw, with_detail=True,
                                     raise_on_error=True)
            fut_turnover = ex.submit(fetch_turnover_top_stocks, turnover_kw)
            api_pool_names    = fut_strong.result()    # {code: name}
            limit_api_failed = False
            try:
                api_limit_detail = fut_limit.result()  # {code: {"name", "limit_dir"}}
            except PromptError as e:
                api_limit_detail, limit_api_failed = {}, True
                log.info(f"涨跌停选股 API 请求失败：{e}")
            api_turnover_rows = fut_turnover.result()  # [{"code","name",...}, ...]

        api_pool_codes    = set(api_pool_names)
        api_limit_codes   = set(api_limit_detail)
        api_turnover_codes = {row["code"] for row in api_turnover_rows}
        if api_turnover_codes:
            log.info(f"成交额选股 API: {len(api_turnover_codes)} 只（并入候选股，补全强势股字段）")
        # 用于刷新已知候选股的 name，并给新股直接命名，替代全市场列表拉取——三路来源
        # 都可以用来补名字。
        api_name_map: dict[str, str] = {
            **api_pool_names,
            **{c: d["name"] for c, d in api_limit_detail.items()},
            **{row["code"]: row["name"] for row in api_turnover_rows},
        }
        # 真实bug修复（2026-08-25，外部评审指出）：is_st=False（摘帽自动修正）此前
        # 只要出现在上面任一来源的合并map里就触发——但 TURNOVER_POOL_KEYWORD（"成交额
        # 排序前60；成交额大于20亿"）没有"非ST"这个筛选条件，不像STRONG_POOL_KEYWORD/
        # LIMIT_MOVE_KEYWORD那样明确写了"非ST"。一只真实ST股票只要成交额够大进了成交额
        # 前60榜单（ST股完全可能放量），就会被这个逻辑误判成"摘帽"清空is_st，进而影响
        # 涨跌停幅度判定（5%错判成10%）。只有明确带"非ST"筛选条件的两路来源才能触发
        # is_st=False这个修正，成交额来源只用来补名字，不参与ST状态判断。
        api_non_st_codes = api_pool_codes | api_limit_codes

        # 涨跌停 API 是否真正返回数据（决定是否以其为涨跌停的权威来源）。
        # 失败回退到 DB 时不做权威覆盖/对账，避免循环依赖与误清。
        limit_api_ok = bool(api_limit_codes)

        # 强势池：API 结果为准，失败回退 DB
        db_pool_codes = {
            s.code for s in db.query(Stock).filter(Stock.in_strong_pool == True).all()  # noqa
        }
        if api_pool_codes:
            strong_pool_codes = api_pool_codes
            log.info(f"强势股 API: {len(api_pool_codes)} 只")
            in_db_not_api = db_pool_codes - api_pool_codes
            in_api_not_db = api_pool_codes - db_pool_codes
            if in_db_not_api:
                log.info(f"  DB有但API无（待退出）: {sorted(in_db_not_api)}")
            if in_api_not_db:
                log.info(f"  API有但DB无（待入池）: {sorted(in_api_not_db)}")
        else:
            strong_pool_codes = db_pool_codes
            log.info(f"强势股 API 不可用，回退 DB {len(db_pool_codes)} 只")
            api_warnings.append("强势股选股 API 调用失败，已回退数据库历史，强势池可能未更新")

        _lv = _limit_api_verdict(len(api_limit_codes), limit_api_failed, _pre_open)
        if _lv == "ok":
            log.info(f"涨跌停 API: {len(api_limit_codes)} 只")
        elif _lv == "pre_open_zero":
            # 盘前问「涨停股票或者跌停股票」问的是今天，集合竞价前本来就是 0 只（2026-11-26 09:03 / 09:10 实测）。
            # 接口是好的，不算降级；这一趟会把目标日修正回上一交易日、按本地 K 线判涨跌停
            log.info(f"涨跌停 API：盘前（市场时间 {market_now:%m-%d %H:%M}），今天还没有涨跌停，接口如实返回 0 只——"
                     f"不算降级，本次按本地 K 线判")
        else:
            # 涨跌停 API 失败时回退：从昨日快照补充
            api_limit_codes = {
                row[0]
                for row in db.query(Stock.code)
                .join(StockDailySnapshot, StockDailySnapshot.stock_id == Stock.id)
                .filter(
                    StockDailySnapshot.date == target_date,
                    or_(
                        StockDailySnapshot.is_limit_up == True,    # noqa
                        StockDailySnapshot.is_limit_down == True,  # noqa
                    ),
                ).all()
            }
            if _lv == "failed":
                log.info(f"涨跌停 API 不可用，回退 DB {len(api_limit_codes)} 只")
                api_warnings.append("涨跌停选股 API 调用失败，已回退数据库历史，今日涨跌停数据可能不完整或过时")
            else:
                log.info(f"涨跌停 API 开盘后返回 0 只（不正常），回退 DB {len(api_limit_codes)} 只")
                api_warnings.append("涨跌停选股 API 开盘后返回 0 只，已回退数据库历史，今日涨跌停数据可能不完整")

        # 候选股 = 强势池 ∪ 涨跌停 ∪ 成交额概览今日上榜（并入后，这些高成交额但不常涨跌停
        # /不常入强势池的大盘股，也能在 Stock 表里留下真实的龙头分/风险分/多周期涨幅，
        # 而不是永远缺失——否则「成交额概览」板块详情面板里这些股票只能显示"—"）
        all_candidate_codes = strong_pool_codes | api_limit_codes | api_turnover_codes

        # 强势池回收：DB 标记 in_strong_pool 但已不在选股 API 结果的「待退出」股，
        # 并入候选重抓 → 走入池判断(in_pool=code in strong_pool_codes=False)自动回收，
        # 同时补今日快照。否则它们永久滞留强势池(幽灵)、且 today_* 长期陈旧。
        # 仅在强势池 API 成功时执行（失败回退 DB 时 strong_pool_codes==db_pool_codes，无差集）。
        if api_pool_codes:
            retire_codes = db_pool_codes - strong_pool_codes
            if retire_codes:
                all_candidate_codes = all_candidate_codes | retire_codes
                log.info(f"强势池回收：并入 {len(retire_codes)} 只待退出股重抓并回收")

        # 涨跌停复核：当日快照已标涨跌停、但已不在 API 名单里的股票，并入候选重抓，
        # 以收盘价重算（解决盘中涨跌停、尾盘打开后因退出候选集而状态无法更新的问题）。
        if limit_api_ok:
            recheck_codes = {
                row[0]
                for row in db.query(Stock.code)
                .join(StockDailySnapshot, StockDailySnapshot.stock_id == Stock.id)
                .filter(
                    StockDailySnapshot.date == target_date,
                    or_(
                        StockDailySnapshot.is_limit_up == True,    # noqa: E712
                        StockDailySnapshot.is_limit_down == True,  # noqa: E712
                    ),
                    Stock.code.notin_(api_limit_codes),
                ).all()
            }
            if recheck_codes:
                all_candidate_codes = all_candidate_codes | recheck_codes
                log.info(f"涨跌停复核：并入 {len(recheck_codes)} 只（曾标记今已退出名单）重抓")

        # 从 DB 构建 StockBasicInfo（已知股票直接读库，未知股票创建 stub）
        known_stocks = {
            s.code: s
            for s in db.query(Stock).filter(Stock.code.in_(all_candidate_codes)).all()
        }

        # 刷新已知候选股的 name / is_st：名字由选股 API 直接带回（api_name_map，三路
        # 来源都可以补名字）；is_st=False 只由明确带「非ST」筛选条件的来源触发
        # （api_non_st_codes，不包括成交额来源，见上面注释）。
        refreshed = 0
        for code, s in known_stocks.items():
            fresh = api_name_map.get(code)
            is_confirmed_non_st = code in api_non_st_codes
            if fresh and (s.name != fresh or (s.is_st and is_confirmed_non_st)):
                s.name = fresh
                if is_confirmed_non_st:
                    s.is_st = False
                refreshed += 1
        if refreshed:
            log.info(f"  刷新股票名称/ST状态 {refreshed} 只（选股API）")

        # 仍缺名字的新代码（不在选股结果里，如复核股/极少数新股）才回退全市场列表补名
        new_codes = all_candidate_codes - set(known_stocks.keys())
        unnamed_new = {c for c in new_codes if c not in api_name_map}
        fallback_name_map: dict[str, str] = {}
        if unnamed_new:
            log.info(f"  {len(unnamed_new)} 只新代码不在选股结果，回退全市场列表补名...")
            try:
                fallback_name_map = {s.code: s.name for s in fetch_main_board_stocks()}
            except Exception as e:
                log.info(f"  全市场列表补名失败（忽略，用 code 占位）: {e}")

        candidates: List[StockBasicInfo] = []
        for code in all_candidate_codes:
            s = known_stocks.get(code)
            if s:
                candidates.append(StockBasicInfo(
                    code=s.code,
                    name=s.name,
                    market=market_int(s.market, s.code),
                    is_st=s.is_st,
                    pct_change=0.0,
                    turnover_rate=0.0,
                    listing_date=getattr(s, "ipo_date", None),
                ))
            else:
                # 新股：按代码前缀推断市场；名称优先选股API，其次全市场列表，最后用 code 占位
                # 注意：北交所(920/8/4 开头)东财 secid 用 market=0；仅 6/5/900(沪B) 为沪市
                mkt = 1 if code.startswith(("6", "5", "900")) else 0
                real_name = api_name_map.get(code) or fallback_name_map.get(code) or code
                is_st_new = "ST" in real_name   # 选股结果非ST→False；fallback名字含ST则True
                stub = Stock(
                    code=code,
                    name=real_name,
                    market="SH" if mkt == 1 else "SZ",
                    is_st=is_st_new,
                    is_new_stock=False,
                )
                db.add(stub)
                db.flush()
                candidates.append(StockBasicInfo(
                    code=code, name=real_name, market=mkt,
                    is_st=is_st_new, pct_change=0.0, turnover_rate=0.0,
                ))
        db.commit()

        stock_map: Dict[str, StockBasicInfo] = {c.code: c for c in candidates}

        if not candidates:
            log.end(ok=False, detail="无候选股，退出")
            return _result()

        lu_cnt = len(api_limit_codes - strong_pool_codes)
        ld_cnt = 0   # API 不区分涨停/跌停，统计合并
        log.end(detail=(
            f"强势池 {len(strong_pool_codes)} 只，涨跌停 {len(api_limit_codes)} 只，"
            f"候选共 {len(candidates)} 只（去重后）"
        ))

        # 预取板块龙头 codes
        from app.models.sector import StockSectorRelation
        leader_code_set: set = {
            row[0]
            for row in db.query(Stock.code)
            .join(StockSectorRelation, StockSectorRelation.stock_id == Stock.id)
            .filter(StockSectorRelation.is_leader == True)  # noqa
            .all()
        }

        # ── 第3步：拉取 K 线 ─────────────────────────────────────
        log.begin("拉取K线数据")

        # 分组：DB 历史足够的只拉今日，其余拉完整 65 日
        db_klines_map, db_group, full_group = _build_klines_from_db(candidates, db, target_date)
        # 历史不足的先用 10 年存档补一次历史，补上了就重新分组——够 60 根的就走 DB
        # 重建，不用逐股拉 65 天。分组判定只有 _build_klines_from_db 这一套，不在这里另写
        if full_group:
            try:
                if _prefill_history_from_archive(db, full_group, target_date, log):
                    db_klines_map, db_group, full_group = _build_klines_from_db(
                        candidates, db, target_date)
            except Exception as e:  # noqa: BLE001
                log.warning(f"存档补历史失败（退回逐股拉取）: {type(e).__name__}: {e}")
                db.rollback()
        log.info(f"DB重建 {len(db_group)} 只（拉近2日），全量拉取 {len(full_group)} 只")

        # 全量拉取（新股 / 历史不足，10 年存档也补不上的）。dump 只有 10 天、prompt 按日期一天一问，65 天的窗口
        # 只能逐只拉。2026-11-27 起跟 dump 没接上那批同一套低并发（原来 12 并发），也不要求带当天那根——
        # 当天那根交给后面的 prompt / 行情兜底，免得源里没有当天就交叉兜底再打一遍
        full_klines = fetch_klines_batch(
            full_group, days=65, max_workers=_KLINE_FALLBACK_WORKERS, delay_between=_KLINE_FALLBACK_DELAY,
            require_date=None,
        ) if full_group else {}

        # DB 重建组拉取天数：**按每只股票各自的缺口算**，不是全体取一个最大值。
        #
        # 2026-08-26 修复：原来是 gap = target_date - min(所有股票的最新快照日期)，
        # min() 取的是全体里最旧的那一个——只要有一只股票的历史停在50天前（比如
        # 长期停牌、或刚进候选池历史不全），**全部 180+ 只都会按52天拉**，而本该
        # 只拉 2-3 天。生产日志里 "拉取近52天补齐/49天/65天" 几乎每次都触发，
        # payload 是应有的 20 倍，既是慢的主因，也是把限流打出来的主因。
        # 边界2 那个"连续停机多日不能只补1根"的初衷仍然保留，只是改成按股票各算。
        # 市场时间在第 1 步之前已经探过（整轮只问一次），dump 判定和下面修正目标日都用它

        # dump 需要覆盖到哪一天。**不是 target_date**——dump 只管历史缺口，当日
        # 那一根走实时行情（用户 2026-08-27）：
        #   · 今天已收盘 → dump 该有今天
        #   · 尚未收盘   → 只需覆盖到上一个已收盘的交易日，也就是库里历史的最新日期
        # 后者用 db_klines_map 现成的最大日期，不需要独立交易日历。
        # 这条决定了"能用缓存就必须用缓存"：盘中缓存覆盖到昨天即可，零请求。
        _hist_latest = max((b[-1].date for b in db_klines_map.values() if b), default=None)
        _dump_settled = bar_is_settled(target_date, market_now)
        _need_through = target_date if _dump_settled else (_hist_latest or target_date)

        # ── dump 优先：全市场日K一次下载，替代逐股拉取 ────────────────────────
        # 用户 2026-08-26 定的边界：一天一次、只更新库里已关注的股票、用完即删、
        # 新增股票仍走实时接口。这里对应的就是 db_group（库里有历史、只需补最近
        # 几天缺口）——它是大头；full_group 需要 65 天窗口，dump 的 10 天不够，
        # 继续走原来的逐股接口。
        #
        # dump 是**加速手段不是依赖**：没配 key、下载失败、pyarrow 没装、解析出错，
        # 任何一种都静默退回逐股那条老路，只记日志，绝不让整轮更新失败。
        today_klines: dict = {}
        _today_prompt_rows: dict = {}     # 补当日bar那一问的原始行（带流通市值），后面推流通股本复用
        _dump_dates: dict = {}            # {代码: dump 里这只票有行的日子}——停牌期间 dump 没有行
        _quote_suspended: set = set()     # 行情是今天的、全天零成交（停牌），收盘后那一跑记下来
        dump_hit: set[str] = set()        # dump 把历史缺口补齐了，不用逐股拉
        dump_no_today: set[str] = set()   # 且 dump 里没有当日那一根 —— 当日走实时行情
        _fuyao_key = get_fuyao_key()
        if _fuyao_key and db_group:
            try:
                with daily_k_dump(_fuyao_key, need_through=_need_through) as dump_path:
                    dump_bars, mb = {}, 0.0
                    if dump_path:
                        mb = dump_path.stat().st_size / 1048576
                        # 用旧缓存之前先判它有没有可能帮上忙（2026-08-28 用户提出）。
                        # 必要条件：至少有一只股票的历史末日 <= 缓存覆盖到的那天。
                        # 反之（缓存比所有股票的历史都旧）它一根也接不上，解析 1MB
                        # parquet 纯属白费，而且日志会显示"命中 0/218"——看起来像
                        # 另一种故障，查起来绕远路。
                        # 只做这个必要条件，不在这里重算"每只股票接不接得上"——
                        # 那是下面循环的事，写两遍迟早不一致。
                        _st = dump_last_access().get("stale_through")
                        _usable = True
                        if _st:
                            _st_d = date.fromisoformat(_st)
                            _usable = any((b[-1].date <= _st_d)
                                          for b in db_klines_map.values() if b)
                            if not _usable:
                                log.warning(
                                    f"旧 dump 只覆盖到 {_st}，比库里所有股票的历史都旧，"
                                    f"一根也接不上——跳过解析，改走选股 prompt / 逐只K线")
                        if _usable:
                            wanted = {i.code: i.is_st for i in db_group}
                            dump_bars = load_bars(dump_path, wanted)
                            # 停牌期间 dump 没有行：记下每只票有行的日子，后面对着交易日历认停牌
                            _dump_dates = {c: [b.date for b in bs] for c, bs in dump_bars.items() if bs}
                for info in db_group:
                    bars = dump_bars.get(info.code) or []
                    hist = db_klines_map.get(info.code) or []
                    if not bars or not hist:
                        continue          # 没历史的属于 full_group 那类，dump 的10天不够
                    # dump 只负责**历史缺口**，当日那一根不归它管——它是收盘后生成的，
                    # 盘中拿它当实时数据一定是错的（用户 2026-08-26 指出）。
                    #
                    # 上一版这里要求 bars[-1].date == target_date，等于逼 dump 把当日
                    # 也给齐，否则整只票退回逐股拉。后果是**盘中/盘前/周末 dump 完全
                    # 不起作用**：盘中 dump 末根是昨天 → 0/182 命中 → 182 次逐股请求，
                    # 而 dump 引进来就是为了消灭这 182 次请求。盘前那一跑更冤——它要的
                    # 就是昨天的数据，dump 手里正好有。
                    #
                    # 现在的判据只问一件事：**这段历史缺口 dump 能不能接上并补齐**。
                    #   · 接得上：dump 最早一根不能晚于库里最后一根的次日，否则中间是洞
                    #   · 有推进：dump 最后一根不能早于库里最后一根，否则等于没补
                    # 当日那一根交给下面的「定向行情兜底」——它拿实时行情构造 bar，
                    # 而且会校验行情自身的 trade_date 必须等于 target_date，拒绝过期源。
                    if bars[0].date > hist[-1].date + timedelta(days=1):
                        continue
                    if bars[-1].date < hist[-1].date:
                        continue
                    today_klines[info.code] = bars
                    dump_hit.add(info.code)
                    if bars[-1].date != target_date:
                        dump_no_today.add(info.code)
                _ci = dump_cache_info() or {}
                # "covered" 指缓存覆盖到了**本次所需**的那天（need_through），盘中/盘前
                # 是上一个已收盘交易日，盘后才是当天。原来写死"已覆盖当日"，于是盘中会
                # 打出「覆盖至 2026-08-28 ... 已覆盖当日」这种同一行自相矛盾的日志
                # （2026-08-31 14:16 的实跑），让人分不清是逻辑错了还是措辞错了。
                _MODE = {"covered": f"复用缓存(已覆盖所需 {_need_through})", "unchanged": "复用缓存(上游未变)",
                         "downloaded": "重新下载",
                         # 下不到新的、用手上旧的。必须在日志里说出来——用了过期
                         # 数据而不声明，比不用更危险
                         "stale": "⚠️下载失败，用的是旧缓存",
                         "skipped": "本轮已判不可用"}
                _la = dump_last_access()
                _how = _MODE.get(_la.get("mode"), "?")
                if _dump_settled and _la.get("mode") in ("stale", "skipped"):
                    api_warnings.append(
                        f"收盘后未能取得当日 dump，用的是覆盖至 "
                        f"{_ci.get('max_trade_date', '?')} 的旧缓存；"
                        f"当日K线由实时行情补齐，下一次收盘后会自动再试")
                _tail = (f"；其中 {len(dump_no_today)} 只 dump 无当日数据，当日bar走实时行情"
                         if dump_no_today else "")
                # 用了旧缓存就要说清楚旧多少、够不够用——"命中 0/218"配上"用了旧缓存"
                # 才是一句完整的话，只报其中一个都会把人带偏
                if _la.get("mode") == "stale":
                    _tail += (f"；旧缓存覆盖至 {_la.get('stale_through')}，"
                              f"本需覆盖至 {_la.get('need_through')}")
                    if not dump_hit:
                        _tail += "，**一只都没接上**"
                log.info(f"  📦 fuyao dump({mb:.1f}MB，覆盖至 {_ci.get('max_trade_date','?')}，"
                         f"{(_ci.get('fetched_at') or '')[11:19]} 取得，本次{_how}"
                         f"，耗时{_la.get('seconds', 0)}s)："
                         f"历史缺口命中 {len(dump_hit)}/{len(db_group)} 只，"
                         f"省下同等数量的逐股请求{_tail}")
                # 重试留痕：静默重试会变成查不出来的耗时。2026-08-26 生产上这一步
                # 从 12.1s 跳到 56.7s，各项数字却一模一样，当时没法归因就是因为这个。
                for _e in (_la.get("errors") or []):
                    log.warning(f"  dump 下载重试：{_e}")
            except Exception as e:  # noqa: BLE001
                log.warning(f"fuyao dump 不可用（{type(e).__name__}: {e}），"
                            f"本轮先用选股 prompt 补，补不上的才逐只拉K线（低并发、有上限）")
                if _dump_settled:
                    # 盘后拿不到当日 dump 要在界面上看得见，不能只躺在日志里。
                    # 调度器的"失败重试"对这种情况**不会触发**——dump 失败是被
                    # except 接住、降级跑完的，整跑并没有抛异常（2026-08-28 用户
                    # 问到这一点）。系统靠的是"每天盘后 need_through 都等于当天、
                    # 缓存必然不够用"来自动重试，最坏多用一天逐股路径。
                    api_warnings.append(
                        f"收盘后未能取得当日 dump（{type(e).__name__}），"
                        f"K线改由选股 prompt / 逐只K线补；下一次收盘后会自动再试")
        elif db_group:
            log.info("  未配置 FUYAO_API_KEY，历史缺口走选股 prompt / 逐只K线（配置后可省下绝大部分请求）")

        # 交易日历（2026-11-27 挪到这里）：下面要靠它分清 dump 没接上的股票「缺哪几天」。缓存在库里，常态零请求
        try:
            from app.services.trading_calendar import get_trading_days as _gtd
            _cal = _gtd(db, need_through=target_date, log=log)
        except Exception:  # noqa: BLE001
            _cal = None      # 拿不到日历就退回旧行为，但那只在序列无空洞时才对

        def _has_today_bar(bars: list) -> bool:
            return bool(bars) and bars[-1].date == target_date

        # ── dump 没接上的：先问 prompt，补不上的才逐只拉 K 线（2026-11-27）──────────────
        # 原来这里把 dump 没接上的全部按 12 并发逐只拉 2~65 天、再低并发重试一轮——dump 一挂就是
        # 150~200 个 K 线请求，正是会被封的打法。见 _fill_history_gaps_from_prompt。
        _not_hit = [info for info in db_group if info.code not in dump_hit]
        _gap_reserve = -(-len(candidates) // 100) + _PROMPT_RESERVE_AFTER_GAPS   # 当日那根 + 后面必需的
        from app.services.popularity_service import has_complete_archive
        from app.services.popularity_requests import request_status
        if (bar_is_settled(target_date, market_now)
                and target_date == market_now.date()
                and (_prompt_api.task_left() or 0) >= _gap_reserve + 2
                and not has_complete_archive(db, target_date)
                and request_status(db, target_date, "rank")["remaining"] >= 2):
            _gap_reserve += 2  # 只从可选历史补数让出两次，不动总预算及核心额度
        kline_fallback, _, _gap_bars = _fill_history_gaps_from_prompt(
            _not_hit, db_klines_map, today_klines, target_date, _cal, _gap_reserve, log)
        if _gap_bars:
            # 补上的历史日落库（只补没有的行、不覆盖），下一趟不用再问
            try:
                _sid = {c: i for c, i in db.query(Stock.code, Stock.id)
                        .filter(Stock.code.in_(list(_gap_bars))).all()}
                _added, _ = insert_history_bars(db, _gap_bars, _sid, target_date)
                if _added:
                    log.info(f"  选股 prompt 补的历史日落库 {_added} 条")
            except Exception as e:  # noqa: BLE001
                log.warning(f"  prompt 补的历史日落库失败（本趟计算照用）: {type(e).__name__}: {e}")
                db.rollback()

        # 逐只 K 线：低并发、有只数上限。强势池的先拉，缺得少的先拉
        def _hist_last(info) -> date:
            bars = db_klines_map.get(info.code) or []
            return bars[-1].date if bars else date.min
        kline_fallback.sort(key=lambda i: (i.code not in strong_pool_codes, -_hist_last(i).toordinal()))
        _kl_skipped = kline_fallback[_KLINE_FALLBACK_CAP:]
        kline_fallback = kline_fallback[:_KLINE_FALLBACK_CAP]
        by_days: dict[int, List[StockBasicInfo]] = {}
        for info in kline_fallback:
            bars = db_klines_map.get(info.code) or []
            gap = (target_date - bars[-1].date).days if bars else 63
            by_days.setdefault(max(2, min(gap + 2, 65)), []).append(info)
        if by_days:
            spread = sorted(by_days)
            log.info(f"  逐只K线 {len(kline_fallback)} 只（{spread[0]}~{spread[-1]}天，"
                     f"{_KLINE_FALLBACK_WORKERS} 并发）")
            for d, group in by_days.items():
                # 不要求带当天那根（require_date=None）：要求的话源里没有当天就会交叉兜底再打一遍，
                # 当天那根交给后面的 prompt / 行情兜底
                today_klines.update(fetch_klines_batch(
                    group, days=d, max_workers=_KLINE_FALLBACK_WORKERS,
                    delay_between=_KLINE_FALLBACK_DELAY, require_date=None,
                ))
        if _kl_skipped:
            log.warning(f"  dump 没接上、prompt 也没补上的还有 {len(_kl_skipped)} 只超过逐只K线上限 "
                        f"{_KLINE_FALLBACK_CAP}，这趟不补历史缺口（窗口里留洞）："
                        f"{', '.join(i.code for i in _kl_skipped[:10])}{' …' if len(_kl_skipped) > 10 else ''}")
            api_warnings.append(f"{len(_kl_skipped)} 只股票的历史K线这趟没补齐（dump 不可用、超过逐只K线上限），"
                                f"窗口指标可能偏差，下一趟会再补")

        # full_group 一根都没拉到的低并发再试一次（2026-11-27 改）：原来是「缺当天那根」就整只 65 天重拉，
        # 当天那根现在交给后面的 prompt / 行情兜底，重拉只为「整只没拿到」——没历史的票连当日兜底都不补
        full_missing_codes = [info for info in full_group if not full_klines.get(info.code)]
        if full_missing_codes:
            log.info(f"  全量组 {len(full_missing_codes)} 只一根K线都没拿到，低并发重试一次...")
            retry_full = fetch_klines_batch(
                full_missing_codes, days=65, max_workers=_KLINE_FALLBACK_WORKERS,
                delay_between=_KLINE_FALLBACK_DELAY, require_date=None,
            )
            recovered_full = sum(1 for bars in retry_full.values() if bars)
            if recovered_full:
                log.info(f"  重试补齐 {recovered_full}/{len(full_missing_codes)} 只")
            for code, bars in retry_full.items():
                if bars:
                    full_klines[code] = bars

        # 合并：历史快照 + 新拉 bar，按日期并集去重（新数据覆盖同日历史并补齐缺口日）
        klines_map: dict = {}
        for info in full_group:
            klines_map[info.code] = full_klines.get(info.code, [])
        for info in db_group:
            hist_bars = db_klines_map[info.code]
            new_bars = today_klines.get(info.code, [])
            if not new_bars:
                klines_map[info.code] = hist_bars  # 今日无数据，降级用历史
                continue
            by_date = {b.date: b for b in hist_bars}
            for b in new_bars:
                by_date[b.date] = b                # 新数据覆盖/补齐缺口
            klines_map[info.code] = [by_date[d] for d in sorted(by_date)]

        fetched = sum(1 for v in klines_map.values() if v)
        failed = len(candidates) - fetched

        # target_date 跟随「最新一根 K 线」自动修正：用所有股票的最大日期，
        # 避免个别停牌股的陈旧末日 bar 把 target_date 误导到过去。
        #
        # **只在 target_date 确实还不是一个开了盘的交易日时才修正**（2026-11-25 生产事故）：
        # 那天 10:54 起服务器拿不到腾讯日 K，全落到新浪——新浪日 K 当天晚上才加当天那根——
        # 234 只的 K 线都只到 11-24，于是 15:03 收盘后那趟也被「修正」成 11-24：11-25 一直
        # 没有收盘终值（跌停显示 2 家，实际 45 家），成交额前列 / 召回名单这些只给当前值的
        # 数据被记成了 11-24。「K 线源没给今天那根」不等于「今天不是交易日」：市场时钟
        # （腾讯字段 30，非交易日停在上一交易日收盘）已经走到 target_date 的 09:15 之后、
        # 日历也没说休市，就不改目标日，当日那根由下面的「当日 bar 兜底」补（先 prompt 再行情）。
        session_today = _is_open_session(target_date, market_now, _market_probed, _cal)
        all_latest = [bars[-1].date for bars in klines_map.values() if bars]
        if all_latest:
            kline_latest_date = max(all_latest)
            if kline_latest_date != target_date:
                if session_today and kline_latest_date < target_date:
                    log.info(f"⚠️  K线源最新只到 {kline_latest_date}，但市场时钟 {market_now:%Y-%m-%d %H:%M} "
                             f"显示 {target_date} 是开了盘的交易日——**不改目标日**，当日bar用选股 prompt / 行情补")
                else:
                    log.info(f"⚠️  {target_date} 非交易日/无当日数据，自动修正为 {kline_latest_date}")
                    target_date = kline_latest_date

        # ── 定向行情兜底：只给"今日那一根还是没拉到"的少数股票补 ─────────────
        # 2026-08-25新增，针对上一轮修复后仍然存在的根因。此前的做法是"今日无数据
        # 就降级用历史"，然后在下游一个个字段去打补丁——但补丁只能救那几个能被独立
        # 权威来源交叉验证的字段（收盘价/涨幅/涨跌停），窗口统计算出来的连板数、
        # 涨停天数、10/20/60日涨幅、龙头分/风险分/情绪分/阶段全都还是基于旧bar的，
        # 而且它们在 compute_window_stats() 里一次性算完，比任何字段级补丁都更早。
        # （交易日历已在上面修正目标日之前取过：修正只会把 target_date 往前挪，覆盖得到）
        #
        # 与其在下游修字段，不如在上游把那一根真的补回来：拿实时行情快照构造一根
        # 当日 bar 塞进窗口，后面所有指标自动全部算对。请求量极小（只补缺的那几只，
        # 常态个位数），而且走的是腾讯/新浪两路——跟K线接口不是同一个源，K线这边
        # 被限流时这两路通常还是好的，正是需要兜底的那种场景。
        #
        # 关键约束：kline_bar_from_quote 会校验行情自身的 trade_date 必须等于
        # target_date，日期对不上（含数据源没给日期）一律拒绝。不校验就成了"用一个
        # 可能同样过期的源去修另一个过期的源"，等于换个门再犯一次同样的错。
        # 放在 target_date 自动修正之后：非交易日跑的时候 target_date 已经先被修正到
        # 真实的最后交易日，这里才不会把全市场都当成"缺今日数据"去拉一遍行情。
        # 一根历史都没有的股票不补：compute_window_stats 对空bars本来就返回None、
        # 整只跳过，硬塞一根孤零零的当日bar反而会让它带着"基于1根K线"的连板数/
        # N日涨幅/评分混进结果里，比跳过更糟。有历史的才补——补上去等于把K线接口
        # 本该返回的那一根还原回去，窗口统计口径完全不变。
        stale_infos = [
            info for info in candidates
            if klines_map.get(info.code) and not _has_today_bar(klines_map.get(info.code))
        ]
        if stale_infos:
            # 先问选股 prompt（按代码一次 100 只，开高低收量额都有），剩下的才打实时行情（2026-11-25）
            log.info(f"  {len(stale_infos)} 只今日K线仍缺失，先用选股 prompt 按代码补当日bar...")
            p_rep, p_rej = _repair_today_bar_from_prompt(stale_infos, klines_map, target_date, log,
                                                         rows_out=_today_prompt_rows)
            log.info(f"  选股 prompt 补回 {p_rep}/{len(stale_infos)} 只当日bar"
                     + (f"（另有 {p_rej} 只数据日期不是{target_date}，已拒绝）" if p_rej else ""))
            stale_infos = [i for i in stale_infos if not _has_today_bar(klines_map.get(i.code))]
        if stale_infos:
            log.info(f"  {len(stale_infos)} 只仍缺，用实时行情定向补当日bar...")
            repaired, rejected_stale_quote = _repair_today_bar_from_quotes(
                stale_infos, klines_map, target_date, log, suspended=_quote_suspended)
            log.info(
                f"  行情兜底补回 {repaired}/{len(stale_infos)} 只当日bar"
                + (f"（另有 {rejected_stale_quote} 只行情自身日期也不是{target_date}，已拒绝）"
                   if rejected_stale_quote else "")
                + (f"；{len(_quote_suspended)} 只全天零成交（停牌），不补 bar"
                   if _quote_suspended else "")
            )

        # 上一交易日：全体候选K线里 target_date 之前的最大日期。跟 target_date 自身
        # "取所有股票最新bar的最大值"同源——几百只股票一起取最大值，个别股票停牌/
        # 缺数据不会带偏。给下面涨跌停反推校验"前收价确实来自上一交易日"用。
        prev_dates = [b.date for bars in klines_map.values() for b in bars if b.date < target_date]
        prev_trading_date = max(prev_dates) if prev_dates else None

        # ── target_date 那天收盘了没有 ──────────────────────────────────────
        # 整轮只问一次市场时间。这个判断决定本次写入的是"当日终值"还是"盘中快照"：
        # daily_update 可以被 UI 随时手动触发，而腾讯K线接口盘中就发当日那根未收盘
        # 的 bar，它的 date 确实是今天、close 却是现价。只看日期分不出这两者，
        # 2026-08-26 生产上就因此把 14:00 的盘中价当成了收盘价（见 model 注释）。
        #
        # 时间取自腾讯行情字段30（市场自己的时间戳），不用本机时钟：既避免服务器
        # 时钟漂移，也天然处理半日市这种收盘时间不是15:00的日子。探测不到才退回
        # 本机 Asia/Shanghai 时钟——那是最后手段，会明确记进日志。
        # market_now 在拉K线之前已经探过一次，这里直接复用（整轮只问一次市场时间）。
        # 但 run_settled 要**用修正后的 target_date 重算**：非交易日跑的时候
        # target_date 会被 max(所有股票末根日期) 往回修正到真实的最后交易日，
        # 那一天其实早已收盘——用修正前的日期算会得出"未收盘"，把快照错标成盘中值。
        run_settled = bar_is_settled(target_date, market_now)
        # 「只给当前值」的接口（成交额前列、召回名单、监管状态）此刻给的是哪个交易日的数据。
        # 跟 target_date 对不上的就不写——宁可这天缺，也不把别的日子的数据记到这天（2026-11-25）
        from app.services.trading_calendar import market_data_day as _mdd
        _mn = market_now.astimezone(SH_TZ).replace(tzinfo=None) if market_now.tzinfo else market_now
        current_data_day = _mdd(_cal, _mn)
        log.info(f"市场时间 {market_now:%Y-%m-%d %H:%M:%S} → {target_date} "
                 f"{'已收盘，本次写入当日终值' if run_settled else '尚未收盘，本次写入盘中快照(is_settled=False)'}")

        # 今日数据缺失检测（疑似限流）：在行情兜底之后统计，反映的是"最终还是没有
        # 可信当日数据"的真实规模，而不是"K线接口这一路失败了多少"——后者已经被
        # 上面的重试和行情兜底救回来一部分，拿它告警会虚高。
        missing_today = sum(1 for info in candidates if not _has_today_bar(klines_map.get(info.code)))
        if candidates and missing_today / len(candidates) >= 0.1:
            api_warnings.append(
                f"K线今日数据缺失 {missing_today}/{len(candidates)} 只（疑似限流/接口异常），"
                f"今日涨跌停与评分可能不完整"
            )
            log.info(f"⚠️  今日数据缺失 {missing_today}/{len(candidates)} 只（K线重试+行情兜底后仍缺）")

        # 边界3：选股API数据日期须与（修正后的）target_date 一致，才以其为涨跌停权威。
        # 盘前等场景 API 可能返回另一交易日的数据，错配会把标志写到错误日期或误清对账。
        # 不一致时回退本地 K 线判定（不做权威覆盖/对账）。
        limit_dates = {d.get("limit_date") for d in api_limit_detail.values() if d.get("limit_date")}
        limit_authority_ok = limit_api_ok and (
            not limit_dates or (len(limit_dates) == 1 and next(iter(limit_dates)) == target_date)
        )
        if limit_api_ok and not limit_authority_ok:
            log.info(f"⚠️  选股API数据日期 {sorted(map(str, limit_dates))} ≠ target_date {target_date}，"
                     f"跳过涨跌停权威覆盖，回退本地K线判定")

        existing_snap_count = (
            db.query(StockDailySnapshot)
            .filter(StockDailySnapshot.date == target_date)
            .count()
        )
        if existing_snap_count > 0:
            log.info(f"ℹ️  {target_date} 已有 {existing_snap_count} 条快照（覆盖更新）")
        log.end(detail=f"成功 {fetched}/{len(candidates)} 只" + (f"，失败 {failed} 只" if failed else ""))

        # ── 停牌日：记下来，窗口统计和龙头周期都按「这只票自己的交易日」算 ──────
        # 停牌那天本来就不该有 K 线：不能当成缺口，更不能写一根「涨跌 0」的假 bar
        # （龙版传媒 09-09~11）。来源两个：fuyao dump 里那天没有这只票（dump 覆盖的
        # 十来天）；收盘后行情显示今天全天零成交。停牌核查后复牌接着涨停，连板照样接着数
        from app.services.suspension_service import stock_calendar as _stock_cal
        _susp_by_code: dict = {}
        try:
            from app.services.suspension_service import (
                load_suspensions_by_code, record_suspensions, suspended_days_from_rows,
            )
            _sid_by_code = dict(db.query(Stock.code, Stock.id)
                                .filter(Stock.code.in_([c.code for c in candidates])).all())
            n_dump = n_quote = 0
            if _dump_dates and _cal:
                _lo = min(min(v) for v in _dump_dates.values())
                _hi = max(max(v) for v in _dump_dates.values())
                _mk = [d for d in _cal if _lo <= d <= _hi]
                n_dump = record_suspensions(db, [
                    (_sid_by_code[c], d)
                    for c, days in suspended_days_from_rows(_dump_dates, _mk).items()
                    if c in _sid_by_code for d in days], "dump")
            if run_settled and _quote_suspended:
                n_quote = record_suspensions(db, [
                    (_sid_by_code[c], target_date) for c in _quote_suspended if c in _sid_by_code],
                    "quote")
            db.commit()
            _susp_by_code = load_suspensions_by_code(
                db, list(_sid_by_code), since=_cal[-120] if _cal and len(_cal) >= 120 else None)
            if n_dump or n_quote or _susp_by_code:
                log.info(f"停牌日：新记 {n_dump + n_quote} 条（dump {n_dump}、收盘行情 {n_quote}），"
                         f"候选里有停牌记录的 {len(_susp_by_code)} 只")
        except Exception as e:  # noqa: BLE001
            db.rollback()
            _susp_by_code = {}
            log.info(f"[suspension] 停牌日记录失败（不影响主流程，停牌照旧当缺口处理）: {e}")

        # ── 第4步：计算指标 & 写入快照 ───────────────────────────
        log.begin("计算指标&写入快照")
        stats_list: List[StockWindowStats] = []
        for info in candidates:
            bars = klines_map.get(info.code, [])
            stats = compute_window_stats(
                code=info.code, name=info.name, is_st=info.is_st, bars=bars,
                new_stock_months=criteria.new_stock_months,
                listing_date=getattr(info, "listing_date", None),
                is_sector_leader=info.code in leader_code_set,
                # 连板计数必须知道交易日历，否则缺行会把不相邻的涨停日
                # 挤到一起数成连板（603065 被数成 6 板，真实 2 板）。
                # 用这只票自己的交易日：停牌日不算缺口，停牌两边的涨停照样相邻
                trading_days=_stock_cal(_cal, _susp_by_code.get(info.code),
                                        traded=[b.date for b in bars]),
            )
            if stats:
                stats_list.append(stats)

        new_in_pool = removed_from_pool = total_in_pool = 0

        for stats in stats_list:
            # 入池判断：直接以选股 API 返回的代码集合为准
            in_pool = stats.code in strong_pool_codes
            info = stock_map.get(stats.code)
            if not info:
                continue
            was_in_pool = stats.code in db_pool_codes
            if in_pool and not was_in_pool:
                new_in_pool += 1
            elif not in_pool and was_in_pool:
                removed_from_pool += 1
            if in_pool:
                total_in_pool += 1
            # 这只股票的K线窗口是不是真的算到了今天。行情兜底已经在上游尽力补过
            # 一轮，走到这里还是 False 的，就是K线接口和腾讯/新浪行情都拿不到当日
            # 数据（或行情自身日期也过期）的少数情况。
            bar_fresh = stats.today_bar_date == target_date

            stock = _upsert_stock(db, info, stats, in_pool, derived_fresh=bar_fresh)
            db.flush()
            # 涨跌停以选股 API 名单为权威来源：方向取 API 显式字段 limit_dir，
            # 缺失时回退 pct 符号。规避本地用前收价反推跌停价的脆弱逻辑
            # （脏前收→漏判 / 北交所阈值缺失）。仅在数据日期与 target_date 一致时生效。
            #
            # 2026-08-25新增 not stats.is_st 这个条件（外部评审指出，核实属实）：
            # 涨跌停选股的Prompt是"非ST；非退市股票；涨停股票或者跌停股票"，它的
            # 全集天生就不含ST股。但候选池是三路并集，成交额选股那一路**没有**非ST
            # 筛选（生产上确实有 *ST威领 这样的ST股因成交额进候选）。于是一只今天
            # 真涨停的ST股：K线正确判出涨停 → 但它永远不会出现在涨跌停API名单里 →
            # detail=None → auth_lu=False 被当成权威值写回去，把正确结果覆盖成"没
            # 涨停"。这是典型的 Authority Universe ≠ Candidate Universe：一个数据源
            # 的权威性只在它真正覆盖的范围内成立，超出范围的"查不到"是"我不知道"，
            # 不是"不存在"。ST股这里退回本地K线判定（传None给_upsert_snapshot）。
            use_limit_authority = limit_authority_ok and not stats.is_st
            if use_limit_authority:
                detail = api_limit_detail.get(stats.code)
                if detail:
                    d = detail["limit_dir"]
                    if d is None:
                        # API 未给方向 → 回退当日 pct 符号，但**只在当日K线可信时**。
                        # 2026-08-25收紧（外部评审指出）：bar过期时 today_pct_change
                        # 是旧那天的涨跌幅，拿它猜方向可能把一只今天跌停的股票判成
                        # 涨停，再据此反推出一个凭空捏造的涨停价——比不判更糟。
                        # _parse_limit_dir 已经先试过显式字段再试过CHG字段才返回
                        # None，到这里的 None 是"权威源明确表示方向不可判定"，
                        # 业务层不该拿一份更差的本地旧数据替它重新编一个答案。
                        pct = stats.today_pct_change or 0.0
                        if bar_fresh:
                            d = "up" if pct > 0 else ("down" if pct < 0 else None)
                    auth_lu = d == "up"
                    auth_ld = d == "down"
                else:
                    auth_lu = auth_ld = False
            else:
                auth_lu = auth_ld = False

            # 真实bug修复（2026-08-25，用户在生产上发现凯莱英today_is_limit_up=True
            # 却today_pct_change=-6.86%自相矛盾）：K线拉取当日失败时会静默退回历史
            # 最后一根（今日无数据，降级用历史那段逻辑），bars[-1]其实是旧数据，
            # today_close_price/today_pct_change因此是错的；但涨跌停方向是从独立的
            # 选股API权威来源覆盖的，跟K线是否成功无关，于是出现"权威涨跌停标记正确，
            # 但价格/涨幅字段是几天前的旧值"这种组合。
            #
            # 三个字段组各自的可信度分开判（2026-08-25拆开，上一轮混成一个开关是
            # 外部评审确认的真实bug：涨跌停反推只重建得出价格和涨幅，重建不出换手率，
            # 却把换手率也一起标成了"新鲜"，于是旧那天的换手率盖着今天的日期入了库）：
            #   close_pct_fresh — bar是今天的就可信；bar过期但选股API确认了涨跌停
            #     方向时，用交易所规则精确反推同样可信（涨跌停当天的收盘价由规则唯一
            #     确定，不是估计值）。
            #   turnover_fresh  — 只有bar是今天的、**并且这个数据源真的提供了换手率**
            #     才可信。2026-08-25改成直接看 stats.today_turnover is not None，而不是
            #     另外维护一张"哪些股票走了哪条路"的边表：换手率知不知道是 KLineBar
            #     自己的属性，谁构造的这根bar谁最清楚，不该由下游去猜。当前腾讯/新浪
            #     K线都不提供换手率（而腾讯是主力源），所以这个值常态就是 None——
            #     此前它们统一写0.0冒充"已知0%"，生产库里因此每一天每只股票的换手率
            #     都是0.0，情绪分/龙头分里的换手因子事实上长期失效。
            #   bar_fresh       — 决定所有窗口统计/评分能不能写，见 _upsert_stock 注释。
            close_pct_fresh = bar_fresh
            turnover_fresh = bar_fresh and stats.today_turnover is not None
            if not close_pct_fresh and (auth_lu or auth_ld):
                prev_snap = (
                    db.query(StockDailySnapshot)
                    .filter(StockDailySnapshot.stock_id == stock.id, StockDailySnapshot.date < target_date)
                    .order_by(StockDailySnapshot.date.desc())
                    .first()
                )
                # prev_snap 必须**确实是上一个交易日**才能拿来当前收价（2026-08-25
                # 收紧，外部评审指出）。它原本只是"DB里 date<target_date 的最近一条"，
                # 中间完全可能缺了几天：拿 08-21 的收盘价去反推 08-25 的涨停价，算出
                # 来的是一个凭空捏造的价格，还会被标成 close_pct_fresh=True。
                # prev_trading_date 取自全体候选K线里 target_date 之前的最大日期——
                # 跟 target_date 自身的推导同源，几百只股票取最大值足够可靠，不需要
                # 等独立交易日历落地。证明不了就宁可没有：留着权威涨跌停标记，也比
                # 捏一个价格出来安全，这跟这轮"宁可缺失，不要伪造确定性"是同一条原则。
                if prev_snap and prev_snap.close_price and prev_snap.date == prev_trading_date:
                    actual_pct = get_actual_limit_pct(stats.code, stats.is_st)
                    stats.today_close_price, stats.today_pct_change = derive_limit_close_price(
                        prev_snap.close_price, actual_pct, is_up=auth_lu,
                    )
                    close_pct_fresh = True
                    log.info(f"[涨跌停修正] {stats.code} K线+行情当日均拉取失败(退回{stats.today_bar_date})，"
                             f"用权威涨跌停方向+前收价({prev_snap.date})反推今日收盘价={stats.today_close_price}"
                             f"/涨幅={stats.today_pct_change}%（换手率与连板数/评分等窗口指标无法反推，本次不更新）")
                elif prev_snap and prev_snap.close_price:
                    log.info(f"[反推放弃] {stats.code} 已确认涨跌停，但DB里最近的前一条快照是"
                             f"{prev_snap.date}，不是上一交易日{prev_trading_date}，中间有缺口，"
                             f"拿它当前收价会算出错误的涨跌停价——保留权威涨跌停标记，不反推价格")
            if not close_pct_fresh:
                # 旧文案是"保留上次可信值"——那是错的，见 _upsert_snapshot 里的说明：
                # 盘中手动跑过的话，"上次"写的就是盘中现价，不是收盘价。
                log.info(f"[数据过期跳过] {stats.code} K线+行情当日均拉取失败(退回{stats.today_bar_date})"
                         f"且非已确认涨跌停；只有上次写入确实是收盘后终值时才保留，"
                         f"是盘中值则清空（本次{'已收盘' if run_settled else '盘中'}）")

            if use_limit_authority:
                _upsert_snapshot(db, stock, stats, target_date,
                                 is_limit_up=auth_lu, is_limit_down=auth_ld,
                                 close_pct_fresh=close_pct_fresh, turnover_fresh=turnover_fresh,
                                 derived_fresh=bar_fresh, settled=run_settled)
            else:
                _upsert_snapshot(db, stock, stats, target_date,
                                 close_pct_fresh=close_pct_fresh, turnover_fresh=turnover_fresh,
                                 derived_fresh=bar_fresh, settled=run_settled)

        db.commit()
        log.end(detail=f"快照写入 {len(stats_list)} 只，强势池: +{new_in_pool}/-{removed_from_pool}，当前 {total_in_pool} 只")

        _settle_dropped_out_snapshots(
            db, target_date, run_settled,
            handled={st.code for st in stats_list}, fuyao_key=_fuyao_key, log=log,
            need_through=_need_through,
        )

        # ── 第4.02步：高标龙头生命周期事实快照 ────────────────────
        # 复用上面已经拿到的 klines_map 和 stats_list，**不重新拉任何数据**。
        # 必须在池子更新（in_strong_pool 已是最新）和补结算之后——它读的就是这两样。
        #
        # 只落事实、不落状态判定：状态机的六条转换全是人定阈值，阈值会改；
        # 把结论冻进历史，口径一变整段历史就失去意义，只存事实则永远可以重算。
        try:
            from app.services.leader_cycle_snapshot_service import build_snapshots
            _tdays = None
            try:
                from app.services.trading_calendar import get_trading_days
                _tdays = get_trading_days(db, need_through=target_date, log=log)
            except Exception:  # noqa: BLE001
                pass          # 拿不到日历就不算缺口，snapshot 里会如实标成"没检查"
            _lc = build_snapshots(
                db, target_date, klines_map,
                trading_days=_tdays,
                stats_map={st.code: st for st in stats_list},
                # 停牌日单独传：连板跨停牌接着数，停牌也不算数据缺口（上面第4步前记下的）
                suspended_map={c: sorted(s) for c, s in _susp_by_code.items()},
                # 收盘了没有——用上面已经算好的 run_settled，**不另起一套判定**。
                # 在此之前这个信息压根没传到快照层：盘中跑出来的盘中价标着
                # data_fresh=True 躺在表里，事后无从分辨是终值还是 11 点的现价
                settled=run_settled,
            )
            log.info(
                f"高标龙头周期快照：{_lc['written']} 只"
                # 连板段顶到 bar 序列开头 = board_count_60d 只是下界。先量频率，
                # 高到一定程度再考虑加列表达；现在只记录，不假装它不存在
                + (f"，{sum(1 for st in stats_list if st.board_count_60d_truncated)}"
                   " 只连板段顶到数据边界(板数为下界)"
                   if any(st.board_count_60d_truncated for st in stats_list) else "")
                + (f"，{_lc['no_cycle']} 只当前识别不出≥4连板周期" if _lc["no_cycle"] else "")
                + (f"，清理 {_lc['cleaned']} 行已失效的旧结论" if _lc.get("cleaned") else "")
                + (f"，{_lc['skipped']} 只无K线跳过" if _lc["skipped"] else "")
                # 当日 bar 不是今天的，那些股票的当日字段一律留空——必须报出来，
                # 静默留空跟"今天真的没量"看起来一模一样
                + (f"，⚠️{_lc['stale']} 只当日K线不是{target_date}，当日字段已留空"
                   if _lc.get("stale") else "")
            )
        except Exception as e:  # noqa: BLE001
            log.info(f"[leader-cycle] 生命周期快照失败（不影响主流程）: {e}")
            db.rollback()

        # ── 第4.03步：生命周期前瞻证据（离线评估产物）────────────
        # 强势股概览那张「事件历史表现」读的就是这个文件。之前只能手工跑，
        # 于是页面上的证据永远停在上一次有人想起来的那天。
        #
        # **只在收盘之后跑。** 它的 T+N 全靠 StockDailySnapshot 的收盘价，盘中
        # 跑等于拿 11 点的现价当收盘价——Bars 现在会滤掉未结算的行，所以盘中跑
        # 出来的不是错的，是**少了今天**、而且看不出来少了。宁可不刷新，也不
        # 生成一份悄悄退化的证据。
        if run_settled:
            try:
                from scripts.evaluate_lifecycle import write_evidence  # type: ignore
                _ev = write_evidence(db)
                log.info(f"[lifecycle-evidence] {_ev['events']} 类事件 → "
                         f"{_ev['path']}（{_ev['seconds']}s）")
            except Exception as e:  # noqa: BLE001
                # 证据是"锦上添花"，事实快照才是主线。它挂了不能影响日更
                log.info(f"[lifecycle-evidence] 评估失败（不影响主流程）: {e}")
                db.rollback()
        else:
            log.info("[lifecycle-evidence] 尚未收盘，跳过（盘中价不能算 T+N）")

        # ── 第4.05步：历史快照自举 ────────────────────────────────
        # full_group 这次全量拉到的 65 日 K 线，把历史日(< target_date)一并落库，
        # 使该股下次更新即可走 DB 重建（仅拉今日）——每只股票全量拉取一生只发生一次。
        # 历史快照仅存 K 线原始字段（close_price/pct/换手/涨跌停标志），供窗口重建用。
        if full_group:
            fg_codes = [info.code for info in full_group]
            sid_by_code = {
                row[0]: row[1]
                for row in db.query(Stock.code, Stock.id).filter(Stock.code.in_(fg_codes)).all()
            }
            sids = list(sid_by_code.values())
            existing_pairs = {
                (r[0], r[1])
                for r in db.query(StockDailySnapshot.stock_id, StockDailySnapshot.date)
                .filter(StockDailySnapshot.stock_id.in_(sids)).all()
            } if sids else set()
            backfilled = 0
            for info in full_group:
                sid = sid_by_code.get(info.code)
                if not sid:
                    continue
                for bar in klines_map.get(info.code, []):
                    if bar.date >= target_date or (bar.close_price or 0) <= 0:
                        continue
                    if (sid, bar.date) in existing_pairs:
                        continue
                    db.add(StockDailySnapshot(
                        stock_id=sid, date=bar.date,
                        close_price=round(bar.close_price, 4),
                        pct_change=round(bar.pct_change or 0.0, 4),
                        # OHLC：0 表示这根 bar 自己就没有（比如从快照重建来的），
                        # 落 NULL 而不是 0.0——0.0 会被下游当成"最高价是0元"
                        open_price=(round(bar.open_price, 4) if bar.open_price else None),
                        high_price=(round(bar.high_price, 4) if bar.high_price else None),
                        low_price=(round(bar.low_price, 4) if bar.low_price else None),
                        # None＝该数据源没有换手率，落 NULL 而不是假的0.0
                        turnover_rate=(round(bar.turnover_rate, 4)
                                       if bar.turnover_rate is not None else None),
                        volume=bar.volume, amount=bar.amount,
                        volume_source=bar.volume_source,
                        is_limit_up=bar.is_limit_up,
                        is_limit_down=bar.is_limit_down,
                        is_broken_board=bar.is_broken_board,
                        is_one_word_limit_up=bar.is_one_word_limit_up,
                        is_one_word_limit_down=bar.is_one_word_limit_down,
                    ))
                    existing_pairs.add((sid, bar.date))
                    backfilled += 1
            if backfilled:
                db.commit()
                log.info(f"历史快照自举：补录 {backfilled} 条（full_group {len(full_group)} 只，下次可走DB重建）")

        # ── 第4.06步：全库历史快照补全（用已下载的 dump，零额外请求）────────
        # 上面的自举只管 full_group 那几只，缺口的大头在"掉出池子放空一段时间"的
        # 股票身上。见 _backfill_history_from_dump 的 docstring。
        try:
            _backfill_history_from_dump(db, target_date, _fuyao_key, log, _need_through)
        except Exception as e:  # noqa: BLE001
            log.warning(f"历史快照补全失败（不影响主流程）: {type(e).__name__}: {e}")
            db.rollback()

        # ── 第4.1步：涨跌停对账 ──────────────────────────────────
        # 当日快照中仍标着涨跌停、但已不在选股 API 名单里的股票，强制清除标记。
        # 解决「盘中涨跌停、尾盘打开」的票因退出候选集而无法被后续更新修正的问题。
        # 仅在数据日期与 target_date 一致时执行，避免用错日期的名单误清。
        #
        # 2026-08-25新增 Stock.is_st == False 这个条件：这套对账的逻辑前提是
        # "api_limit_codes 是今日涨跌停的完整全集，不在里面就是没涨跌停"。但涨跌停
        # 选股的Prompt写死了"非ST"，这个全集对ST股根本不成立——一只今天真涨停的ST股
        # 永远不可能出现在名单里，于是每次跑都会被这里强制清掉涨停标记，等于系统性
        # 地否认所有ST股的涨跌停。ST股不参与这套negative reconciliation，只信本地
        # K线判定（跟上面写快照那里 use_limit_authority 的口径保持一致）。
        if limit_authority_ok:
            stale_snaps = (
                db.query(StockDailySnapshot)
                .join(Stock, Stock.id == StockDailySnapshot.stock_id)
                .filter(
                    StockDailySnapshot.date == target_date,
                    or_(
                        StockDailySnapshot.is_limit_up == True,    # noqa: E712
                        StockDailySnapshot.is_limit_down == True,  # noqa: E712
                    ),
                    Stock.code.notin_(api_limit_codes),
                    Stock.is_st == False,   # noqa: E712  权威名单不覆盖ST，不能拿它否认ST
                )
                .all()
            )
            for snap in stale_snaps:
                snap.is_limit_up = False
                snap.is_limit_down = False
                snap.is_one_word_limit_up = False
                snap.is_one_word_limit_down = False
            if stale_snaps:
                db.commit()
                log.info(f"涨跌停对账：清除过期标记 {len(stale_snaps)} 只")

        # ── 第4.15步：昨日群体行情补全 ──────────────────────────
        # 市场效应的「今日反馈」只看快照，而快照只有候选池里的票才有今天那一行。
        # 昨日群体里掉出池子的（多半走弱的）要到明天才补上，于是今天的反馈只算了
        # 幸存者——09-10 昨日涨停 +3.83%（28/48），全部 48 只其实是 -1.04%。
        # 对这批票批量查一次行情，只存给市场效应用，不写快照。放在 4.2 重算之前。
        try:
            _need_q, _saved_q, _rej_q = _fetch_cohort_outcome_quotes(db, target_date, market_now, log)
            if _need_q:
                log.info(f"昨日群体行情补全：{_need_q} 只不在今日候选池，补上 {_saved_q} 只"
                         + (f"（{_rej_q} 只行情自身日期不是 {target_date}，已拒绝）" if _rej_q else ""))
        except Exception as e:  # noqa: BLE001
            log.warning(f"昨日群体行情补全失败（不影响主流程）: {type(e).__name__}: {e}")
            db.rollback()

        # ── 第4.2步：重算最近的市场效应 ──────────────────────────
        # 市场效应按天缓存、算出就不再更新，而上面几步刚改了它依赖的快照：今天的
        # 收盘值、4.06 补上的昨日群体次日结果、4.1 对账改掉的涨跌停标志。不重算，
        # 「昨日群体·今日反馈」就一直停在第一次被请求那一刻，而且只含当天还留在
        # 候选池里的票——生产核对 09-10 昨日涨停：缓存 +3.83%（28/48），全部 48 只
        # 是 -1.04%，符号是反的。
        # 放在弱转强之前：它的市场闸门读的也是这份效应。
        try:
            _t_eff = time.time()
            _n_eff = refresh_recent(db, 12)
            log.info(f"市场效应重算：最近 {_n_eff} 个交易日（{time.time() - _t_eff:.1f}s）")
        except Exception as e:  # noqa: BLE001
            log.warning(f"市场效应重算失败（不影响主流程）: {type(e).__name__}: {e}")
            db.rollback()

        # ── 第4.5步：补全涨跌停股板块关联 ────────────────────────
        # 对今日涨跌停但 stock_sector_relations 为空的股票，
        # 实时拉取东方财富板块归属并建立关联，确保涨停池展示正确的板块
        log.begin("补全涨跌停板块关联")
        limit_move_stocks = (
            db.query(Stock)
            .join(StockDailySnapshot, StockDailySnapshot.stock_id == Stock.id)
            .filter(
                StockDailySnapshot.date == target_date,
                or_(
                    StockDailySnapshot.is_limit_up == True,    # noqa: E712
                    StockDailySnapshot.is_limit_down == True,  # noqa: E712
                ),
            )
            .all()
        )
        created_rels = _sync_missing_sector_relations(db, limit_move_stocks, log=log)
        log.end(detail=f"涨跌停共 {len(limit_move_stocks)} 只，补建关联 {created_rels} 条")

        # ── 第5步：刷新板块统计 & 阶段 & 排名tag ────────────────
        log.begin("刷新板块统计")
        _refresh_sector_stats(db, target_date)
        refresh_sector_phases(db)
        _refresh_sector_ranks(db)
        sector_count = db.query(Sector).count()
        watched_count = db.query(Sector).filter(Sector.is_watched == True).count()  # noqa
        log.end(detail=f"共 {sector_count} 个板块，关注 {watched_count} 个")

        # ── 第6步：更新主板块 ────────────────────────────────────
        log.begin("更新主板块")
        _update_primary_sectors(db)
        log.end()

        # ── 第7步：写入 DailyReview ──────────────────────────────
        log.begin("写入DailyReview")
        _save_daily_review(db, target_date)
        review = db.query(DailyReview).filter(DailyReview.date == target_date).first()
        log.end(detail=(
            f"市场阶段={review.market_phase}，温度={review.emotional_temperature:.0f}，"
            f"仓位={review.suggested_position_level:.0f}%"
        ) if review else "写入成功")

        # ── 股性：涨停次日溢价（独立步骤，失败不影响主流程）──────────────────
        # 每只票「有记录的每次涨停，次一交易日的平均涨跌幅」写回 Stock。只在收盘那一跑算：
        # 盘前、盘中那一跑今天的行还没结算，算出来跟上一次一样
        if run_settled:
            try:
                from app.services.limit_up_premium_service import refresh_limit_up_premium
                from app.services.trading_calendar import get_trading_days as _gtd_lup
                r_lup = refresh_limit_up_premium(
                    db, as_of=target_date, cal=_gtd_lup(db, need_through=target_date, log=log))
                log.info(f"股性（涨停次日溢价）：{len(r_lup['by_stock'])} 只有样本，"
                         f"共 {r_lup['samples']} 次，更新 {r_lup['updated']} 只")
            except Exception as e:
                log.info(f"[limit-up-premium] 涨停次日溢价计算失败（不影响主流程）: {e}")
                db.rollback()
            log.lap("涨停次日溢价")

        # ── 重点监管名单同步（独立步骤，失败不影响主流程）──────────────────
        # 注：「即将进入监管」预警改用东财实时接口，无需本地指数偏离值管道。
        # 须在 log.summary() 之前执行——summary() 会关闭日志文件。
        try:
            from app.services.regulatory_service import (
                sync_regulatory_unusual, snapshot_regulatory_status,
            )
            reg = sync_regulatory_unusual(db)
            if reg.get("ok"):
                log.info(f"重点监管名单同步完成：{reg.get('count')} 条")
            else:
                api_warnings.append("重点监管名单 API 调用失败，已保留旧名单")
            # 每日状态快照：名单同步是「上游镜像」（每次 DELETE 重建，昨天的被物理
            # 删除），这里补一条时间序列，破局雷达才能算出进入/解除/延长这些事件。
            # 必须在 sync 之后跑——它读的就是刚同步进来的名单。
            if current_data_day != target_date:
                log.info(f"监管状态快照：名单是 {current_data_day} 此刻的状态，不是 {target_date} 的，不记")
            else:
                snap = snapshot_regulatory_status(db, target_date)
                log.info(
                    f"监管状态快照：{snap['total']} 只（新增{snap['added']}，"
                    f"更新{snap['updated']}，移出{snap['removed']}）"
                    + (f"，{snap['dupes']} 只同时命中多个状态桶已去重" if snap['dupes'] else "")
                )
        except Exception as e:
            log.info(f"[regulatory] 重点监管名单同步失败（不影响主流程）: {e}")
            db.rollback()
        log.lap("重点监管名单")

        # ── 大盘趋势数据同步（独立步骤，失败不影响主流程）──────────────────
        # 指数日线（东财→腾讯→新浪兜底）+ 市场宽度（两融/涨跌统计/成交额）入库，
        # 大盘趋势页读库展示。
        try:
            from app.services.index_trend_service import sync_index_bars
            from app.services.windvane_service import sync_market_breadth
            r_idx = sync_index_bars(db)
            r_brd = sync_market_breadth(db)
            log.info(
                f"大盘趋势数据同步：指数 {r_idx['ok']}/5（upsert {r_idx['upserts']} 行）；"
                f"市场宽度 {r_brd['ok']}/3 模块"
            )
            for w in (r_idx.get("errors") or []) + (r_brd.get("errors") or []):
                api_warnings.append(f"大盘数据: {w}")
        except Exception as e:
            log.info(f"[market-trend] 大盘趋势数据同步失败（不影响主流程）: {e}")
            db.rollback()
        log.lap("大盘趋势(指数+宽度)")

        # 人气榜优先于可选的收尾补数；核心候选池及当日K线此时已完成。
        if run_settled and target_date == current_data_day:
            try:
                from app.services.popularity_service import sync_popularity_on
                n = sync_popularity_on(db, target_date, market_now=market_now if _market_probed else None)
                log.info(f"人气榜：{target_date} 新归档 {n} 只")
            except Exception as e:
                msg = f"人气榜 {target_date} 未更新（保留有效归档）：{e}"
                api_warnings.append(msg)
                log.warning(msg)
                db.rollback()
            log.lap("人气榜归档")

        # ── 成交额概览数据同步（独立步骤，失败不影响主流程）────────────────
        # 每天存一份成交额前列快照，供成交额概览页面按板块聚合赚钱效应、
        # 跟前一天名单对比标「新进」股票；靠自愈懒同步无法保证每天都有存档
        # （没人手动刷新页面就不会触发），所以在这里主动跑一次。
        # 记在 target_date 名下（上面按K线最大日期修正过的那个），不是跑的那天：
        # 周末/节假日/盘前跑，选股 API 给的是上一交易日收盘的名单（2026-11-08 修）。
        try:
            from app.services.turnover_service import sync_turnover_pool
            # 第 1 步已经问过同一句（2026-11-27：同一个问题一趟只问一次），拿到了就直接存；没拿到才再问
            r_tov = sync_turnover_pool(db, trade_date=target_date, market_now=market_now,
                                       stocks=api_turnover_rows or None)
            log.info(f"成交额概览数据同步：{r_tov['count']} 只 → {r_tov.get('date') or '未写'}"
                     + ("" if r_tov.get("settled") is not False else "（尚未收盘，盘中名单）"))
            for w in (r_tov.get("errors") or []):
                api_warnings.append(f"成交额概览: {w}")
        except Exception as e:
            log.info(f"[turnover] 成交额概览数据同步失败（不影响主流程）: {e}")
            db.rollback()
        log.lap("成交额概览")

        # ── 涨停板块雷达：当日涨停/炸板明细归档（独立步骤，失败不影响主流程）──
        # 盘后跑到的是当天的最终封板状态（封单额/最终封板时间不会再变），作为正式
        # 存档。页面上的手动刷新是同一个同步函数，盘中随时可以把最新状态刷进来，
        # 两者写同一张表、互相覆盖没有冲突。
        # 放在这里而不是更靠前：它只写自己的两张新表，跟本次更新的 K线/评分/板块
        # 统计没有任何依赖关系；用 try 包住是为了保证东财这个接口挂了也绝不拖垮
        # 已有的 KLine/Stock/Sector 主链路——涨停明细缺一天，页面显示上一份并标注
        # 时间即可，比整个 daily_update 失败的代价小得多。
        _popularity_recall_rows = {}
        try:
            from app.services.limit_up_detail_service import (
                sync_limit_up_details, sync_core_recall_ex,
            )
            lu_n, bb_n, lu_warnings = sync_limit_up_details(db, target_date)
            # 板块核心召回名单：本地从快照数涨停日会因历史缺口偏低（实测覆盖率94.3%），
            # 偏低就是漏召回，用东财服务端算好的结果兜底，见 CORE_RECALL_KEYWORD 注释
            recall_n, recall_why = sync_core_recall_ex(
                db, target_date, popularity_rows=_popularity_recall_rows if not run_settled else None)
            log.info(f"涨停板块雷达：涨停明细 {lu_n} 只 / 炸板明细 {bb_n} 只 / 核心召回名单 {recall_n} 只"
                     + (f"（{recall_why}）" if recall_why else ""))
            for w in lu_warnings:
                log.info(f"  {w}")
            # 必须在「区间涨幅补全」之前打点：那一块嵌在本 try 内部，
            # 不先截断就会把上面两个 sync 的耗时算到它头上
            # 用当日涨停/炸板明细里的流通市值反推流通股本（零新增请求）。
            # 必须在明细归档之后——它读的就是刚写进去的那张表。
            # **刻意不接进情绪分/龙头分**：流通股本只有进过涨停池的股票才有，
            # 接进打分就变成"曾经涨停过"成为打分优势，跟 kline_bar_from_quote
            # 当年避开的是同一个坑（见 turnover_rate_service docstring）。
            try:
                from app.services.turnover_rate_service import refresh_float_shares
                # 流通市值：**只查强势池那几十只**。明细表只含当天涨停/炸板的股票，上限卡在
                # "这只票最近进没进过涨停池"，跟它的流通股本毫无关系——实测
                # 61 只只覆盖到 38 只。拉失败就退回只用明细表，行为跟以前一样。
                # 2026-11-26 起走选股 prompt 按代码问（一次 100 只），不再打 push2（对生产 IP 一直 502）
                _caps = {}
                try:
                    from app.services.eastmoney_fetcher import fetch_float_market_caps_prompt
                    _pool = db.query(Stock).filter(Stock.in_strong_pool.is_(True)).all()
                    _cm = [st.code for st in _pool]
                    # 补当日bar那一问（按代码、同一批票）的结果里本来就带流通市值和最新价，直接用；
                    # 那一问没覆盖到的（K 线已带当天那根、盘前没有价）才另问（2026-11-27）
                    _caps = {c: (r["float_market_cap"], r["price"]) for c, r in _today_prompt_rows.items()
                             if c in set(_cm) and r.get("float_market_cap") and r.get("price")}
                    _ask = [c for c in _cm if c not in _caps]
                    _bad = 0
                    if _ask:
                        _more, _bad = fetch_float_market_caps_prompt(_ask)
                        _caps.update(_more)
                    log.info(f"  流通市值：{len(_cm) - len(_ask)} 只用补当日bar那一问的结果，另问 {len(_ask)} 只")
                    if _bad:
                        # 拿到多少必须报出来。静默用一份残缺数据，跟"这只票本来
                        # 就没有流通市值"看起来一模一样
                        log.info(f"  流通市值（选股 prompt）：{len(_caps)}/{len(_cm)} 只，"
                                 f"{_bad} 批失败（这趟不完整）")
                except Exception as e:  # noqa: BLE001
                    log.info(f"  流通市值拉取失败（退回明细表口径）: {e}")
                _fs = refresh_float_shares(db, target_date, market_caps=_caps)
                if _fs["updated"]:
                    log.info(f"  流通股本刷新：{_fs['updated']}/{_fs['seen']} 只"
                             f"（明细 {_fs['from_detail']} + 全市场 {_fs['from_clist']}"
                             f"，供换手率推算，未接入打分）")
                # 两个来源都有值却差 5% 以上的。**分歧率异常高就是字段口径理解错了**
                # （比如 f21 根本不是流通市值），必须能看见而不是静默取其一
                if _fs.get("disagree"):
                    log.info(f"  ⚠️ 流通股本两源分歧 {_fs['disagree']} 只（>5%）"
                             f"，明细表为准；分歧率高说明 clist 字段口径要重新核对")
            except Exception as e:  # noqa: BLE001
                log.info(f"  流通股本刷新失败（不影响主流程）: {e}")
                db.rollback()

            log.lap("涨停雷达(明细+召回)")

            # ── 区间涨幅补全（收尾步骤，低并发）─────────────────────────────
            # 区间涨幅那三列此前只认东财核心召回接口的 INTERVAL_CHG，进不了那份
            # 名单（今天356只）的股票整行显示 —。今天首板、历史没涨停记录的票
            # 必然进不去，而它们恰恰是用户最需要判断"是不是已经涨过一大截"的那批。
            #
            # 不用 Stock.pct_change_Nd 顶上：那是"日涨幅简单相加"的近似，大涨股
            # 能低估80个百分点（603580近60日 真实204.85% vs 相加123.14%）。
            # 显示一个错40%的数比显示 — 更糟。所以只在有精确来源时才补。
            #
            # 只补缺的那几只（常态 6~50 只），并发 12。这个数字是量出来的不是拍的：
            # 对 prices/historical 本身做 12并发×24次，全部 code=0、无 4001、无丢包。
            # 此前压到 3，是因为当时唯一的并发实测打的是 prices/snapshot——那个端点
            # 返回一行、这个返回200+根bar，重两个数量级，结论不能直接搬。
            try:
                from app.services.limit_up_detail_service import (
                    backfill_interval_chg, get_core_recall_details,
                )
                from app.models.limit_up_detail import LimitUpDailyDetail
                _recall = get_core_recall_details(db, target_date)
                _rows = (
                    db.query(LimitUpDailyDetail.stock_code)
                    .join(Stock, Stock.id == LimitUpDailyDetail.stock_id)
                    .filter(LimitUpDailyDetail.trade_date == target_date)
                    .all()
                )
                # 后缀按代码前缀判，不能用 Stock.market——那个字段只有 SH/SZ 两个值，
                # 北交所会被归成 SZ，fuyao 直接回 Unknown thscode（920895 实测）
                _need = [(c, thscode_suffix(c)) for (c,) in _rows
                         if not (_recall.get(c) and _recall[c].interval_chg_60d is not None)]
                if _need:
                    n_ic, ic_fail = backfill_interval_chg(db, target_date, _need)
                    log.info(f"  区间涨幅补全：{len(_need)} 只不在东财召回名单里，"
                             f"逐只拉取补到 {n_ic} 只")
                    if ic_fail:
                        # 失败明细必须落地：只报"补到21只"分不出那1只是请求挂了
                        # 还是上市太短本来就没有——分不清故障和事实等于没有监控
                        log.info(f"    未补到 {len(ic_fail)} 只：{'、'.join(ic_fail[:8])}"
                                 + ("…" if len(ic_fail) > 8 else ""))
            except Exception as e:  # noqa: BLE001
                log.info(f"  区间涨幅补全失败（不影响主流程）: {e}")
                db.rollback()
            log.lap("区间涨幅补全")
        except Exception as e:
            log.info(f"[limit-up-radar] 涨停明细归档失败（不影响主流程）: {e}")
            api_warnings.append("涨停明细归档失败，涨停板块雷达可能缺少当日数据")
            db.rollback()

        # ── 弱转强雷达：板块每日快照 + 候选池发现（独立步骤，失败不影响主流程）──
        # 板块快照必须在第5步「刷新板块统计」之后跑（依赖今日 Sector 字段已是最新），
        # 候选发现依赖 Stock.pct_change_20d / close_price 等同样由本次更新写入的字段。
        try:
            from app.services.w2s_sector_gate_service import upsert_sector_daily_snapshot
            from app.services.w2s_candidate_service import discover_candidates
            snap_count = upsert_sector_daily_snapshot(db, target_date)
            cand_stats = discover_candidates(db, target_date)
            log.info(
                f"弱转强雷达：板块快照 {snap_count} 条；候选来源 "
                f"强势{cand_stats.get('strong_raw', 0)}/涨停{cand_stats.get('limit_up_raw', 0)}"
                f"/成交额{cand_stats.get('turnover_raw', 0)}（去重 {cand_stats.get('source_raw', 0)}），"
                f"verified={cand_stats['verified']}（新增{cand_stats['new']}，续期{cand_stats['renewed']}，失活{cand_stats['expired']}）"
            )
        except Exception as e:
            log.info(f"[weak-to-strong-radar] 板块快照/候选池发现失败（不影响主流程）: {e}")
            db.rollback()
        log.lap("弱转强(快照+候选池)")

        # ── 弱转强雷达：候选状态刷新（独立步骤，失败不影响主流程）──────────────
        # 候选发现只维护"名单"（新增/续期/失活），不会重算已有候选的 price/结构态/
        # BUYABLE 判断——那部分只有用户手动点「刷新数据并重新评估」才会算。这意味着
        # 如果用户当天没打开页面点刷新，候选列表会一直停在上次手动刷新时的旧状态，
        # 哪怕候选名单本身每天都在正常更新（2026-08-25 用户指出的真实缺口）。这里在
        # 收盘后批量更新的同一个时间点顺手跑一次，保证至少每天有一次收盘后的准确
        # 状态落库，不依赖用户当天有没有点开页面——这跟之前移除的09:26盘中自动刷新
        # 不是一回事：09:26那次是"盘中高频轮询"的第一步，已经确认对判断没有增量
        # 价值而移除；这里是跟其余所有步骤同频（每天一次、收盘后）的批量收尾，性质
        # 上更接近"写入复盘"这类日终归档，不是新增自动轮询。用跟手动/refresh接口
        # 同一把锁文件，避免撞上用户手动点刷新的并发写入。
        #
        # **2026-09-04 补一道闸：只在收盘后跑。** 上面那段"每天一次、收盘后"的论证
        # 只考虑了 15:30 那次，漏了 scheduler 里还有一次 **09:26 盘前** daily_update
        # ——而 run_refresh 内部会调 fetch_stock_quotes_batch 打实时行情。于是产品上
        # 锁定的"弱转强雷达不做自动轮询"，实际变成了"自动轮询从独立任务搬进了
        # daily_update"。行为没变，只是换了个入口，边界照样被越过。
        # 盘前那次跳过：盘前的实时报价对"昨日收盘后的候选状态"没有任何增量价值。
        if not run_settled:
            log.info("[weak-to-strong-radar] 尚未收盘，跳过候选状态刷新"
                     "——它会打实时行情，而盘前刷新对收盘后的状态判断没有增量价值")
            _skip_w2s_refresh = True
        else:
            _skip_w2s_refresh = False
        try:
            if _skip_w2s_refresh:
                raise _SkipW2SRefresh()
            import fcntl as _fcntl
            from app.services.w2s_refresh_service import run_refresh
            W2S_LOCK_FILE = "/tmp/tradeflux_w2s_radar.lock"
            lock_fd = open(W2S_LOCK_FILE, "w")
            try:
                _fcntl.flock(lock_fd, _fcntl.LOCK_EX | _fcntl.LOCK_NB)
            except BlockingIOError:
                log.info("[weak-to-strong-radar] 候选状态刷新跳过：锁已被占用（用户可能正在手动刷新）")
            else:
                try:
                    refresh_stats = run_refresh(db)
                    log.info(f"弱转强雷达：候选状态刷新 {refresh_stats}")
                finally:
                    _fcntl.flock(lock_fd, _fcntl.LOCK_UN)
                    lock_fd.close()
        except _SkipW2SRefresh:
            pass          # 盘前主动跳过，不是失败——别记成错误日志
        except Exception as e:
            log.info(f"[weak-to-strong-radar] 候选状态刷新失败（不影响主流程）: {e}")
            db.rollback()
        log.lap("弱转强(状态刷新)")

        if run_settled and target_date == current_data_day:
            try:
                from app.services.popularity_service import quote_coverage, repair_popularity_quotes
                # 留给原有板块兜底最多四次；人气补行情一趟最多一次，先补本地。
                budget = min(1, max(0, (_prompt_api.task_left() or 0) - (0 if skip_boards else 4)))
                n = repair_popularity_quotes(db, target_date, market_now=market_now if _market_probed else None,
                                             max_requests=budget)
                coverage = quote_coverage(db, target_date)
                total = coverage["total"]
                log.info(f"人气榜：{target_date} 补行情 {n} 只｜涨跌幅 {coverage['pct_change']}/{total}，"
                         f"成交额 {coverage['amount']}/{total}，换手率 {coverage['turnover_rate']}/{total}")
            except Exception as e:
                log.warning(f"人气榜补行情失败（不改榜单）: {e}")
                db.rollback()
            log.lap("人气行情覆盖")

        # Live is optional and runs after the existing stockwork. Its daily ledger
        # is separate from the two pages reserved for final close archiving.
        if not run_settled and session_today and target_date == current_data_day:
            try:
                from app.services.popularity_service import sync_live_popularity
                remaining = (_prompt_api.task_left() or 0) - (0 if skip_boards else 4)
                if remaining < 2:
                    log.info(f"人气榜：{target_date} 盘中更新跳过（任务余量不足，未发请求）")
                else:
                    coverage = {}
                    n, reason = sync_live_popularity(
                        db, target_date, market_now=market_now, market_verified=_market_probed,
                        quote_rows=_today_prompt_rows, recall_rows=_popularity_recall_rows, coverage=coverage)
                    if n:
                        log.info(f"人气榜：{target_date} 盘中快照更新 {n} 只｜"
                                 f"榜单自带涨幅 {coverage['pct_change']}/{n}、成交额 {coverage['amount']}/{n}、"
                                 f"换手率 {coverage['turnover_rate']}/{n}；"
                                 f"复用本轮已有行情 {coverage['reused_quotes']} 只、区间或涨停统计 "
                                 f"{coverage['reused_metrics']} 只（不另发请求）")
                    else:
                        log.info(f"人气榜：{target_date} 跳过（{reason}，未发请求）")
            except Exception as e:
                message = f"人气榜 {target_date} 盘中更新失败（保留上次同日快照）：{e}"
                api_warnings.append(message)
                log.warning(message)
                db.rollback()
            log.lap("人气榜盘中")

        _pt = _prompt_api.task_status()
        if _pt and _pt["refused"]:
            api_warnings.append(f"选股 prompt 超出本次上限 {_pt['limit']} 次，{len(_pt['refused'])} 问没发出"
                                f"（{'；'.join(_pt['refused'][:3])}），相关数据走了兜底或这趟缺")
        if _pt and _pt.get("tripped"):
            api_warnings.append(f"选股 prompt {_pt['tripped']}，这趟判定不通，之后 {_pt['skipped']} 问没发出、"
                                f"走了兜底（强势池 / 涨跌停回退库里的）")
        log.summary()

    except Exception as e:
        import traceback
        log.error(str(e))
        log.info(traceback.format_exc())
        log.summary()
        db.rollback()
        raise
    finally:
        _prompt_api.finish_task()
        db.close()
        from app.database import engine
        engine.dispose()

    # ── 板块同步（独立步骤，失败不影响主流程）──────────────────────────
    if not skip_boards:
        # 主流程已写出汇总。单独统计板块阶段，避免重复计算上半段的选股请求。
        api_call_counter.reset()
        try:
            from scripts.sync_boards import run_sync_boards
            # 成份股数量不是每天要的，周六全量同步更新就够；F10 关联只拉新面孔（2026-11-29）。
            # 定时日更只在这里拉一次板块列表——调度器原来接着在网站进程里再拉一遍（meta_only），已去掉
            # 股票与板块共用选股主机；延用上一阶段预算，股票优先。
            prompt_max_batches = 0 if not _pt or _pt.get("tripped") else _pt["limit"] - _pt["used"]
            run_sync_boards(stock_count=False, relations_only_new=True, prompt_max_batches=prompt_max_batches)
        except Exception as e:
            print(f"[sync_boards] 板块同步失败（不影响主流程）: {e}")
        finally:
            st = api_call_counter.take()
            if st:
                lines = api_call_counter.lines(prefix="[日更板块] ", st=st)
                lines.append(api_call_counter.json_line("日更板块同步", st=st))
                for line in lines:
                    print(line)
                try:
                    with open(log.log_path, "a", encoding="utf-8") as f:
                        f.write("\n".join(lines) + "\n")
                except OSError as exc:
                    print(f"[日更板块] 写入接口统计失败：{exc}")

    return _result()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="TradeFlux 每日复盘更新")
    parser.add_argument(
        "--date",
        type=str,
        default=None,
        help="指定更新日期，格式 YYYY-MM-DD，默认为今天",
    )
    parser.add_argument(
        "--skip-boards",
        action="store_true",
        default=False,
        help="跳过东财概念板块同步（sync_boards.py），节省约10分钟",
    )
    parser.add_argument(
        "--result-json",
        default=None,
        help="把 {degraded, warnings} 汇总写到这个文件。**子进程调用方靠它拿返回值**"
             "——被 API 进程当子进程拉起时，返回的 dict 没法跨进程传回去",
    )
    args = parser.parse_args()

    if args.date:
        target = date.fromisoformat(args.date)
    else:
        target = date.today()

    _res = run_daily_update(target, skip_boards=args.skip_boards) or {}
    if args.result_json:
        import json as _json
        try:
            with open(args.result_json, "w", encoding="utf-8") as _f:
                _json.dump(_res, _f, ensure_ascii=False)
        except OSError as _e:      # 写不出来不能让整次更新算失败
            print(f"⚠️ 汇总结果写入失败（不影响本次更新）: {_e}")
