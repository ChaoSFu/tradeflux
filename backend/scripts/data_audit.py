"""
数据体检的命令行入口（2026-09-12）。页面上的「立即检测 / 试跑 / 确认补上 / 导入」调的都是它（子进程）。

    cd /opt/code/tradeflux/backend
    .venv/bin/python -m scripts.data_audit run                   # 检测全部，打印报告（不落盘）
    .venv/bin/python -m scripts.data_audit run --save            # 检测并写 logs/data_audit/latest.json（页面读这份）
    .venv/bin/python -m scripts.data_audit run --check index_daily --save   # 只重查一项，合并进报告
    .venv/bin/python -m scripts.data_audit fix index_daily           # 试跑：只列出将补什么，不写库
    .venv/bin/python -m scripts.data_audit fix index_daily --apply   # 真的补，补完自动复查这一项
    .venv/bin/python -m scripts.data_audit fix sector_index --file sector_klines_xxx.jsonl [--apply]
                                                                 # 导入收件箱 data/inbox/ 里的板块日线文件
    .venv/bin/python -m scripts.data_audit export-script > export.js # 板块指数导出脚本（已填好缺数据的板块）
    .venv/bin/python -m scripts.data_audit export-script --codes     # 只打印缺数据的板块码，给 export_sector_klines.py --codes

每类缺口的补法都固定成三步：试跑（列出将补什么）→ 确认（--apply）→ 自动复查。
补数拿日更那把锁，跟日更 / 板块全量同步互斥；检测只探一下锁（日更写到一半去查，会把
还没写完的数据当成缺口）。

退出码：0 正常；2 参数不对；3 日更或别的补数任务正在跑（什么都没动）。
"""
import argparse
import fcntl
import os
import re
import shutil
import sys
import time
from contextlib import contextmanager, nullcontext
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SessionLocal  # noqa: E402
from app.services import data_audit_service as svc  # noqa: E402

LOCK_FILE = "/tmp/tradeflux_daily_update.lock"      # 跟日更、板块全量同步同一把
EXIT_BUSY = 3
_FILE_RE = re.compile(r"^[\w.\-]+\.jsonl$")
_ICON = {svc.ERROR: "✗", svc.GAP: "✗", svc.WARN: "⚠", svc.EXPIRED: "·", svc.OK: "✓"}
_ORDER = [svc.ERROR, svc.GAP, svc.WARN, svc.EXPIRED, svc.OK]
#: 补完复查哪几项。补快照会改市场效应的输入，所以一起复查
RECHECK = {"archive": {"archive", "stock_snapshots"},
           "stock_snapshots": {"stock_snapshots", "market_effect"},
           "suspension_rows": {"suspension_rows", "stock_snapshots"}}


class Busy(Exception):
    pass


@contextmanager
def update_lock(hold: bool):
    """hold=True：整段拿住日更那把锁（真写库时）；hold=False：只探一下有没有人在跑，立刻放掉。"""
    fd = open(LOCK_FILE, "w")
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy()
        if not hold:
            fcntl.flock(fd, fcntl.LOCK_UN)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        fd.close()


# ── 打印 ─────────────────────────────────────────────────────────────────────

def print_checks(checks, quiet: bool = False) -> None:
    for st in _ORDER:
        for c in (x for x in checks if x["status"] == st):
            if quiet and st in (svc.OK, svc.EXPIRED):
                continue
            print(f"  {_ICON[st]} {c['title']}：{c['summary']}")
            fx = c.get("fix") or {}
            if not quiet and st in (svc.ERROR, svc.GAP, svc.WARN) and fx.get("label"):
                hint = f"（python -m scripts.data_audit fix {c['id']}）" if fx.get("kind") == "server" else ""
                print(f"      补法：{fx['label']}{hint}")


