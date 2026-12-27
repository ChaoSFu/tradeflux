"""
Admin endpoints — manual triggers for background data jobs + sector visibility management.
"""
import sys
import os
import json
import fcntl
import threading
from datetime import date, datetime
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from pydantic import BaseModel

from app.database import get_db
from app.models.sector import Sector
from app.auth import require_auth

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/source-limits")
def get_source_limits():
    """供更新菜单和体检页显示选股保护状态。不向东财发请求。"""
    from app.services.prompt_api import rate_limit_status

    try:
        return rate_limit_status()
    except (OSError, ValueError, OverflowError):
        raise HTTPException(status_code=503, detail="暂时无法读取选股限流状态") from None


# ── 选股 API prompt 配置（强势池 / 涨跌停池）──────────────────────────────────
class PoolPromptUpdate(BaseModel):
    strong_pool_keyword: Optional[str] = None  # None=不改；空字符串=恢复默认
    limit_move_keyword: Optional[str] = None
    turnover_pool_keyword: Optional[str] = None
    popularity_pool_keyword: Optional[str] = None


@router.get("/pool-prompts")
def get_pool_prompts(db: Session = Depends(get_db)):
    from app.services.pool_config_service import get_pool_keywords
    return get_pool_keywords(db)


@router.put("/pool-prompts")
def update_pool_prompts(payload: PoolPromptUpdate, db: Session = Depends(get_db),
                        _: str = Depends(require_auth)):
    from app.services.pool_config_service import (
        set_pool_keyword, get_pool_keywords, KEY_STRONG, KEY_LIMIT, KEY_TURNOVER, KEY_POPULARITY,
        normalize_popularity_prompt, POPULARITY_DEFAULT,
    )
    popularity = None
    if payload.popularity_pool_keyword is not None:
        try:
            popularity = normalize_popularity_prompt(payload.popularity_pool_keyword)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
    if payload.strong_pool_keyword is not None:
        set_pool_keyword(db, KEY_STRONG, payload.strong_pool_keyword)
    if payload.limit_move_keyword is not None:
        set_pool_keyword(db, KEY_LIMIT, payload.limit_move_keyword)
    if payload.turnover_pool_keyword is not None:
        set_pool_keyword(db, KEY_TURNOVER, payload.turnover_pool_keyword)
    if popularity is not None:
        set_pool_keyword(db, KEY_POPULARITY, None if popularity == POPULARITY_DEFAULT else popularity)
    return get_pool_keywords(db)

# ── 进程级互斥锁文件（与 cron 任务共享，防止并发执行）─────────────────────────
DAILY_UPDATE_LOCK_FILE = "/tmp/tradeflux_daily_update.lock"

# ── 最后一次更新结果持久化文件（服务重启后仍可读）──────────────────────────────
def _get_last_update_path() -> str:
    backend_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    return os.path.join(backend_dir, "logs", "last_update_status.json")

def _save_last_update(
    source: str, status: str, started_at: str | None, finished_at: str | None, message: str,
    degraded: bool = False, warnings: list[str] | None = None,
) -> None:
    try:
        path = _get_last_update_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            json.dump({
                "source": source,          # "manual" | "scheduled"
                "status": status,          # "done" | "error"
                "started_at": started_at,
                "finished_at": finished_at,
                "message": message,
                "degraded": degraded,      # True=有数据源API降级，数据可能不完整/过时
                "warnings": warnings or [],
            }, f, ensure_ascii=False)
    except Exception:
        pass

def _load_last_update() -> dict | None:
    try:
        path = _get_last_update_path()
        if not os.path.exists(path):
            return None
        with open(path) as f:
            return json.load(f)
    except Exception:
        return None


# ── 任务耗时历史（最近10次滚动平均，供前端"约 XX秒"参考展示）───────────────────
# 手动触发（UI）和定时触发（scheduler.py）共用同一份历史文件，任务实际耗时
# 跟触发方式无关，混在一起求均值才是真实参考值。
_JOB_DURATIONS_LEN = 10

def _get_job_durations_path() -> str:
    backend_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    return os.path.join(backend_dir, "logs", "job_durations.json")

