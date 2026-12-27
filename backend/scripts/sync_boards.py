"""
东方财富板块数据全量同步脚本。

流程：
    1. 拉取全量板块元数据（名称/涨幅/市值等）→ 更新 sectors 表
    2. 对 DB 中有快照的活跃股票，并发调 F10 接口获取其所属板块 BK 码
       → 增量更新 stock_sector_relations（只改变有变化的记录）

设计原则：
    - 板块 → 个股（反向遍历930个板块拉成分股）已废弃，成本过高
    - 改为个股 → 板块（每只股票查自己属于哪些板块），只维护实际跟踪的股票
    - 只关联 is_watched=True 的板块（前端可见），其余忽略
    - 关联未变化时跳过写入，避免无谓 DB 操作

用法：
    cd backend && .venv/bin/python scripts/sync_boards.py
    cd backend && .venv/bin/python scripts/sync_boards.py --stocks-only  # 只更新关联，跳过板块元数据
    cd backend && .venv/bin/python scripts/sync_boards.py --meta-only    # 只更新板块元数据
"""
import os
import sys
import time
import argparse
import urllib.parse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

import httpx

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.database import SessionLocal, init_db
from app.models.sector import Sector, StockSectorRelation
from app.models.stock import Stock, StockDailySnapshot
from app.services.eastmoney_fetcher import _warmed_client, fetch_stock_bk_codes, json_or_explain

BASE_URL = "https://push2delay.eastmoney.com/api/qt"

_HTTP_HEADERS = {
    "Referer": "https://quote.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    ),
}

# 各类板块的 fs 参数及对应的 sector_type
BOARD_TYPES = [
    ("m:90+e:3", "concept",  "概念板块"),
    ("b:MK0881", "industry", "行业板块"),
    ("m:90+e:1", "region",   "地区板块"),
]

# 动态/噪声板块黑名单（跳过不同步）
DYNAMIC_BOARD_KEYWORDS = {
    "最近多板", "昨日连板", "昨日涨停", "昨日跌停",
    "今日连板", "今日涨停", "今日跌停",
    "东方财富热股", "东方财富概念", "近期强势", "近期涨停",
    "连续上涨", "连续下跌", "持续缩量", "持续放量",
}


# ---------------------------------------------------------------------------
# 第1步：板块元数据同步（httpx，替换原 curl subprocess）
# ---------------------------------------------------------------------------

# 最近一次同步后，收盘了却还没写上当日点位的关注板块数。run_sync_boards 结尾据此报结果
_index_missing = 0


def _unwritten_index_points(db, day) -> set:
    """
    关注板块里，day 这天还没有指数点位的。

    **按结果核对，不看过程。** clist 某一页失败时只打一行日志就跳过，后面照常走完：
    2026-10 有 12 天写入 0~800 个，日志结尾全是 ✅。接口被掐有好几种样子（空响应、握手
    超时、断在第 4 页），逐种去判不如直接看库里到底有没有。
    """
    from app.models.market_index import SectorIndexDaily
    watched = {c for (c,) in db.query(Sector.code).filter(Sector.is_watched.is_(True)).all()}
    have = {c for (c,) in db.query(SectorIndexDaily.sector_code)
            .filter(SectorIndexDaily.date == day).all()}
    return watched - have