def print_report(rep: dict, quiet: bool = False) -> None:
    s, w = rep["summary"], rep.get("window") or {}
    print(f"数据体检｜截止 {rep.get('through')}｜最近 {w.get('days', 0)} 个交易日"
          f"（{w.get('start')} ~ {w.get('end')}）｜{rep['generated_at']}")
    print(f"  待处理 {s['todo']} 项｜提醒 {s['warn']} 项｜补不回来 {s['expired']} 项｜正常 {s['ok']} 项")
    print_checks(rep["checks"], quiet)


# ── 各项补法（fixer 返回退出码；试跑只打印将做什么）─────────────────────────

def _dates(ds, n: int = 10) -> str:
    return "、".join(ds[:n]) + (f" …共 {len(ds)} 天" if len(ds) > n else "")


def _span(db, oldest: str, extra: int = 3) -> int:
    """从最早缺的那天到截止日有几个交易日（再多几根做余量）。"""
    ctx = svc.build_context(db)
    return len([d for d in ctx.window if d >= date.fromisoformat(oldest)]) + extra


def fix_archive(db, a) -> int:
    from app.services.fuyao_archive import archive_max_date
    print(f"存档现在覆盖到 {archive_max_date() or '（没有存档）'}")
    if not a.apply:
        print("试跑（不写库）：将重新下载同花顺 10 年日K存档（约 6 分钟、可续传；只写 data/fuyao/，不改数据库）")
        return 0
    from scripts.full_dump import cmd_refresh
    return 0 if cmd_refresh() else 1


def fix_stock_snapshots(db, a) -> int:
    from scripts.full_dump import cmd_heal
    cmd_heal(svc.WINDOW_DAYS, a.apply)
    return 0


def fix_index_daily(db, a) -> int:
    r = svc.run_check(db, "index_daily")
    items = r.get("items") or []
    if not items:
        print("指数日线没有缺口")
        return 0
    for it in items:
        print(f"  {it['name']}（{it['code']}）缺 {it['missing']} 天：{_dates(it['missing_dates'])}")
    span = _span(db, min(d for it in items for d in it["missing_dates"]))
    if not a.apply:
        print(f"试跑（不写库）：将按最近 {span} 根重拉 5 个指数（东财→腾讯→新浪兜底），已有行会用同一来源的值刷新")
        return 0
    from app.services.index_trend_service import sync_index_bars
    res = sync_index_bars(db, days=span)
    print(f"完成：{res['ok']}/5 个指数，写入 / 刷新 {res['upserts']} 行"
          + (f"；出错：{'；'.join(res['errors'])}" if res.get("errors") else ""))
    return 0


def fix_market_breadth(db, a) -> int:
    r = svc.run_check(db, "market_breadth")
    print(r["summary"])
    if r["status"] != svc.GAP:
        print("没有能补的缺口")
        return 0
    need_margin = bool(r.get("margin_missing"))
    if not a.apply:
        print("试跑（不写库）：将先跑一次日常同步 sync_market_breadth"
              + ("，再跑两融全历史回填（只写两融 / 市盈率那几列）" if need_margin else ""))
        return 0
    from app.services.windvane_service import sync_market_breadth
    res = sync_market_breadth(db)
    print(f"日常同步：{res['ok']}/3 个模块" + (f"；出错：{'；'.join(res['errors'])}" if res.get("errors") else ""))
    if need_margin:
        from scripts.backfill_margin_history import run as backfill_margin
        backfill_margin()
    return 0


def fix_limit_up_details(db, a) -> int:
    miss = svc.run_check(db, "limit_up_details").get("missing_dates") or []
    if not miss:
        print("涨停 / 炸板明细没有缺口")
        return 0
    print(f"缺 {len(miss)} 个交易日：{_dates(miss)}")
    if not a.apply:
        print("试跑（不写库）：将逐日向东财补涨停 / 炸板明细（每天一次请求，间隔 2 秒；太久远的日子东财可能不给）")
        return 0
    from app.services.limit_up_detail_service import sync_limit_up_details
    for i, d in enumerate(miss):
        if i:
            time.sleep(2)
        try:
            lu, bb, warns = sync_limit_up_details(db, date.fromisoformat(d))
            print(f"  {d}：涨停 {lu} 只，炸板 {bb} 只" + (f"（{'；'.join(warns)}）" if warns else ""))
        except Exception as e:  # noqa: BLE001
            db.rollback()
            print(f"  {d}：失败 {type(e).__name__}: {str(e)[:100]}")
    return 0


