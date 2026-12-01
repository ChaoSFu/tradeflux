"""
TradeFlux 内置调度器
- 与 FastAPI 应用同生同死（lifespan 管理）
- 服务重启自动 kill 旧调度器、启动新调度器
- 与 UI 手动触发共享文件锁，互斥执行
- 失败后 10 分钟内重试，最多 3 次
"""
import fcntl
import logging
import os
import sys
import time
from datetime import date, datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.date import DateTrigger

logger = logging.getLogger(__name__)

LOCK_FILE = "/tmp/tradeflux_daily_update.lock"
MAX_RETRIES = 3
RETRY_INTERVAL = 600  # 10 分钟


def _log(log_path: str, tag: str, msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = f"[{ts}] [{tag}] {msg}"
    with open(log_path, "a") as f:
        f.write(line + "\n")
    logger.info(line)


def _do_update(log_path: str, today: date) -> dict:
    """
    执行一次完整的更新流程。返回 daily_update 的汇总 dict。

    板块列表只在日更子进程末尾拉一次（2026-11-29）：原来子进程拉完，这里接着在网站进程里再跑一遍
    板块行情同步（meta_only），一趟日更拉两次、一天四次；11-25 起 15:30 那两次每天都拿不到。
    """
    backend_dir = os.path.dirname(os.path.dirname(__file__))
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)

    from app.routers.admin import record_job_duration  # type: ignore
    from app.services.daily_update_runner import run_daily_update_subprocess  # type: ignore

    t0 = datetime.now().isoformat(timespec="seconds")
    # **子进程跑。** 跟 UI 手动触发同一条路径——在 API 进程里 import 执行会把
    # ~700MB 的峰值永久留在常驻服务的堆里，这台 1.87G 的机器扛不住（见
    # services/daily_update_runner.py 里的现场数据）
    result = run_daily_update_subprocess(
        today, on_line=lambda ln: _log(log_path, "SCHED", ln)) or {}
    t1 = datetime.now().isoformat(timespec="seconds")
    record_job_duration("daily_update", t0, t1)
    _log(log_path, "SCHED", "✅ 每日数据更新完成（含板块行情同步）")

    # 数据体检：日更和板块同步刚跑完，趁热查一遍各表的缺口（只读、子进程）。只能当天
    # 补的数据（监管快照、成交额前列……）过了今天就补不回来，所以要紧跟在日更后面查。
    # 父进程这时正拿着日更的锁，所以传 --no-lock；体检失败只记日志，不影响日更结果
    try:
        from app.services.data_audit_service import run_audit_subprocess  # type: ignore
        code = run_audit_subprocess(["run", "--save", "--no-lock", "--quiet"],
                                    on_line=lambda ln: _log(log_path, "AUDIT", ln))
        _log(log_path, "SCHED", "✅ 数据体检完成" if code == 0
             else f"⚠️ 数据体检退出码 {code}（不影响日更）")
    except Exception as exc:  # noqa: BLE001
        _log(log_path, "SCHED", f"⚠️ 数据体检失败（不影响日更）: {exc}")
    _catch_up_sector_index(log_path, result)
    _sync_large_cap(log_path)
    return result


def _sync_large_cap(log_path: str, now=None, wait: bool = False) -> None:
    """
    大市值概览的全市场收盘快照。独立一步：失败只记日志，不影响日更结果，也不亮「数据降级」
    ——页面自己会标「数据过期」。

    **另起线程跑，不拖着日更**：翻 58 页 + 补分类要 2~6 分钟，同步跑的话日更那把锁要多拿
    这么久，手动更新也得一直排队。它有自己的锁（/tmp/tradeflux_large_cap.lock），用不着日更的。

    只在收盘后跑：盘前那次拿到的是集合竞价价格，不是收盘市值。
    """
    import threading
    from app.services.eastmoney_fetcher import SH_TZ
    if (now or datetime.now(SH_TZ)).hour < 15:
        return
    t = threading.Thread(target=_run_large_cap_sync, args=(log_path, ("--apply",)),
                         daemon=True, name="large-cap-sync")
    t.start()
    if wait:
        t.join()


