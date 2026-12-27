"""
生命周期口径的赚钱效应 —— **昨天处于某状态的票，今天赚不赚钱**。

## 为什么要换掉旧口径

强势股概览原来那四张卡（昨日涨停龙头 / 震荡龙头 / 走弱龙头 / 破位龙头）分组依据
是 `Stock.phase`，那只是"收盘价在哪条均线下面"的单日快照，说不出结构演化到哪
一步——一只刚断板正在修复的票和一只连跌十天的老龙，都可能被叫做"震荡龙头"。

换成生命周期分组之后，同一张卡回答的是有意义的问题：

    昨天判定为「修复中」的那批，今天中位收益多少？红盘率多少？
    昨天判定为「成功后走弱」的那批呢？

两者的差就是这套状态**当天**有没有区分度。

## 两个时间尺度

    当日 cohort   昨天的状态 → 今天的表现。样本小、噪声大，但**是今天的事实**
    历史前瞻      过去 N 天里所有转入该状态的样本 → 之后 T+1/T+3/T+5 的表现

历史那部分刻意**不做 bootstrap**：那要 1000 次重抽，放进接口太慢。所以它只是
线索不是结论，返回里带 `n`，界面上必须标明。真要下结论用
`scripts/evaluate_lifecycle.py`，那里有区间。

## 纪律

· 只用 settled 的行。盘中价不能进赚钱效应统计——那会让上午的浮动冒充当日结果。
· 样本不足时给 None，不给 0。`n` 一起返回，让看的人自己判断够不够。
· 不产出任何合成分。只给中位数、红盘率、样本数。
"""
from collections import defaultdict
from datetime import date
from statistics import median
from typing import Dict, List, Optional

from sqlalchemy import func as sqlfunc
from sqlalchemy.orm import Session

from ..models.leader_cycle import LeaderCycleSnapshot
from ..models.stock import Stock, StockDailySnapshot
from ..services.leader_cycle_state_service import (
    FORMULA_VERSION, replay_series,
)
from ..services.trading_calendar import get_trading_days

# 历史前瞻看几个 horizon（交易日）
HORIZONS = (1, 3, 5)
# 少于这个样本就不给中位数——个位数样本的中位数没有意义
MIN_N = 5


def _trimmed_mean(vals: List[float]) -> Optional[float]:
    """
    去掉一个最高、一个最低，再取均值。

    为什么不用中位数：中位数只看排在中间的那一两只，组里其余的涨跌完全不进结果；
    为什么不用裸均值：一只涨停就能把 5 只的组拽红。截尾均值两头都挡一下。

    **n < 3 算不出**——去掉两端就没剩下了。这时返回 None，界面显示「样本不足」，
    **不退回裸均值**：那会让同一列里两种口径混着，而看的人分不出哪个是哪个。
    n = 3 时剩一只，等于中位数，这是它该有的行为。
    """
    if len(vals) < 3:
        return None
    inner = sorted(vals)[1:-1]
    return round(sum(inner) / len(inner), 2)