def fix_market_effect(db, a) -> int:
    miss = svc.run_check(db, "market_effect").get("missing_dates") or []
    if not miss:
        print("市场效应没有缺口")
        return 0
    print(f"缺 {len(miss)} 个交易日：{_dates(miss)}")
    if not a.apply:
        print("试跑（不写库）：将用库里已有的快照重算（不向外部请求；已是最新版本的行跳过）")
        return 0
    from scripts.backfill_market_effects import run as backfill_effects
    backfill_effects(force=False)
    return 0


def fix_leader_cycle(db, a) -> int:
    r = svc.run_check(db, "leader_cycle")
    miss = r.get("missing_dates") or []
    print(r["summary"])
    if (r.get("fix") or {}).get("kind") != "server" or not miss:
        print("没有能在这里补的缺口（今天那行归日更写）")
        return 0
    print(r["fix"]["note"])
    days = _span(db, miss[0], extra=0)
    if not a.apply:
        print(f"试跑（不写库）：将用库里 K 线重建最近 {days} 个交易日里缺的那些天（已有行不动）")
        return 0
    import scripts.backfill_leader_cycle_snapshots as blc
    argv, sys.argv = sys.argv, ["backfill_leader_cycle_snapshots", "--days", str(days)]
    try:
        blc.main()
    finally:
        sys.argv = argv
    return 0


def fix_sector_index(db, a) -> int:
    """
    板块指数的「补」有两条路：

      · **默认：直接从 push2his 回填**。2026-10-13 实测服务器又能直连了
        （2026-09-06 那条「出口被拒」已经过期），不必再走本机浏览器导出。
        **缺口名单直接取体检算好的那一份**——「哪天算缺」只有体检一个定义，
        不在这里重算第二套。
      · `--file 文件名`：导入收件箱里本机导出的文件。push2his 再被拒时的兜底，
        流程一行没动。
    """
    if not a.file:
        return _backfill_sector_index(db, a)
    path = svc.INBOX_DIR / a.file
    if not _FILE_RE.match(a.file) or not path.is_file():
        print(f"收件箱里没有 {a.file}")
        return 2
    from scripts.import_sector_klines import import_file, summarize_import
    now = datetime.now(svc.SH)
    r = import_file(db, str(path), dry_run=not a.apply, now=now)
    print(summarize_import(r))
    if not a.apply:
        print("试跑（不写库）。数字没问题就确认导入——已有的值一律不覆盖，只补空字段")
        return 0
    if r["added"] == 0 and r["filled"] == 0 and not r["no_data"]:
        print("⚠️ 一行都没写——文件里的数据库里都已经有了，或者文件是空的")
    if r["unsettled"] and not (r["added"] or r["filled"] or r["no_data"]):
        print("文件保留在收件箱，请核对行情日期和取数时间。")
        return 0
    if r["added"] or r["filled"]:
        _refresh_sector_quotes(db, market_now=now)
    done = svc.INBOX_DIR / "done"
    done.mkdir(exist_ok=True)
    shutil.move(str(path), str(done / a.file))
    print(f"文件已挪到 {done}")
    return 0