def _fetch_boards_by_fs(fs_code: str, label: str,
                        client: "httpx.Client | None" = None) -> tuple[list[dict], str]:
    """
    拉取指定 fs 类型的全量板块列表。返回 (板块, 状态)：状态 "ok" 全拿到、"partial" 中途某页失败、
    "failed" 第 1 页就拿不到（2026-11-29 加：调用方据此判「接口不通」，后面几类不再试）。
    client 建议传入调用方持有的复用连接（同一进程内多次分页请求共用一条连接，
    减少握手次数）；不传则每次自己新建（向后兼容）。
    """
    all_boards: list[dict] = []
    page = 1
    total = None
    status = "ok"
    own_client = client is None
    if own_client:
        client = httpx.Client(headers=_HTTP_HEADERS, follow_redirects=True)

    while True:
        params = {
            "pn": str(page), "pz": "100", "po": "1", "np": "1",
            "fltt": "2", "invt": "2", "fid": "f3",
            "fs": fs_code,
            # f2 = 板块指数点位（2026-09-03 加）。RS_sector 的每日增量靠它，
            # 零新增请求——这个 clist 调用每天本来就在打。
            # f17/f15/f16/f5 = 板块指数当日开盘/最高/最低/成交量（2026-09-13 加，板块趋势的
            # 「放量」事实要用，同样零新增请求）。含义不是猜的：09-11 收盘后拿 65 个板块跟
            # push2his 日K逐字段核对，开高低收量额 390 个数 0 处不一致；f6 成交额单位是元
            # 区间涨幅 f109/f160/f110/f24 = 5/10/20/60 日（2026-11-02 跟 K 线逐一核对 8 个
            # 板块 + 4 只个股，0 处不一致）。此前把 f110、f160 接反了，f165 也不是涨幅
            "fields": "f12,f14,f2,f3,f5,f6,f8,f15,f16,f17,f20,f24,f109,f110,f160",
        }
        # 最多重试 3 次，每次间隔递增。超时给10s而不是30s——握手真挂了没必要
        # 傻等30秒才报错，3次重试全部超时的极端情况下 30s×3=90s 比 10s×3=30s
        # 省下一分钟，且10s对一个正常的JSON API请求已经绰绰有余
        data = None
        for attempt in range(3):
            try:
                resp = client.get(
                    f"{BASE_URL}/clist/get",
                    params=params,
                    headers=_HTTP_HEADERS,
                    timeout=10,
                )
                resp.raise_for_status()
                data = json_or_explain(resp, "东财板块列表 ")
                break
            except Exception as e:
                wait = (attempt + 1) * 3
                print(f"  [{label}] 第{page}页请求失败（第{attempt+1}次）: {e}，{wait}s 后重试...")
                time.sleep(wait)
        if data is None:
            print(f"  [{label}] 第{page}页重试3次均失败，跳过此页")
            status = "failed" if page == 1 else "partial"
            break

        diff = (data.get("data") or {}).get("diff") or []
        if total is None:
            total = (data.get("data") or {}).get("total", 0)

        all_boards.extend(diff)
        print(f"  [{label}] 第{page}页: {len(diff)}条 (累计 {len(all_boards)}/{total})")

        if not diff or len(all_boards) >= (total or 0):
            break

        page += 1
        time.sleep(0.3)

    if own_client:
        client.close()
    if status == "ok" and total and len(all_boards) < total:
        status = "partial"
    return all_boards, status


def _fetch_board_stock_count(bk_code: str, client: "httpx.Client | None" = None) -> int:
    """
    调用东财 clist API 获取指定板块的成份股总数。
    fs=b:{bk_code} 时 data.total 即为该板块成份股数量。
    只取第1页1条数据（pz=1），仅用 total 字段，轻量快速。
    失败返回 -1（调用方据此决定是否跳过更新）。

    调用方并发拉取全部板块（888个）时应传入共享 httpx.Client，避免每个
    板块各开一条新连接重复走 TLS 握手。
    """
    get = client.get if client is not None else httpx.get
    try:
        resp = get(
            f"{BASE_URL}/clist/get",
            params={
                "pn": "1", "pz": "1", "np": "1",
                "fltt": "2", "invt": "2", "fid": "f3",
                "fs": f"b:{bk_code}",
                "fields": "f12",
            },
            headers=_HTTP_HEADERS,
            timeout=10,
        )
        total = (resp.json().get("data") or {}).get("total")
        return int(total) if total is not None else -1
    except Exception:
        return -1


def _upsert_board(db, board: dict, sector_type: str) -> tuple["Sector | None", bool]:
    """更新或创建板块元数据记录。name 为空时跳过（API 偶发返回无名称的板块）。"""
    bk_code = board["f12"]
    name = board.get("f14") or None
    if not name:
        return None, False  # 无名称，跳过

    sector = db.query(Sector).filter(Sector.code == bk_code).first()
    is_new = sector is None
    if is_new:
        # 创建时即带上 name/sector_type，避免 flush 时触发 NOT NULL 约束
        sector = Sector(code=bk_code, name=name, sector_type=sector_type, is_watched=False)
        db.add(sector)
        db.flush()  # 立即写入 session，避免同一 code 重复出现时查询不到

    sector.name = name
    sector.sector_type = sector_type
    sector.total_market_cap = round((board.get("f20") or 0) / 1e8, 2)
    sector.turnover_rate    = round(board.get("f8") or 0, 4)
    sector.amount           = round((board.get("f6") or 0) / 1e8, 2)
    sector.pct_change_30d   = round(board.get("f3") or 0, 2)
    sector.pct_change_5d    = round(board.get("f109") or 0, 2)
    sector.pct_change_10d   = round(board.get("f160") or 0, 2)
    sector.pct_change_20d   = round(board.get("f110") or 0, 2)
    sector.pct_change_60d   = round(board.get("f24") or 0, 2)

    return sector, is_new