def _states_by_date(snaps_by_code: Dict[str, list], days: List[date],
                    cal: List[date],
                    susp_by_code: Optional[Dict[str, set]] = None,
                    members: Optional[Dict[date, set]] = None,
                    entered_out: Optional[Dict[date, Dict[str, str]]] = None) -> Dict[date, Dict[str, str]]:
    """
    {日期: {代码: 状态}}。**每只票只 replay 一趟**。

    `members`：{日期: 那天有快照行的代码}，给了就只要当天在高标池里的票。
    2026-11-15 补：一只票掉出高标池后那天没有快照行，replay 给的是 UNKNOWN + 最后一次
    有效状态，而下面「判不出来就用最后一次有效状态」会把它按旧状态一直算下去——本机
    60 天窗口里 96 条这样的记录。「当天判不出来」只该给当天还在池子里、只是那行事实
    不完整（停牌、未结算）的票用。

    `entered_out`：顺手收集 {日期: {代码: 状态}}——当天**刚转入**该状态的票（只认当天
    有效判定出来的转移，不算用旧状态顶上的）。

    原来是对窗口里的每一天各调一次 `replay_price_lifecycle`，而那个函数每次都从
    周期起点重新推——59 只 × 60 天 = 3540 次 replay，总步数 O(天²)。
    2026-09-07 实测这个接口 0.9 秒，大头就在这儿。
    `replay_series` 一趟走完产出所有要的日期，同一套实现（见它的 docstring）。

    look-ahead guard 不变：算 d 那天只吃 `date <= d` 的行。
    """
    from .suspension_service import stock_calendar
    out: Dict[date, Dict[str, str]] = {d: {} for d in days}
    for code, rows in snaps_by_code.items():
        # 按这只票自己的交易日走（停牌日不算），跟龙头周期页面同一个口径
        scal = stock_calendar(cal, (susp_by_code or {}).get(code))
        for d, s in replay_series(rows, days, trading_days=scal).items():
            if members is not None and code not in members.get(d, ()):
                continue                 # 当天不在高标池里
            # 当日判不出来时用最近一次有效状态——跟界面同一个口径
            st = s.state if s.state not in ("UNKNOWN",) else s.last_valid_state
            if st:
                out[d][code] = st
                if entered_out is not None and s.transitioned_today and s.state == st:
                    entered_out.setdefault(d, {})[code] = st
    return out


def lifecycle_states_on(db: Session, days: List[date], *,
                        calendar: Optional[List[date]] = None) -> Dict[date, Dict[str, str]]:
    """
    {日期: {代码: 状态}}——给别的页面按生命周期筛票用（2026-12-08 起：强势股概览的板块效应「未出局」）。

    跟 compute_effect、/leader-cycle 同一套 replay：只认当天在高标池（那天有快照行）的票，
    当天判不出来用最近一次有效状态。加载行的下界取法跟 compute_effect 一样（窗口内各行最早的
    cycle_start_date，扩到不动点）——某天的状态只取决于它所在那个周期的行。
    """
    days = sorted({d for d in days if d})
    if not days:
        return {}
    hi = days[-1]
    lower = days[0]
    for _ in range(10):
        _min_cycle = (db.query(sqlfunc.min(LeaderCycleSnapshot.cycle_start_date))
                      .filter(LeaderCycleSnapshot.date >= lower,
                              LeaderCycleSnapshot.date <= hi).scalar())
        if not _min_cycle or _min_cycle >= lower:
            break
        lower = _min_cycle
    rows = (db.query(LeaderCycleSnapshot)
            .filter(LeaderCycleSnapshot.date >= lower, LeaderCycleSnapshot.date <= hi).all())
    if not rows:
        return {d: {} for d in days}
    snaps: Dict[str, list] = defaultdict(list)
    members: Dict[date, set] = defaultdict(set)
    for r in rows:
        snaps[r.stock_code].append(r)
        members[r.date].add(r.stock_code)
    source = calendar if calendar is not None else (get_trading_days(db, need_through=hi) or [])
    cal = [d for d in source if d <= hi]
    if not cal:
        # 没日历状态机推不动（判不了相邻交易日）——全当判不出来，不硬算
        return {d: {} for d in days}
    from .suspension_service import load_suspensions_by_code
    susp = load_suspensions_by_code(db, list(snaps), since=cal[0])
    return _states_by_date(snaps, days, cal, susp, members=members)


