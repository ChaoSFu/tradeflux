"""
大市值日快照同步（大市值概览页的数据源）。日更之后、几次重试、页面上的「立即同步」都调它（子进程）。

    cd /opt/code/tradeflux/backend
    .venv/bin/python -m scripts.large_cap_sync                         # 试跑：抓全市场、判完整，不写库
    .venv/bin/python -m scripts.large_cap_sync --apply                 # 写快照 + 冻结当天人气核心池（F10 分类默认不补，要补加 --classify）
    .venv/bin/python -m scripts.large_cap_sync --apply --if-missing    # 最近一个收盘日已有东财完整快照就不动（定时重试用）
    .venv/bin/python -m scripts.large_cap_sync --apply --source tencent   # 只走腾讯备用
    .venv/bin/python -m scripts.large_cap_sync --apply --source eastmoney # 东财全市场列表（58 页，容易被限流，默认不用）

2026-11-25 起默认（auto）= 选股 prompt「总市值大于 300 亿」→ 腾讯备用，不再翻全市场；写好快照后顺带
问人气核心池的区间涨幅前列（4 次），再冻结当天的核心池。
    .venv/bin/python -m scripts.large_cap_sync --classify-only         # 只补 F10 分类（按库里最新快照）

只写已收盘的数据；拿不全就一行不写（见 large_cap_sync_service 的模块注释）。

退出码：0 写入成功 / 已有；1 没拿到完整的收盘数据；3 另一个大市值同步正在跑。
"""
import argparse
import fcntl
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SessionLocal, init_db  # noqa: E402
from app.models.large_cap import LargeCapMarketDaily, LargeCapSyncBatch  # noqa: E402
from app.services import large_cap_sync_service as sync  # noqa: E402
from app.services.large_cap_service import expected_latest, get_config  # noqa: E402

LOCK_FILE = "/tmp/tradeflux_large_cap.lock"
EXIT_FAIL, EXIT_BUSY = 1, 3


def _log(msg: str) -> None:
    print(msg, flush=True)


def _classify(db, codes_by_cap, limit: int) -> None:
    cfg = get_config(db)
    # 门槛附近也要有分类：跨入的公司昨天还在门槛下面
    floor = min(float(cfg["threshold_yi"]), 500.0) * 0.8
    st = sync.refresh_classification(db, codes_by_cap, floor_yi=floor, limit=limit, log=_log)
    _log(f"[大市值] F10 分类：≥{floor:.0f}亿 {st['targets']} 只，本次试 {st['tried']}，"
         f"成功 {st['ok']}，拉空 {st['empty']}，失败 {st['error']}，还差 {st['remaining_missing']} 只没分类"
         + ("（连续失败，提前停手）" if st.get("aborted") else ""))


def _gain_tops(db, d) -> None:
    """人气核心池的区间涨幅前列（5/10/20/60 日，选股 prompt 4 次）。拿不到只记日志，核心池照样冻结（这几项标缺失）。"""
    from app.services import stock_day_facts as sdf
    if d is None:
        return
    try:
        r = sdf.sync_gain_tops(db, d)
        if r["ok"]:
            _log(f"[人气核心] 区间涨幅前列：{r['reason'] or r['counts']}")
        else:
            _log(f"[人气核心] ⚠️ 区间涨幅前列没取：{r['reason']}")
    except Exception as e:  # noqa: BLE001
        db.rollback()
        _log(f"[人气核心] ⚠️ 区间涨幅前列失败：{type(e).__name__}: {e}")


def _freeze_cores(db, d) -> None:
    """
    人气核心池的区间涨幅排名要这份全市场快照，所以接在它后面冻结当天的池子和活跃事件。
    失败只记日志——快照已经写好了，不受影响；每日复盘页没冻结时会现算。
    """
    from sqlalchemy import func
    from app.models.stock import StockDailySnapshot
    from app.services import popular_core_service as pc
    from app.services.trading_calendar import get_trading_days
    if d is None:
        return
    try:
        if not db.query(StockDailySnapshot.id).filter(StockDailySnapshot.date == d).first():
            _log(f"[人气核心] {d} 还没有股票日快照，先不冻结")
            return
        latest = db.query(func.max(StockDailySnapshot.date)).scalar()
        st = pc.freeze(db, d, get_trading_days(db, need_through=d) or [], latest)
        _log(f"[人气核心] ✅ {d} 冻结 {st['cores']} 只核心、{st['events']} 个活跃事件")
    except Exception as e:  # noqa: BLE001
        db.rollback()
        _log(f"[人气核心] ⚠️ 冻结失败（不影响大市值快照）：{type(e).__name__}: {e}")


def _already_have(db) -> bool:
    from app.services.eastmoney_fetcher import SH_TZ
    from app.services.trading_calendar import get_trading_days
    now = datetime.now(SH_TZ).replace(tzinfo=None)
    # 缓存不含今天就刷一次（子进程里，一天至多一次）——拿旧日历定目标日，会把今天漏掉
    cal = get_trading_days(db, need_through=now.date()) or []
    target, _ = expected_latest(cal, now) if cal else (None, False)
    if target is None:
        return False
    b = (db.query(LargeCapSyncBatch)
         .filter(LargeCapSyncBatch.trade_date == target, LargeCapSyncBatch.applied.is_(True),
                 LargeCapSyncBatch.source.in_(sync.AUTHORITATIVE)).first())
    if b is not None:
        _log(f"[大市值] {target} 已有完整快照（批次 {b.id}，{b.source}），不重复同步")
        return True
    _log(f"[大市值] 期望的最近收盘日 {target} 还没有完整快照，开始同步（同步的是行情此刻那一天）")
    return False