def _num(v):
    """clist 的数值字段：停牌 / 没数时给 "-"。不是正数就当不知道（None），不当 0。"""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x > 0 else None


# SectorIndexDaily 列 ← clist 字段。字段含义 09-11 跟 push2his 日K逐字段核对过（见 fields 注释）
_BAR_FIELDS = (("open", "f17"), ("high", "f15"), ("low", "f16"), ("volume", "f5"), ("amount", "f6"))


def _upsert_sector_index_bar(db, board: dict, code: str, trade_date, settled: bool) -> bool:
    """
    把板块当日那根 bar（f2 收盘、f17/f15/f16 开高低、f5/f6 量额）落进 SectorIndexDaily，
    供 RS_sector 和板块趋势用。零新增请求。

    **盘中不写**：f2 盘中给的是当时的点位，不是收盘点位。写进去就等于让盘中值
    冒充当日收盘——本仓库为这个模式栽过（股票快照的"盘中价就地转正成收盘价"，
    600984 被记成涨停而实际收盘炸板）。这里从一开始就不给它机会。

    开高低量额是 2026-09-13 才加的，之前那几天只有收盘和涨跌幅，空字段由
    import_sector_klines 从导出文件补。clist 给 "-" 的字段不写，也不拿空值盖掉已有的值。

    历史那 300 根靠 sector_index_service.backfill_sector_index() 从 push2his 一次性
    回填；这个函数只负责往后每天接一根。
    """
    from app.models.market_index import SectorIndexDaily

    if not settled:
        return False
    close = _num(board.get("f2"))
    if close is None:
        return False
    row = (db.query(SectorIndexDaily)
             .filter(SectorIndexDaily.sector_code == code,
                     SectorIndexDaily.date == trade_date).first())
    if row is None:
        row = SectorIndexDaily(sector_code=code, date=trade_date)
        db.add(row)
    row.close = round(close, 4)
    pct = board.get("f3")
    row.pct_change = round(float(pct), 4) if isinstance(pct, (int, float)) else None
    for col, key in _BAR_FIELDS:
        v = _num(board.get(key))
        if v is not None:
            setattr(row, col, round(v, 4) if col in ("open", "high", "low") else v)
    return True


def _quotes_current(db, day) -> tuple[bool, str]:
    """
    库里关注板块展示的数据是不是 day 收盘那一份（2026-11-29 用户定：库里跟最新的一致就不拉，对不上才拉）。

    按结果核对、零请求：每个关注板块都有 day 的收盘点位（东财没有指数日线的除外，见数据体检的 no_data），
    并且板块上展示的今日涨幅跟那根点位的涨跌幅一致。两条路写的都满足：板块列表收盘后写的（点位和涨幅
    同一份 f3），列表被掐、push2his 补点位再用点位刷新涨幅的（refresh_watched_sector_quotes）。
    对不上的典型：早上 09:27 列表拉到了（集合竞价的涨幅），收盘后被掐——点位是 push2his 补的收盘值，
    板块上挂的还是早上的涨幅。
    只看关注板块：排名、顶栏、板块雷达都只用关注板块；非关注板块的行情只靠板块列表，列表不通时会旧。
    """
    from app.models.market_index import SectorIndexDaily
    from app.services.data_audit_service import load_no_data_codes
    watched = db.query(Sector).filter(Sector.is_watched.is_(True)).all()
    if not watched:
        return False, "没有关注板块"
    no_data = set(load_no_data_codes(db))
    pct = {c: p for c, p in db.query(SectorIndexDaily.sector_code, SectorIndexDaily.pct_change)
           .filter(SectorIndexDaily.date == day,
                   SectorIndexDaily.sector_code.in_([x.code for x in watched]))}
    missing = [x.code for x in watched if x.code not in pct and x.code not in no_data]
    if missing:
        return False, f"{len(missing)} 个关注板块还没有 {day} 的收盘点位"
    stale = [x.code for x in watched
             if pct.get(x.code) is not None and abs((x.pct_change_30d or 0) - round(pct[x.code], 2)) > 0.005]
    if stale:
        return False, f"{len(stale)} 个关注板块展示的今日涨幅跟 {day} 收盘对不上"
    return True, f"{len(pct)} 个关注板块的点位和涨幅都已是 {day} 收盘的"


# 成份股数量（周六全量 / 手动全量才拉）：只拉关注板块、低并发；开头连着这么多个都失败就判接口不通、停手
_COUNT_WORKERS = 3
_COUNT_FAIL_FAST = 10
_PROMPT_BOARD_MAX_BATCHES = 4  # 每批最多 100；不翻全市场，不对失败的请求重试