def _run_large_cap_sync(log_path: str, args) -> None:
    from app.services.daily_update_runner import run_script_subprocess
    try:
        code = run_script_subprocess(["-m", "scripts.large_cap_sync", *args],
                                     on_line=lambda ln: _log(log_path, "LARGECAP", ln))
        _log(log_path, "SCHED", "✅ 大市值快照完成" if code == 0
             else f"⚠️ 大市值快照没写入（退出码 {code}，不影响日更，稍后定时重试）")
    except Exception as exc:  # noqa: BLE001
        _log(log_path, "SCHED", f"⚠️ 大市值快照失败（不影响日更）: {exc}")


def _run_large_cap_retry() -> None:
    """
    东财 clist 经常被掐（2026-10 板块同步 15 天里 12 天），盘后那一次没拿到就靠这几次补。
    收盘数据到第二天开盘前都不会变，所以晚上和次日 08:45 再试都拿得到同一份。
    已经有东财完整快照就什么都不做（--if-missing）。
    """
    backend_dir = os.path.dirname(os.path.dirname(__file__))
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    log_dir = os.path.join(backend_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"large_cap_{date.today().isoformat()}.log")
    _run_large_cap_sync(log_path, ("--apply", "--if-missing"))


def _catch_up_sector_index(log_path: str, result: dict, now=None) -> None:
    """
    收盘后走 push2his 把板块指数补齐（今天那根 + 窗口里的洞）。

    板块同步靠东财 clist，2026-10-12 ~ 10-30 的 15 个交易日里有 12 天被掐（空响应 /
    握手超时），当天只写上 0~800 个。而同一天下午 push2his 回填 80 个全部成功，所以
    补救走 push2his，不是重试 clist。两者的点位是同一个数：09-11 收盘后逐字段核对过。

    **补不齐要亮「数据降级」**：原来这种情况日志结尾是 ✅，洞积了两周半才被看见。

    只在收盘后跑：盘前那次要赶在开盘前结束，而且今天那根此时还不存在。父进程正持着
    日更的锁，所以传 --no-lock。失败只记日志，不影响日更结果。
    """
    from app.services.data_audit_service import OK, load_report, run_audit_subprocess
    from app.services.eastmoney_fetcher import SH_TZ
    if (now or datetime.now(SH_TZ)).hour < 15:
        return
    # 302 个关注板块 + 余量。被拦 4 次会主动停手并写冷却，不会硬打
    try:
        code = run_audit_subprocess(
            ["fix", "sector_index", "--apply", "--no-lock", "--max-requests", "320"],
            on_line=lambda ln: _log(log_path, "AUDIT", ln))
        chk = next((c for c in (load_report() or {}).get("checks", [])
                    if c.get("id") == "sector_index"), None)
        if code == 0 and (chk is None or chk.get("status") == OK):
            _log(log_path, "SCHED", "✅ 板块指数已补齐")
            return
        detail = (chk or {}).get("summary") or f"退出码 {code}"
    except Exception as exc:  # noqa: BLE001
        detail = str(exc)
    _log(log_path, "SCHED", f"⚠️ 板块指数没补齐（不影响日更）: {detail}")
    result["degraded"] = True
    result["warnings"] = [*(result.get("warnings") or []), f"板块指数没补齐：{detail}"]