def record_job_duration(job_key: str, started_at: str, finished_at: str) -> None:
    """job_key: 'daily_update' | 'board_meta' | 'board_full'。started/finished 为 isoformat 字符串。"""
    try:
        seconds = (datetime.fromisoformat(finished_at) - datetime.fromisoformat(started_at)).total_seconds()
        if seconds <= 0:
            return
        path = _get_job_durations_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        data: dict = {}
        if os.path.exists(path):
            try:
                with open(path) as f:
                    data = json.load(f)
            except Exception:
                data = {}
        history = data.get(job_key, [])
        history.append(round(seconds, 1))
        data[job_key] = history[-_JOB_DURATIONS_LEN:]
        with open(path, "w") as f:
            json.dump(data, f, ensure_ascii=False)
    except Exception:
        pass

def get_job_duration_stats() -> dict:
    """返回 {job_key: {'avg_secs': float|None, 'count': int}}，count=0 时前端回退到静态估算文案。"""
    path = _get_job_durations_path()
    data: dict = {}
    if os.path.exists(path):
        try:
            with open(path) as f:
                data = json.load(f)
        except Exception:
            data = {}
    return {
        key: {
            "avg_secs": round(sum(history) / len(history), 1) if history else None,
            "count": len(history),
        }
        for key, history in data.items()
    }


# ── In-memory job state ────────────────────────────────────────────────────────
_lock = threading.Lock()
_job: dict = {
    "status": "idle",       # idle | running | done | error
    "started_at": None,
    "finished_at": None,
    "message": "",
    "log_lines": [],        # last N lines of stdout captured
    "degraded": False,      # True=有数据源API降级，数据可能不完整/过时
    "warnings": [],
}

_boards_lock = threading.Lock()
_boards_job: dict = {
    "status": "idle",
    "started_at": None,
    "finished_at": None,
    "message": "",
    "log_lines": [],
    "mode": None,   # "meta" | "full"，区分板块行情同步和板块全量同步
}

_MAX_LOG = 200  # Boards sync is long; keep more lines


def _write_log_file(target_date: date, message: str) -> None:
    """向当日 daily_update 日志文件追加一条记录。"""
    try:
        backend_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        log_dir = os.path.join(backend_dir, "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"daily_update_{target_date.isoformat()}.log")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a") as f:
            f.write(f"\n[{ts}] [UI] {message}\n")
    except Exception:
        pass


def _append_log_line(target_date: date, line: str) -> None:
    """
    手动日更的每一行输出写进当日日志文件（2026-12-01）：带时间、前缀 [UI]，跟定时日更的 [SCHED] 一个格式。
    原来只进页面上的滚动窗口，`[fetcher] … 失败` 这类报错行在文件里找不到，统计接口失败时手动那几趟是空白。
    """
    try:
        backend_dir = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
        log_path = os.path.join(backend_dir, "logs", f"daily_update_{target_date.isoformat()}.log")
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[{ts}] [UI] {line}\n")
    except Exception:  # noqa: BLE001 —— 写日志失败不能拦住更新
        pass


def _sh_now() -> datetime:
    from ..services.eastmoney_fetcher import SH_TZ
    return datetime.now(SH_TZ)


def _chain_large_cap(target_date: date, flush) -> None:
    """
    收盘后的手动更新也接上大市值收盘快照——定时日更那条链（scheduler._do_update）本来就有，
    手动这条一直没接：2026-11-11 15:17 手动更新跑完，大市值概览还停在前一天。

    **同步跑、跑完才报「更新完成」**：顶栏在更新完成时刷新全部页面数据，后台另起线程的话，
    页面刷新那一刻快照还没写，照样是旧的。日更的锁在调用前已经放掉了。
    `--if-missing`：今天已经有完整快照就秒退，重复点更新不会重复取（2026-11-25 起取的是选股 prompt
    「总市值大于 300 亿」约 6 次请求，不再翻东财全市场 58 页）。
    收盘前不跑（拿到的不是收盘市值）。失败只记日志，不影响这次日更的结果。
    """
    if _sh_now().hour < 15:
        return
    from ..services.daily_update_runner import run_script_subprocess
    with _lock:
        _job["message"] = "日更已完成，正在同步大市值收盘快照……"
    _write_log_file(target_date, "收盘后手动更新：接着同步大市值收盘快照（今天已有就跳过）")

    def on_line(ln: str) -> None:
        flush(f"[大市值] {ln}\n")
        _write_log_file(target_date, f"[LARGECAP] {ln}")
    try:
        code = run_script_subprocess(["-m", "scripts.large_cap_sync", "--apply", "--if-missing"], on_line=on_line)
        _write_log_file(target_date, "✅ 大市值快照就绪" if code == 0
                        else f"⚠️ 大市值快照没写入（退出码 {code}，不影响日更，定时任务会重试）")
    except Exception as exc:  # noqa: BLE001
        _write_log_file(target_date, f"⚠️ 大市值快照失败（不影响日更）: {exc}")