def _fill_missing_board_closes(db, day: date, max_batches: int) -> int:
    from app.services import prompt_api, sector_prompt
    from app.services.data_audit_service import load_no_data_codes

    missing = _unwritten_index_points(db, day) - set(load_no_data_codes(db))
    if not missing:
        return 0
    sectors = {s.code: s for s in db.query(Sector).filter(Sector.code.in_(missing)).all()
               if s.code.startswith("BK") and len(s.code) == 6 and s.code[2:].isascii() and s.code[2:].isdigit()}
    if not sectors:
        return 0
    if max_batches <= 0:
        print("  [板块选股] 日更选股接口已熔断或预算用完，本次跳过")
        return 0

    codes = sorted(sectors)
    page_size = prompt_api.CODES_PER_QUERY
    filled = 0
    print(f"  [板块选股] 补 {day} 收盘：{len(codes)} 个关注板块，最多 {max_batches} 批")
    for i in range(0, min(len(codes), max_batches * page_size), page_size):
        batch = codes[i:i + page_size]
        try:
            quotes = sector_prompt.fetch_close_batch(batch, day)
        except prompt_api.PromptError as exc:
            print(f"  [板块选股] 第 {i // page_size + 1} 批失败，停止后续请求：{exc}")
            break
        still_missing = _unwritten_index_points(db, day)
        written = 0
        for code, board in quotes.items():
            if code not in still_missing:
                continue
            if not _upsert_sector_index_bar(db, board, code, day, settled=True):
                continue
            sector = sectors[code]
            sector.pct_change_30d = round(board["f3"], 2)
            for field, key, scale, places in (
                ("amount", "f6", 1e8, 2), ("turnover_rate", "f8", 1, 4),
                ("total_market_cap", "f20", 1e8, 2),
            ):
                v = board.get(key)
                if v is not None and v >= 0:
                    setattr(sector, field, round(v / scale, places))
            written += 1
        db.commit()
        filled += written
        print(f"  [板块选股] 第 {i // page_size + 1} 批补齐 {written}/{len(batch)} 个")
    return filled