def _run_with_retry(attempt: int = 1) -> None:
    """
    定时任务执行体，支持失败重试。
    attempt：当前是第几次尝试（1=首次，2/3=重试）
    """
    today = date.today()
    backend_dir = os.path.dirname(os.path.dirname(__file__))
    log_dir = os.path.join(backend_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"daily_update_{today.isoformat()}.log")

    tag = "SCHED" if attempt == 1 else f"RETRY{attempt-1}"
    _log(log_path, tag, "=" * 40)
    if attempt == 1:
        _log(log_path, tag, "定时任务触发，尝试获取锁...")
    else:
        _log(log_path, tag, f"第 {attempt-1} 次重试，尝试获取锁...")

    lock_fd = None
    try:
        lock_fd = open(LOCK_FILE, "w")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _log(log_path, tag, "❌ 锁已被占用（UI 手动触发正在运行），本次跳过")
            return

        _log(log_path, tag, f"✅ 获取锁成功，开始执行（第 {attempt}/{MAX_RETRIES} 次）")
        started = datetime.now().isoformat(timespec="seconds")

        result = _do_update(log_path, today)
        degraded = bool(result.get("degraded"))
        warnings = list(result.get("warnings") or [])

        finished = datetime.now().isoformat(timespec="seconds")
        _log(log_path, tag, f"✅ 全部完成（共尝试 {attempt} 次）"
             + (f"，数据降级：{'；'.join(warnings)}" if degraded else ""))

        try:
            from app.routers.admin import _save_last_update  # type: ignore
            _save_last_update("scheduled", "done", started, finished,
                              f"定时更新完成 {today}（第{attempt}次）"
                              + ("（部分数据源降级）" if degraded else ""),
                              degraded=degraded, warnings=warnings)
        except Exception:
            pass

    except Exception as exc:
        finished = datetime.now().isoformat(timespec="seconds")
        _log(log_path, tag, f"❌ 失败: {exc}")
        logger.exception(f"定时更新异常（第{attempt}次）")

        if attempt < MAX_RETRIES:
            _log(log_path, tag,
                 f"⏳ {RETRY_INTERVAL // 60} 分钟后进行第 {attempt} 次重试（最多 {MAX_RETRIES} 次）...")
            # 调度一次性重试任务
            from datetime import timedelta
            retry_time = datetime.now() + timedelta(seconds=RETRY_INTERVAL)
            try:
                # 通过全局 scheduler 注册单次重试任务
                from app.main import _scheduler  # type: ignore
                if _scheduler and _scheduler.running:
                    _scheduler.add_job(
                        _run_with_retry,
                        trigger=DateTrigger(run_date=retry_time),
                        args=[attempt + 1],
                        id=f"daily_update_retry_{attempt}",
                        name=f"每日更新重试#{attempt}",
                        replace_existing=True,
                    )
                    _log(log_path, tag,
                         f"  重试任务已注册，将于 {retry_time.strftime('%H:%M:%S')} 执行")
                else:
                    _log(log_path, tag, "  ⚠️ 调度器不可用，无法注册重试任务")
            except Exception as e:
                _log(log_path, tag, f"  ⚠️ 注册重试任务失败: {e}")
        else:
            _log(log_path, tag, f"❌ 已达最大重试次数（{MAX_RETRIES}），今日更新放弃")
            try:
                from app.routers.admin import _save_last_update  # type: ignore
                _save_last_update("scheduled", "error", None, finished,
                                  f"定时更新失败（已重试{MAX_RETRIES}次）: {exc}")
            except Exception:
                pass
    finally:
        if lock_fd:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                lock_fd.close()
            except Exception:
                pass
        _log(log_path, tag, "=" * 40)


def _run_daily_update() -> None:
    """调度器入口：首次触发（attempt=1）。"""
    _run_with_retry(attempt=1)


def _web_api_stats() -> None:
    """
    网站进程这一小时的外部接口调用（2026-12-01）：有调用才打，打完清零，进 journal（uvicorn 的 stdout）。
    给人看的几行 + 一行 [api-stats]，scripts/api_health.py 统计时用 `--journal` 读它。
    """
    from app.services import api_call_counter
    st = api_call_counter.take()
    if not st:
        return
    for ln in api_call_counter.lines(prefix="[网站] ", st=st):
        print(ln, flush=True)
    print(api_call_counter.json_line("网站（近 1 小时）", st=st), flush=True)