def _print_dry(out: dict) -> None:
    rows = out.get("rows") or {}
    caps = sorted((r["total_market_cap"] for r in rows.values() if r["total_market_cap"]), reverse=True)
    _log(f"[试跑] 交易日 {out.get('trade_date')}，{len(rows)} 只，有效总市值 {len(caps)}")
    for t in (500, 800, 1000, 1500, 2000):
        _log(f"  ≥{t}亿：{sum(1 for c in caps if c >= t)} 只")
    top = sorted(rows.values(), key=lambda r: -(r["total_market_cap"] or 0))[:5]
    for r in top:
        _log(f"  {r['stock_code']} {r['stock_name']} 总市值 {r['total_market_cap']:.2f}亿 "
             f"今日 {r['pct_change']}% 20日 {r['pct_change_20d']}% 换手 {r['turnover_rate']}% "
             f"量比 {r['volume_ratio']} 行业 {r['industry']}")


def main() -> int:
    ap = argparse.ArgumentParser(description="大市值日快照同步")
    ap.add_argument("--apply", action="store_true", help="写库（不加就是试跑）")
    ap.add_argument("--source", choices=["auto", "prompt", "eastmoney", "tencent"], default="auto")
    ap.add_argument("--if-missing", action="store_true", help="最近收盘日已有东财完整快照就什么都不做")
    ap.add_argument("--classify-limit", type=int, default=150, help="本次最多补多少只 F10 分类")
    # F10 分类默认不跑：概念取快照里的 f103、一级行业走随代码发版的东财层级表，F10 只剩「发现行业
    # 层级变了」这一个用处，而生产上它常年超时。要刷新时加 --classify，或单独跑 --classify-only
    ap.add_argument("--classify", action="store_true", help="同步完顺带补 F10 分类（默认不补）")
    ap.add_argument("--no-classify", action="store_true", help="兼容旧参数，现在默认就不补")
    ap.add_argument("--classify-only", action="store_true")
    a = ap.parse_args()

    fd = open(LOCK_FILE, "w")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        _log("[大市值] 另一个大市值同步正在跑，这次跳过")
        return EXIT_BUSY

    init_db()
    from app.services import api_call_counter
    api_call_counter.install()
    db = SessionLocal()
    try:
        if a.classify_only:
            latest = (db.query(LargeCapSyncBatch.trade_date)
                      .filter(LargeCapSyncBatch.applied.is_(True))
                      .order_by(LargeCapSyncBatch.trade_date.desc()).first())
            if not latest:
                _log("[大市值] 库里还没有快照，没法定分类范围")
                return EXIT_FAIL
            codes = [(c, cap) for c, cap in db.query(LargeCapMarketDaily.stock_code,
                                                     LargeCapMarketDaily.total_market_cap)
                     .filter(LargeCapMarketDaily.trade_date == latest[0],
                             LargeCapMarketDaily.total_market_cap.isnot(None))]
            codes.sort(key=lambda x: -x[1])
            _classify(db, codes, a.classify_limit)
            return 0

        if a.apply and a.if_missing and _already_have(db):
            return 0

        out = sync.sync_snapshot(db, apply=a.apply, source=a.source, log=_log)
        if not a.apply:
            if str(out["status"]).startswith("dry_run"):
                _print_dry(out)
                return 0
            _log("[试跑] 没拿到完整数据")
            return EXIT_FAIL
        if out.get("applied") or out["status"] == "kept_existing":
            _log(f"[大市值] ✅ {out.get('trade_date')} 收盘快照就绪")
            _gain_tops(db, out.get("trade_date"))
            # 先冻结人气核心池：它只要这份快照。分类放最后、默认不跑——11-09 生产上 F10 每个
            # 请求都读超时，排在前面时人等不及 Ctrl+C，核心池就跟着没冻结
            _freeze_cores(db, out.get("trade_date"))
            if out.get("applied") and a.classify:
                try:
                    _classify(db, out.get("codes_by_cap") or [], a.classify_limit)
                except Exception as e:  # noqa: BLE001 —— 分类失败不影响已经写好的快照和核心池
                    db.rollback()
                    _log(f"[大市值] ⚠️ F10 分类失败（快照、核心池已写好，不受影响）：{type(e).__name__}: {e}")
            return 0
        _log(f"[大市值] ❌ 没写入：{out['status']}")
        # 快照没写成，核心池的区间涨幅前列和成员事实不依赖它（按代码问），照样收盘后取、冻结
        d = next((a.get("trade_date") for a in out.get("attempts") or [] if a.get("trade_date")), None)
        if d is not None and any(a.get("status") != "intraday" for a in out.get("attempts") or []):
            _gain_tops(db, d)
            _freeze_cores(db, d)
        return EXIT_FAIL
    finally:
        for ln in api_call_counter.lines(prefix="[大市值] "):
            _log(ln)
        _log(api_call_counter.json_line("大市值同步"))
        db.close()
        fcntl.flock(fd, fcntl.LOCK_UN)
        fd.close()


if __name__ == "__main__":
    sys.exit(main())