def _capture_update(target_date: date, skip_boards: bool, source: str = "manual") -> None:
    """
    起一个线程跑日更，把子进程的 stdout 逐行收进 _job['log_lines']。

    **日更本身跑在子进程里**（services/daily_update_runner.py）——进程内 import
    执行会把 ~700MB 的峰值留在常驻服务的堆里，这台 1.87G 的机器扛不住。
    """
    log: list[str] = []

    def _flush(text: str) -> None:
        for line in text.splitlines():
            if line.strip():
                log.append(line)
        with _lock:
            _job["log_lines"] = log[-60:]

    lock_fd = None
    try:
        # ── 文件锁：与 cron 任务互斥，防止并发执行 ──────────────────────────
        lock_fd = open(DAILY_UPDATE_LOCK_FILE, "w")
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            msg = "另一个更新任务正在运行（定时任务或手动触发），请稍后再试"
            _write_log_file(target_date, f"❌ 获取锁失败：{msg}")
            with _lock:
                _job["status"] = "error"
                _job["finished_at"] = datetime.now().isoformat(timespec="seconds")
                _job["message"] = msg
            return

        _write_log_file(target_date, "✅ UI 手动触发，获取锁成功，开始执行")

        # ── **子进程跑，不在 API 进程里 import 执行** ────────────────────
        # 2026-09-07 现场：手动触发期间 RSS 700~870MB，而那几个采样窗口里唯一的
        # 请求是几十字节的 /api/admin/update/status 轮询。这台机器只有 1.87G，
        # 峰值一上来就换页，整站超时。详见 services/daily_update_runner.py
        #
        # 顺带一个好处：以前 redirect_stdout 要等跑完才 flush 一次，现在是逐行
        # 回调，UI 能看到实时进度
        from ..services.daily_update_runner import run_daily_update_subprocess
        def _on_line(ln: str) -> None:
            _flush(ln + "\n")
            _append_log_line(target_date, ln)

        result = run_daily_update_subprocess(target_date, skip_boards=skip_boards, on_line=_on_line)

        degraded = bool(result and result.get("degraded"))
        warnings = list((result or {}).get("warnings") or [])
        # 先放掉日更的锁再接大市值同步：它有自己的锁，不该拦着 15:30 的定时日更
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        lock_fd.close()
        lock_fd = None
        _chain_large_cap(target_date, _flush)
        finished = datetime.now().isoformat(timespec="seconds")
        _write_log_file(target_date, f"✅ {source} 触发完成"
                        + (f"（数据降级：{'；'.join(warnings)}）" if degraded else ""))
        message = f"更新完成 {target_date}" + ("（部分数据源降级，详见告警）" if degraded else "")
        _save_last_update(source, "done", _job.get("started_at"), finished, message,
                          degraded=degraded, warnings=warnings)
        if _job.get("started_at"):
            record_job_duration("daily_update", _job["started_at"], finished)
        with _lock:
            _job["status"] = "done"
            _job["finished_at"] = finished
            _job["message"] = message
            _job["degraded"] = degraded
            _job["warnings"] = warnings

    except Exception as exc:  # noqa: BLE001
        # 日志已经逐行进过 _flush 了，这里不用再补——失败前跑到哪一步，
        # log_lines 里就有到哪一步
        finished = datetime.now().isoformat(timespec="seconds")
        _write_log_file(target_date, f"❌ {source} 触发失败: {exc}")
        _save_last_update(source, "error", _job.get("started_at"), finished, str(exc))
        with _lock:
            _job["status"] = "error"
            _job["finished_at"] = finished
            _job["message"] = str(exc)
            _job["degraded"] = False
            _job["warnings"] = []
    finally:
        if lock_fd:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            lock_fd.close()