def _run_weekly_full_board_sync() -> None:
    """
    板块全量同步（周度兜底任务）：核对全部跟踪股票的板块归属（个股→板块
    F10），捕获"每日数据更新/板块行情同步"这两个快路径没覆盖到的变化——
    daily_update 里的板块关联同步只处理当日涨跌停股票，board 元数据同步
    （meta_only=True）跳过个股关联，都不会发现"某只股票板块归属变了"这种
    情况。全量同步成本较高（要过一遍全部跟踪股票），不适合每天跑，放在
    周六（休市、不抢每日更新的锁）跑一次，专门保证数据完整性。
    跟每日更新共享同一把锁，避免并发写库冲突；失败不做多次重试——反正
    下周还会再跑，是兜底任务不是关键路径，没必要像 daily_update 那样重试。
    """
    backend_dir = os.path.dirname(os.path.dirname(__file__))
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    log_dir = os.path.join(backend_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"sync_boards_full_{date.today().isoformat()}.log")

    lock_fd = None
    try:
        lock_fd = open(LOCK_FILE, "w")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            _log(log_path, "SCHED", "❌ 锁已被占用（其他更新任务正在运行），本次跳过，下周再试")
            return

        _log(log_path, "SCHED", "板块全量同步（周度兜底）开始...")
        from app.routers.admin import record_job_duration  # type: ignore
        from app.services.daily_update_runner import run_script_subprocess  # type: ignore
        t0 = datetime.now().isoformat(timespec="seconds")
        # 子进程跑、逐行进日志（2026-11-30）：原来在网站进程里跑，输出只进 journal，日志文件里只有开始 / 结束两行
        code = run_script_subprocess(["-m", "scripts.sync_boards"],
                                     on_line=lambda ln: _log(log_path, "BOARDS", ln))
        t1 = datetime.now().isoformat(timespec="seconds")
        if code != 0:
            _log(log_path, "SCHED", f"❌ 板块全量同步失败（退出码 {code}）")
            return
        record_job_duration("board_full", t0, t1)
        _log(log_path, "SCHED", "✅ 板块全量同步（周度兜底）完成")
    except Exception as exc:
        _log(log_path, "SCHED", f"❌ 板块全量同步失败: {exc}")
        logger.exception("板块全量同步（周度兜底）异常")
    finally:
        if lock_fd:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                lock_fd.close()
            except Exception:
                pass


def _run_weekly_data_audit() -> None:
    """
    周六 11:00 再体检一次（在 10:00 板块全量同步之后）。每次日更后本来就会体检；这一次
    兜的是「周中哪天日更整个没跑、体检也就没触发」。检测只读，自己在子进程里探锁，
    日更 / 补数正在跑就跳过（退出码 3）。
    """
    backend_dir = os.path.dirname(os.path.dirname(__file__))
    if backend_dir not in sys.path:
        sys.path.insert(0, backend_dir)
    log_dir = os.path.join(backend_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"data_audit_{date.today().isoformat()}.log")
    try:
        from app.services.data_audit_service import run_audit_subprocess  # type: ignore
        code = run_audit_subprocess(["run", "--save"], on_line=lambda ln: _log(log_path, "AUDIT", ln))
        _log(log_path, "SCHED", "✅ 数据体检（周度）完成" if code == 0
             else f"⚠️ 数据体检（周度）退出码 {code}")
    except Exception as exc:  # noqa: BLE001
        _log(log_path, "SCHED", f"❌ 数据体检（周度）失败: {exc}")
        logger.exception("数据体检（周度）异常")