def _backfill_sector_index(db, a) -> int:
    """从 push2his 补板块指数：缺多少天补多少天，已有的行一律不动。"""
    r = svc.run_check(db, "sector_index")
    items = r.get("items") or []
    today = r.get("today_missing_codes") or []
    if not items and not today:
        print(r.get("summary") or "板块指数没有缺口")
        if a.apply:
            _refresh_sector_quotes(db)
        return 0
    short = [it for it in items if it.get("reason") == "历史不足"]
    holes = [it for it in items if it.get("reason") != "历史不足"]
    print(f"要补 {len(items)} 个板块：{len(short)} 个历史不足、{len(holes)} 个窗口里有洞")
    for it in items[:10]:
        gap = f"，缺 {_dates(it['holes'])}" if it.get("holes") else ""
        print(f"  {it['code']} {it['name']}：{it['bars']} 根{gap}")
    if len(items) > 10:
        print(f"  …… 其余 {len(items) - 10} 个")
    if today:
        print(f"今天的点位还缺 {len(today)} 个板块（回填只在收盘后写今天那根）")
    if not a.apply:
        print("试跑（不写库）：将逐个板块向 push2his 拉日线，只插缺的日期，已有行不覆盖。"
              "被限流会自动退避并写冷却；一次补不完的下次重跑（可重入）。")
        print(f"收件箱导入仍然可用（push2his 再被拒时的兜底）：--file 文件名")
        return 0
    from app.services.sector_index_service import backfill_sector_index
    # dict.fromkeys 去重且保序：有洞的板块多半今天也缺，同一个板块不用打两次
    codes = list(dict.fromkeys([it["code"] for it in items] + today))
    res = backfill_sector_index(db, codes, only_short=False, max_requests=a.max_requests)
    if res.get("cooling_down"):
        return 2
    print(f"补齐 {res['filled']} 个板块，写入 {res['bars']} 行；"
          f"实发请求 {res['requests']} 次，等待 {res['slept'] / 60:.1f} 分钟")
    if res["no_data"]:
        # 不是失败：这些板块东财本来就没有指数日线。它们下面股票的 RS_sector
        # 会一直是 None，如实标注，不拿别的板块顶替
        print(f"无指数日线 {len(res['no_data'])} 个（非失败）：{'、'.join(res['no_data'][:12])}"
              + ("…" if len(res["no_data"]) > 12 else ""))
    if res["failed"]:
        print(f"被拦 {len(res['failed'])} 个：{'、'.join(res['failed'][:12])}"
              + ("…" if len(res["failed"]) > 12 else ""))
    if res.get("aborted"):
        print("本次没跑完（请求上限或被限流）——**再跑一次**接着补，已补的不会重复打")
    _refresh_sector_quotes(db)
    return 0


def _refresh_sector_quotes(db, *, market_now=None) -> None:
    """clist 被掐那天，板块涨跌幅还停在旧值。点位补齐了就用它刷新（不发 K 线请求）。"""
    from app.services.sector_index_service import refresh_watched_sector_quotes
    n = (refresh_watched_sector_quotes(db) if market_now is None
         else refresh_watched_sector_quotes(db, market_now=market_now))
    print("尚未收盘，板块涨跌幅不刷新" if n is None
          else f"已用板块指数刷新 {n} 个关注板块的涨跌幅和成交额（换手率、市值不在内）")


def fix_suspension_rows(db, a) -> int:
    from app.services.suspension_service import convert_zero_volume_rows
    r = convert_zero_volume_rows(db, apply=a.apply)
    if not r["rows"]:
        print("没有零成交的假行")
        return 0
    verb = "已转成停牌记录并删除" if r["applied"] else "将转成停牌记录并删除（试跑，没写库）"
    print(f"{verb}：{r['rows']:,} 行，涉及 {r['stocks']:,} 只票")
    for code, e in sorted(r["per_stock"].items(), key=lambda kv: -len(kv[1]["dates"]))[:20]:
        print(f"  {code} {e['name'] or ''}：{'、'.join(d.strftime('%m-%d') for d in e['dates'])}")
    if r["applied"]:
        print(f"停牌记录新增 {r['recorded']:,} 条；删掉快照 {r['deleted']:,} 行、"
              f"同日龙头周期快照 {r['cycle_rows_deleted']:,} 行")
        print("连板、龙头周期要等下一次日更才按新口径重算；想现在就看到，在顶栏「数据更新」里重跑一次今天的日更")
    return 0