def compute_effect(db: Session, trade_date: Optional[date] = None,
                   history_days: int = 60) -> dict:
    """
    返回 {as_of, prev, formula_version, cohorts, history, notes}。

    `cohorts` 是当日的：昨天状态 → 今天涨跌幅**截尾均值**（去掉一个最高一个
    最低再平均）/ 红盘率 / 样本数。
    `history` 是累积的：过去 history_days 里处于该状态的所有股票日 →
    之后 T+1/T+3/T+5 的中位收益。
    """
    # **免责声明永远带上**，包括下面几个早退分支——否则拿到空结果的调用方
    # 恰好看不到那句最该看的话
    base_notes = [
        "历史前瞻只是线索不是结论：没有做同日同池对照，也没有置信区间。"
        "多数状态的区间是跨 0 的——要下结论用 scripts/evaluate_lifecycle.py。",
        "只统计已结算的收盘价，盘中价不计入。",
    ]
    # ── 只加载**算得到窗口所需**的行，不是整表 ──────────────────────────
    # 这张表每个交易日给池内每只票写一行（~60 行/天），而窗口固定 60 天。
    # 整表加载的成本随时间线性增长，窗口却不变——2026-09-07 实测 3725 行
    # （06-11 起）刚好约等于窗口，所以今天省不了多少；但半年后表是窗口的三倍。
    # **已知是问题就先解决，不等它长出来。**
    #
    # 截到哪一天才安全：新周期时状态机做 `obs = [row]` + `_initial_state(row)`，
    # 并把 ever_success 归零——**某天的状态只取决于它所在那个周期的行**。所以
    # 下界取「窗口内各行的最早 cycle_start_date」，窗口里每一天的 state /
    # last_valid_state 逐位不变。
    #
    # 会变的是 `previous_state`（最早那个周期看不到它的前一个状态）和
    # reason_codes 里的 NEW_CYCLE——**这两样本函数一个都不读**。/leader-cycle
    # 那边要读 previous_state，但它走自己的查询，不受这里影响。
    dates = [d for (d,) in db.query(LeaderCycleSnapshot.date).distinct()
             .order_by(LeaderCycleSnapshot.date).all()]
    if not dates:
        return {"as_of": None, "prev": None, "cohorts": [], "history": [], "series": [], "today_estimate": None, "state_counts": None,
                "formula_version": FORMULA_VERSION,
                "notes": ["暂无生命周期快照", *base_notes]}
    as_of = trade_date or dates[-1]
    _win = [d for d in dates if d <= as_of][-history_days:]
    _win_start = _win[0] if _win else as_of
    # 下界要取到不动点：周期身份按区间交集判（same_cycle），老周期起点滑出
    # K 线窗口后，窗口里的行记的是被截过的起始日，同一段周期更早那些行记的
    # 才是真起点。往回扩一次就能看到它们，扩到不再变为止（通常两轮）
    lower = _win_start
    for _ in range(10):
        _min_cycle = (db.query(sqlfunc.min(LeaderCycleSnapshot.cycle_start_date))
                      .filter(LeaderCycleSnapshot.date >= lower,
                              LeaderCycleSnapshot.date <= as_of).scalar())
        if not _min_cycle or _min_cycle >= lower:
            break
        lower = _min_cycle

    rows = (db.query(LeaderCycleSnapshot)
            .filter(LeaderCycleSnapshot.date >= lower,
                    LeaderCycleSnapshot.date <= as_of).all())
    if not rows:
        return {"as_of": as_of, "prev": None, "cohorts": [], "history": [], "series": [], "today_estimate": None, "state_counts": None,
                "formula_version": FORMULA_VERSION,
                "notes": ["窗口内没有生命周期快照", *base_notes]}

    snaps: Dict[str, list] = defaultdict(list)
    members: Dict[date, set] = defaultdict(set)      # 当天高标池 = 那天有快照行的票
    unsettled_days: set = set()
    for r in rows:
        snaps[r.stock_code].append(r)
        members[r.date].add(r.stock_code)
        if r.bar_settled is not True:
            unsettled_days.add(r.date)

    cal_all = get_trading_days(db, need_through=as_of) or []
    cal = [d for d in cal_all if d <= as_of]
    notes: List[str] = []
    if not cal:
        # 没日历就没法判"相邻交易日"，状态机会停在原地——如实说，不硬算
        notes.append("拿不到交易日历，生命周期无法推进")
        return {"as_of": as_of, "prev": None, "cohorts": [], "history": [], "series": [], "today_estimate": None, "state_counts": None,
                "formula_version": FORMULA_VERSION, "notes": notes + base_notes}

    # ── 收盘价：只排除**最新日期上**未结算的行 ──────────────────────────
    # 盘中价不能进赚钱效应——上午的浮动冒充当日结果。但「没标 is_settled」
    # ≠ 盘中价：2026-09-07 实测生产库，该字段 2026-05-28 才开始有值，更早的
    # 17 万行全是 False，那是**字段还不存在时写进去的收盘价**。
    #
    # 原来这里硬滤 is_settled=True，等于把半年前的历史一起扔掉，而且丢掉的
    # 样本跟时间强相关（越老丢得越多）——系统性偏向近期行情，不是随机损失。
    # `nullable=False, default=False` 让「不知道」在写入那一刻就被压成 False，
    # 读的时候分不出来；既然分不出，就只排除**能确定是活的**那一批。
    #
    # 口径必须跟 scripts/evaluate_lifecycle.py 的 Bars 一致——同一个「哪根 bar
    # 算数」的事实不能有两套判定。
    # ── **只取用得到的股票、日期、列** ──────────────────────────────────
    # 这里原来是 `db.query(StockDailySnapshot).filter(close_price.isnot(None)).all()`
    # ——**整张表**，生产 21 万行、每行 40+ 列的映射对象。2026-09-07 探针抓到：
    # 单次请求 +405MB / 11.95s，全站其余接口都在 20~40MB。
    #
    # 而这个函数只需要「池子里那几十只票、窗口那几十天、收盘价和结算标记」。
    # 下面三个 filter 把 21 万行削到几千个 tuple。
    #
    # 顺带一句自我记录：今天下午摘掉 is_settled 硬过滤（那个改动是对的）时，
    # 没注意到它同时还兼着"把 21 万行削到 3.8 万行"的副作用，于是这个接口的
    # 内存一下涨了 5 倍。**一个 filter 同时承担两个职责，删掉它的时候只想着
    # 其中一个。**
    win_start = min([d for d in dates if d <= as_of][-history_days:], default=as_of)
    pool_ids = [r.stock_id for rows_ in snaps.values() for r in rows_[:1]]
    sid = {i: c for i, c in db.query(Stock.id, Stock.code)
           .filter(Stock.id.in_(pool_ids)).all()} if pool_ids else {}
    px: Dict[str, Dict[date, float]] = defaultdict(dict)
    unsettled_kept = 0
    q = (db.query(StockDailySnapshot.stock_id, StockDailySnapshot.date,
                  StockDailySnapshot.close_price, StockDailySnapshot.is_settled)
         .filter(StockDailySnapshot.close_price.isnot(None),
                 StockDailySnapshot.date >= win_start,
                 StockDailySnapshot.date <= as_of))
    if pool_ids:
        q = q.filter(StockDailySnapshot.stock_id.in_(pool_ids))
    live_px: Dict[str, float] = {}       # 当日未结算的盘中价，只给「今日估算」用
    for stock_id, d_, close, settled in q.all():
        code = sid.get(stock_id)
        if not code:
            continue
        if d_ == as_of and settled is not True:
            # 今天还没收盘，这一行是活价格：**不进 px**（不能污染任何跨日统计），
            # 但单独留一份，用来给界面算一个明确标注为「盘中估算」的当日点
            live_px[code] = close
            continue
        px[code][d_] = close
        if settled is not True:
            unsettled_kept += 1
    if unsettled_kept:
        notes.append(
            f"历史里有 {unsettled_kept} 行快照没标 is_settled（该字段 2026-05-28 "
            "才开始有值）。它们按收盘价采用，只排除了今天未结算的行。")

    def _ret(code: str, a: date, b: date) -> Optional[float]:
        pa, pb = px.get(code, {}).get(a), px.get(code, {}).get(b)
        return (pb / pa - 1) * 100 if pa and pb and pa > 0 else None

    def _nth(ref: date, n: int) -> Optional[date]:
        try:
            i = cal.index(ref)
        except ValueError:
            return None
        return cal[i + n] if 0 <= i + n < len(cal) else None

    # ── 状态：**每只票一趟 replay，把窗口和 prev 一次算齐** ──────────────
    # 下面两处（当日 cohort、历史前瞻）用的是同一批日期，没有理由算两遍
    window = [d for d in dates if d <= as_of][-history_days:]
    prev = _nth(as_of, -1)
    need_days = sorted(set(window) | ({prev} if prev else set()))
    from .suspension_service import load_suspensions_by_code
    _susp = load_suspensions_by_code(db, list(snaps), since=cal[0] if cal else None)
    entered: Dict[date, Dict[str, str]] = {}
    states = _states_by_date(snaps, need_days, cal, _susp, members=members,
                             entered_out=entered) if need_days else {}

    # ── 当日 cohort：昨天的状态 → 今天的表现 ────────────────────────────
    cohorts = []
    if prev is None:
        notes.append("没有上一个交易日，当日 cohort 无法计算")
    else:
        by_state: Dict[str, List[float]] = defaultdict(list)
        for code, st in (states.get(prev) or {}).items():
            r = _ret(code, prev, as_of)
            if r is not None:
                by_state[st].append(r)
        for st, vals in by_state.items():
            cohorts.append({
                "state": st,
                "count": len(vals),
                "trimmed_avg_pct_change": _trimmed_mean(vals),
                "red_ratio": round(sum(1 for v in vals if v > 0) / len(vals), 3),
            })
        # 按涨幅从高到低；同分看红盘率。**算不出的（样本不足）永远沉底**——
        # 「不知道」不是「最低」，让它跟真的跌了的那组抢倒数第一是把空值当事实
        cohorts.sort(key=lambda c: (
            c["trimmed_avg_pct_change"] is None,
            -(c["trimmed_avg_pct_change"] or 0.0),
            -c["red_ratio"]))

    # ── 历史前瞻：过去 N 天所有该状态的股票日 → 之后 T+h ──────────────
    fwd: Dict[str, Dict[int, List[float]]] = defaultdict(lambda: defaultdict(list))
    # 逐日赚钱效应：**昨天处于某状态的票，今天的平均涨幅**。
    # 顺着 h=1 那一趟顺手攒起来，不额外 replay 一遍——replay 是这里最贵的一步。
    # 归到 nd（收益发生的那天），所以图上 09-07 那一点读作"昨天该状态的票今天涨了多少"
    daily: Dict[date, Dict[str, List[float]]] = defaultdict(lambda: defaultdict(list))
    for d in window:
        for code, st in (states.get(d) or {}).items():
            for h in HORIZONS:
                nd = _nth(d, h)
                if nd is None:
                    continue          # 窗口没走完，不用"目前为止"顶替
                r = _ret(code, d, nd)
                if r is None:
                    continue
                fwd[st][h].append(r)
                if h == 1:
                    daily[nd][st].append(r)
    history = []
    for st, per_h in fwd.items():
        item = {"state": st}
        for h in HORIZONS:
            vals = per_h.get(h) or []
            item[f"t{h}"] = round(median(vals), 2) if len(vals) >= MIN_N else None
            item[f"t{h}_n"] = len(vals)
            item[f"t{h}_win"] = (round(sum(1 for v in vals if v > 0) / len(vals), 3)
                                 if len(vals) >= MIN_N else None)
        history.append(item)
    history.sort(key=lambda x: -(x.get("t1_n") or 0))

    # **均值不是中位数。** 这条线要跟旧的「强势股均涨幅」可比，那条一直是均值；
    # 而且"昨日该状态的票今天平均涨了多少"本来问的就是均值。
    # n 一起给出去——n=1 的那天是一只票的涨幅，画成线看着跟 n=20 一样权威
    series = [
        {"trade_date": d.isoformat(),
         "values": {st: {"avg": round(sum(v) / len(v), 2), "n": len(v)}
                    for st, v in per_state.items() if v}}
        for d, per_state in sorted(daily.items())
    ]

    # ── 今日盘中估算：**不落库、不进 series、不进任何统计** ────────────────
    # 收盘之前 as_of 那天的行是活价格，上面已经把它挡在 px 之外——跨日统计一旦
    # 掺进盘中价，上午的浮动就会冒充当日结果。
    #
    # 但界面上「今天各组走成什么样」本身是有用的，只要它被明确标成估算。所以
    # 单独算一个点：昨天处于某状态的票 × 今天的**现价**涨幅。
    # is_estimate=True 一路带到前端，让它在图上和 tooltip 里都说得出自己是估算。
    today_estimate = None
    if live_px and prev:
        by_st: Dict[str, List[float]] = defaultdict(list)
        for code, st in (states.get(prev) or {}).items():
            base, cur = px.get(code, {}).get(prev), live_px.get(code)
            if base and cur and base > 0:
                by_st[st].append((cur / base - 1) * 100)
        if by_st:
            today_estimate = {
                "trade_date": as_of.isoformat(),
                "based_on": prev.isoformat(),
                "is_estimate": True,
                "values": {st: {"avg": round(sum(v) / len(v), 2), "n": len(v)}
                           for st, v in by_st.items()},
            }
            notes.append(
                f"曲线最后一点（{as_of}）是**盘中估算**：昨日各状态的票 × 今天的"
                f"现价涨幅。今天还没收盘，这个点不写库、不进任何跨日统计，"
                f"收盘后会被真实值取代。")

    state_counts = _state_counts(window, states, entered, members, as_of_unsettled=as_of in unsettled_days)
    return {"as_of": as_of, "prev": prev, "formula_version": FORMULA_VERSION,
            "cohorts": cohorts, "history": history, "series": series,
            "today_estimate": today_estimate, "state_counts": state_counts,
            "notes": notes + base_notes}