def create_scheduler() -> BackgroundScheduler:
    """
    创建并配置后台调度器。四个定时任务：
    - 盘后 15:30 触发每日数据更新
    - 盘前 09:26 触发每日数据更新（集合竞价 9:25 之后、开盘 9:30 之前）
    - 周六 10:00 触发板块全量同步（周度兜底，见 BACKEND.md §0.3）
    - 周六 11:00 数据体检（周度兜底；平时每次日更跑完都会接着体检一次）
    - 工作日 16:40 / 18:40 / 21:40 / 08:45 大市值快照重试（已有就秒退，自己一把锁）
    前三者共享同一把文件锁互斥；max_instances=1；每日更新失败后 10 分钟自动重试
    最多 3 次，周度兜底失败不重试（下周还会再跑，非关键路径）。

    **四个都是准点起跑，这里没有随机窗口。** 两个日更原来各挂着 `jitter=3600` /
    `jitter=60`，注释也写着「±1h 内随机」「9:26:00~9:28:00 随机」——**那两个参数
    从来没生效过**：APScheduler 3.x 的 jitter 是**触发器**的参数，而这里
    `add_job(trigger=CronTrigger(...), jitter=...)` 传的是构造好的实例，
    `_create_trigger` 见到实例就原样返回、多出来的 kwargs 静默丢掉
    （apscheduler/schedulers/base.py:1120）。2026-09-16 实测 `trigger.jitter` 是
    None，同一触发器采样 50 次落点全是同一秒。所以删掉那两行、注释按真实行为写。
    真要随机窗口得写成 `CronTrigger(..., jitter=N)`，那是行为变更，得单独定。
    """
    scheduler = BackgroundScheduler(timezone="Asia/Shanghai")
    # 盘后更新（收盘后最终数据）
    scheduler.add_job(
        _run_daily_update,
        trigger=CronTrigger(
            day_of_week="mon-fri",
            hour=15,
            minute=30,
            timezone="Asia/Shanghai",
        ),
        max_instances=1,    # 同一任务只允许一个实例运行
        id="daily_update",
        name="每日数据更新",
        replace_existing=True,
        misfire_grace_time=7200,  # 错过触发时间 2 小时内仍可补跑
    )
    # 盘前更新（集合竞价 9:25 之后、开盘 9:30 之前）
    #
    # 2026-09-16 从 09:27 提前到 09:26：要的是开盘前就拿到准确数字，而日更本身要跑
    # 一分半左右（09-16 那次 1 分 26 秒），09:27 起跑等于 09:28:26 才出数，离开盘只
    # 剩一分半。09:26 起跑留出约两分半。
    # **不再往前挪**：9:25 竞价刚撮完，那一秒的行情不一定已经发出来。
    scheduler.add_job(
        _run_daily_update,
        trigger=CronTrigger(
            day_of_week="mon-fri",
            hour=9,
            minute=26,
            timezone="Asia/Shanghai",
        ),
        max_instances=1,
        id="daily_update_preopen",
        name="盘前数据更新",
        replace_existing=True,
        misfire_grace_time=1800,  # 错过 30 分钟内补跑（避免太晚跑进盘中）
    )
    # 板块全量同步（周度兜底）：休市日跑，不抢工作日每日更新的锁
    scheduler.add_job(
        _run_weekly_full_board_sync,
        trigger=CronTrigger(
            day_of_week="sat",
            hour=10,
            minute=0,
            timezone="Asia/Shanghai",
        ),
        max_instances=1,
        id="weekly_full_board_sync",
        name="板块全量同步（周度兜底）",
        replace_existing=True,
        misfire_grace_time=3600 * 6,  # 错过 6 小时内仍可补跑（非关键路径，宽松些）
    )
    # 网站进程的外部接口调用汇总（2026-12-01）：每小时整点打一次
    scheduler.add_job(
        _web_api_stats,
        trigger=CronTrigger(minute=0, timezone="Asia/Shanghai"),
        max_instances=1,
        id="web_api_stats",
        name="网站进程外部接口调用汇总（每小时）",
        replace_existing=True,
        misfire_grace_time=600,
    )
    # 数据体检（周度兜底）：只读，平时每次日更之后已经体检过
    scheduler.add_job(
        _run_weekly_data_audit,
        trigger=CronTrigger(
            day_of_week="sat",
            hour=11,
            minute=0,
            timezone="Asia/Shanghai",
        ),
        max_instances=1,
        id="weekly_data_audit",
        name="数据体检（周度）",
        replace_existing=True,
        misfire_grace_time=3600 * 6,
    )
    # 大市值快照重试：盘后日更里那一次没拿全时补（已有就秒退）。不拿日更的锁，有自己的锁
    # 2026-11-25：从 4 次减到 2 次。当天已经写成就什么都不做（--if-missing）；没写成才问选股 prompt
    # （约 6 次请求），不再翻东财全市场（58 页那条把生产 IP 翻进了限流）
    for hh, mm in ((16, 40), (21, 40)):
        scheduler.add_job(
            _run_large_cap_retry,
            trigger=CronTrigger(day_of_week="mon-fri", hour=hh, minute=mm, timezone="Asia/Shanghai"),
            max_instances=1,
            id=f"large_cap_retry_{hh:02d}{mm:02d}",
            name=f"大市值快照重试 {hh:02d}:{mm:02d}",
            replace_existing=True,
            misfire_grace_time=1800,
        )
    return scheduler