FIXERS = {
    "archive": fix_archive,
    "stock_snapshots": fix_stock_snapshots,
    "suspension_rows": fix_suspension_rows,
    "index_daily": fix_index_daily,
    "market_breadth": fix_market_breadth,
    "limit_up_details": fix_limit_up_details,
    "market_effect": fix_market_effect,
    "leader_cycle": fix_leader_cycle,
    "sector_index": fix_sector_index,
}


# ── 子命令 ───────────────────────────────────────────────────────────────────

def cmd_run(a) -> int:
    try:
        with (nullcontext() if a.no_lock else update_lock(hold=False)):
            db = SessionLocal()
            try:
                rep = svc.run_audit(db, only=set(a.check) if a.check else None)
            finally:
                db.close()
    except Busy:
        print("日更或补数任务正在跑，这次先不查（写到一半的数据会被当成缺口）")
        return EXIT_BUSY
    if a.save:
        rep = svc.save_report(rep, merge=bool(a.check))
    print_report(rep, quiet=a.quiet)
    return 0


def cmd_fix(a) -> int:
    fixer = FIXERS.get(a.check)
    if fixer is None:
        print(f"「{a.check}」没有一键补法。能一键补的：{'、'.join(FIXERS)}")
        return 2
    recheck = RECHECK.get(a.check, {a.check})
    try:
        # 试跑也探锁：日更写到一半时列出来的「将补什么」是错的
        with (nullcontext() if a.no_lock else update_lock(hold=a.apply)):
            db = SessionLocal()
            try:
                code = fixer(db, a)
                if code or not a.apply:
                    return code
                print("\n—— 复查 ——")
                rep = svc.save_report(svc.run_audit(db, only=recheck), merge=True)
                print_checks([c for c in rep["checks"] if c["id"] in recheck])
            finally:
                db.close()
    except Busy:
        print("日更或别的补数任务正在跑，这次什么都没动。等它跑完再来")
        return EXIT_BUSY
    return 0


def cmd_export(a) -> int:
    rep = svc.load_report()
    if rep is None:
        db = SessionLocal()
        try:
            rep = svc.run_audit(db, only={"sector_index"})
        finally:
            db.close()
    codes = svc.sector_export_codes(rep)
    if a.codes:
        print(",".join(codes))
        return 0
    js = svc.render_export_script(codes)
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(js)
        print(f"{len(codes)} 个板块 → {a.out}", file=sys.stderr)
    else:
        sys.stdout.write(js)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="检测（只读）")
    r.add_argument("--check", action="append", choices=svc.CHECK_IDS,
                   help="只查这一项（可重复）；配 --save 时合并进现有报告")
    r.add_argument("--save", action="store_true", help="写 logs/data_audit/latest.json")
    r.add_argument("--no-lock", action="store_true", help="不探日更锁（只给正持着锁的日更自己调用）")
    r.add_argument("--quiet", action="store_true", help="只打印要处理的项")
    f = sub.add_parser("fix", help="补数：默认试跑，--apply 才写库")
    f.add_argument("check")
    f.add_argument("--apply", action="store_true")
    f.add_argument("--file", help="sector_index 专用：收件箱里的文件名")
    f.add_argument("--no-lock", action="store_true", help="不拿日更锁（只给正持着锁的日更自己调用）")
    f.add_argument("--max-requests", type=int, default=80,
                   help="sector_index 专用：这次最多打多少次 push2his")
    e = sub.add_parser("export-script", help="生成板块指数导出脚本")
    e.add_argument("--out")
    e.add_argument("--codes", action="store_true",
                   help="只打印缺数据的板块码（逗号分隔），给 export_sector_klines.py --codes 用")
    a = ap.parse_args()
    return {"run": cmd_run, "fix": cmd_fix, "export-script": cmd_export}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