POOL_SCOPE = "高标池 = 近 60 个交易日最高连板 ≥ 4（不含 ST、退市整理期、北交所），每天的成员不一样"


def _state_counts(window: List[date], states: Dict[date, Dict[str, str]],
                  entered: Dict[date, Dict[str, str]], members: Dict[date, set],
                  as_of_unsettled: bool = False) -> dict:
    """
    逐日各状态的只数（2026-11-15 用户提：标杆穿越成功之后一批模仿，模仿规模够大时往往是
    短期顶部——先把「各状态有多少只」摆出来看）。**只是计数，不打分、不判见顶。**

    · `pool` = 当天高标池的只数（那天有快照行的票）。池子大小每天在变，只数要跟它一起看。
    · `counts` = 当天处于该状态的只数（存量）；当天判不出来的用最近一次有效状态，跟上面
      赚钱效应同一个口径。没有周期 / 判不出来又没有有效状态的，只算进 pool。
    · `entered` = 当天刚转入该状态的只数（增量）。
    · 最新那天有未收盘的快照行（盘中跑过日更）就**不出那个点**：状态机对未结算的行判
      UNKNOWN、退回昨天的状态，那天的「只数」其实是昨天的，画出来就是拿昨天冒充今天。
      只看最新那天：bar_settled 只有当天盘中跑才会是 False / 空，历史行都是 True。
    """
    from collections import Counter
    series, skipped = [], []
    for d in window:
        if as_of_unsettled and d == window[-1]:
            skipped.append(d.isoformat())
            continue
        st = states.get(d) or {}
        series.append({"trade_date": d.isoformat(), "pool": len(members.get(d, ())),
                       "counts": dict(Counter(st.values())),
                       "entered": dict(Counter((entered.get(d) or {}).values()))})
    return {"scope": POOL_SCOPE, "series": series, "skipped_unsettled": skipped}