def sync_board_metadata(db, update_stock_count: bool = True, force: bool = False,
                        prompt_max_batches: int = _PROMPT_BOARD_MAX_BATCHES) -> tuple[int, int]:
    """
    第1步：同步全量板块元数据。
    update_stock_count=True：额外拉关注板块的成份股数量（全量同步时使用）。
    update_stock_count=False：仅更新涨跌幅/换手/市值等，跳过成份股数量（meta_only 模式）。
    force=True：库里已是最新也照拉（默认按 _quotes_current 判，一致就不拉）。
    返回 (新增数, 更新数)

    2026-11-29 三处改动（生产 11-25 起每天 15:30 板块列表都拿不到，此刻 push2 / push2delay 502、push2his 断连）：
      · 先看库里是不是已经是最新收盘的数据，是就不拉（盘中 / 盘前照拉——那时最新的就是此刻）。
      · 板块列表第 1 页就拿不到 = 接口不通：后面几类不再各试 3 次，成份股数量（同一个接口）也不拉。
        原来 11-28 那次照样发了 921 个注定失败的请求。
      · 成份股数量只拉关注板块（约 300 个，原来全部 921 个）、3 并发（原来 20）。
    """
    global _index_missing
    from datetime import datetime as _dt
    from app.services.eastmoney_fetcher import bar_is_settled, probe_market_now, SH_TZ

    # 收没收盘用市场自己的时间判（比本机时钟可靠，也不用硬编码15:00和半日市）。
    # 只问一次，下面几百个板块共用。探测失败退回本机时钟并明说。
    # 周末市场时钟停在周五收盘，_today 就是周五
    market_now = probe_market_now()
    _now = market_now
    if _now is None:
        _now = _dt.now(SH_TZ)
        print(f"  市场时间探测失败，退回本机时钟 {_now:%H:%M:%S}（板块当日点位可能被跳过）")
    _today = _now.date()
    _settled = bar_is_settled(_today, _now)

    new_count = updated_count = bar_count = 0
    list_down = False
    current, why = (False, "")
    if _settled and not force:
        current, why = _quotes_current(db, _today)
    if current:
        print(f"\n[第1步] 库里已是最新：{why}——这次不拉板块列表")
    else:
        if _settled and why:
            print(f"\n[第1步] 库里跟 {_today} 收盘对不上（{why}），拉板块列表")
        print("\n[第1步] 拉取东财全量板块元数据...")
        all_boards: list[tuple[dict, str]] = []

        # 3种板块类型共用一条长连接（不再每页都新建连接），减少握手次数。
        # 先预热：冷连接直接打接口会被静默丢弃（见 _warmed_client）。2026-10 clist 反复返回
        # 空响应，跟那段描述的现象一样，而同一天走预热连接的 push2his 是通的。
        # 这只是推测的原因：有没有用要看之后每天的「板块指数当日点位」
        with _warmed_client(headers=_HTTP_HEADERS, tag="sync_boards") as client:
            for k, (fs_code, sector_type, label) in enumerate(BOARD_TYPES):
                boards, status = _fetch_boards_by_fs(fs_code, label, client=client)
                print(f"  {label}共 {len(boards)} 个")
                for b in boards:
                    all_boards.append((b, sector_type))
                if status == "failed":
                    rest = "、".join(x[2] for x in BOARD_TYPES[k + 1:])
                    list_down = not all_boards
                    print(f"  ❌ {label}第 1 页 3 次都拿不到，判定板块列表接口不通"
                          + (f"：{rest}不再试" if rest else "")
                          + ("；成份股数量也不拉（同一个接口）" if update_stock_count and list_down else ""))
                    break
                time.sleep(0.5)

        for board, sector_type in all_boards:
            name = board.get("f14") or ""
            if not name or any(kw in name for kw in DYNAMIC_BOARD_KEYWORDS):
                continue
            sector, is_new = _upsert_board(db, board, sector_type)
            if sector is None:
                continue  # _upsert_board 内部已过滤无名称板块
            if is_new:
                new_count += 1
            else:
                updated_count += 1
            if _upsert_sector_index_bar(db, board, sector.code, _today, _settled):
                bar_count += 1

        db.commit()
        print(f"  板块元数据同步完成: 新增 {new_count} 个，更新 {updated_count} 个")

    _index_missing = 0
    if _settled:
        if not current:
            print(f"  板块指数当日点位: clist 写入 {bar_count} 个（RS_sector 基准，零新增请求）")
            # 只有市场时间可信，才允许把「最新行情」当成目标日收盘来补。
            if market_now is not None:
                updated_count += _fill_missing_board_closes(
                    db, _today, min(_PROMPT_BOARD_MAX_BATCHES, prompt_max_batches))
        _index_missing = len(_unwritten_index_points(db, _today))
        if _index_missing:
            print(f"  ❌ 板块指数当日点位没写全：{_index_missing} 个关注板块缺今天那根"
                  f"，收盘后定时日更会尝试走 push2his 回填")
    else:
        print(f"  尚未收盘，跳过板块指数当日点位——盘中的 f2 不是收盘点位，"
              f"写进去就是让盘中值冒充收盘")

    if not update_stock_count or list_down:
        return new_count, updated_count

    # ── 拉关注板块的成份股数量，更新 stock_count ──────────────────────────
    print("\n[第1步-补充] 拉取关注板块的成份股数量...")
    t0 = time.time()
    code_to_sector = {s.code: s for s in db.query(Sector)
                      .filter(Sector.code.isnot(None), Sector.is_watched.is_(True)).all()}

    import threading
    ok_count = skip_count = unsent = 0
    stop = threading.Event()

    tally_lock = threading.Lock()
    tally = {"ok": 0, "fail": 0}

    def _fetch_one(code: str, client: httpx.Client) -> tuple[str, "int | None"]:
        if stop.is_set():
            return code, None               # 判定接口不通之后排着的，不发
        total = _fetch_board_stock_count(code, client=client)
        with tally_lock:                    # 在工作线程里判，别等主线程读到结果——那时排着的早发出去了
            tally["ok" if total >= 0 else "fail"] += 1
            if tally["ok"] == 0 and tally["fail"] >= _COUNT_FAIL_FAST:
                stop.set()
        return code, total

    with httpx.Client(
        headers=_HTTP_HEADERS,
        limits=httpx.Limits(max_connections=_COUNT_WORKERS, max_keepalive_connections=_COUNT_WORKERS),
    ) as shared_client:
        with ThreadPoolExecutor(max_workers=_COUNT_WORKERS) as executor:
            futures = {
                executor.submit(_fetch_one, code, shared_client): code
                for code in code_to_sector
            }
            for i, future in enumerate(as_completed(futures), 1):
                code, total = future.result()
                if total is None:
                    unsent += 1
                elif total >= 0:  # -1 表示失败，保持原值
                    code_to_sector[code].stock_count = total
                    ok_count += 1
                else:
                    skip_count += 1
                if i % 100 == 0 and not stop.is_set():
                    print(f"    进度: {i}/{len(futures)}", flush=True)

    db.commit()
    elapsed = time.time() - t0
    print(f"  成份股数量更新完成: 成功 {ok_count} 个，失败保持原值 {skip_count} 个，耗时 {elapsed:.1f}s"
          + (f"；开头连续 {_COUNT_FAIL_FAST} 个都失败，判定接口不通，其余 {unsent} 个没发" if unsent else ""))

    return new_count, updated_count