def _capture_sync_boards(meta_only: bool = False) -> None:
    """
    子进程跑板块同步，**逐行**把输出推到 _boards_job（2026-11-30 改）。

    原来在网站进程里 redirect_stdout 到一个缓冲区、跑完才一次性倒出来：全量同步要好几分钟，页面上一直是
    「等待输出…」，看不出卡在哪；而且那几分钟里网站进程别的 print 也被吞进这个缓冲区。改成跟日更一样
    的子进程 + 行回调。日志文件由脚本自己写（scripts/sync_boards.py 命令行入口，logs/sync_boards_日期.log）。
    """
    from ..services.daily_update_runner import run_script_subprocess

    log: list[str] = []

    def _on_line(line: str) -> None:
        log.append(line)
        with _boards_lock:
            _boards_job["log_lines"] = log[-_MAX_LOG:]

    try:
        code = run_script_subprocess(["-m", "scripts.sync_boards", *(["--meta-only"] if meta_only else [])],
                                     on_line=_on_line)
        finished = datetime.now().isoformat(timespec="seconds")
        with _boards_lock:
            if code == 0:
                _boards_job["status"] = "done"
                _boards_job["message"] = "板块元数据更新完成" if meta_only else "板块全量同步完成"
            else:
                _boards_job["status"] = "error"
                _boards_job["message"] = f"板块同步失败（退出码 {code}），详见日志"
            _boards_job["finished_at"] = finished
            started = _boards_job.get("started_at")
        if code == 0 and started:
            record_job_duration("board_meta" if meta_only else "board_full", started, finished)
    except Exception as exc:  # noqa: BLE001
        with _boards_lock:
            _boards_job["status"] = "error"
            _boards_job["finished_at"] = datetime.now().isoformat(timespec="seconds")
            _boards_job["message"] = str(exc)


# ── Endpoints ─────────────────────────────────────────────────────────────────

@router.post("/update")
def trigger_update(skip_boards: bool = True, _: str = Depends(require_auth)):
    """Start a daily data update in the background."""
    with _lock:
        if _job["status"] == "running":
            return {"ok": False, "message": "已有更新任务在运行中，请稍后"}

        # 互斥检查：板块同步正在运行时不允许启动日更
        # 两者都写 stock_sector_relations，并发会导致 DeadlockDetected
        with _boards_lock:
            if _boards_job["status"] == "running":
                return {
                    "ok": False,
                    "message": "板块同步正在运行中，请等待同步完成后再执行数据更新（避免数据库死锁）",
                }

        _job["status"] = "running"
        _job["started_at"] = datetime.now().isoformat(timespec="seconds")
        _job["finished_at"] = None
        _job["log_lines"] = []
        _job["degraded"] = False
        _job["warnings"] = []

        now = datetime.now()
        h, m = now.hour, now.minute
        in_trading = (9, 25) <= (h, m) <= (15, 0)
        _job["message"] = (
            "⚠️ 当前为交易时段，K 线数据为实时盘中价，收盘后需再次更新以获取最终价格"
            if in_trading else "启动中…"
        )

    t = threading.Thread(
        target=_capture_update,
        args=(date.today(), skip_boards),
        daemon=True,
    )
    t.start()
    return {"ok": True, "message": "数据更新已启动"}


@router.get("/update/status")
def get_update_status():
    """Return current job state."""
    with _lock:
        return dict(_job)


@router.get("/rss-stats")
def get_rss_stats():
    """
    进程内存归因：**哪个接口涨得最多**。

    单行日志只回答"刚才是谁"，这里回答"长期看谁最贵"。2026-09-07 那次整站超时
    排查里，如果早有这张表，第一分钟就能看出 /leader-cycle/effect 是唯一一个百 MB
    量级的接口——那次从外面采样猜了四次才定位。

    只统计单次增量 ≥ 阈值（默认 20MB）的请求。RSS 会被并发请求和后台线程干扰，
    所以这是**线索不是精确归因**；但量级差一个数量级时足够定位。
    """
    from ..rss_probe import stats
    return stats()


@router.get("/job-durations")
def get_job_durations():
    """
    三个数据更新入口最近10次实际运行耗时的滚动平均（手动+定时触发共用同一份
    历史）。count=0 表示还没有历史数据，前端此时应回退到静态估算文案。
    """
    return get_job_duration_stats()


@router.post("/sync-boards")
def trigger_sync_boards(meta_only: bool = False, _: str = Depends(require_auth)):
    """
    启动板块同步。
    meta_only=true：仅更新涨跌幅/换手/市值等频繁变化的元数据（约30s），供每日调用。
    meta_only=false（默认）：全量同步，含成份股数量 + 个股板块关联（约5-8分钟），建议每周一次。
    """
    with _boards_lock:
        if _boards_job["status"] == "running":
            return {"ok": False, "message": "已有板块同步任务在运行中，请稍后"}

        # 互斥检查：日更正在运行时不允许启动板块同步
        with _lock:
            if _job["status"] == "running":
                return {
                    "ok": False,
                    "message": "数据更新正在运行中，请等待更新完成后再执行板块同步（避免数据库死锁）",
                }

        _boards_job["status"] = "running"
        _boards_job["started_at"] = datetime.now().isoformat(timespec="seconds")
        _boards_job["finished_at"] = None
        _boards_job["log_lines"] = []
        _boards_job["mode"] = "meta" if meta_only else "full"
        _boards_job["message"] = (
            "正在更新板块元数据（涨跌幅/换手/市值），约30秒..." if meta_only
            else "正在全量同步板块：元数据 + 成份股数量 + 个股关联，预计 5-8 分钟..."
        )

    t = threading.Thread(target=_capture_sync_boards, args=(meta_only,), daemon=True)
    t.start()
    return {"ok": True, "message": "板块元数据更新已启动" if meta_only else "板块全量同步已启动"}


@router.get("/sync-boards/status")
def get_sync_boards_status():
    """返回板块同步任务当前状态。"""
    with _boards_lock:
        return dict(_boards_job)


@router.get("/update/last")
def get_last_update():
    """返回最后一次更新结果（持久化，服务重启后仍可读）。"""
    data = _load_last_update()
    if not data:
        return {"source": None, "status": None, "started_at": None, "finished_at": None, "message": None}
    return data


@router.get("/scheduler/status")
def get_scheduler_status():
    """返回内置调度器状态及下次执行时间。"""
    try:
        from apscheduler.schedulers.base import STATE_RUNNING
        # 通过 app state 获取 scheduler（lifespan 中绑定）
        from app.main import _scheduler  # type: ignore
        if _scheduler is None:
            return {"running": False, "next_run": None, "message": "调度器未启动"}
        # 盘后 + 盘前两个定时任务，取最早的下次执行时间
        jobs = [j for j in (_scheduler.get_job("daily_update"),
                            _scheduler.get_job("daily_update_preopen")) if j]
        runs = [(j.id, j.next_run_time) for j in jobs if j.next_run_time]
        runs.sort(key=lambda x: x[1])
        soonest = runs[0] if runs else (None, None)
        return {
            "running": _scheduler.state == STATE_RUNNING,
            "next_run": soonest[1].isoformat() if soonest[1] else None,
            "job_id": soonest[0],
            "jobs": [{"id": jid, "next_run": t.isoformat()} for jid, t in runs],
        }
    except Exception as exc:
        return {"running": False, "next_run": None, "message": str(exc)}


# ── Sector visibility management ──────────────────────────────────────────────

class SectorVisibilityItem(BaseModel):
    id: int
    code: str
    name: str
    sector_type: Optional[str]
    is_watched: bool
    stock_count: Optional[int]
    total_market_cap: Optional[float]  # 亿
    amount: Optional[float]            # 亿
    turnover_rate: Optional[float]     # %
    pct_change_30d: Optional[float]    # 今日涨幅 %
    pct_change_5d: Optional[float]     # 近5日涨幅 %
    pct_change_10d: Optional[float]    # 近10日涨幅 %

    model_config = {"from_attributes": True}


@router.get("/sectors", response_model=List[SectorVisibilityItem])
def list_sectors_for_config(db: Session = Depends(get_db)):
    """返回所有板块及其 is_watched 状态，供管理页面使用。"""
    sectors = (
        db.query(Sector)
        .filter(Sector.sector_type.in_(["concept", "industry", "region"]))
        .order_by(Sector.sector_type, Sector.stock_count.desc().nullslast())
        .all()
    )
    return sectors


@router.patch("/sectors/{sector_id}/watch")
def toggle_sector_watch(sector_id: int, db: Session = Depends(get_db)):
    """切换指定板块的 is_watched 状态。"""
    sector = db.query(Sector).filter(Sector.id == sector_id).first()
    if not sector:
        raise HTTPException(status_code=404, detail="Sector not found")
    sector.is_watched = not sector.is_watched
    db.commit()
    return {"id": sector.id, "name": sector.name, "is_watched": sector.is_watched}


@router.post("/sectors/batch-watch")
def batch_set_watch(
    sector_ids: List[int],
    watched: bool,
    db: Session = Depends(get_db),
):
    """批量设置一批板块的 is_watched。"""
    updated = (
        db.query(Sector)
        .filter(Sector.id.in_(sector_ids))
        .all()
    )
    for s in updated:
        s.is_watched = watched
    db.commit()
    return {"updated": len(updated), "is_watched": watched}