# ---------------------------------------------------------------------------
# 第2步：个股→板块关联同步（F10 接口，增量更新）
# ---------------------------------------------------------------------------

# 只拉新面孔时（日更），这么多天内 F10 已经成功拉过的不再拉——有的票所属板块全都不在关注范围里，
# 库里永远没有它的关联，不记一笔就会天天拉
_F10_RECHECK_DAYS = 7
F10_CHECKED_KEY = "board_rel:f10_checked"


def _load_f10_checked(db) -> dict:
    import json
    from app.models.app_config import AppConfig
    row = db.query(AppConfig).filter(AppConfig.key == F10_CHECKED_KEY).first()
    try:
        return dict(json.loads(row.value)) if row and row.value else {}
    except (ValueError, TypeError):
        return {}


def _save_f10_checked(db, checked: dict, today: date) -> None:
    import json
    from datetime import timedelta
    from app.models.app_config import AppConfig
    keep_from = (today - timedelta(days=30)).isoformat()
    val = json.dumps({c: d for c, d in checked.items() if d >= keep_from}, separators=(",", ":"))
    row = db.query(AppConfig).filter(AppConfig.key == F10_CHECKED_KEY).first()
    if row:
        row.value = val
    else:
        db.add(AppConfig(key=F10_CHECKED_KEY, value=val))


def sync_stock_sector_relations(db, max_workers: int = 10, only_new: bool = False) -> dict:
    """
    第2步：以个股为中心，并发查询 F10 接口，增量更新 stock_sector_relations。

    只处理 DB 中有快照记录的活跃股票（candidates 池），
    只关联 is_watched=True 的板块。
    有变化才写入，无变化跳过。

    only_new=True（日更用，2026-11-29）：只拉库里还没有关注板块关联、且近 _F10_RECHECK_DAYS 天没成功拉过
    F10 的票——新进池子、新涨停的。其余交给周六全量：所属板块很少变，11-28 全量 259 只拉到、0 变化，
    而原来每趟日更都把 475 只全拉一遍（一天两趟）。
    """
    from sqlalchemy import func as sqlfunc, or_

    # ── 目标股票：当日涨跌停 + 当日强势股池 ──────────────────────────────
    latest_date = db.query(sqlfunc.max(StockDailySnapshot.date)).scalar()
    if not latest_date:
        print("\n[第2步] 无快照数据，跳过")
        return {"stocks_processed": 0, "skipped": 0, "relations_added": 0,
                "relations_removed": 0, "fetch_failed": 0}

    target_stock_ids = {
        row[0]
        for row in db.query(StockDailySnapshot.stock_id)
        .filter(
            StockDailySnapshot.date == latest_date,
            or_(
                StockDailySnapshot.is_limit_up == True,    # noqa
                StockDailySnapshot.is_limit_down == True,  # noqa
            ),
        )
        .all()
    }
    # 加上强势股池
    target_stock_ids |= {
        row[0]
        for row in db.query(Stock.id).filter(Stock.in_strong_pool == True).all()  # noqa
    }

    stocks = db.query(Stock).filter(Stock.id.in_(target_stock_ids)).all()
    print(f"\n[第2步] 同步个股→板块关联")
    print(f"  最新日期: {latest_date}")
    print(f"  目标股票: {len(stocks)} 只（当日涨跌停 + 强势股池）")
    checked = _load_f10_checked(db)
    if only_new:
        from datetime import timedelta
        has_rel = {sid for (sid,) in db.query(StockSectorRelation.stock_id)
                   .filter(StockSectorRelation.stock_id.in_(target_stock_ids)).distinct()}
        recent = (date.today() - timedelta(days=_F10_RECHECK_DAYS)).isoformat()
        n_all = len(stocks)
        stocks = [x for x in stocks if x.id not in has_rel and checked.get(x.code, "") < recent]
        print(f"  只拉新面孔：库里没有关联、近 {_F10_RECHECK_DAYS} 天也没拉过的 {len(stocks)} 只"
              f"（其余 {n_all - len(stocks)} 只交给周六全量）")
        if not stocks:
            return {"stocks_processed": 0, "skipped": 0, "relations_added": 0,
                    "relations_removed": 0, "fetch_failed": 0, "fetch_empty": 0}

    # ── watched 板块的 code→Sector 映射 ──────────────────────────────────
    sector_map: dict[str, Sector] = {
        s.code: s
        for s in db.query(Sector).filter(Sector.is_watched == True).all()  # noqa
    }
    print(f"  关联范围: is_watched 板块共 {len(sector_map)} 个")

    # ── 读取当前 DB 里的关联（{stock_id: set(sector_id)}）──────────────
    existing_rels = (
        db.query(StockSectorRelation)
        .filter(StockSectorRelation.stock_id.in_(target_stock_ids))
        .all()
    )
    current_map: dict[int, set[int]] = defaultdict(set)
    for rel in existing_rels:
        current_map[rel.stock_id].add(rel.sector_id)

    # ── 并发拉取 F10 ──────────────────────────────────────────────────────
    print(f"  并发拉取 F10（{max_workers} workers）...")
    t0 = time.time()

    fetch_results: list[tuple[Stock, list[str]]] = []
    failed = 0

    with httpx.Client(
        limits=httpx.Limits(max_connections=max_workers, max_keepalive_connections=max_workers),
    ) as shared_client:
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            futures = {
                executor.submit(fetch_stock_bk_codes, s.code, shared_client): s
                for s in stocks
            }
            for i, future in enumerate(as_completed(futures), 1):
                stock = futures[future]
                try:
                    bk_codes = future.result()
                    fetch_results.append((stock, bk_codes))
                except Exception:
                    failed += 1
                # 进度（2026-11-30）：这一步常要几分钟，页面上一直没输出就看不出卡在哪
                if i % 50 == 0 or i == len(futures):
                    empty = sum(1 for _, c in fetch_results if not c)
                    print(f"    F10 进度: {i}/{len(futures)}，拉空 {empty}，失败 {failed}，"
                          f"已用 {time.time() - t0:.0f}s", flush=True)

    elapsed = time.time() - t0
    got = sum(1 for _, codes in fetch_results if codes)
    print(f"  F10 拉取完成: {got}/{len(stocks)} 只，耗时 {elapsed:.1f}s")

    # ── 增量对比 & 写入 ───────────────────────────────────────────────────
    added = removed = skipped = fetch_empty = 0

    for stock, bk_codes in fetch_results:
        # **拉空不等于没有板块。** fetch_stock_bk_codes 失败时返回空列表，A 股也不存在一个
        # 板块都没有的票，所以空结果只能说明没拿到。原来空列表直接进增量对比，等于
        # 「这只票现在没有任何板块」，把旧关联全删了：2026-11-02 强势池 73 只有 37 只、
        # 当日涨停 125 只有 49 只一个板块都没有，而它们的主板块还在
        if not bk_codes:
            fetch_empty += 1
            continue
        checked[stock.code] = date.today().isoformat()
        # 新的 sector_id 集合（只保留 watched 板块）
        new_ids: set[int] = {
            sector_map[code].id
            for code in bk_codes
            if code in sector_map
        }
        old_ids = current_map.get(stock.id, set())

        if new_ids == old_ids:
            skipped += 1
            continue

        # 只删增量变化部分
        to_add = new_ids - old_ids
        to_del = old_ids - new_ids

        if to_del:
            db.query(StockSectorRelation).filter(
                StockSectorRelation.stock_id == stock.id,
                StockSectorRelation.sector_id.in_(to_del),
            ).delete(synchronize_session=False)
            removed += len(to_del)

        for sid in to_add:
            db.add(StockSectorRelation(stock_id=stock.id, sector_id=sid))
            added += 1

    _save_f10_checked(db, checked, date.today())
    db.commit()

    # 注意：stock_count 由 sync_board_metadata 通过东财 API(fs=b:{code}) 获取真实成份股数
    # 不在此处用 stock_sector_relations 覆盖，避免用部分关联数（仅强势股+涨跌停）污染全量数据

    return {
        "stocks_processed": len(stocks),
        "skipped": skipped,
        "relations_added": added,
        "relations_removed": removed,
        "fetch_failed": failed,
        "fetch_empty": fetch_empty,
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

def run_sync_boards(
    meta_only: bool = False,
    stocks_only: bool = False,
    write_log: bool = True,   # 命令行直接运行时自己写日志；admin 调用时由 admin 写
    stock_count: bool = True, # 日更传 False：成份股数量周六全量同步更新就够
    relations_only_new: bool = False,  # 日更传 True：F10 只拉新面孔，见 sync_stock_sector_relations
    force: bool = False,      # 库里已是最新收盘数据也照拉板块列表，见 _quotes_current
    prompt_max_batches: int = _PROMPT_BOARD_MAX_BATCHES,
) -> None:
    from datetime import datetime
    today = date.today().isoformat()

    mode_label = "板块行情同步（meta_only）" if meta_only else "板块全量同步（full）"
    print(f"\n{'='*60}")
    print(f"  TradeFlux {mode_label}  [{today}]  启动于 {datetime.now().strftime('%H:%M:%S')}")
    if meta_only:
        print(f"  模式：仅更新涨跌幅/换手率/市值等行情数据，跳过成份股数量和个股关联")
    else:
        print(f"  模式：全量同步，含成份股数量（并发拉取）+ 个股→板块关联（F10）")
    print(f"{'='*60}")

    db = SessionLocal()
    try:
        init_db()
        t_start = time.time()
        steps = []
        output_lines: list[str] = []

        if not stocks_only:
            t0 = time.time()
            _count = stock_count and not meta_only
            print(f"\n[步骤1] 板块元数据同步（update_stock_count={'是' if _count else '否'}）...")
            sync_board_metadata(db, update_stock_count=_count, force=force, prompt_max_batches=prompt_max_batches)
            elapsed = time.time() - t0
            print(f"  ✅ 板块元数据完成，耗时 {elapsed:.1f}s")
            steps.append(("板块元数据", elapsed))

        if not meta_only:
            t0 = time.time()
            print(f"\n[步骤2] 个股→板块关联同步（F10）...")
            stats = sync_stock_sector_relations(db, only_new=relations_only_new)
            t1 = time.time() - t0
            print(f"  ✅ 关联同步完成，耗时 {t1:.1f}s")
            steps.append(("个股关联同步", t1))
            print(f"\n  关联同步结果:")
            print(f"    处理股票:   {stats['stocks_processed']} 只")
            print(f"    无变化跳过: {stats['skipped']} 只")
            print(f"    新增关联:   {stats['relations_added']} 条")
            print(f"    移除关联:   {stats['relations_removed']} 条")
            if stats['fetch_failed']:
                print(f"    F10 失败:   {stats['fetch_failed']} 只")
            if stats.get('fetch_empty'):
                print(f"    ⚠️ F10 拉空: {stats['fetch_empty']} 只（已跳过，旧关联保留）")

        total = time.time() - t_start
        print(f"\n{'─'*60}")
        print(f"  {'步骤':<16} {'耗时':>8}")
        print(f"  {'─'*26}")
        for name, t in steps:
            print(f"  {name:<16} {t:>7.1f}s")
        print(f"  {'─'*26}")
        print(f"  {'总耗时':<16} {total:>7.1f}s  完成于 {datetime.now().strftime('%H:%M:%S')}")
        print(f"{'─'*60}")
        print(f"\n⚠️ 板块同步结束，但 {_index_missing} 个关注板块缺当日点位\n"
              if _index_missing else "\n✅ 板块同步完成\n")

    except Exception as e:
        db.rollback()
        print(f"\n❌ 同步失败: {e}")
        import traceback; traceback.print_exc()
        raise
    finally:
        db.close()
        from app.database import engine
        engine.dispose()


if __name__ == "__main__":
    import io, sys as _sys

    parser = argparse.ArgumentParser(description="TradeFlux 板块同步")
    parser.add_argument("--meta-only",   action="store_true", help="只同步板块元数据，跳过个股关联")
    parser.add_argument("--stocks-only", action="store_true", help="只同步个股关联，跳过板块元数据")
    args = parser.parse_args()

    # 命令行运行时：同时写日志文件
    log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f"sync_boards_{date.today().isoformat()}.log")

    class _Tee:
        def __init__(self, *files): self.files = files
        def write(self, s): [f.write(s) for f in self.files]
        def flush(self): [f.flush() for f in self.files]

    # 外部接口调用计数（2026-12-01）：跟日更同一份，结尾打给人看的几行 + 一行 [api-stats] 给 scripts/api_health.py
    from app.services import api_call_counter
    api_call_counter.install()
    with open(log_path, "a", encoding="utf-8") as lf:
        orig = _sys.stdout
        _sys.stdout = _Tee(orig, lf)
        try:
            run_sync_boards(meta_only=args.meta_only, stocks_only=args.stocks_only)
        finally:
            for ln in api_call_counter.lines(prefix="[板块同步] "):
                print(ln)
            print(api_call_counter.json_line("板块行情同步" if args.meta_only else "板块全量同步"))
            _sys.stdout = orig
    print(f"[日志已写入 {log_path}]")
