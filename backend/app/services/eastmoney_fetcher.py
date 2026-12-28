"""
行情数据抓取层。

封装东方财富公开 API（主力）及 AkShare/新浪财经（备用），提供：
  - fetch_main_board_stocks()     获取 A 股全市场股票列表（沪主板/科创板 + 深主板/创业板）
  - fetch_kline()                 拉取单股 N 日 K 线
  - fetch_klines_batch()          并发批量拉取 K 线

涨跌停幅度（2026-07-06新规后，ST/*ST均跟同板块非ST规则一致，不再单独更小；
已用WebSearch核实新浪财经/澎湃新闻/证券时报等多个独立信源，2026-08-25更新）：
  - 主板（600/601/603/605, 000/001/002/003）：±10%（含ST/*ST）
  - 科创板（688）、创业板（300/301）：±20%（含ST/*ST）
  - 北交所：±30%（含ST/*ST）
  - 炸板判断：当日最高价触及涨停价，但收盘未封板

股票列表主力是 AkShare/新浪（约 30s），AkShare 失败才退到东方财富 clist。
"""
import httpx
import math
import time
import random
import string
import threading
from contextlib import contextmanager
from datetime import date, datetime, time as dtime, timedelta, timezone
from dataclasses import dataclass, field
from typing import List, Dict, Sequence, Set, Tuple, Optional, Callable
from concurrent.futures import ThreadPoolExecutor, as_completed

HEADERS = {
    "Referer": "https://quote.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}

# 全市场列表 clist 的主机，push2delay 在前：2026-11-08 本机实测 push2 的 clist 回
# 302 空包、push2delay 正常（09-04 生产上 push2 列表端点也整片 502 过，见 ULIST_HOSTS）。
# push2delay 只是行情延迟；用到这份列表的地方目前只取代码和名字。
CLIST_HOSTS = ("push2delay.eastmoney.com", "push2.eastmoney.com")
# **单页上限 100 条**：2026-11-08 实测 pz=200 / pz=500 都只回 100。按 pz=200 翻页、
# "不满 200 条就停"的写法每个市场只拿得到第 1 页
CLIST_PAGE_SIZE = 100
CLIST_PAGE_TRIES = 4
_CLIST_BACKOFF = (1.0, 3.0, 6.0)
from .rate_limiter import AdaptiveRateLimiter, Outcome  # noqa: E402

KLINE_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
_WARMUP_URL = "https://quote.eastmoney.com/zs000001.html"


@contextmanager
def _warmed_client(headers: dict = HEADERS, timeout: int = 15, tag: str = ""):
    """
    push2his.eastmoney.com 的行情接口对"冷连接直接打接口"会静默丢弃请求
    （TLS 握手、HTTP 请求都正常发出，服务器不返回任何响应），但同一个
    连接/会话如果先访问过一次普通网页，紧接着再请求接口就能正常拿到数据
    ——跟具体 cookie 内容无关，只是需要连接不是"冷启动直接打 API"。
    用法与 httpx.Client 一致：`with _warmed_client() as client: ...`。
    预热请求失败不阻断——后续请求仍按原样尝试，失败自有上层重试/兜底处理。

    tag 仅用于日志前缀，方便确认这版代码是否真的在跑、以及预热本身
    是否成功（和后面接口请求是否成功分开看，出问题时才能定位到底是
    预热没生效、还是预热成功了但接口依然被拒）。
    """
    label = f"[warmup{f':{tag}' if tag else ''}]"
    with httpx.Client(headers=headers, timeout=timeout, follow_redirects=True) as client:
        try:
            r = client.get(_WARMUP_URL)
            print(f"{label} 预热请求完成 status={r.status_code} len={len(r.content)}", flush=True)
        except Exception as e:  # noqa: BLE001
            print(f"{label} 预热请求失败（不阻断，继续按原样尝试正式请求）: {type(e).__name__}: {e}", flush=True)
        yield client


_thread_local = threading.local()


def _thread_warmed_client(headers: dict = HEADERS, timeout: int = 15) -> httpx.Client:
    """
    单只股票 K 线请求量小、但批量并发拉取时数量很大（可达上百只），如果
    每只股票都单独预热一次连接（额外一次网页请求），批量拉取会成倍变慢。
    这里改为每个工作线程只预热一次、同一线程后续请求复用同一个 Client——
    ThreadPoolExecutor 的每个线程在一次 fetch_klines_batch 调用内会处理
    多只股票，预热成本被摊薄到接近可忽略。
    Client 不主动关闭，随线程结束由 GC 回收（线程是短生命周期的批量任务
    线程，不会无限累积）。
    """
    client = getattr(_thread_local, "client", None)
    if client is not None:
        return client
    client = httpx.Client(headers=headers, timeout=timeout, follow_redirects=True)
    tid = threading.get_ident()
    try:
        r = client.get(_WARMUP_URL)
        msg = f"[warmup:thread-{tid}] 预热请求完成 status={r.status_code} len={len(r.content)}"
        print(msg, flush=True)
        _w2s_log("QUOTE", msg)
    except Exception as e:  # noqa: BLE001
        msg = f"[warmup:thread-{tid}] 预热请求失败（不阻断，继续按原样尝试正式请求）: {type(e).__name__}: {e}"
        print(msg, flush=True)
        _w2s_log("QUOTE", msg)
    _thread_local.client = client
    return client

# 纳入范围：主板 + 科创板(688) + 创业板(300/301)
# 排除：北交所(8xxxxx)
SH_INCLUDED_PREFIXES = ("600", "601", "603", "605", "688")
SZ_INCLUDED_PREFIXES = ("000", "001", "002", "003", "300", "301")

# 高幅涨跌停代码前缀（±20%）
_HIGH_LIMIT_PREFIXES = ("688", "300", "301")

# 北交所代码前缀（43/83/87/88/920… 东财 secid 用 market=0，腾讯用 bj 前缀，涨跌停 ±30%）
_BJ_PREFIXES = ("4", "8", "92")


def quote_prefix(code: str, market: int) -> str:
    """
    腾讯/新浪行情与K线接口的交易所前缀：sh / sz / **bj**。

    2026-08-28 生产事故：920087（秋乐种业，北交所）连续三跑拿不到行情。三家实测
    腾讯 `bj920087` 正常、新浪 `bj920087` 正常、东财 `0.920087` 返回 302——可我们
    偏偏一只都没拿到，最后落到东财兜底吃了三次 502。
    根因是 _fetch_quotes_sina 和 fetch_today_pct_sina 各写了一份
    `prefix_map = {1: "sh", 0: "sz"}`，**没有 bj 这一支**，北交所被拼成 `sz920087`，
    新浪回一个空串 `var hq_str_sz920087="";`——不报错、不抛异常，只是没数据。

    这是"同一个市场事实只能有一套判定函数"在本仓库的第五次违反（前四次：
    build_kline_bar / exact_limit_price / bar_is_settled / thscode_suffix）。
    文件里明明已经有 _is_bj_code 了，这两处却各自又写了一份二分映射。
    """
    if _is_bj_code(code):
        return "bj"
    return "sh" if market == 1 else "sz"


def market_int(market: Optional[str], code: str = "") -> int:
    """
    `Stock.market` 的字符串标签 → 行情/K线接口用的数字 market（1=SH，0=SZ/BJ）。
    `market_label` 的逆函数。

    2026-09-02 抽出来，是因为它在生产上真的咬人了：全仓 **8 处** 手写这个映射，
    7 处写的是 `1 if market == "SH" else 0`，只有 `_settle_dropped_out_snapshots`
    写成了 `0 if st.market == "SH" else 1` —— **反的**。

    后果：掉出候选池的股票补结算时，SH 股被拼成 `sz600xxx`、SZ 股被拼成 `sh00xxx`，
    腾讯/新浪两边都取不到数，于是 2026-08-31 那次实跑
    「[掉出池补结算] 结算 0 只，拿不到数据清空 42 只」——42 只股票的收盘价、涨跌幅、
    换手率被整片清成 NULL。清空逻辑本身是对的（不能让盘中价冒充收盘价），错在压根
    没问对地方就先清了。

    北交所（4/8/92 开头）返回 0：东财 secid 也用 market=0，而腾讯/新浪那三条路都是
    先 `_is_bj_code(code)` 短路走 bj 前缀，这个数字轮不到。传 code 只为让 BJ 这一支
    显式可见，不传也不影响现有两市。

    这是"同一个市场事实只能有一套判定函数"的第 6 次违反（前五次：build_kline_bar /
    exact_limit_price / bar_is_settled / thscode_suffix / quote_prefix）。前几次都是
    "两套算法算出不同结果"，这次更隐蔽——**8 份拷贝里只有 1 份是错的**，另外 7 处
    正确的存在反而让人以为这个映射没问题。
    """
    if code and _is_bj_code(code):
        return 0
    return 1 if (market or "").upper() == "SH" else 0


def market_label(code: str, market: int) -> str:
    """
    东财的数字 market + 代码 → 存进 Stock.market 的字符串标签。

    2026-08-27 加 BJ：原来各处都写死 `"SH" if market == 1 else "SZ"`，北交所
    （4/8/92 开头，东财 secid 也用 market=0）因此全被标成了 SZ。

    取数链路其实不受影响——腾讯/新浪/东财三条路都是先 `_is_bj_code(code)` 按代码
    前缀判、再看 market，北交所短路走 bj 前缀，那个字段轮不到。真正咬人的是
    **拿它去拼别的东西**：920895 被拼成 `920895.SZ` 发给 fuyao，直接 Unknown
    thscode（见 fuyao_dump.thscode_suffix）；以及展示——前端拿到的交易所是错的。

    判定复用 _is_bj_code，跟涨跌停(±30%)、K线前缀同一套。
    """
    if _is_bj_code(code):
        return "BJ"
    return "SH" if market == 1 else "SZ"


class ResponseNotJSON(ValueError):
    """
    响应解析不出 JSON。**刻意继承 ValueError**——被替换掉的 json.JSONDecodeError
    本身就是 ValueError 的子类，全仓库有十几处 `except ValueError` / `except
    (ValueError, IndexError)` 之类的窄捕获（见 :161 :285 :552 :726 …）。如果这里改抛
    RuntimeError，那些地方就再也接不住，异常会从原本被兜住的位置漏出去——一个
    "改善诊断"的提交把可恢复的解析失败升级成崩溃，正是本仓库 2026-08-26 那次
    "兜底路径自己崩了"的翻版。继承 ValueError 就是纯增量：老的捕获照样生效，
    错误消息变得能查。
    """


def json_or_explain(resp, what: str = ""):
    """
    resp.json()，但解析失败时抛出**说得清是怎么回事**的错误。

    裸 resp.json() 失败只会给你一句 `Expecting value: line 1 column 1 (char 0)`——
    那句话的信息量是零：分不清 403、空响应、还是返回了 HTML 错误页。生产上五个
    指数每跑一次就报五行这个，报了几周没人能查（2026-08-27 用户提出）。
    带上 HTTP 状态码和 body 开头，一眼能分辨：
      · HTTP 403/451 + HTML     → 被拦
      · HTTP 200 + body 0 字节  → 空响应，多半是限流的静默表现
      · HTTP 200 + 有内容但非JSON → 接口变了或返回了别的格式
    """
    try:
        return resp.json()
    except ValueError:
        body = (resp.text or "")[:100].replace("\n", " ")
        raise ResponseNotJSON(
            f"{what}HTTP {resp.status_code}，body {len(resp.content)} 字节"
            + (f"：{body!r}" if body else "（空）")
        ) from None


def _num_or_none(v) -> Optional[float]:
    """
    东财对停牌 / 无数据的字段返回字符串 "-"。转不出来就是 None，**不是 0**
    ——0 在这里意味着"流通市值为零"，跟 turnover_rate=0.0 是同一类错。
    """
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f > 0 else None


def _float_or_none(v) -> Optional[float]:
    """
    跟 _num_or_none 一样把 "-" / 缺失转成 None，但**保留 0 和负数**——涨跌幅可以是
    0 和负数；停牌股东财给的换手率就是 0.0（没成交），那是真值不是"不知道"。
    """
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _is_bj_code(code: str) -> bool:
    return code.startswith(_BJ_PREFIXES)


@dataclass
class StockBasicInfo:
    """从行情接口获取的股票基础信息（每日刷新）"""
    code: str
    name: str
    market: int               # 1=SH, 0=SZ
    is_st: bool
    # 今日涨跌幅 % / 今日换手率 %。东财 clist 路径：停牌股涨幅是 None（东财给 "-"），
    # 换手率取 f8（**f10 是量比**，2026-11-08 前这里一直把量比当换手率）。
    # AkShare 主力路径和各处手工构造仍写 0.0 占位——目前全仓没有任何地方读这两个字段
    pct_change: Optional[float]
    turnover_rate: Optional[float]
    listing_date: date | None = None  # 上市日期（AkShare 备用路径可获取；东方财富路径为 None）
    # 流通市值（元）与最新价。用来推算流通股本 → 换手率。
    # None = 这条路径没给（AkShare 备用路径、以及各处手工构造的 info），
    # **不是 0** —— 0 会被当成"这只票流通市值为零"，那是 turnover_rate=0.0 那类错
    float_market_cap: float | None = None
    last_price: float | None = None


@dataclass
class KLineBar:
    """单根 K 线（临时对象，计算后不存入 DB）

    turnover_rate 是 Optional 且 **None 表示"这个数据源不提供换手率"，不是"换手率
    是0%"**（2026-08-25改）。腾讯/新浪的K线接口都没有换手率字段，此前两个解析器
    都写 turnover_rate=0.0 顶替，而腾讯正是当前K线主力源——结果就是生产库里每一
    天每只股票的换手率全是0.0，情绪分里的 `turnover*0.8`、龙头分里的
    `turnover_bonus`、以及5日/20日换手趋势全部长期恒为0，一个本该参与打分的因子
    事实上已经死掉很久，却因为"0是个合法数字"而完全没有报错、没人发现。
    这是本仓库反复出现的同一类问题：**用0表达"不知道"**。
    """
    date: date
    open_price: float
    close_price: float
    high_price: float
    low_price: float
    pct_change: float
    turnover_rate: Optional[float]
    is_limit_up: bool = False
    is_limit_down: bool = False
    is_broken_board: bool = False  # 炸板
    is_one_word_limit_up: bool = False    # 一字板涨停（全天最低价未跌破涨停价）
    is_one_word_limit_down: bool = False  # 一字板跌停（全天最高价未涨破跌停价）

    # 成交量（股）/ 成交额（元）。2026-09-03 接入——**数据一直都在，只是没接住**：
    # fuyao dump 的 parquet 本来就有 volume/turnover 两列，load_bars 只是 read_table
    # 时没选；腾讯 K 线每行的 row[5] 同样被解析器直接丢掉。零新增请求。
    #
    # **两个源的量不可混入同一序列**：dump 是未复权，腾讯是 qfq 前复权，而复权会
    # 同时调整价和量。这跟收盘价的两口径问题是同一件事，用同样的纪律——
    # volume_source 记下这根 bar 的量来自哪条路，下游要比较时先看口径。
    #
    # None 表示"这个源没给"，不是 0。turnover_rate 那一版就是用 0.0 顶替"不知道"，
    # 结果全市场换手率长期恒为 0、情绪分里的因子事实上死掉很久却没人发现。
    volume: Optional[float] = None        # 成交量（股）
    amount: Optional[float] = None        # 成交额（元）
    volume_source: Optional[str] = None   # "dump"(未复权) | "tencent"(qfq) | None


def _should_include_stock(code: str, market: int) -> bool:
    """判断是否在抓取范围内（主板 + 科创板 + 创业板，排除北交所）"""
    if market == 1:  # 沪
        return code.startswith(SH_INCLUDED_PREFIXES)
    else:            # 深
        return code.startswith(SZ_INCLUDED_PREFIXES)


def get_limit_pct(code: str, is_st: bool) -> float:
    """
    返回该股票的涨跌停**判定容差阈值**（9.90/19.90/29.90，比真实规则少
    0.1个百分点）——专给"这根K线today是不是涨停/跌停/炸板"这类容差判断用
    （浮点取整误差可能让真实10%涨停算出9.998%这种情况，用9.90做阈值才不会
    漏判），不是真实的交易所涨跌幅规则本身。

    2026-08-23起：如果要算的是涨停价/跌停价/压力止损这类**真实价格**，必须用
    下面的 get_actual_limit_pct()，不能用这个——外部评审指出 w2s_refresh_service.py
    此前直接拿这个容差阈值去算 limit_price/limit_room/stress_stop，导致这几个
    值系统性比真实规则小0.1个百分点（比如主板算成9.9%涨停而不是10%），已修复。

    2026-08-25修复真实规则bug（外部评审指出、已用WebSearch核实多个独立信源，
    非chatgpt.com转发链接那种不可信来源）：沪深交易所自2026-07-06起，主板
    ST/*ST涨跌幅由5%上调至10%，与主板普通股规则完全一致；创业板/科创板/
    北交所的ST股本来就跟本板块非ST规则一致（20%/30%，从未有过单独更严格的
    ST规则）。也就是说这个新规生效后，is_st对任何板块的涨跌幅百分比都不再
    产生区分——is_st参数因此保留（call site兼容/未来如需要按trade_date还原
    历史规则时备用），但不再参与判断。这里只反映"当前"生效的规则，不做历史
    日期区分（K线解析这块本来就是拿当前阈值统一套用整个历史窗口，是本仓库
    一直以来的既有简化，不是这次新引入的；如果以后要精确到"哪天用哪天的
    规则"，需要单独把trade_date也参数化，这次没做，范围太大）。
    """
    if _is_bj_code(code):
        return 29.90  # 北交所 ±30%（含ST，同板块规则）
    if code.startswith(_HIGH_LIMIT_PREFIXES):
        return 19.90  # 科创板 / 创业板 ±20%（含ST，同板块规则）
    return 9.90       # 主板 ±10%（含ST，2026-07-06新规后与非ST一致）


def get_actual_limit_pct(code: str, is_st: bool) -> float:
    """
    返回该股票**真实**的涨跌停幅度规则（10/20/30），不含判定容差。
    算涨停价/跌停价/剩余空间/压力止损这类需要真实价格的场景用这个，不要用
    get_limit_pct()（那个是给K线涨跌停/炸板判定用的容差阈值，会系统性偏小
    0.1个百分点）。

    is_st 不再改变返回值——原因见 get_limit_pct() 的 2026-08-25 修复说明
    （2026-07-06新规后主板ST已跟主板非ST规则一致，其余板块ST本来就没有
    单独更严格的规则）。
    """
    if _is_bj_code(code):
        return 30.0  # 北交所 ±30%（含ST，同板块规则）
    if code.startswith(_HIGH_LIMIT_PREFIXES):
        return 20.0  # 科创板 / 创业板 ±20%（含ST，同板块规则）
    return 10.0      # 主板 ±10%（含ST，2026-07-06新规后与非ST一致）


def _parse_kline_bar(line: str, is_st: bool = False, limit_pct: float = 9.90) -> KLineBar | None:
    """
    解析单行 K 线字符串。
    格式：日期,开盘,收盘,最高,最低,成交量,成交额,振幅,涨跌幅,涨跌额,换手率
    limit_pct 由调用方根据股票代码传入（主板 9.90，科创/创业 19.90，北交所 29.90；
    ST 2026-07-06新规后跟同板块非ST规则一致，不再是单独更小的容差，见get_limit_pct()）。
    """
    parts = line.split(",")
    if len(parts) < 11:
        return None
    try:
        dt = date.fromisoformat(parts[0])
        open_p  = float(parts[1])
        close_p = float(parts[2])
        high_p  = float(parts[3])
        low_p   = float(parts[4])
        pct     = float(parts[8])
        turnover = float(parts[10])
    except (ValueError, IndexError):
        return None
    return build_kline_bar(
        dt=dt, open_p=open_p, close_p=close_p, high_p=high_p, low_p=low_p,
        pct=pct, turnover=turnover, is_st=is_st, limit_pct=limit_pct,
    )


def exact_limit_price(prev_close: float, actual_limit_pct: float, is_up: bool) -> float:
    """
    交易所真实涨/跌停价 = 四舍五入到分(前收 × (1 ± 实际涨跌幅限制/100))。

    2026-08-25抽出来做唯一口径。此前"涨停价"这个概念在仓库里有三种算法各自为政：
      · 涨跌停判定：round(prev*(1+(limit_pct+0.1)/100), 2) —— 对的
      · 炸板判定：  prev*(1+limit_pct/100)*0.999          —— 错的
      · 反推收盘价：Decimal + ROUND_HALF_UP                —— 对的
    第二个用的 limit_pct 是**K线判定容差**(9.90)而不是真实规则(10.0)，再乘 0.999，
    等效阈值只有 +9.79%——一只盘中最高只冲到 +9.85%、从没碰过涨停价的股票会被
    判成"炸板"。而炸板在风险分里是 近3日每次 +28 分、龙头分里 -12 分，是全仓库
    单笔权重最大的惩罚项之一，这个 0.2 个百分点的宽松带正好覆盖"冲高回落"这类
    最常见形态，误判代价很高。
    用 Decimal + ROUND_HALF_UP 贴近交易所"四舍五入"惯例（Python 内置 round() 是
    银行家舍入，5 会向偶数靠，跟交易所规则不一致）。
    """
    from decimal import Decimal, ROUND_HALF_UP

    signed = actual_limit_pct if is_up else -actual_limit_pct
    prev_d = Decimal(str(prev_close))
    factor = Decimal("1") + Decimal(str(signed)) / Decimal("100")
    return float((prev_d * factor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def board_streaks(bars: Sequence["KLineBar"], *, down: bool = False,
                  calendar: Optional[Sequence[date]] = None) -> List[tuple]:
    """
    把 bar 序列切成连板段：[(起始下标, 结束下标, 段内连板数), ...]。

    ## calendar 不是可选的装饰，是正确性的前提

    2026-09-04 实测：603065 宿迁联盛 06-03~06-12 被数成 **6 连板**，而补齐快照
    空洞之后真实序列是

        06-03 涨停  06-04 +3.46%  06-05 涨停  06-08 -1.05%
        06-09 涨停  06-10 涨停    06-11 +8.04%  06-12 涨停

    最长连板是 **2**。之所以数成 6，是因为那几个**非涨停日在库里没有行**——
    它们一消失，五个涨停日在数组里就挨在了一起。

    传入 calendar（交易日历）之后，相邻两根 bar 在日历上不相邻就断开连板段：
    中间那天可能涨停也可能没涨停，**我们不知道**，而"不知道"不能算作连续。
    这个方向是保守的：宁可少算连板，也不要凭空造出一段不存在的连板——后者会
    把股票错误地送进高标池，还会抬高"市场投机高度"这个指标本身。

    不传 calendar 时退回旧行为（按数组相邻），但那**只在确知序列无空洞时才对**。

    这是"数组下标相邻 ≠ 交易日相邻"在本仓库的第三次现形（前两次：状态机的
    「连续两个 observation」、快照空洞脚本的复权校验）。见 DATA_SOURCES 坑 16。

    2026-09-04 从 leader_cycle_service 抽上来共用。抽之前 screening_service 手写了
    一遍自己的计数循环，两套实现对同一批 bar 得出不同的连板数——见
    max_board_in_window 的 docstring。这是本仓库第 8 次撞上"同一个市场事实两套判定
    函数"，前七次是涨跌停判定、涨跌停价、结算判定、THS后缀、行情前缀、市场编号、
    RS板块。规律很稳定：只要允许存在第二个实现，它迟早会跟第一个分叉。
    """
    hit = (lambda b: b.is_limit_down) if down else (lambda b: b.is_limit_up)
    pos = {d: i for i, d in enumerate(calendar)} if calendar else None

    def _adjacent(a, b) -> bool:
        """a、b 两根 bar 是不是相邻交易日。没有日历就只能假设是（旧行为）。"""
        if pos is None:
            return True
        ia, ib = pos.get(a.date), pos.get(b.date)
        return ia is not None and ib is not None and ib - ia == 1

    out, start, run = [], None, 0
    for i, b in enumerate(bars):
        # 跟上一根不相邻 → 中间有我们看不见的交易日，连板段必须在这里断开
        if start is not None and not _adjacent(bars[i - 1], b):
            out.append((start, i - 1, run))
            start, run = None, 0
        if hit(b):
            if start is None:
                start = i
            run += 1
        elif start is not None:
            out.append((start, i - 1, run))
            start, run = None, 0
    if start is not None:
        out.append((start, len(bars) - 1, run))
    return out


def max_board_in_window(
    bars: Sequence["KLineBar"], window: int = 60, *, down: bool = False,
    calendar: Optional[Sequence[date]] = None,
) -> tuple:
    """
    近 window 根 bar 内的最高连板数，返回 (板数, 是否可能被数据边界截断)。

    **连板段横跨窗口边界时算整段，不算被切剩的那截。** 这是 2026-09-04 实测出来的
    错：603065 宿迁联盛 06-03~06-12 连 6 板，到 09-04 时这段的起点在 63 个交易日前、
    终点在 60 个交易日内。旧实现 `bars[-60:]` 从中间把这段切开，数出 2 板，于是
    "近60日最高连板"报了 2——而这个数不描述任何真实的东西：它既不是这只票的连板
    高度（6），也不是任何一段真实的连板（被切出来的残段不是一段更短的连板）。

    同期 identify_leader_cycle 扫的是全段，报 6 板。同一批 bar、同一个 is_limit_up
    字段，两个数字。这也解释了强势池那批"口径不符"：东财报 >=4、我们报 <4，不是
    对方口径松，是我们在窗口边界上把段切碎了。

    连板段是一个**原子事件**，它要么发生过要么没有，不存在"发生了 2/6"。所以只要
    段与窗口有交集就算整段。代价是段起点最多比窗口早一个段长，这远好过系统性低估。

    第二个返回值：被计入的段顶到了 bars[0]，说明更早的涨停可能压根没拉进来，这个
    数**只是下界**。跟 peak_board_confident 一样，宁可说"可能偏低"也不给假的确信。
    """
    if not bars:
        return 0, False
    lo = max(0, len(bars) - window)
    best, truncated = 0, False
    for start, end, run in board_streaks(bars, down=down, calendar=calendar):
        if end < lo:                 # 整段都在窗口之前，不算
            continue
        best = max(best, run)
        if start == 0:               # 顶到数据边界，更早的涨停没拉到
            truncated = True
    return best, truncated


def build_kline_bar(
    *, dt: date, open_p: float, close_p: float, high_p: float, low_p: float,
    pct: float, turnover: Optional[float], is_st: bool = False, limit_pct: float = 9.90,
    prev_close: float | None = None,
    volume: Optional[float] = None, amount: Optional[float] = None,
    volume_source: Optional[str] = None,
) -> KLineBar:
    """
    由一组 OHLC + 涨跌幅 + 换手率构造一根 KLineBar，含涨跌停/炸板/一字板判定。

    2026-08-25 从 _parse_kline_bar 里抽出来共用：kline_bar_from_quote() 需要用
    实时行情补一根"今日"K线（K线接口当日拉取失败时的兜底），这两条路径必须用
    完全同一套涨跌停判定，否则同一只股票会因为"这根bar是从哪个源来的"得出不同
    的涨停结论——正是这种脱节造成了凯莱英那次生产事故。

    prev_close 传入时直接用（实时行情有权威昨收字段）；传 None 时按老办法从
    close/pct 反推（K线接口不给昨收，只能这么算）。
    """
    # ── 使用实际价格判断涨跌停（比单纯 pct 阈值更准确）────────────────────────
    # 交易所规则：涨跌停价 = round(前收盘 × (1 ± board_limit/100), 2)
    # pct 由东方财富 API 返回，精确到 2 位小数，据此反推前收盘近似值。
    # actual_limit = limit_pct + 0.1：9.90→10.0, 19.90→20.0, 29.90→30.0（ST走同板块
    # 阈值，2026-07-06新规后不再单独更小，这里不需要再为ST单独举例）
    if prev_close is None and close_p > 0 and abs(pct) < 99.9:
        prev_close = close_p / (1 + pct / 100)   # K线接口不给昨收，只能反推
    actual_limit = limit_pct + 0.1
    lu_price = None
    if prev_close and prev_close > 0 and close_p > 0:
        lu_price = exact_limit_price(prev_close, actual_limit, is_up=True)
        ld_price = exact_limit_price(prev_close, actual_limit, is_up=False)
        # 容差 0.005：规避浮点取整（如 51.699 vs 涨停价 51.70）导致漏判
        is_lu = close_p >= lu_price - 0.005
        is_ld = close_p <= ld_price + 0.005
    else:
        prev_close = 0.0
        is_lu = pct >= limit_pct
        is_ld = pct <= -limit_pct

    # 炸板判断：盘中最高价确实触及了真实涨停价，但收盘没封住。
    # 2026-08-25修正：此前这里用的是 prev*(1+limit_pct/100)*0.999，即判定容差
    # 9.90% 再打个 0.999 折 ≈ +9.79%，比真实涨停价低了 0.2 个百分点，冲高到
    # +9.8% 从没碰过涨停板的股票会被误判炸板（详见 exact_limit_price 注释）。
    # 现在跟涨停判定共用同一个 lu_price，同一个事实只有一套价格口径。
    if not is_st and not is_lu and lu_price is not None:
        is_broken = high_p >= lu_price - 0.005
    else:
        is_broken = False

    # 一字板：涨停且全天最低价未跌破涨停价（涨停时收盘=涨停价，low>=close 即全天一字）；
    # 跌停对称：全天最高价未涨破跌停价（high<=close）
    is_one_word_up = is_lu and low_p > 0 and low_p >= close_p - 0.005
    is_one_word_down = is_ld and high_p > 0 and high_p <= close_p + 0.005

    return KLineBar(
        date=dt,
        open_price=open_p,
        close_price=close_p,
        high_price=high_p,
        low_price=low_p,
        pct_change=pct,
        turnover_rate=turnover,
        is_limit_up=is_lu,
        is_limit_down=is_ld,
        is_broken_board=is_broken,
        is_one_word_limit_up=is_one_word_up,
        is_one_word_limit_down=is_one_word_down,
        volume=volume, amount=amount, volume_source=volume_source,
    )


def kline_bar_from_quote(
    quote: "StockQuote", code: str, is_st: bool, expect_date: date,
) -> "KLineBar | None":
    """
    用实时行情快照构造 expect_date 这一天的 KLineBar，给"K线接口当日那一根拉不到"
    做定向兜底。无法可信构造时返回 None。

    2026-08-25新增。此前 daily_update 遇到今日K线拉取失败是"降级用历史"——直接拿
    上一根旧bar当今天用，于是收盘价/涨幅/换手率/连板数/各种评分全都是旧的却盖着
    今天的日期（凯莱英那次生产事故的根因）。补一根真的当日bar比事后再去修某几个
    字段干净得多：窗口统计、龙头分、连板数这些全部自动算对，不需要在下游一个个
    字段打补丁。

    严格拒绝的三种情况（宁可没有，不要假的）：
      1. quote.trade_date != expect_date —— 包括 None（数据源没给日期）。不校验
         日期就等于用一个可能同样过期的源去修另一个过期的源。
      2. 没有可信现价或昨收 —— 涨跌停判定完全依赖昨收，缺了只能瞎猜。
      3. 停牌（价格<=0）。

    换手率一律置 None，**即使腾讯这一路的行情其实带了真实换手率**（2026-08-25
    的刻意决定）。理由：这根bar是在顶替K线接口那一根，而当前K线主力源（腾讯/
    新浪）本来就不提供换手率、全市场每只股票的换手率长期都是缺失的。如果只有
    "K线拉取失败、走了行情兜底"的这少数几只带上真实换手率，它们就会凭空多拿到
    情绪分里的 `turnover*0.8`（高换手股可达+16）和龙头分里的 turnover_bonus
    (+5)，等于"数据源恰好走了哪条路"变成了打分优势——龙头分/情绪分是拿来做
    横向排序和板块均值的，来源不一致造成的系统性偏差比少一个因子更有害，而且
    "拉取失败反而加分"这个方向本身就说不通。
    换手率要恢复成一个真正参与打分的因子，应该是给**所有**候选统一补齐，那是
    一个会改变全市场评分分布的产品决策，不能顺手夹带在一次数据契约修复里。
    """
    if quote.trade_date != expect_date:
        return None
    price, prev_close = quote.price, quote.prev_close
    if not price or price <= 0 or not prev_close or prev_close <= 0:
        return None
    # 当天零成交 = 没交易（停牌），不是「涨跌 0」。上面「停牌（价格<=0）」那条拦不住：
    # 腾讯对停牌股报的现价就是昨收、成交量 0。2026-09 龙版传媒 09-09~09-11 停牌，就这样
    # 被写成三根「涨跌 0、成交量 0」的假 bar——占掉窗口位置，还被龙头周期当成三次观测。
    # 盘前那一跑没有集合竞价成交的票也会落到这里：本来就是盘中值，不补没有损失
    if quote.volume is not None and quote.volume <= 0:
        return None
    pct = quote.pct_change
    if pct is None:
        pct = round((price - prev_close) / prev_close * 100, 2)
    return build_kline_bar(
        # 成交量跟着 close 走，**不单独发明一条"干脆不要"的规矩**（2026-09-03 补）。
        # 当初没接是担心"盘中 quote 的量是半日累计，写成全天量就是盘中值冒充终值"
        # ——可 close_price 有一模一样的问题，而它的解法不是不写，是跟着
        # close_pct_fresh 走、收盘后拿不到就清空。量沿用同一套纪律即可。
        # 不接反而更糟：dump 没有当日数据，今天那根 bar 正是走这条路补的，
        # 结果生产上 leader_cycle_snapshots 的 volume 全空。
        #
        # amount 仍然不给：quote 里没有可靠的成交额，不拿 volume×price 估算。
        volume=quote.volume, amount=None,
        volume_source="quote" if quote.volume else None,
        dt=expect_date,
        open_p=quote.open if quote.open and quote.open > 0 else price,
        close_p=price,
        # 高开低价缺失时退回现价：会让炸板/一字板判定偏保守（不会误报），
        # 比用0导致 is_one_word 恒假、is_broken 乱判要安全。
        high_p=quote.high if quote.high and quote.high > 0 else price,
        low_p=quote.low if quote.low and quote.low > 0 else price,
        pct=pct,
        turnover=None,          # 见上面 docstring：刻意不带，避免来源相关的打分偏差
        is_st=is_st,
        limit_pct=get_limit_pct(code, is_st),
        prev_close=prev_close,
    )


def kline_bar_from_prompt_row(r: dict, code: str, is_st: bool, d: date) -> "KLineBar | None":
    """
    选股 prompt 的一行（prompt_api.parse_row / parse_row_on 的字典）→ d 那天的 KLineBar（2026-11-27 抽出来，
    日更补当日 bar、补历史缺口和涨停雷达刷新共用）。数据日期（列名里的日期）不是 d 的一律不要；构 bar 走
    kline_bar_from_quote，跟行情兜底同一套判定（停牌零成交、没价格的返回 None）。
    """
    if not r or r.get("data_date") != d:
        return None
    q = StockQuote(code=code, name=r.get("name") or "", price=r.get("price"),
                   pct_change=r.get("pct_change"), open=r.get("open"), high=r.get("high"),
                   low=r.get("low"), prev_close=r.get("prev_close"), volume=r.get("volume"),
                   amount=r.get("amount"), trade_date=r.get("data_date"))
    return kline_bar_from_quote(q, code, is_st, d)


# ---------------------------------------------------------------------------
# 股票列表抓取（主力：AkShare/新浪；备用：东方财富 clist）
# ---------------------------------------------------------------------------

# 东财 clist 的板块筛选（fs 参数）。提成模块常量是为了能直接测——写成函数内的
# 局部变量时，测试只能对整个函数源码做字符串匹配，而 docstring 里提到的板块代码
# 会让断言误判（2026-09-03 实际踩到）。
EM_MARKET_CONFIGS: List[Tuple[str, int]] = [
    ("m:1+t:2",  1),   # 沪主板
    ("m:1+t:23", 1),   # 科创板
    ("m:0+t:6",  0),   # 深主板
    ("m:0+t:80", 0),   # 创业板
    # 刻意不含北交所 m:0+t:81+s:2048，理由见 _fetch_from_eastmoney docstring
]
EM_MARKET_LABELS: Dict[str, str] = {
    "m:1+t:2": "沪主板", "m:1+t:23": "科创板", "m:0+t:6": "深主板", "m:0+t:80": "创业板",
}

# f8=换手率（等于 K 线 f61）、f10=量比，**别弄反**（2026-11-08 用贵州茅台实测：
# f8=0.34、f10=0.65）。f21=流通市值、f2=最新价
_CLIST_FIELDS = "f12,f13,f14,f2,f3,f8,f21"


class ClistPageError(ValueError):
    """clist 某一页在所有主机上都没拿到。继承 ValueError 的理由同 ResponseNotJSON。"""


def _clist_page_getter(client, *, hosts: Sequence[str] = CLIST_HOSTS,
                       tries: int = CLIST_PAGE_TRIES,
                       sleep: Callable[[float], None] = time.sleep):
    """
    返回 get(fs, pn) -> data。每页最多试 tries 次、主机轮换，**上一页成功的主机先试**
    ——push2 整片挂掉时不必每页都先白打它一次。

    按代码升序排（fid=f12, po=0）。原来按涨幅 f3 排，盘中翻页时行情一变，同一只票
    会跨页漂移：有的被拿两次、有的一次都没拿到，去重后就对不上 total。
    """
    state = {"host": 0}

    def get(fs: str, pn: int) -> dict:
        last = ""
        for attempt in range(tries):
            hi = (state["host"] + attempt) % len(hosts)
            host = hosts[hi]
            try:
                resp = client.get(f"https://{host}/api/qt/clist/get", params={
                    "pn": pn, "pz": CLIST_PAGE_SIZE, "po": 0, "np": 1,
                    "fltt": 2, "invt": 2, "fid": "f12",
                    "fs": fs, "fields": _CLIST_FIELDS,
                })
                data = json_or_explain(resp, f"东财全市场列表 {host} ").get("data") or {}
                if data.get("diff"):
                    state["host"] = hi
                    return data
                last = f"{host} 空页"
            except Exception as e:  # noqa: BLE001
                last = f"{host} {type(e).__name__}: {str(e)[:80]}"
            if attempt < tries - 1:
                sleep(_CLIST_BACKOFF[min(attempt, len(_CLIST_BACKOFF) - 1)])
        raise ClistPageError(
            f"{EM_MARKET_LABELS.get(fs, fs)} 第 {pn} 页 {tries} 次都没拿到（{last}）")
    return get


def _collect_clist(get_page: Callable[[str, int], dict],
                   markets: Sequence[Tuple[str, int]] = EM_MARKET_CONFIGS,
                   pause: Callable[[], None] = lambda: time.sleep(0.3),
                   ) -> List[Tuple[int, List[dict]]]:
    """
    逐个市场翻完全部页，返回 [(market_id, 去重后的原始条目), ...]。

    **完整 = 每个市场去重后的条数等于源头报的 total**，不是"凑够 800 只"。任何一页
    拿不到、或条数对不上，整趟作废（抛异常）——残缺名单跟"这只票不存在"看起来一样。
    计数用的是源头返回的全部条目，范围过滤（如 689 开头的科创板 CDR）在这之后做。
    """
    out: List[Tuple[int, List[dict]]] = []
    for fs, market_id in markets:
        label = EM_MARKET_LABELS.get(fs, fs)
        first = get_page(fs, 1)
        total = int(first.get("total") or 0)
        n_pages = math.ceil(total / CLIST_PAGE_SIZE)
        seen: Dict[str, dict] = {}
        for pn in range(1, n_pages + 1):
            if pn == 1:
                data = first
            else:
                pause()
                data = get_page(fs, pn)
            for item in data.get("diff") or []:
                code = str(item.get("f12") or "")
                if code:
                    seen[code] = item
        if total <= 0 or len(seen) != total:
            raise ValueError(
                f"东方财富 clist {label} 不完整：源头报 {total} 只，"
                f"翻完 {n_pages} 页去重后 {len(seen)} 只")
        out.append((market_id, list(seen.values())))
    return out


def _stocks_from_clist(markets_items: Sequence[Tuple[int, List[dict]]]) -> List[StockBasicInfo]:
    results: List[StockBasicInfo] = []
    for market_id, items in markets_items:
        for item in items:
            code = str(item.get("f12", ""))
            if not _should_include_stock(code, market_id):
                continue
            name = str(item.get("f14", ""))
            results.append(StockBasicInfo(
                code=code,
                name=name,
                market=market_id,
                is_st="ST" in name,
                # 东财对停牌/无数据的字段返回字符串 "-"：拿不到就是 None，不填 0
                pct_change=_float_or_none(item.get("f3")),
                turnover_rate=_float_or_none(item.get("f8")),
                float_market_cap=_num_or_none(item.get("f21")),
                last_price=_num_or_none(item.get("f2")),
            ))
    return results


def _fetch_from_eastmoney(timeout: int = 10) -> List[StockBasicInfo]:
    """
    东方财富 clist 接口获取 A 股全市场列表（主板 + 科创板 + 创业板）。
    成功返回列表；数据不完整或网络异常则抛出异常，由上层切换备用。

    市场代码（fs 参数）：
      m:1+t:2          沪主板
      m:1+t:23         科创板（688）
      m:0+t:6          深主板
      m:0+t:80         创业板（300/301）

    **刻意不含北交所**（m:0+t:81+s:2048，实测 352 只）。这跟主力路径
    `_fetch_from_akshare` / `_should_include_stock` 的口径保持一致——那边 docstring
    明写「排除北交所」，而且 AkShare 是有 `stock_info_bj_name_code()` 的（340 只），
    是主动没用，不是不知道。

    2026-09-03 我一度在这里加上了北交所，理由是东财连板天梯对账报「920895 我们
    没有」。**那个改动是错的**：它只改了备用路径，主力路径仍然排除，两条路走出来
    的股票池不一样，比原来更糟。

    维持排除的实质理由是**口径不可混**：北交所涨跌幅 30%，一个"3连板"是 +120%，
    而主板 10% 的 3 连板是 +33%。破局雷达要回答"市场投机高度的天花板"，两种板
    混进同一个「最高连板」指标会让曲线失去可比性——东财天梯 08-28 给 920895 记
    2 板，那是 +69%，在主板口径下相当于五六个板。

    2026-11-08 修过三个叠在一起的 bug（按当天实测的接口行为，修之前这条备用路径
    **不可能成功**；东财是哪天把单页压到 100 的不知道，旧注释写过"每天跑 25 页"）：
      · 按 pz=200 请求、"不满 200 条就停"——东财单页上限 100，每个市场只拿到第 1 页，
        四个市场共约 400 只，必然撞上下面"低于 800 只"的门槛抛异常；
      · 把 f10（量比）当换手率；
      · `float(f3 or 0)` 遇到停牌股的 "-" 直接抛 ValueError（只翻第 1 页时按涨幅
        倒序排，停牌股排在最后，碰不到）。
    """
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
        results = _stocks_from_clist(_collect_clist(_clist_page_getter(client)))

    # 四个市场每个都已核对过 total；这道门槛只防 fs 口径整体变了（全市场应有 5000+ 只）
    if len(results) < 800:
        raise ValueError(f"东方财富 clist 返回数据不完整（仅 {len(results)} 只），切换备用")
    return results


SINA_HQ_URL = "https://hq.sinajs.cn/list="
SINA_HEADERS = {
    "Referer": "https://finance.sina.com.cn/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}


def _batch_sina_pct_change(
    code_list: List[Tuple[str, int]],  # [(code, market), ...]
    batch_size: int = 150,
    timeout: int = 10,
) -> Dict[str, float]:
    """
    用新浪 hq.sinajs.cn 批量查询今日涨跌幅。
    返回 {code: pct_change}。
    格式：var hq_str_sh600000="名称,今开,昨收,现价,最高,最低,...";
    涨跌幅 = (现价 - 昨收) / 昨收 * 100
    """
    pct_map: Dict[str, float] = {}
    # 前缀统一走 quote_prefix（含北交所 bj），不要在这里再写一份二分映射

    # 分批请求
    batches = [code_list[i:i+batch_size] for i in range(0, len(code_list), batch_size)]
    with httpx.Client(headers=SINA_HEADERS, timeout=timeout) as client:
        for batch in batches:
            sina_keys = [f"{quote_prefix(code, mkt)}{code}" for code, mkt in batch]
            try:
                resp = client.get(SINA_HQ_URL + ",".join(sina_keys))
                for line in resp.text.splitlines():
                    # var hq_str_sh600000="..."; → extract code + fields
                    if not line.startswith("var hq_str_"):
                        continue
                    try:
                        key_part = line.split("=")[0]          # var hq_str_sh600000
                        raw_code = key_part.split("_")[-1]     # sh600000
                        pure_code = raw_code[2:]               # 600000
                        content = line.split('"')[1]            # 名称,今开,昨收,现价,...
                        fields = content.split(",")
                        if len(fields) < 4:
                            continue
                        prev_close = float(fields[2])
                        curr_price = float(fields[3])
                        if prev_close > 0:
                            pct = (curr_price - prev_close) / prev_close * 100
                            pct_map[pure_code] = round(pct, 2)
                    except (ValueError, IndexError):
                        continue
            except Exception as e:
                print(f"[fetcher] 新浪批量查询异常: {e}")
                continue

    return pct_map


def _fetch_from_akshare() -> List[StockBasicInfo]:
    """
    AkShare + 新浪财经 备用接口。
    覆盖：沪主板 + 科创板(688) + 深主板 + 创业板(300/301)
    1. 从交易所官方 API 获取代码列表（AkShare）
    2. 从新浪 hq.sinajs.cn 批量查询今日涨跌幅（约 10-20s）
    """
    import akshare as ak
    import pandas as pd

    print("[fetcher] 切换备用接口（交易所列表 + 新浪行情）...")

    # ── 1. 沪市：主板 + 科创板 ────────────────────────────────────────
    sh_frames = []

    sh_main = ak.stock_info_sh_name_code(symbol="主板A股")
    sh_main = sh_main.rename(columns={"证券代码": "code", "证券简称": "name", "上市日期": "listing_date"})
    sh_main["market"] = 1
    sh_main["code"] = sh_main["code"].astype(str).str.zfill(6)
    sh_frames.append(sh_main)

    try:
        sh_star = ak.stock_info_sh_name_code(symbol="科创板")
        sh_star = sh_star.rename(columns={"证券代码": "code", "证券简称": "name", "上市日期": "listing_date"})
        sh_star["market"] = 1
        sh_star["code"] = sh_star["code"].astype(str).str.zfill(6)
        sh_frames.append(sh_star)
        print(f"[fetcher]   科创板: {len(sh_star)} 只")
    except Exception as e:
        print(f"[fetcher]   科创板列表获取失败（跳过）: {e}")

    sh_df = pd.concat(sh_frames, ignore_index=True).drop_duplicates(subset=["code"])

    # ── 2. 深市：主板 + 创业板 ────────────────────────────────────────
    sz_combined = None
    for _attempt in range(3):
        try:
            sz_raw = ak.stock_info_sz_name_code(symbol="A股列表")
            # 板块列可能包含：主板、中小板、创业板
            sz_combined = sz_raw[sz_raw["板块"].isin(["主板", "创业板"])].copy()
            sz_combined = sz_combined.rename(
                columns={"A股代码": "code", "A股简称": "name", "A股上市日期": "listing_date"}
            )
            sz_combined["market"] = 0
            sz_combined["code"] = sz_combined["code"].astype(str).str.zfill(6)
            break
        except Exception as e:
            print(f"[fetcher]   深交所列表第{_attempt+1}次尝试失败: {e}")
            if _attempt < 2:
                time.sleep(3)

    if sz_combined is None:
        print("[fetcher]   深交所接口不可用，跳过深市")
        sz_combined = pd.DataFrame(columns=["code", "name", "market", "listing_date"])
        sz_combined["market"] = 0

    # ── 3. 合并去重 ───────────────────────────────────────────────────
    combined = pd.concat([
        sh_df[["code", "name", "market", "listing_date"]],
        sz_combined[["code", "name", "market", "listing_date"]],
    ], ignore_index=True).drop_duplicates(subset=["code"])
    combined = combined[combined["code"].str.len() == 6]

    # 过滤：只保留我们关心的代码前缀
    combined = combined[combined.apply(
        lambda r: _should_include_stock(str(r["code"]), int(r["market"])), axis=1
    )]

    print(f"[fetcher]   交易所列表: 沪 {len(sh_df)} + 深 {len(sz_combined)} → 合并 {len(combined)} 只")

    # ── 2. 批量查询今日涨跌幅（新浪 hq.sinajs.cn）────────────────────
    print("[fetcher]   批量拉取涨跌幅（新浪，约 5-10s）...")
    code_list = [(row["code"], int(row["market"])) for _, row in combined.iterrows()]
    pct_map = _batch_sina_pct_change(code_list)
    print(f"[fetcher]   涨跌幅获取成功: {len(pct_map)} 只")

    # ── 3. 组装结果 ───────────────────────────────────────────────────
    results: List[StockBasicInfo] = []
    for _, row in combined.iterrows():
        code = row["code"]
        # 解析上市日期（格式可能为 Timestamp 或字符串）
        try:
            raw_ld = row.get("listing_date")
            if pd.notna(raw_ld):
                listing_dt = pd.Timestamp(raw_ld).date()
            else:
                listing_dt = None
        except Exception:
            listing_dt = None

        results.append(StockBasicInfo(
            code=code,
            name=str(row["name"]),
            market=int(row["market"]),
            is_st="ST" in str(row["name"]),
            pct_change=pct_map.get(code, 0.0),
            turnover_rate=0.0,  # 新浪无换手率，从 K 线获取
            listing_date=listing_dt,
        ))

    print(f"[fetcher]   备用接口完成: {len(results)} 只（主板+科创板+创业板）")
    return results


# 批量行情的备用主机。push2delay 提供**同一套 API**，只是行情延迟——而流通市值
# 只在除权、解禁时台阶式跳变，延迟对它毫无影响。
# 2026-09-04 实测：push2 的列表端点（clist / ulist.np）整片 502（nginx 上游错误页，
# 不是 403 反爬页），而 push2delay / push2ex / datacenter 三个子域名全部正常，
# quote 网页也正常 —— 所以不是 IP 被封，是 push2 那一片后端在故障。
ULIST_HOSTS = ("push2.eastmoney.com", "push2delay.eastmoney.com")


def fetch_float_market_caps_prompt(codes: list) -> tuple:
    """
    同 fetch_float_market_caps 的形状：({code: (流通市值元, 最新价)}, 失败批数)，但走选股 prompt 按代码问
    （2026-11-26：push2 / push2delay 对生产 IP 一直 502，每天白打 4 次；用户定的原则是少用实时接口）。
    选股接口给的是「1207.84亿」这种字符串：万亿以下精确到 0.01 亿（推流通股本误差万分之一量级）；万亿级是
    「1.84万亿」，误差到 0.3%——强势池基本都是中小盘，够用。市值和价格是同一刻的，比值（= 流通股本）跟哪天无关。
    **不能问「收盘价」**：盘前 / 盘中问的是今天的收盘价，还没有，没收盘的票会被筛掉（2026-11-26 09:15 实测
    4 只只回 1 只）；问「最新价」4 只全回。
    """
    from . import prompt_api
    try:
        rows = prompt_api.fetch_codes(codes, fields="流通市值；最新价")
    except prompt_api.PromptError as e:
        print(f"[fetcher] 流通市值（选股 prompt）失败: {e}", flush=True)
        return {}, 1
    out = {c: (r["float_market_cap"], r["price"]) for c, r in rows.items()
           if r.get("float_market_cap") and r.get("price")}
    return out, 0


def fetch_float_market_caps(codes_markets: list, timeout: int = 20) -> tuple:
    """
    指定这些股票的 {code: (流通市值, 最新价)}，用来推流通股本 → 换手率。
    返回 `(caps, failed_batches)`。

    ## 只查要用的那些

    首版扫了全市场 5000 只，理由只是"一次调用形态更简单"——那不是理由。换手率
    只有强势池那几十只要用，25 页请求换回 4939 只用不上的数据，还正好撞上列表
    端点故障。批量行情一次带 60 个 secid，**整个池子 2 个请求就够**。

    ## 两个主机

    push2 挂了就换 push2delay：同一套 API，行情延迟而已，而流通市值只在除权、
    解禁时跳变，延迟对它毫无影响。一批在两个主机上都拿不到才记为失败。

    ## 一批失败不扔整趟

    失败的批次跳过继续，最后把 failed_batches 一起返回。**部分结果仍然有用，而
    "这趟拿到了多少"必须能被调用方看见**——静默用一份残缺数据，跟"这只票本来
    就没有流通市值"看起来一模一样。
    """
    out: Dict[str, tuple] = {}
    failed = 0
    if not codes_markets:
        return out, 0
    limiter = AdaptiveRateLimiter(base_delay=0.3, max_delay=8.0, jitter=0.3)
    batches = [codes_markets[i:i + _QUOTE_BATCH_SIZE]
               for i in range(0, len(codes_markets), _QUOTE_BATCH_SIZE)]

    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
        for bi, batch in enumerate(batches):
            secids = ",".join(f"{m}.{c}" for c, m in batch)
            got = False
            for host in ULIST_HOSTS:
                limiter.before_request()
                try:
                    resp = client.get(f"https://{host}/api/qt/ulist.np/get", params={
                        "secids": secids, "fields": "f12,f21,f2", "fltt": 2, "invt": 2,
                    })
                    payload = json_or_explain(resp, f"东财流通市值 {host} ")
                    for it in (payload.get("data") or {}).get("diff") or []:
                        code = str(it.get("f12", ""))
                        fmc = _num_or_none(it.get("f21"))
                        px = _num_or_none(it.get("f2"))
                        if code and fmc and px:
                            out[code] = (fmc, px)
                    limiter.on_outcome(Outcome(kind="ok"))
                    got = True
                    break
                except Exception as e:  # noqa: BLE001
                    limiter.on_outcome(Outcome(kind="blocked", detail=str(e)[:80]))
                    print(f"[fetcher] 流通市值 批次{bi + 1} {host} 失败: "
                          f"{type(e).__name__}: {str(e)[:70]}", flush=True)
            if not got:
                failed += 1
    return out, failed


def fetch_main_board_stocks(timeout: int = 60) -> List[StockBasicInfo]:
    """
    获取 A 股全市场（主板 + 科创板 + 创业板）全部股票的当日基础信息。

    主力：AkShare（交易所官方列表 + 新浪涨跌幅），完整约 4500 只，耗时约 30s。
    备用：东方财富 clist，四个市场逐页翻完（单页 100 条，约 50 多页），每个市场条数
    都要对上源头 total，否则整趟失败——成功返回的就是完整名单。
    """
    try:
        result = _fetch_from_akshare()
        print(f"[fetcher] AkShare 列表接口成功: 主板 {len(result)} 只")
        return result
    except Exception as e:
        print(f"[fetcher] AkShare 接口失败 ({e})，尝试东方财富备用...")

    try:
        result = _fetch_from_eastmoney(timeout=min(timeout, 15))
        # 保留"东方财富列表接口成功"这个前缀：grep 生产日志看备用路径有没有被走到靠它
        print(f"[fetcher] 东方财富列表接口成功（四个市场均已对上 total）: {len(result)} 只")
        return result
    except Exception as e:
        raise RuntimeError(f"主板列表获取失败（AkShare + 东方财富均不可用）: {e}") from e


# ---------------------------------------------------------------------------
# K 线抓取
# ---------------------------------------------------------------------------

TENCENT_KLINE_URL = "https://web.ifzq.gtimg.cn/appstock/app/fqkline/get"
TENCENT_HEADERS = {
    "Referer": "https://finance.qq.com/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}


def _parse_tencent_klines(
    raw_bars: list,
    is_st: bool = False,
    limit_pct: float = 9.90,
) -> List[KLineBar]:
    """
    解析腾讯财经 K 线数据。
    格式：[date, open, close, high, low, volume]
    涨跌幅由相邻两根 K 线的收盘价推算；换手率该接口不提供，置 None（不是0——
    见 KLineBar 的 docstring）。

    2026-08-25：涨跌停/炸板/一字板判定改为调用公用的 build_kline_bar()，不再自己
    抄一份。此前东财/腾讯/新浪三个解析器各写了一套几乎相同的判定代码，而腾讯是
    当前主力源——意味着以后任何一次判定规则调整如果只改了公用函数，主力源反而
    改不到，同一只股票会因为"这根bar来自哪个源"得出不同的涨停结论。凯莱英那次
    事故的本质就是同一个事实在不同来源之间脱节，不能在这里再留一个同样的口子。
    """
    bars: List[KLineBar] = []
    for i, row in enumerate(raw_bars):
        try:
            dt = date.fromisoformat(str(row[0]))
            open_p  = float(row[1])
            close_p = float(row[2])
            high_p  = float(row[3])
            low_p   = float(row[4])
        except (ValueError, IndexError):
            continue

        # 涨跌幅：用前一根收盘价计算
        if i == 0:
            pct = 0.0  # 第一根无前置，设 0
            prev_close = 0.0
        else:
            prev_close = float(raw_bars[i - 1][2])
            pct = (close_p - prev_close) / prev_close * 100 if prev_close > 0 else 0.0
            pct = round(pct, 2)

        # 成交量：腾讯 K 线每行第 6 个字段，单位是**手**，×100 换成股。
        # 单位这件事在本仓库咬过人：StockQuote 的 volume 曾经混了"手"和"股"两种
        # 口径（腾讯手/新浪股），导致新浪来源的候选 VWAP 系统性缩小 100 倍。
        # 所以这里跟那个 dataclass 定的规矩一致：**KLineBar.volume 永远是股**。
        # 腾讯不给成交额，amount 保持 None——不拿 volume×close 估算，那是编数据。
        try:
            _vol = float(row[5]) * 100 if len(row) > 5 and row[5] not in (None, "") else None
        except (ValueError, TypeError):
            _vol = None

        # prev_close 显式传 0.0（不是 None）：第一根没有前置bar，pct 是我们自己填的
        # 0.0 而不是真实涨跌幅，交给 build_kline_bar 反推会得出 prev_close=close 的
        # 假前收。传 0.0 表示"确实拿不到前收"，走保守的百分比阈值分支，跟改造前
        # 这两个解析器的行为完全一致。
        bars.append(build_kline_bar(
            dt=dt, open_p=open_p, close_p=close_p, high_p=high_p, low_p=low_p,
            pct=pct, turnover=None, is_st=is_st, limit_pct=limit_pct,
            prev_close=prev_close,
            # 这条路是 qfq 前复权，量跟价一起被调整过——打上来源标记，
            # 别跟 dump（未复权）的量放进同一个序列比较
            volume=_vol, amount=None,
            volume_source="tencent" if _vol is not None else None,
        ))
    return bars


def _fetch_kline_eastmoney(
    code: str, market: int, days: int, is_st: bool, limit_pct: float, timeout: int
) -> List[KLineBar]:
    """东方财富历史 K 线（含换手率）"""
    from datetime import date as _date
    secid = f"{market}.{code}"
    end_date = _date.today().strftime("%Y%m%d")

    client = _thread_warmed_client(timeout=timeout)
    resp = client.get(KLINE_URL, params={
        "secid": secid,
        "fields1": "f1,f2,f3,f4,f5,f6",
        "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        "lmt": days,
        "klt": 101,
        "fqt": 1,
        "end": end_date,
    })
    payload = json_or_explain(resp, f"东财K线 {secid} ")
    data = payload.get("data") or {}
    klines_raw = data.get("klines") or []
    bars = [
        bar for raw in klines_raw
        if (bar := _parse_kline_bar(raw, is_st, limit_pct)) is not None
    ]
    if not bars:
        raise ValueError("东方财富 K 线返回空数据")
    return bars


def _fetch_kline_tencent(
    code: str, market: int, days: int, is_st: bool, limit_pct: float, timeout: int
) -> List[KLineBar]:
    """腾讯财经历史 K 线（无换手率，从相邻收盘价计算涨跌幅）"""
    prefix = quote_prefix(code, market)
    full_code = f"{prefix}{code}"

    with httpx.Client(headers=TENCENT_HEADERS, timeout=timeout) as client:
        resp = client.get(TENCENT_KLINE_URL, params={
            "param": f"{full_code},day,,,{days},qfq",
        })
        try:
            data = json_or_explain(resp)
        except Exception as parse_err:  # noqa: BLE001
            # 生产上成片出现 JSONDecodeError，但本机复现不了（16只×30并发全绿），
            # 判断是服务器出口IP被限流。光看异常类型说明不了问题——把状态码和body
            # 前200字符打出来才能区分"403限流页/空body/格式变了"。写法跟
            # fetch_stock_quotes_batch 里东财那段诊断保持一致。
            raise ValueError(
                f"腾讯K线响应无法解析为JSON（{type(parse_err).__name__}）："
                f"HTTP {resp.status_code}，body长度={len(resp.content)}，"
                f"前200字符={resp.text[:200]!r}"
            ) from parse_err
        node = data.get("data", {}).get(full_code, {}) or {}
        # 前复权数据在 qfqday；部分股票（北交所、无复权调整的沪深股）落在 day，回退取之
        raw_bars = node.get("qfqday") or node.get("day") or []
        if not raw_bars:
            raise ValueError("腾讯财经 K 线返回空数据")
        return _parse_tencent_klines(raw_bars, is_st, limit_pct)


def _parse_sina_klines(rows: list[dict], is_st: bool = False, limit_pct: float = 9.90) -> List[KLineBar]:
    """
    解析新浪财经K线数据（quotes.sina.cn 的 CN_MarketDataService.getKLineData
    接口，指数/个股通用格式）：[{day, open, close, high, low, volume}, ...]。
    涨跌幅由相邻两根K线收盘价推算；换手率该接口不提供，置 None（不是0——见
    KLineBar 的 docstring）。涨跌停/炸板判定跟其他所有来源一样走公用的
    build_kline_bar()（2026-08-25统一，理由见 _parse_tencent_klines）。
    跟 Tencent 版的唯一区别是输入是dict不是list，并且用一个运行变量记录上一根
    有效收盘价，比直接下标回看 rows[i-1] 更稳：中间某根数据畸形被跳过时不会拿
    一个解析失败的值去算涨跌幅。
    """
    bars: List[KLineBar] = []
    prev_close = 0.0
    for i, row in enumerate(rows):
        try:
            dt = date.fromisoformat(str(row["day"]))
            open_p = float(row["open"])
            close_p = float(row["close"])
            high_p = float(row["high"])
            low_p = float(row["low"])
        except (KeyError, ValueError, TypeError):
            continue

        this_prev_close = 0.0 if i == 0 else prev_close
        pct = round((close_p - this_prev_close) / this_prev_close * 100, 2) if this_prev_close > 0 else 0.0

        # 新浪的 volume 单位是**股**，不像腾讯那样要 ×100。两个源单位不同正是
        # 本仓库那次 VWAP 缩小 100 倍事故的成因，这里按 KLineBar 的规矩统一成股。
        try:
            _vol = float(row["volume"]) if row.get("volume") not in (None, "") else None
        except (KeyError, ValueError, TypeError):
            _vol = None

        bars.append(build_kline_bar(
            volume=_vol, amount=None,
            volume_source="sina" if _vol is not None else None,
            dt=dt, open_p=open_p, close_p=close_p, high_p=high_p, low_p=low_p,
            pct=pct, turnover=None, is_st=is_st, limit_pct=limit_pct,
            prev_close=this_prev_close,   # 0.0 = 确实拿不到前收，不要反推
        ))
        prev_close = close_p
    return bars


def _fetch_kline_sina(
    code: str, market: int, days: int, is_st: bool, limit_pct: float, timeout: int
) -> List[KLineBar]:
    """新浪财经历史K线（无换手率），跟 _fetch_kline_tencent 同级的第三个数据源。"""
    import json as _json
    prefix = quote_prefix(code, market)
    url = (
        "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData"
        f"?symbol={prefix}{code}&scale=240&ma=no&datalen={days}"
    )
    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
        text = client.get(url).text
    start, end = text.find("("), text.rfind(")")
    if start < 0 or end <= start:
        # 同上：把实际响应打出来，否则"格式异常"四个字定位不了任何东西
        raise ValueError(
            f"新浪K线返回格式异常：body长度={len(text)}，前200字符={text[:200]!r}"
        )
    rows = _json.loads(text[start + 1: end])
    if not rows:
        raise ValueError("新浪财经 K 线返回空数据")
    return _parse_sina_klines(rows, is_st, limit_pct)


def fetch_kline(
    code: str,
    market: int,
    days: int = 65,
    is_st: bool = False,
    timeout: int = 15,
) -> List[KLineBar]:
    """
    拉取单股日线 K 线数据。2026-08-23起：腾讯/新浪并列主力（先试腾讯，失败试
    新浪），东财push2his降级为两者都失败时的最后兜底——push2/push2his这一系
    域名生产环境被持续限流（详见弱转强雷达行情拉取同一次诊断），不再默认
    优先打它。单只股票场景下顺序尝试即可，不需要并发（批量场景的"两路并发
    分摊"在 fetch_klines_batch 里做）。
    days=65 保证能算出近60日指标（留5日冗余）。
    涨跌停幅度根据股票代码自动判断（主板±10%，科创板/创业板±20%）。
    """
    lp = get_limit_pct(code, is_st)
    try:
        return _fetch_kline_tencent(code, market, days, is_st, lp, timeout)
    except Exception as e:  # noqa: BLE001
        print(f"[fetcher] 个股 {market}.{code} 腾讯K线失败，改试新浪: {type(e).__name__}", flush=True)

    try:
        return _fetch_kline_sina(code, market, days, is_st, lp, timeout)
    except Exception as e:  # noqa: BLE001
        print(f"[fetcher] 个股 {market}.{code} 新浪K线也失败，改试东财兜底: {type(e).__name__}", flush=True)

    try:
        return _fetch_kline_eastmoney(code, market, days, is_st, lp, timeout)
    except Exception as e:
        print(f"[fetcher] K 线拉取最终失败 ({market}.{code}): {e}")
        return []


def _fetch_kline_group(
    stocks: List[StockBasicInfo], days: int, max_workers: int, delay_between: float,
    source_fn: Callable, source_label: str,
) -> Dict[str, List[KLineBar]]:
    """薄封装：一组股票并发跑同一个数据源，单只失败就返回空列表（不拖垮整组），
    调用方按 not results.get(code) 判定这只股票是否需要换源兜底。"""
    group_results: Dict[str, List[KLineBar]] = {}
    if not stocks:
        return group_results

    def _fetch_one(stock: StockBasicInfo) -> Tuple[str, List[KLineBar]]:
        lp = get_limit_pct(stock.code, stock.is_st)
        try:
            bars = source_fn(stock.code, stock.market, days, stock.is_st, lp, 15)
        except Exception as e:  # noqa: BLE001
            # 只打异常类型名等于没打：ValueError 可能是空响应、可能是返回了HTML、
            # 也可能是字段变了，三种的处理方式完全不同。把消息一起带上。
            print(f"[fetcher] 个股 {stock.market}.{stock.code} {source_label}K线失败: "
                  f"{type(e).__name__}: {str(e)[:120]}", flush=True)
            bars = []
        if delay_between > 0:
            time.sleep(delay_between)
        return stock.code, bars

    with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(stocks)))) as executor:
        futures = {executor.submit(_fetch_one, s): s for s in stocks}
        for future in as_completed(futures):
            try:
                code, bars = future.result()
                group_results[code] = bars
            except Exception as e:  # noqa: BLE001
                stock = futures[future]
                print(f"[fetcher] 批量拉取失败 ({stock.code}): {e}")
                group_results[stock.code] = []
    return group_results


def fetch_klines_batch(
    stocks: List[StockBasicInfo],
    days: int = 65,
    max_workers: int = 5,
    delay_between: float = 0.1,
    require_date: Optional[date] = None,
) -> Dict[str, List[KLineBar]]:
    """
    并发批量拉取多只股票的 K 线。返回 {code: [KLineBar, ...]}。

    2026-08-23起：候选轮询拆两组，分别用腾讯/新浪并发拉取（组内仍按
    max_workers 并发多只股票）。2026-08-26 增加**交叉兜底**：本组主力失败的股票
    先去试另一个主力源（分到腾讯的试新浪，反之亦然），两个主力源都拿不到才交给
    东财push2his 兜底一次（单跳，不递归）——push2/push2his 这一系域名生产环境被持续限流
    （详见弱转强雷达行情拉取的同一次诊断，K线专属指数早在更早前就已确认
    "长期被针对性限流"，见 fetch_index_kline），不再让它做主力，只留兜底
    角色。腾讯/新浪都没有换手率字段，东财兜底成功的那部分股票换手率能补回，
    走腾讯/新浪主力的则跟弱转强雷达的行情场景一样，换手率诚实缺失，不编造。
    """
    if not stocks:
        return {}

    def _is_miss(bars) -> bool:
        """
        这只股票算不算"没拿到"。require_date 传入时，**返回了数据但没有那一天的
        bar 也算没拿到**——这是 2026-08-26 定位到的真实问题：

          腾讯日K：66根，末根 2026-08-26（盘中就发布当天未完成的bar）
          新浪日K：65根，末根 2026-08-25（盘中不发布当天那根）

        所以盘中跑 daily_update 时，轮询分到新浪组的股票无论重试多少次都拿不到
        当日bar——不是报错，是这个源就没有。生产日志实测：181只拆两组 → 新浪那
        90只全部缺当日bar → 重试重新轮询 → 45只这次分到腾讯成功、45只又分到新浪
        → 只能走实时行情兜底。90→45→45 完全是分组比例，跟限流没关系。

        只按"结果为空"判断时，新浪返回的65根非空数据会被当成成功，交叉兜底压根
        不会触发，这才是那45只掉到兜底路径的原因。
        """
        if not bars:
            return True
        return require_date is not None and bars[-1].date != require_date

    # ── 决定怎么在腾讯/新浪之间分配（2026-08-26）────────────────────────────
    # 原来无条件 50/50 轮询。但**新浪盘中不发布当日未完成的bar**（实测：盘中腾讯
    # 末根=今天、新浪末根=昨天；收盘后两者一致）。所以盘中把一半股票分给新浪是
    # 纯浪费——那一半必然缺当日bar，只能靠交叉兜底再打一次腾讯，等于两倍请求。
    #
    # 判断"新浪现在能不能给当日bar"不看时钟（节假日/临时休市/新浪改行为都会让
    # 硬编码的市场时段失效），而是**拿一只股票探一次**：一个请求的成本，自我校正。
    #   探到新浪有当日bar（盘后）→ 照旧 50/50，两个源各担一半，对限流更友好
    #   探到没有（盘中）        → 全部走腾讯，新浪只做失败兜底
    if require_date is not None and len(stocks) > 2:
        probe = stocks[0]
        sina_has_today = False
        try:
            pb = _fetch_kline_sina(probe.code, probe.market, days, probe.is_st,
                                   get_limit_pct(probe.code, probe.is_st), 10)
            sina_has_today = bool(pb) and pb[-1].date == require_date
        except Exception:  # noqa: BLE001
            sina_has_today = False
        if not sina_has_today:
            tencent_group, sina_group = stocks, []
        else:
            groups = _split_round_robin(stocks, 2)
            tencent_group, sina_group = groups[0], groups[1]
    else:
        groups = _split_round_robin(stocks, 2)
        tencent_group, sina_group = groups[0], groups[1]

    results: Dict[str, List[KLineBar]] = {}
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {}
        if tencent_group:
            futures[executor.submit(
                _fetch_kline_group, tencent_group, days, max_workers, delay_between,
                _fetch_kline_tencent, "腾讯",
            )] = "tencent"
        if sina_group:
            futures[executor.submit(
                _fetch_kline_group, sina_group, days, max_workers, delay_between,
                _fetch_kline_sina, "新浪",
            )] = "sina"
        for future in as_completed(futures):
            results.update(future.result())

    # ── 交叉兜底：分到腾讯的失败了去试新浪，反之亦然（2026-08-26新增）──────────
    # 原来是"本组主力失败 → 直接跳东财"。问题是东财 push2his 生产环境长期被针对性
    # 限流（RemoteProtocolError 成片），而**另一个主力源当时往往是好的**——它只是
    # 恰好没被分到这只股票而已。生产日志实测：002078 分在腾讯组，腾讯
    # JSONDecodeError → 直接撞东财 RemoteProtocolError → 失败，全程没试过新浪。
    # 那次 169 只里有 106 只（63%）最后是靠实时行情补当日bar 救回来的，代价是换手率
    # 缺失、且只补得到今天这一根。先把另一个健康主力源试完再谈兜底。
    cross_pairs = []
    tencent_codes = {s.code for s in tencent_group}
    retry_on_sina = [s for s in stocks if _is_miss(results.get(s.code)) and s.code in tencent_codes]
    retry_on_tencent = [s for s in stocks if _is_miss(results.get(s.code)) and s.code not in tencent_codes]
    if retry_on_sina:
        cross_pairs.append((retry_on_sina, _fetch_kline_sina, "新浪(交叉兜底)"))
    if retry_on_tencent:
        cross_pairs.append((retry_on_tencent, _fetch_kline_tencent, "腾讯(交叉兜底)"))
    if cross_pairs:
        with ThreadPoolExecutor(max_workers=2) as executor:
            futs = [
                executor.submit(_fetch_kline_group, grp, days, max_workers, delay_between, fn, label)
                for grp, fn, label in cross_pairs
            ]
            for f in as_completed(futs):
                for code, bars in f.result().items():
                    # 只有交叉源拿到的更好（非空、且满足 require_date）才覆盖；
                    # 否则保留原来那份历史数据——它虽然缺当日bar，但历史窗口是有效的
                    if bars and not _is_miss(bars):
                        results[code] = bars
                    elif bars and not results.get(code):
                        results[code] = bars

    # 两个主力源都拿不到才轮到东财（单跳，不递归）
    missing_stocks = [s for s in stocks if _is_miss(results.get(s.code))]
    if missing_stocks:
        em_results = _fetch_kline_group(
            missing_stocks, days, max_workers, delay_between, _fetch_kline_eastmoney, "东财",
        )
        # 不能 results.update(em_results) 一把覆盖：兜底源失败时返回的是空 list，
        # 会把前面主力源拿到的"有效历史窗口、只是缺当日bar"整个抹掉，窗口统计
        # （MA60/连板数/N日涨停）随之全部失真。只有确实更好才替换。
        for code, bars in em_results.items():
            if bars and (not results.get(code) or not _is_miss(bars)):
                results[code] = bars

    return results


# ---------------------------------------------------------------------------
# 强势池筛选 API（东方财富智能选股 search-code 接口）
# ---------------------------------------------------------------------------

STRONG_POOL_SEARCH_URL = (
    "https://np-tjxg-g.eastmoney.com/api/smart-tag/stock/v3/pw/search-code"
)

# 选股关键词：主板非ST、非退市、非新股次新股，满足连板/涨停/涨幅条件之一
# 强势池选股 prompt。2026-09-03 收窄，语义从「近期有哪些强势股」改成
# **「过去60个交易日内真正打开过连续涨停高度的高辨识度龙头」**。
#
# 只留一条：PeakBoard60D >= 4。删掉的三条 OR 召回条件——
#     近60日涨停天数>9 / 近10日涨停天数>4 / 近20日涨幅前10
# ——它们召回的是"涨得多"和"涨停频繁"，跟"打开过市场高度"是两回事。今天首板、
# 二板但历史从未 4 连板的股票不再进池，它们属于涨跌停股池。
#
# 也不再要求"主板"：创业板/科创板真达到高连板同样是高辨识度龙头。板块制度差异
# （10%/20% 涨跌停）由下游按 board_type 区分，不在召回这一层砍掉。
#
# 迁移见 pool_config_service.migrate_strong_pool_keyword()——用户自定义过的
# prompt 不会被无差别覆盖。
STRONG_POOL_KEYWORD = (
    "非ST;非退市股；非新股非次新；"
    "近60个交易日最高连板数大于3;"
)

# 收窄之前用过的默认值（含用户手动去掉"主板"的那个变体）。迁移时只覆盖这些，
# 命中不了的一律认定为真·自定义，不动。见 pool_config_service。
LEGACY_STRONG_POOL_KEYWORDS: tuple[str, ...] = (
    "主板非ST;非退市股；非新股非次新；"
    "近60个交易日最高连板数大于3或者"
    "近60个交易日涨停天数大于9或者"
    "近10个交易日涨停天数大于4或"
    "近20个交易日涨幅前10;",
    "非ST;非退市股；非新股非次新；"
    "近60个交易日最高连板数大于3或者"
    "近60个交易日涨停天数大于9或者"
    "近10个交易日涨停天数大于4或"
    "近20个交易日涨幅前10;",
)

# 选股关键词：当日成交额最大的一批股票（用于成交额概览页面）
TURNOVER_POOL_KEYWORD = "成交额排序前60；成交额大于20亿"

# 涨停板块雷达「板块核心召回」用（2026-08-25新增）。跟 limit_up_radar_service 里
# 本地重算的那组阈值一一对应，但由东财服务端计算——它不依赖本仓库快照历史的完整性。
#
# 为什么需要这一路：本地重算是从 stock_daily_snapshots 数出涨停日，而快照只在股票
# 进候选池那天才写。生产实测10只核心股，快照覆盖率94.3%，2只有缺口（600664哈药股份
# 近60日真实涨停9次、快照里只有6次，漏了07-10/13/14三天）。缺口会让重算偏低，
# 而偏低意味着**漏召回**——对这个功能来说比多召回严重得多。
# 这一路只用来兜底"该不该出现在核心区"，展示的次数仍用本地重算值（可验证的下界）。
# 跟 STRONG_POOL_KEYWORD 的关系（2026-08-25 明确，别再问要不要合并）：
#   两者都是在找"强势/龙头"，但**范围和松紧是有意不同的，不能合并**：
#     强势股池：主板非ST、非新股次新；严阈值（60日≥10次/10日≥5次/最高连板≥4）。
#               进池代价大——每天要算K线、评分、写快照，是系统的重资源跟踪对象。
#     核心召回：不限主板（雷达的板块里有大量创业板/科创板股）；宽阈值。
#               代价只是板块卡上多一行，而"漏掉板块核心"是这个功能最不能接受的失败。
#   合并只能二选一：用严阈值会漏核心，用宽阈值会让强势股池膨胀好几倍。
#   两者的包含关系改用**本地条件**保证（recall_core_roles 里 stock.in_strong_pool
#   直接算一条召回理由），这样强势股池怎么改，核心召回都自动覆盖它，不需要在两个
#   自然语言 prompt 之间维护同步——那才是真正会漂移的地方。
# 末尾三个"涨幅大于-100%"是**恒真条件**，加它们不是为了筛选，而是为了让东财在
# 结果里带回 INTERVAL_CHG{...|10/20/60|天} 这几列——这个接口的返回列是跟着条件走的，
# 没提到的指标就不会出现在 payload 里。选股结果不受影响（跌幅不可能超过100%）。
CORE_RECALL_KEYWORD = (
    "非ST；非退市股票；"
    "近10个交易日涨停天数大于等于2或者"
    "近20个交易日涨停天数大于等于3或者"
    "近60个交易日涨停天数大于等于5或者"
    "近60个交易日最高连板数大于等于3；"
    "近10个交易日涨幅大于-100%；近20个交易日涨幅大于-100%；近60个交易日涨幅大于-100%"
)

_F10_HEADERS = {
    "Referer": "https://emweb.securities.eastmoney.com/",
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
}


def fetch_stock_bk_codes(code: str, client: "httpx.Client | None" = None) -> list[str]:
    """
    通过东财 emweb F10 接口获取个股所属板块代码列表。
    返回 ["BK0665", "BK0940", ...] 格式，与 sectors.code 字段直接对应。
    失败时返回空列表，不阻断主流程。

    调用方在并发（ThreadPoolExecutor）批量查询多只股票时应传入共享的
    httpx.Client（预设 limits 匹配并发数），避免每只股票各开一条新连接
    重复走 TLS 握手——httpx.Client 对多线程并发调用是线程安全的。
    """
    mkt = "SH" if code.startswith(("6", "5", "9")) else "SZ"
    url = (
        f"https://emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax"
        f"?code={mkt}{code}"
    )
    try:
        if client is not None:
            resp = client.get(url, headers=_F10_HEADERS, timeout=10)
        else:
            resp = httpx.get(url, headers=_F10_HEADERS, timeout=10)
        data = json_or_explain(resp, f"东财F10板块 {code} ")
        bk_codes = []
        for item in data.get("ssbk", []):
            board_code = str(item.get("BOARD_CODE", "")).strip()
            if board_code:
                bk_codes.append(f"BK{board_code.zfill(4)}")
        return bk_codes
    except Exception:
        return []


from .prompt_api import HEADERS as _SEARCH_HEADERS  # noqa: E402 —— 选股请求统一走 prompt_api（2026-11-25）


def _parse_limit_dir(item: dict) -> "str | None":
    """
    从选股 API 条目解析涨跌停方向，返回 'up' | 'down' | None。
    优先用显式字段 IS_LIMIT_UP/IS_LIMIT_DOWN（值 '涨停'/'跌停'，字段名带日期后缀），
    缺失/异常时回退 CHG（涨跌幅）符号。
    """
    lu_key = next((k for k in item if k.startswith("IS_LIMIT_UP")), None)
    ld_key = next((k for k in item if k.startswith("IS_LIMIT_DOWN")), None)
    if lu_key and str(item.get(lu_key)) == "涨停":
        return "up"
    if ld_key and str(item.get(ld_key)) == "跌停":
        return "down"
    try:
        chg = float(item.get("CHG"))
        return "up" if chg > 0 else ("down" if chg < 0 else None)
    except (TypeError, ValueError):
        return None


def _parse_limit_date(item: dict) -> "date | None":
    """
    从选股 API 条目的日期后缀字段（如 'IS_LIMIT_DOWN{2026-06-03}'）解析数据日期。
    用于校验 API 数据日期与快照 target_date 是否一致（避免盘前等场景错配）。
    """
    for k in item:
        if k.startswith(("IS_LIMIT_UP", "IS_LIMIT_DOWN", "IFSTSTOCK", "FIRST_LIMITUP")):
            l, r = k.find("{"), k.find("}")
            if 0 <= l < r:
                try:
                    return date.fromisoformat(k[l + 1:r])
                except ValueError:
                    continue
    return None


def fetch_strong_pool_codes(
    xc_id: str = "xc11bd34d6790101033c",
    fingerprint: str = "a3b5b577646954c0a1ff47146894e3d1",
    keyword: str = STRONG_POOL_KEYWORD,
    page_size: int = 100,
    with_names: bool = False,
    with_detail: bool = False,
    with_raw: bool = False,
    raise_on_error: bool = False,
) -> "Set[str] | dict | list":
    """
    调用东方财富智能选股 search-code 接口。自动分页直到拉取全部结果。
    raise_on_error=True：请求失败抛 PromptError，跟「接口如实答了 0 只」分得开（2026-11-26：盘前问
    「涨停股票或者跌停股票」本来就是 0 只，以前跟接口挂了混在一起，界面亮「数据降级」）。

    返回：
      默认             → 股票代码集合 Set[str]（向后兼容）
      with_names=True  → {code: name}（name 取 SECURITY_SHORT_NAME）
      with_detail=True → {code: {"name": str, "limit_dir": "up"|"down"|None}}

    数据完整性：分页过程中任一页请求失败 → 视为本次 API 不可用，返回空
      （空 set / 空 dict）。绝不返回「部分结果」被误当作权威全集——否则会
      漏判涨跌停并触发错误的对账清除。调用方据空结果回退 DB。

    注：选股关键词均含「非ST」→ 出现在结果中的股票当日均为非 ST，
        调用方可据此把 is_st 刷新为 False（摘帽场景自动修正）。
    """
    from . import prompt_api
    details: dict[str, dict] = {}
    raw_items: list[dict] = []
    page_no = 1
    total: int | None = None
    complete = True

    while True:
        # 选股请求统一走 prompt_api：跨进程节流（任意两次至少隔 1 秒）+ 调用计数（2026-11-25）
        try:
            result = prompt_api.search(keyword, page_no=page_no, page_size=page_size,
                                       xc_id=xc_id, fingerprint=fingerprint)
        except prompt_api.PromptError as e:
            if raise_on_error:
                raise
            print(f"[fetcher] 选股 API 第 {page_no} 页失败: {e}（本次视为不可用，回退DB）")
            complete = False
            break

        data_list = result.get("dataList", [])

        if total is None:
            total = result.get("total", len(data_list))

        for item in data_list:
            code = item.get("SECURITY_CODE", "").strip()
            if code:
                details[code] = {
                    "name": (item.get("SECURITY_SHORT_NAME") or "").strip(),
                    "limit_dir": _parse_limit_dir(item),
                    "limit_date": _parse_limit_date(item),
                }
                raw_items.append(item)

        if not data_list or len(details) >= (total or 0):
            break
        page_no += 1

    # 分页未完整拉完 → 视为不可用，返回空，避免「部分结果」被当作权威全集
    if not complete:
        return [] if with_raw else ({} if (with_names or with_detail) else set())
    if with_raw:
        return raw_items
    if with_detail:
        return details
    if with_names:
        return {c: d["name"] for c, d in details.items()}
    return set(details)


@dataclass
class CoreRecallDetail:
    """
    东财条件选股回传的"近期活跃度"事实（涨停板块雷达核心召回用），2026-08-25新增。
    全部由东财服务端实时计算，**不依赖本仓库快照历史的完整性**。
    """
    code: str
    name: str = ""
    limit_up_days_10d: Optional[int] = None
    limit_up_days_20d: Optional[int] = None
    limit_up_days_60d: Optional[int] = None
    max_board_60d: Optional[int] = None
    # 区间涨幅（INTERVAL_CHG）。**是真实复合区间收益**，跟 compute_window_stats 里的
    # pct_change_Nd（日涨幅简单相加的近似）不是同一个算法：2026-08-25 用 603580
    # 艾艾精工核对，近60日真实区间涨幅204.85%、日涨幅相加只有123.14%，东财报208.09%
    # 跟真实值吻合。大涨股票上这个差距非常大，展示时别跟活跃股池那几列混为一谈。
    interval_chg_10d: Optional[float] = None
    interval_chg_20d: Optional[float] = None
    interval_chg_60d: Optional[float] = None
    pct_change: Optional[float] = None      # 今日涨跌幅（CHG）
    turnover_rate: Optional[float] = None
    price: Optional[float] = None
    # 这条数据属于哪天：列名里带的日期（INTERVAL_CHG{起|止|N|天} 的止）。落库前跟目标日核对（2026-11-25）
    data_date: Optional[date] = None
    # The validated subset shared with the live popularity board (not the archived radar payload).
    popularity_facts: Optional[dict] = None


def _parse_core_recall_item(item: dict) -> Optional[CoreRecallDetail]:
    """
    解析选股结果里的活跃度字段。字段名带动态日期区间，必须按前缀 + 窗口天数匹配，
    不能写死完整键名：
      'DURATION_LIMIT_UP{2026-08-12|2026-08-25|10|天}' = 1   近10日涨停天数
      'DURATION_LIMIT_UP{2026-07-29|2026-08-25|20|天}' = 6   近20日涨停天数
      'DURATION_LIMIT_UP{2026-06-02|2026-08-25|60|天}' = 13  近60日涨停天数
      '区间最高连板[2026-06-02至2026-08-25]'            = 9.00 近60日最高连板
    2026-08-25 用 002432/600664/002437 三只股票跟真实K线逐项核对，**三只全对**，
    包括本地快照重算会漏掉3天的 600664（东财60日=9，快照重算只有6）。
    """
    code = (item.get("SECURITY_CODE") or "").strip()
    if not code:
        return None

    def _i(v):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return None

    def _f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    d = CoreRecallDetail(code=code, name=(item.get("SECURITY_SHORT_NAME") or "").strip())
    for key, val in item.items():
        if key.startswith("DURATION_LIMIT_UP{"):
            parts = key.split("|")
            window = parts[2] if len(parts) > 2 else None
            if window == "10":
                d.limit_up_days_10d = _i(val)
            elif window == "20":
                d.limit_up_days_20d = _i(val)
            elif window == "60":
                d.limit_up_days_60d = _i(val)
        elif key.startswith("INTERVAL_CHG{"):
            parts = key.split("|")
            window = parts[2] if len(parts) > 2 else None
            if window == "10":
                d.interval_chg_10d = _f(val)
            elif window == "20":
                d.interval_chg_20d = _f(val)
            elif window == "60":
                d.interval_chg_60d = _f(val)
        elif key.startswith("区间最高连板"):
            d.max_board_60d = _i(val)
    d.pct_change = _f(item.get("CHG"))
    d.turnover_rate = _f(item.get("TURNOVER_RATE"))
    d.price = _f(item.get("NEWEST_PRICE"))
    from . import prompt_api
    ds = prompt_api.key_dates(item)
    d.data_date = max(ds) if ds else None
    if d.data_date is not None:
        # Keep only windows whose own end date matches, rather than trusting the latest date of the row.
        dated = prompt_api.parse_row_on(item, d.data_date)
        metrics = {f"pct_change_{n}d": v for n, v in dated["intervals"].items() if n in (10, 20, 60)}
        for n in (10, 20):
            counts = [val for key, val in item.items() if key.startswith("DURATION_LIMIT_UP{")
                      and key.split("|")[1:3] == [d.data_date.isoformat(), str(n)]]
            if len(counts) == 1:
                metrics[f"limit_up_days_{n}d"] = _i(counts[0])
        dated_quotes = []
        single_date = len(set(ds)) == 1
        d.popularity_facts = {"data_date": d.data_date, "metrics": metrics, "dated_quotes": dated_quotes}
        for field, key in (("pct_change", "CHG"), ("amount", "TRADING_VOLUMES"), ("turnover_rate", "TURNOVER_RATE")):
            value = dated[field]
            if value is not None:
                dated_quotes.append(field)
            elif single_date and not any(k.startswith(key + "{") for k in item):
                value = prompt_api.cn_number(item.get(key))
            d.popularity_facts[field] = value
    return d


def fetch_core_recall_details(
    xc_id: str = "xc11bd34d6790101033c",
    fingerprint: str = "a3b5b577646954c0a1ff47146894e3d1",
    keyword: str = CORE_RECALL_KEYWORD,
    page_size: int = 100,
) -> Dict[str, CoreRecallDetail]:
    """
    拉取核心召回名单 + 每只股票的近期活跃度事实。分页任一页失败即整体判不可用返回
    空（跟其它选股函数一致，绝不返回部分结果被当成权威全集）。
    """
    raw = fetch_strong_pool_codes(
        xc_id=xc_id, fingerprint=fingerprint, keyword=keyword,
        page_size=page_size, with_raw=True,
    )
    out: Dict[str, CoreRecallDetail] = {}
    for item in raw:
        d = _parse_core_recall_item(item)
        if d:
            out[d.code] = d
    return out


def _parse_cn_amount(s: str) -> float:
    """把 "675.11亿"/"7232.30万"/纯数字字符串统一解析成元。解析失败返回 0.0。"""
    s = (s or "").strip()
    if not s:
        return 0.0
    try:
        if s.endswith("亿"):
            return float(s[:-1]) * 1e8
        if s.endswith("万"):
            return float(s[:-1]) * 1e4
        return float(s)
    except ValueError:
        return 0.0


def fetch_turnover_top_stocks(keyword: str, page_size: int = 100) -> list[dict]:
    """
    调用东方财富智能选股 search-code 接口（同 fetch_strong_pool_codes 的接口/
    分页逻辑），用于「成交额排序前N」这类 prompt。选股 API 返回的每条数据本身
    就带涨跌幅/成交额/换手率等字段，不需要再对每只股票单独拉K线/快照补数据。

    返回按 API 原始顺序（即已按成交额降序）排列的
    [{"code","name","pct_change","amount","turnover_rate","market"}, ...]。
    分页过程中任一页失败 → 视为本次不可用，返回空列表（同 fetch_strong_pool_codes
    的完整性约束，不把「部分结果」当作权威全集）。
    """
    from . import prompt_api
    out: list[dict] = []
    seen: set[str] = set()
    page_no = 1
    total: Optional[int] = None
    while True:
        try:
            result = prompt_api.search(keyword, page_no=page_no, page_size=page_size)
        except prompt_api.PromptError as e:
            print(f"[fetcher] 成交额选股 API 第 {page_no} 页失败: {e}（本次视为不可用）", flush=True)
            return []

        data_list = result.get("dataList", [])
        if total is None:
            total = result.get("total", len(data_list))

        for item in data_list:
            code = (item.get("SECURITY_CODE") or "").strip()
            if not code or code in seen:
                continue
            seen.add(code)
            out.append({
                "code": code,
                "name": (item.get("SECURITY_SHORT_NAME") or "").strip(),
                "pct_change": float(item.get("CHG") or 0.0),
                "amount": _parse_cn_amount(item.get("TRADING_VOLUMES")),
                "turnover_rate": float(item.get("TURNOVER_RATE") or 0.0),
                "market": (item.get("MARKET_SHORT_NAME") or "").strip(),
            })

        if not data_list or len(out) >= (total or 0):
            break
        page_no += 1

    return out


# 涨跌停选股关键词
LIMIT_MOVE_KEYWORD = "非ST；非退市股票；涨停股票或者跌停股票"


def fetch_limit_move_codes(
    xc_id: str = "xc11bd34d6790101033c",
    fingerprint: str = "a3b5b577646954c0a1ff47146894e3d1",
    keyword: str = LIMIT_MOVE_KEYWORD,
    page_size: int = 100,
    with_names: bool = False,
    with_detail: bool = False,
    with_raw: bool = False,
    raise_on_error: bool = False,
) -> "Set[str] | dict | list":
    """
    调用东方财富智能选股 API，获取今日涨停 + 跌停的非ST非退市股票。
    with_names=True → {code: name}；with_detail=True → {code: {name, limit_dir}}；
    否则返回代码集合。替代原来扫描全量 5206 只股票再过滤涨跌停的逻辑。
    """
    # 直接复用 fetch_strong_pool_codes 的实现，只换 keyword
    return fetch_strong_pool_codes(
        xc_id=xc_id,
        fingerprint=fingerprint,
        keyword=keyword,
        page_size=page_size,
        with_names=with_names,
        with_detail=with_detail,
        raise_on_error=raise_on_error,
    )


# ─── 异常波动 / 重点监控（严重异常波动 UNUSUAL_TYPE=002）─────────────────────────
REGULATORY_UNUSUAL_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"

_REGULATORY_COLUMNS = (
    "SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,UNUSUAL_TYPE,START_DATE,END_DATE,"
    "INFO_CODE,NOTICE_DATE,UNUSUAL_REASON,UNUSUAL_REASON_TYPE,MRAKET_TYPE,"
    "PREDICT_START_DATE,PREDICT_END_DATE,IS_HIS"
)


def fetch_regulatory_unusual(is_his: str = "0", page_size: int = 500) -> list[dict]:
    """
    拉取交易所「严重异常波动 / 重点监控」名单（UNUSUAL_TYPE=002）。
    is_his="0" 当前在监管；"1" 历史。自动翻页。

    数据完整性：任一页失败 → 返回空列表（视为本次不可用），调用方据此保留旧数据、
    不做清除，避免「部分结果」被误当作全集。
    """
    items: list[dict] = []
    page_no = 1
    pages: int | None = None
    complete = True

    with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=20) as client:
        while True:
            params = {
                "pageNumber": page_no,
                "pageSize": page_size,
                "sortColumns": "NOTICE_DATE,END_DATE",
                "sortTypes": "-1,-1",
                "source": "SECURITIES",
                "client": "APP",
                "reportName": "RPT_APP_UNUSUALBASIC",
                "columns": _REGULATORY_COLUMNS,
                "quoteColumns": "",
                "filter": f'(UNUSUAL_TYPE="002")(IS_HIS="{is_his}")',
            }
            try:
                resp = client.get(REGULATORY_UNUSUAL_URL, params=params)
                resp.raise_for_status()
                data = json_or_explain(resp)
            except Exception as e:
                print(f"[fetcher] 重点监管名单第 {page_no} 页失败: {e}（本次视为不可用）")
                complete = False
                break

            result = data.get("result") or {}
            page_data = result.get("data") or []
            if pages is None:
                pages = int(result.get("pages") or 1)

            items.extend(page_data)

            if not page_data or page_no >= (pages or 1):
                break
            page_no += 1
            time.sleep(0.2)

    if not complete:
        return []
    return items


WATCH_UNUSUAL_URL = "https://datacenter.eastmoney.com/securities/api/data/v1/get"
_WATCH_COLUMNS = (
    "SECURITY_CODE,SECURITY_NAME_ABBR,TRADE_DATE,MARKET_CODE,CHANGE_RATE,"
    "MAX_DAYS,DEVUATION_VALUE,CHANGE_RATE_TARGET,IS_HAPPEN,UNUSUAL_TYPE"
)


def fetch_watch_unusual_fluctuate(page_size: int = 500, timeout: int = 20) -> list[dict]:
    """
    东财官方「严重异动预警」(RPT_WATCH_UNUSUAL_FLUCTUATE)——预计算的累计偏离值与逼近度。
    含字段：DEVUATION_VALUE(累计偏离值)、MAX_DAYS(天数)、CHANGE_RATE_TARGET(今日还需涨跌%)、
    IS_HAPPEN(0未触发/1已触发)、UNUSUAL_TYPE(规则原文)。
    按 TRADE_DATE 降序取最新交易日那批；失败返回空。
    """
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
            resp = client.get(WATCH_UNUSUAL_URL, params={
                "reportName": "RPT_WATCH_UNUSUAL_FLUCTUATE",
                "columns": _WATCH_COLUMNS,
                "pageNumber": 1,
                "pageSize": page_size,
                "sortColumns": "TRADE_DATE",
                "sortTypes": "-1",
                "source": "SECURITIES",
                "client": "APP",
            })
            resp.raise_for_status()
            data = json_or_explain(resp)
    except Exception as e:
        print(f"[fetcher] 严重异动预警接口失败: {e}")
        return []

    rows = (data.get("result") or {}).get("data") or []
    if not rows:
        return []
    # 仅保留最新交易日那批（已按 TRADE_DATE 降序）
    latest = (rows[0].get("TRADE_DATE") or "")[:10]
    return [r for r in rows if (r.get("TRADE_DATE") or "")[:10] == latest]


PRICE_ANOMALY_URL = "https://dycalchis.eastmoney.com/price-anomaly/list"


def fetch_price_anomaly_list(page_size: int = 400, timeout: int = 15) -> tuple[list[dict], bool]:
    """
    东财实时「严重异动预测」(dycalchis)。返回 (列表, is_open)。
    字段：c=代码 n=名称 m=市场 x=累计偏离值 d=天数 t=今日还需涨跌幅% a=今日涨跌幅%
      e=规则(4:10日+100% 5:10日-50% 6:30日+200% 7:30日-70%)
      o=状态（盘后 open=0：2=将触发/0=消退；盘中 open=1：1=已触发/0=未触发）
    is_open：True=盘中（o 不区分将触发，需用接近度判定）。失败返回 ([], False)。
    """
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
            resp = client.get(PRICE_ANOMALY_URL, params={
                "team": "h5", "product": "EastMoney", "client": "WAP",
                "version": "9001", "name": "WAP", "user": "12",
                "pageSize": page_size, "pageNo": 1, "sortKey": 0, "sortDir": 0,
            })
            resp.raise_for_status()
            data = json_or_explain(resp)
    except Exception as e:
        print(f"[fetcher] 实时严重异动预测接口失败: {e}")
        return [], False
    return (data.get("data") or [], bool(data.get("open")))


QUOTE_URL = "https://push2.eastmoney.com/api/qt/stock/get"


def _fetch_index_amount_sina(secid: str, timeout: int = 10) -> Optional[float]:
    """
    指数当日成交额（元）——新浪 hq.sinajs.cn 实时行情接口，跟东财完全独立的
    数据源/服务器。格式：var hq_str_sh000001="名称,今开,昨收,现价,最高,最低,
    买一,卖一,成交量,成交额,...";（跟 _batch_sina_pct_change 用的是同一接口）。
    失败返回 None。
    """
    market, _, code = secid.partition(".")
    prefix = "bj" if code.startswith("899") else ("sh" if market == "1" else "sz")
    key = f"{prefix}{code}"
    try:
        with httpx.Client(headers=SINA_HEADERS, timeout=timeout) as client:
            resp = client.get(SINA_HQ_URL + key)
        content = resp.text.split('"')[1]
        fields = content.split(",")
        if len(fields) < 10:
            return None
        return float(fields[9])
    except Exception as e:  # noqa: BLE001
        print(f"[fetcher] 指数 {secid} 新浪实时成交额补数失败: {type(e).__name__}: {e}", flush=True)
        return None


def _fetch_index_amount_eastmoney(secid: str, timeout: int = 15) -> Optional[float]:
    """
    指数当日成交额（元）——东财实时行情快照接口（push2，非持续被限流的push2his
    历史K线接口），只取 f48（成交额）这一个字段。作为新浪失败时的兜底。
    """
    try:
        client = _thread_warmed_client(timeout=timeout)
        resp = client.get(QUOTE_URL, params={"secid": secid, "fields": "f48", "invt": 2, "fltt": 1})
        amt = (json_or_explain(resp, f"东财指数成交额 {secid} ").get("data") or {}).get("f48")
        return float(amt) if amt is not None else None
    except Exception as e:  # noqa: BLE001
        print(f"[fetcher] 指数 {secid} 东财实时成交额补数失败: {type(e).__name__}: {e}", flush=True)
        return None


ULIST_QUOTE_URL = "https://push2.eastmoney.com/api/qt/ulist.np/get"
_QUOTE_FIELDS = "f2,f3,f5,f6,f8,f12,f14,f15,f16,f17,f18"
_QUOTE_BATCH_SIZE = 60  # 单次请求 secids 数量上限（实测60只没问题），超出自动分批


def _w2s_log(tag: str, msg: str) -> None:
    """
    诊断日志：追加写到 backend/logs/w2s_radar_{今天}.log，跟 scheduler.py 里
    定时刷新用的是同一个文件——不管这次刷新是定时任务触发还是用户点按钮触发，
    都写进同一份当天的日志，用户点完刷新按钮后直接 `cat`/`tail` 这一个文件
    就能拿到完整诊断信息，不用去翻 journalctl。故意不复用 scheduler.py 的
    `_log`（避免 service 层反向依赖 scheduler 模块），就地实现同样的几行。
    """
    import os
    from datetime import datetime as _dt
    try:
        log_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "logs")
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, f"w2s_radar_{date.today().isoformat()}.log")
        ts = _dt.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(log_path, "a") as f:
            f.write(f"[{ts}] [{tag}] {msg}\n")
    except Exception:  # noqa: BLE001
        pass  # 诊断日志本身不能变成新的故障点


@dataclass
class StockQuote:
    """个股实时快照（弱转强雷达用）。全仓库此前没有任何地方暴露过当前绝对价格
    ——之前所有页面都只用涨跌幅，这是第一个真正拉「现价」的地方。

    2026-08-23起三路数据源并发/兜底后修的一个真实bug：东财原始字段单位是
    "手"、腾讯也是"手"，但新浪是"股"，三者混进同一个 volume 字段却在下游
    统一按"手"处理（*100换算股数），导致新浪来源的候选VWAP系统性缩小100倍
    被合理性校验拦掉、悄悄退化成MA5——不是随机噪音，是"只要这只股票这次
    刷新恰好分到新浪那一路，VWAP就必然丢"。现在统一规定：**volume 字段在
    这个 dataclass 里永远是"股"**，各数据源自己的解析函数负责把各自的原始
    单位换算成股，调用方（比如 _compute_vwap）不用再关心数据来自哪个源。
    """
    code: str
    name: str
    price: Optional[float] = None
    pct_change: Optional[float] = None
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    prev_close: Optional[float] = None
    volume: Optional[float] = None  # 股（不是手）——见上面class docstring
    amount: Optional[float] = None
    turnover_rate: Optional[float] = None
    # 这条报价属于哪个交易日（2026-08-25新增）。新增它是因为 kline_bar_from_quote()
    # 要拿实时行情去补K线拉取失败的那一根"今日"——如果不校验行情本身的日期，
    # 就会用一个可能同样过期的数据源去"修"另一个过期数据源，等于换个门再犯一次
    # 同样的错（本仓库反复踩过的"自证式新鲜度"坑）。None = 该数据源没提供日期，
    # 一律当作不可信、不用于补K线（东财push2这一路就是None：它的字段集里没有
    # 可靠日期字段，而且生产上这一路本来就已经降级为纯兜底）。
    trade_date: Optional[date] = None
    # 完整的行情时间戳（2026-08-26新增）。只有日期不够用：腾讯的K线接口在盘中就会
    # 发当日那根**尚未收盘**的bar，它的date确实是今天，close字段却是现价。此前
    # daily_update 只校验"bar是不是今天的"，于是盘中每跑一次就把当时的现价当收盘价
    # 写进当日快照——生产上用户一天手动点了9次更新，600984盘中封涨停时被记成
    # close=5.43/+9.92%，实际收盘4.66/-5.67%（炸板），库里却是一个涨停。
    # 这个时间戳是**市场自己给的时间**，比本机时钟可靠（也不用硬编码15:00收盘、
    # 半日市那种特例），所以判定"这一天收没收盘"一律以它为准。
    trade_dt: Optional[datetime] = None


TENCENT_QUOTE_URL = "https://qt.gtimg.cn/q="


SH_TZ = timezone(timedelta(hours=8))
# A股收盘时间。用它只是给"已收盘"划一条线，不用于判断"现在能不能拿到数据"——
# 后者一律用能力探测（见 fetch_klines_batch 里的新浪当日bar探测），不看时钟。
_MARKET_CLOSE = dtime(15, 0)


def _parse_tencent_trade_dt(fields: list[str]) -> Optional[datetime]:
    """
    腾讯字段30是 'YYYYMMDDHHMMSS' 形式的行情时间戳（2026-08-25用实盘响应核对：
    sh600000 返回 '20260825161259'；2026-08-26盘后复核 sh600984 返回
    '20260826161449'，秒级都对得上）。取不到/格式不对返回 None，调用方按
    "时间未知=不可信"处理，不猜。

    时分秒部分残缺时退回当天 00:00:00——那样 bar_is_settled() 会判成"未收盘"，
    是安全的方向（宁可少写一次，不可把盘中价当收盘价）。
    """
    if len(fields) <= 30:
        return None
    raw = fields[30].strip()
    if len(raw) < 8 or not raw[:8].isdigit():
        return None
    try:
        y, m, d = int(raw[:4]), int(raw[4:6]), int(raw[6:8])
        hh = mm = ss = 0
        if len(raw) >= 14 and raw[8:14].isdigit():
            hh, mm, ss = int(raw[8:10]), int(raw[10:12]), int(raw[12:14])
        return datetime(y, m, d, hh, mm, ss, tzinfo=SH_TZ)
    except ValueError:
        return None


def _parse_tencent_trade_date(fields: list[str]) -> Optional[date]:
    """只要日期的场景（校验行情是不是今天的）。时间部分见 _parse_tencent_trade_dt。"""
    dt = _parse_tencent_trade_dt(fields)
    return dt.date() if dt else None


def bar_is_settled(bar_date: date, market_now: datetime) -> bool:
    """
    这根bar代表的那个交易日**收盘了没有**——决定它的 close 是"收盘价"还是"现价"。

    这是本仓库第三个"同一个市场事实只能有一套判定函数"的地方（前两个是
    build_kline_bar 和 exact_limit_price）。之所以必须单独抽出来：腾讯K线接口盘中
    就发当日bar，`bar.date == today` 恒为真，光看日期永远分不出"今天已收盘的终值"
    和"今天进行中的现价"。

    market_now 用市场自己的时间戳（腾讯行情字段30），不用本机时钟。
    """
    if bar_date < market_now.date():
        return True            # 历史交易日，必然已收盘
    if bar_date > market_now.date():
        return False           # 未来日期，防御性判否
    return market_now.time() >= _MARKET_CLOSE


def probe_market_now(timeout: int = 8) -> Optional[datetime]:
    """
    向腾讯要一条报价，读出**市场时间**。整轮 daily_update 只需要问一次。

    拿不到返回 None，调用方自己决定退回本机时钟还是放弃——这里不替它做决定，
    也不悄悄用本机时钟冒充市场时间（那正是"自证式新鲜度"那类坑）。
    """
    try:
        quotes = _fetch_quotes_tencent([("600000", 1)], timeout=timeout)
    except Exception:  # noqa: BLE001
        return None
    q = quotes.get("600000")
    return q.trade_dt if q else None


def _parse_tencent_quote_line(line: str) -> Optional[Tuple[str, "StockQuote"]]:
    """
    解析腾讯 qt.gtimg.cn 单行实时行情：v_sh600000="...~"分隔的约90个字段。
    字段含义没有官方文档，下面几个下标是 2026-08-23 用真实数据跟东财权威值
    交叉核对过的（600000/002081 两只股票，价格/成交量/成交额/换手率均对得上，
    不是拍脑袋猜的位置）：
      1=名称(GBK编码，不用) 2=代码 3=现价 4=昨收 5=今开 6=成交量(手，
      单位跟东财原始f5字段一致，这里在解析层直接*100换算成股——
      StockQuote.volume 的统一约定是"股"，不能指望下游VWAP计算函数自己
      知道"这条数据是腾讯来的所以要*100、新浪来的就不用"，那样跟本仓库
      当前多源并发的架构不匹配，2026-08-23 就是因为这个不一致导致走新浪
      那一路的候选VWAP系统性缩小100倍被合理性校验拦掉、悄悄退化成MA5
      的真实bug，修复后统一在这里转换）
      33=最高 34=最低 37=成交额(万元，需*10000换算成元) 38=换手率(%，
      跟东财 turnover_rate 语义/数值完全一致，是本仓库唯一一个新浪没有
      而腾讯有的关键字段，兜底时用腾讯而不是新浪能保留这个数据不缺失)。
    """
    if not line.startswith("v_"):
        return None
    try:
        key_part = line.split("=")[0]
        raw_code = key_part.split("_", 1)[-1]  # sh600000
        pure_code = raw_code[2:]
        content = line.split('"')[1]
        fields = content.split("~")
        if len(fields) < 39:
            return None
        price = float(fields[3])
        prev_close = float(fields[4])
        open_p = float(fields[5])
        volume = float(fields[6]) * 100  # 手→股
        high = float(fields[33])
        low = float(fields[34])
        amount = float(fields[37]) * 10000
        turnover_rate = float(fields[38]) if fields[38] not in ("", "-") else None
        if price <= 0 and prev_close <= 0:
            return None  # 停牌/无数据，不构造一个全零的假报价
        pct_change = round((price - prev_close) / prev_close * 100, 2) if prev_close > 0 else None
        return pure_code, StockQuote(
            code=pure_code, name="", price=price, pct_change=pct_change,
            open=open_p, high=high, low=low, prev_close=prev_close,
            volume=volume, amount=amount, turnover_rate=turnover_rate,
            trade_date=_parse_tencent_trade_date(fields),
            trade_dt=_parse_tencent_trade_dt(fields),
        )
    except (ValueError, IndexError):
        return None


def _fetch_quotes_tencent(codes_markets: list[tuple[str, int]], timeout: int = 10) -> Dict[str, StockQuote]:
    """
    腾讯 qt.gtimg.cn 批量实时行情——push2.eastmoney.com 兜底源，排在新浪之前，
    因为腾讯格式里有换手率（新浪没有），字段完整度更接近东财原始数据，兜底时
    数据损失更小。跟 _fetch_kline_tencent（K线兜底）是同一个"东财→腾讯"模式，
    只是这里是实时快照不是历史K线。
    """
    result: Dict[str, StockQuote] = {}
    if not codes_markets:
        return result
    batch_size = 60
    batches = [codes_markets[i:i + batch_size] for i in range(0, len(codes_markets), batch_size)]
    with httpx.Client(headers=TENCENT_HEADERS, timeout=timeout) as client:
        for batch in batches:
            keys = [
                f"{quote_prefix(code, market)}{code}"
                for code, market in batch
            ]
            try:
                resp = client.get(TENCENT_QUOTE_URL + ",".join(keys))
                for line in resp.text.splitlines():
                    parsed = _parse_tencent_quote_line(line)
                    if parsed:
                        code, quote = parsed
                        result[code] = quote
            except Exception as e:  # noqa: BLE001
                _w2s_log("QUOTE", f"腾讯兜底批量请求失败（{len(batch)}只）: {type(e).__name__}: {e}")
    return result


def _parse_sina_quote_line(line: str) -> Optional[Tuple[str, "StockQuote"]]:
    """
    解析新浪 hq.sinajs.cn 单行实时行情：var hq_str_sh600000="名称,今开,昨收,现价,
    最高,最低,竞买价,竞卖价,成交量,成交额,...(买卖五档)...,日期,时间,状态,扩展字段";
    成交量字段单位是"股"（不像东财 f5 是"手"，这里不需要 *100 换算）。新浪不
    直接提供换手率，quote.turnover_rate 留 None，不编造。名称字段是GBK编码，
    这里不使用（跟 _batch_sina_pct_change 的既有处理方式一致，只取数值字段）。
    """
    if not line.startswith("var hq_str_"):
        return None
    try:
        key_part = line.split("=")[0]
        raw_code = key_part.split("_")[-1]  # sh600000
        pure_code = raw_code[2:]
        content = line.split('"')[1]
        fields = content.split(",")
        if len(fields) < 10:
            return None
        open_p = float(fields[1])
        prev_close = float(fields[2])
        price = float(fields[3])
        high = float(fields[4])
        low = float(fields[5])
        volume = float(fields[8])
        amount = float(fields[9])
        if price <= 0 and prev_close <= 0:
            return None  # 停牌/无数据，不构造一个全零的假报价
        pct_change = round((price - prev_close) / prev_close * 100, 2) if prev_close > 0 else None
        # 字段30是行情日期（2026-08-25用实盘响应核对：sh600000 返回 '2026-08-25'）。
        # 新浪对部分标的会返回更短的行情串（没有买卖五档也就没有后面的日期），
        # 这时留 None，调用方按"日期未知=不可信"处理。
        trade_date = None
        if len(fields) > 30:
            try:
                trade_date = date.fromisoformat(fields[30].strip())
            except ValueError:
                trade_date = None
        return pure_code, StockQuote(
            code=pure_code, name="", price=price, pct_change=pct_change,
            open=open_p, high=high, low=low, prev_close=prev_close,
            volume=volume, amount=amount, turnover_rate=None,
            trade_date=trade_date,
        )
    except (ValueError, IndexError):
        return None


def _fetch_quotes_sina(codes_markets: list[tuple[str, int]], timeout: int = 10) -> Dict[str, StockQuote]:
    """
    新浪 hq.sinajs.cn 批量实时行情——兜底链路的最后一道（东财push2、腾讯都
    拿不到数据时才用）。2026-08-23 生产环境实测：push2.eastmoney.com 三个
    后端IP针对本服务器出口IP全部返回502（本地测试始终正常），但新浪/腾讯/
    东财智能选股接口（不同子域名）均正常，判断是 push2 这一个域名被针对性
    限流/防护，不是东财整体故障也不是网络链路问题。排在腾讯之后是因为新浪
    的公开行情格式没有换手率字段（腾讯有，且经真实数据核对跟东财完全一致），
    数据完整度更低，只在腾讯也失败时才用。新浪接口本身在本仓库已经用于
    涨跌幅/指数成交额查询（见 _batch_sina_pct_change/_fetch_index_amount_sina），
    是验证过的独立数据源。返回格式跟东财版本完全一致（Dict[code, StockQuote]），
    调用方不需要关心数据来自哪个源。
    """
    result: Dict[str, StockQuote] = {}
    if not codes_markets:
        return result
    # 前缀统一走 quote_prefix（含北交所 bj），不要在这里再写一份二分映射
    batch_size = 150  # 沿用 _batch_sina_pct_change 的既有批量大小
    batches = [codes_markets[i:i + batch_size] for i in range(0, len(codes_markets), batch_size)]
    with httpx.Client(headers=SINA_HEADERS, timeout=timeout) as client:
        for batch in batches:
            keys = [f"{quote_prefix(code, mkt)}{code}" for code, mkt in batch]
            try:
                resp = client.get(SINA_HQ_URL + ",".join(keys))
                for line in resp.text.splitlines():
                    parsed = _parse_sina_quote_line(line)
                    if parsed:
                        code, quote = parsed
                        result[code] = quote
            except Exception as e:  # noqa: BLE001
                _w2s_log("QUOTE", f"新浪兜底批量请求失败（{len(batch)}只）: {type(e).__name__}: {e}")
    return result


def _split_round_robin(items: list, n: int) -> list[list]:
    """轮询分组，尽量均匀——不用顺序切片，避免候选列表本身如果有板块/代码
    聚集，切片后某一路正好全是同一个板块这种偏差。"""
    groups: list[list] = [[] for _ in range(n)]
    for i, item in enumerate(items):
        groups[i % n].append(item)
    return groups


def _fetch_quotes_eastmoney(codes_markets: list[tuple[str, int]], timeout: int = 15) -> Dict[str, StockQuote]:
    """
    东财 push2 批量拉取一组代码：分批（超过 _QUOTE_BATCH_SIZE）+ 批内并发 +
    每批3次快速重试（间隔0.5-1秒，处理连接抖动这类几秒内能过去的瞬时故障）。
    3次都没拿到可解析响应的批次直接放弃、留给调用方（fetch_stock_quotes_batch）
    换别的数据源兜底——不在这里做"同源二次重试"，那属于更高层的兜底策略。
    """
    result: Dict[str, StockQuote] = {}
    if not codes_markets:
        return result
    batches = [codes_markets[i:i + _QUOTE_BATCH_SIZE] for i in range(0, len(codes_markets), _QUOTE_BATCH_SIZE)]

    def _fetch_one_batch(batch: list[tuple[str, int]], batch_label: str) -> None:
        secids = ",".join(f"{market}.{code}" for code, market in batch)
        for attempt in range(3):
            resp = None
            try:
                client = _thread_warmed_client(timeout=timeout)
                resp = client.get(ULIST_QUOTE_URL, params={"secids": secids, "fields": _QUOTE_FIELDS, "fltt": 2})
                try:
                    payload = resp.json()
                except Exception as parse_err:  # noqa: BLE001
                    _w2s_log(
                        "QUOTE",
                        f"东财批次{batch_label}第{attempt + 1}次尝试：HTTP {resp.status_code}响应无法解析为JSON"
                        f"（{type(parse_err).__name__}），Content-Length={resp.headers.get('content-length', '?')}，"
                        f"实际body长度={len(resp.content)}，body前200字符={resp.text[:200]!r}",
                    )
                    raise
                diff = ((payload.get("data") or {}).get("diff")) or []
                for row in diff:
                    code = row.get("f12")
                    if not code:
                        continue
                    raw_volume = row.get("f5")  # 原始单位"手"
                    result[code] = StockQuote(
                        code=code,
                        name=row.get("f14") or "",
                        price=row.get("f2"),
                        pct_change=row.get("f3"),
                        volume=raw_volume * 100 if raw_volume is not None else None,  # 手→股
                        amount=row.get("f6"),
                        turnover_rate=row.get("f8"),
                        high=row.get("f15"),
                        low=row.get("f16"),
                        open=row.get("f17"),
                        prev_close=row.get("f18"),
                    )
                if len(diff) < len(batch):
                    _w2s_log(
                        "QUOTE",
                        f"东财批次{batch_label}第{attempt + 1}次尝试：HTTP {resp.status_code}，"
                        f"请求{len(batch)}只只返回{len(diff)}只（部分缺席，非报错，可能是停牌/退市/代码不存在）",
                    )
                else:
                    _w2s_log("QUOTE", f"东财批次{batch_label}第{attempt + 1}次尝试：成功，{len(batch)}只全部返回")
                return
            except Exception as e:  # noqa: BLE001
                if resp is None:
                    _w2s_log(
                        "QUOTE",
                        f"东财批次{batch_label}第{attempt + 1}次尝试失败（{len(batch)}只，未收到响应）: {type(e).__name__}: {e}",
                    )
                if attempt == 2:
                    # 详细诊断（HTTP状态/Content-Length/body前200字符）在上面写进了
                    # w2s_radar 日志；控制台这行原来只打异常类型名，等于什么也没说
                    print(f"[fetcher] 东财批量行情快照拉取失败（{len(batch)}只，重试3次均失败）: "
                          f"{type(e).__name__}: {str(e)[:160]}"
                          f"（详细诊断见 logs/w2s_radar_*.log 的 [QUOTE] 行）", flush=True)
                else:
                    time.sleep(0.5 * (attempt + 1))

    if len(batches) == 1:
        _fetch_one_batch(batches[0], "1")
    else:
        with ThreadPoolExecutor(max_workers=min(5, len(batches))) as executor:
            list(executor.map(lambda pair: _fetch_one_batch(pair[1], str(pair[0] + 1)), enumerate(batches)))
    return result


# 2026-08-23 二次调整：push2.eastmoney.com 在生产环境持续（跨越18:30-21:00
# 多轮测试，超过2.5小时）针对本服务器出口IP返回502，不是瞬时抖动，用户
# 明确要求把东财push2从"三路主力之一"降级为"纯兜底"——腾讯+新浪两路并发
# 做主力，东财只在腾讯/新浪都拿不到数据时才顶上（单跳，不递归重试）。
# 腾讯/新浪目前观察下来稳定，主力流量不再分给一个已知持续故障的源，避免
# 白白浪费3次重试+502的时间。东财一旦自己恢复正常，这里不需要再改代码——
# 它依然是兜底源，只是不再是主力，恢复后兜底命中率自然会体现出来。


def fetch_stock_quotes_batch(codes_markets: list[tuple[str, int]], timeout: int = 15) -> Dict[str, StockQuote]:
    """
    批量拉取个股实时快照：现价/涨跌幅/今开/最高/最低/昨收/成交量/成交额/换手率。
    codes_markets: [(code, market), ...]，market 约定同 fetch_kline：1=SH，0=SZ。

    2026-08-23 两次调整：
      1）改为多路并发分摊 + 单跳兜底（原来是"全部先打东财，东财整批失败才
         依次落到腾讯/新浪"，生产环境实测 push2.eastmoney.com 被针对性限流
         后这种"全量集中打一个源"的模式会导致该源持续拿不到数据；改成候选
         轮询拆开分别打不同源并发，某一路彻底拿不到数据时只换一个源单独
         补一次，不原地重试也不轮流试遍所有源，避免连带把兜底目标也打出
         限流）。
      2）push2.eastmoney.com 持续故障超过2.5小时（跨多轮测试确认不是瞬时
         抖动）后，东财从"三路主力之一"降级为"纯兜底"——腾讯+新浪两路
         并发做主力，东财只在两路都拿不到数据时才顶上（单跳兜底，同样不
         递归重试）。腾讯字段完整度最接近东财（含换手率，经真实数据核对
         跟东财权威值完全一致，见 _parse_tencent_quote_line），新浪没有
         换手率、完整度最低，两路都缺席时东财兜底能补回完整数据。

    调用方按 code not in result 处理缺失，不因为个别股票/个别源失败拖垮整批。
    """
    result: Dict[str, StockQuote] = {}
    if not codes_markets:
        return result

    groups = _split_round_robin(codes_markets, 2)
    sources: dict[str, tuple[list[tuple[str, int]], Callable]] = {
        "tencent": (groups[0], lambda pairs: _fetch_quotes_tencent(pairs, timeout=timeout)),
        "sina": (groups[1], lambda pairs: _fetch_quotes_sina(pairs, timeout=timeout)),
    }
    _w2s_log(
        "QUOTE",
        f"两路并发拉取行情（东财push2降级为纯兜底）：请求{len(codes_markets)}只，"
        f"腾讯{len(groups[0])}只/新浪{len(groups[1])}只",
    )

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = {executor.submit(fn, pairs): name for name, (pairs, fn) in sources.items() if pairs}
        for future in as_completed(futures):
            name = futures[future]
            try:
                partial = future.result()
            except Exception as e:  # noqa: BLE001
                partial = {}
                _w2s_log("QUOTE", f"{name}主路请求异常: {type(e).__name__}: {e}")
            result.update(partial)
            assigned = len(sources[name][0])
            _w2s_log("QUOTE", f"{name}主路完成：分配{assigned}只，成功{len(partial)}只")

    # 单跳兜底：腾讯/新浪两路里没拿到数据的部分，合并成一批统一交给东财push2
    # 兜底一次——不是原地重试，也不是每一路各自单独发一次兜底请求（那样会
    # 对同一个兜底源发两次并发请求，没有必要，合并成一批更省请求量）。
    still_missing = [(code, market) for code, market in codes_markets if code not in result]
    if still_missing:
        _w2s_log("QUOTE", f"腾讯+新浪后仍缺席{len(still_missing)}只，东财push2兜底一次")
        try:
            fb_result = _fetch_quotes_eastmoney(still_missing, timeout=timeout)
        except Exception as e:  # noqa: BLE001
            fb_result = {}
            _w2s_log("QUOTE", f"东财push2兜底时异常: {type(e).__name__}: {e}")
        result.update(fb_result)
        _w2s_log("QUOTE", f"东财push2兜底完成：{len(fb_result)}/{len(still_missing)}只补齐")

    missing = [code for code, _ in codes_markets if code not in result]
    _w2s_log(
        "QUOTE",
        f"批量拉取完成：请求{len(codes_markets)}只，成功{len(result)}只，缺席{len(missing)}只"
        + (f"（前10个：{','.join(missing[:10])}）" if missing else ""),
    )
    return result


def fetch_index_amount(secid: str, timeout: int = 15) -> Optional[float]:
    """
    指数当日成交额（元）——默认走新浪实时行情（跟东财完全独立的服务器，
    历史上没出现过东财这种针对性限流），失败才回退东财 push2 快照接口。
    用于 K 线因东财限流回退腾讯/新浪、但那两个源没有成交额字段时，单独
    补齐"最新一日成交额"。两个源都失败返回 None（调用方按"仍缺失"处理，
    不阻断整体流程）。
    """
    amt = _fetch_index_amount_sina(secid, timeout=min(timeout, 10))
    if amt is not None:
        return amt
    return _fetch_index_amount_eastmoney(secid, timeout=timeout)


def fetch_index_kline(secid: str, days: int = 70, timeout: int = 15) -> list[dict]:
    """
    拉取指数日线（用于偏离值基准）。secid 形如 '1.000001'（上证）/'0.399006'（创业板指）。
    返回 [{'date': 'YYYY-MM-DD', 'close': float, 'pct_change': float}, ...]，按日期升序。
    失败返回空列表。

    2026-08-23起：腾讯为主力，新浪补北证指数历史缺口（腾讯对北证只有最新
    一根），东财push2his降级为两者都不够时的最后兜底——这几个固定指数secid
    此前就已经确认"长期被东财push2his接口针对性限流"（实测重试基本不会
    成功），加上同一次诊断发现的 push2/push2his 域名持续故障，没有理由继续
    把东财当主力，指数只有5个，顺序尝试即可，不需要并发分摊。

    "够不够"要跟这次实际请求的 days 比，不能跟固定的61硬比——daily_update
    的日常同步走 index_trend_service._gap_days()，绝大多数时候只补几天的
    缺口（days个位数到十位数很常见），腾讯只要把这几天补齐就已经完全满足
    这次请求，不该因为"少于61根"就白白再去试新浪、甚至捎带打一次已知会
    失败的东财——61只在"days本来就要得多"（比如首次建库拉320天）时才有
    意义。这是2026-08-23这版重构上线当天从真实daily_update日志里发现的
    真实问题，不是假设。
    """
    threshold = min(days, 61)
    out = _fetch_index_kline_tencent(secid, days=days, timeout=timeout)
    if len(out) < threshold:
        # 腾讯对北证指数只有最新一根 → 用新浪补（有北证50完整历史）
        sina = _fetch_index_kline_sina(secid, days=days, timeout=timeout)
        if len(sina) > len(out):
            out = sina
    if len(out) >= threshold:
        return out

    # 腾讯+新浪都不够，东财兜底（原始 klines 字段：f51 日期, f53 收盘, f59 涨跌幅%）
    end_date = date.today().strftime("%Y%m%d")
    raw: list = []
    try:
        client = _thread_warmed_client(timeout=timeout)
        resp = client.get(KLINE_URL, params={
            "secid": secid,
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "lmt": days,
            "klt": 101,
            "fqt": 1,
            "end": end_date,
        })
        payload = json_or_explain(resp, f"东财指数K线 {secid} ")
        raw = (payload.get("data") or {}).get("klines") or []
    except Exception as e:  # noqa: BLE001
        print(f"[fetcher] 指数 {secid} 腾讯+新浪均不足，东财兜底也失败: {type(e).__name__}", flush=True)
        return out  # 东财也失败，返回目前手头最好的结果（可能仍不足61条，但好过空）

    em_out: list[dict] = []
    for line in raw:
        parts = line.split(",")
        if len(parts) < 9:
            continue
        try:
            em_out.append({
                "date": parts[0],
                "open": float(parts[1]),
                "close": float(parts[2]),
                "high": float(parts[3]),
                "low": float(parts[4]),
                "volume": float(parts[5]),   # 成交量（手）
                "amount": float(parts[6]),   # 成交额（元）
                "pct_change": float(parts[8]),
            })
        except (ValueError, IndexError):
            continue
    return em_out if len(em_out) > len(out) else out


def fetch_sector_kline_detailed(sector_code: str, days: int = 300,
                                timeout: int = 15) -> tuple:
    """
    同 fetch_sector_kline，但额外返回**为什么没拿到**：(rows, kind, detail, retry_after)。

    2026-09-04 加。原来三件不同的事都返回 `[]`——网络异常、HTTP 200 但没有序列、
    行全部解析失败。回填靠"连续 N 次失败"判定被限流，而这三者里只有第一类该退避：

        no_data  合法 JSON、确实没有这段序列  → 数据本身如此，退避没有意义
        blocked  被拦 / 空响应 / 连接被掐    → 必须退避
        error    拿到了却解析不出来           → 接口变了，退避也没用但要报出来

    分不清就只有两种结局：该退避时硬打（加深封锁），不该退避时空等。这是
    "用一个空值表达好几件事"在限速场景下的具体代价，跟 turnover_rate=0.0 同源。

    retry_after 来自服务端的 Retry-After 头——它明说了等多久就听它的。
    """
    try:
        client = _thread_warmed_client(timeout=timeout)
        resp = client.get(KLINE_URL, params={
            "secid": f"90.{sector_code}",
            "fields1": "f1,f2,f3,f4,f5,f6",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
            "lmt": days, "klt": 101, "fqt": 1,
            "end": date.today().strftime("%Y%m%d"),
        })
    except Exception as e:  # noqa: BLE001
        # 连接层异常：连接重置、超时、协议错误。push2his 被限流时正是成片的
        # RemoteProtocolError（见 fetch_index_kline 那段历史），一律当被限流处理
        return [], "blocked", f"{type(e).__name__}: {str(e)[:80]}", None

    retry_after = None
    try:
        retry_after = float(resp.headers.get("Retry-After") or 0) or None
    except (TypeError, ValueError):
        retry_after = None
    if resp.status_code in (403, 429, 451, 503):
        return [], "blocked", f"HTTP {resp.status_code}", retry_after

    try:
        payload = json_or_explain(resp, f"东财板块K线 {sector_code} ")
    except ResponseNotJSON as e:
        # HTTP 200 + 空 body / HTML 拦截页都落在这里，都是限流的表现
        return [], "blocked", str(e)[:120], retry_after

    raw = (payload.get("data") or {}).get("klines") or []
    if not raw:
        # 合法 JSON 但没有序列 —— 这个板块本来就没有指数日线，不是我们被拦了。
        # **不退避**：退避解决不了"数据不存在"
        return [], "no_data", "接口返回合法 JSON，但 data.klines 为空", None

    out = _parse_sector_klines(raw)
    if not out:
        return [], "error", f"拿到 {len(raw)} 行但一行都解析不出（接口格式可能变了）", None
    return out, "ok", "", None


def _parse_sector_klines(raw: list) -> list[dict]:
    out: list[dict] = []
    for line in raw:
        parts = line.split(",")
        if len(parts) < 9:
            continue
        try:
            out.append({
                "date": parts[0],
                "open": float(parts[1]), "close": float(parts[2]),
                "high": float(parts[3]), "low": float(parts[4]),
                "volume": float(parts[5]),      # 手（东财板块口径，同板块内可比）
                "amount": float(parts[6]),      # 元
                "pct_change": float(parts[8]),
            })
        except (ValueError, IndexError):
            continue
    return out


def fetch_sector_kline(sector_code: str, days: int = 300,
                       timeout: int = 15) -> list[dict]:
    """
    板块指数日线。`sector_code` 是 `BK0832` 这种码（对应 sectors.code）。
    返回与 fetch_index_kline 同结构的 dict 列表，按日期升序；失败返回空列表。

    **刻意不复用 fetch_index_kline()**：那个函数是**腾讯优先**的——那个优先级是为
    那 5 个固定指数定的（它们此前确认被 push2his 针对性限流），而腾讯根本没有 BK
    板块码。实测 `fetch_index_kline("90.BK0832")` 会先走腾讯拿到畸形数据，再在兜底
    里抛 `'list' object has no attribute 'get'`——**不是"板块拉不到"，是走错了路**。

    板块只有东财这一个源，所以直连 push2his，不做多源兜底。失败就是失败，
    返回空列表让调用方如实记录，不用别的板块或别的日期顶替。

    实测 BK0832 工业互联网可取 300 根（2025-06-16 ~ 2026-09-03），够 RS_sector 用。

    **只是 fetch_sector_kline_detailed 的薄封装**，丢掉失败原因。要做限速的调用方
    一律用 detailed 版——分不清"被限流"和"这个板块没数据"就做不对退避。
    """
    rows, kind, detail, _ = fetch_sector_kline_detailed(sector_code, days, timeout)
    if kind != "ok":
        print(f"[fetcher] 板块K线 {sector_code} {kind}: {detail}", flush=True)
    return rows


def _fetch_index_kline_sina(secid: str, days: int = 320, timeout: int = 15) -> list[dict]:
    """
    指数日线新浪兜底源（东财被指纹封锁、腾讯无北证指数历史时使用）。
    返回与 fetch_index_kline 相同的 dict 结构；失败返回空列表。
    """
    import json as _json
    market, _, code = secid.partition(".")
    prefix = "bj" if code.startswith("899") else ("sh" if market == "1" else "sz")
    url = (
        "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData"
        f"?symbol={prefix}{code}&scale=240&ma=no&datalen={days}"
    )
    try:
        with httpx.Client(headers=HEADERS, follow_redirects=True, timeout=timeout) as client:
            text = client.get(url).text
        # JSONP：var _=([...]) → 取第一个 '(' 与最后一个 ')' 之间
        start, end = text.find("("), text.rfind(")")
        if start < 0 or end <= start:
            return []
        rows = _json.loads(text[start + 1: end])
    except Exception as e:
        print(f"[fetcher] 指数 {secid} 新浪兜底失败: {e}")
        return []

    out: list[dict] = []
    prev_close: float | None = None
    for r in rows:
        try:
            close = float(r["close"])
            out.append({
                "date": str(r["day"]),
                "open": float(r["open"]),
                "close": close,
                "high": float(r["high"]),
                "low": float(r["low"]),
                "volume": float(r.get("volume") or 0),
                "pct_change": round((close - prev_close) / prev_close * 100, 4) if prev_close else 0.0,
            })
            prev_close = close
        except (KeyError, ValueError, TypeError):
            continue
    return out


def _fetch_index_kline_tencent(secid: str, days: int = 70, timeout: int = 15) -> list[dict]:
    """指数日线腾讯兜底源。secid '1.000001'→'sh000001'，'0.399006'→'sz399006'。
    腾讯无涨跌幅字段，用相邻收盘价计算。"""
    market, _, code = secid.partition(".")
    # 北证指数（899xxx）走 bj 前缀；沪 1→sh，深 0→sz
    prefix = "bj" if code.startswith("899") else ("sh" if market == "1" else "sz")
    full = f"{prefix}{code}"
    try:
        with httpx.Client(headers=TENCENT_HEADERS, timeout=timeout) as client:
            resp = client.get(TENCENT_KLINE_URL, params={"param": f"{full},day,,,{days},qfq"})
            data = json_or_explain(resp, f"腾讯指数K线 {full} ")
        node = data.get("data", {}).get(full, {})
        raw = node.get("day") or node.get("qfqday") or []
    except Exception as e:
        print(f"[fetcher] 指数 {secid} 腾讯兜底失败: {e}", flush=True)
        return []

    out: list[dict] = []
    prev_close: float | None = None
    for bar in raw:
        try:
            d, close = bar[0], float(bar[2])
            open_p, high_p, low_p = float(bar[1]), float(bar[3]), float(bar[4])
        except (ValueError, IndexError):
            continue
        try:
            vol = float(bar[5])
        except (ValueError, IndexError):
            vol = 0.0
        pct = ((close - prev_close) / prev_close * 100) if prev_close else 0.0
        out.append({
            "date": d, "open": open_p, "close": close,
            "high": high_p, "low": low_p, "volume": vol, "pct_change": round(pct, 4),
        })
        prev_close = close
    return out


# ── 分钟 K（2026-09-11 买入检查新增）──────────────────────────────────────────
#
# 仓库此前只有日 K。买入检查要回答「as_of 那一刻结构走到哪了」，得有分钟数据，
# 而且**时间边界必须卡死**——as_of 之后的任何一笔成交都不能进来。
#
# 两个源都按 bar **结束**的时刻标时间（2026-09-11 实测）：
#   · 腾讯 day/query：'0931 11.04 108986 125348899.00' = 09:31:00 那一刻的价、
#     累计量（手）、累计额（元）；'0930' 那行是开盘价。只有价，没有分钟内高低
#   · 新浪 getKLineData：'2026-09-11 09:31:00' 覆盖 09:30~09:31，有 OHLC，量是股
# 所以调用方过滤一律按 dt <= as_of：bar 没结束，里面就混着 as_of 之后的成交。
#
# 能回溯多远（实测）：腾讯 day/query 5 个交易日（整天）；新浪 scale=1 最多 1023 根
# ≈ 4 天多（最早那天从中间截断）；新浪 scale=5 1023 根 ≈ 22 个交易日。再往前没有。

@dataclass
class MinuteBar:
    dt: datetime                     # bar **结束**时刻（北京时间，naive）
    close: float
    open: Optional[float] = None
    high: Optional[float] = None
    low: Optional[float] = None
    volume: Optional[float] = None   # 这一根的成交量（股）
    amount: Optional[float] = None   # 这一根的成交额（元）


TENCENT_MINUTE_DAYS_URL = "https://web.ifzq.gtimg.cn/appstock/app/day/query"
SINA_MINUTE_KLINE_URL = "https://quotes.sina.cn/cn/api/json_v2.php/CN_MarketDataService.getKLineData"


def _parse_tencent_minute_day(day_str, rows) -> List[MinuteBar]:
    """'HHMM price cum_vol(手) cum_amt' → 每分钟一根，量额换成本分钟增量（股 / 元）。"""
    try:
        d = datetime.strptime(str(day_str), "%Y%m%d").date()
    except (TypeError, ValueError):
        return []
    out: List[MinuteBar] = []
    prev_vol = prev_amt = 0.0
    for row in rows or []:
        parts = str(row).split()
        if len(parts) < 2 or len(parts[0]) != 4 or not parts[0].isdigit():
            continue
        price = _num_or_none(parts[1])
        if not price or price <= 0:
            continue
        cum_vol = _num_or_none(parts[2]) if len(parts) > 2 else None
        cum_amt = _num_or_none(parts[3]) if len(parts) > 3 else None
        vol = amt = None
        if cum_vol is not None:
            vol = max(cum_vol - prev_vol, 0.0) * 100      # 手 → 股
            prev_vol = cum_vol
        if cum_amt is not None:
            amt = max(cum_amt - prev_amt, 0.0)
            prev_amt = cum_amt
        out.append(MinuteBar(dt=datetime(d.year, d.month, d.day, int(parts[0][:2]), int(parts[0][2:])),
                             close=price, volume=vol, amount=amt))
    return out


def fetch_minute_days_tencent(code: str, market: int,
                              timeout: int = 10) -> Dict[date, Tuple[Optional[float], List[MinuteBar]]]:
    """
    腾讯最近 5 个交易日的 1 分钟数据：{交易日: (昨收, bars)}。
    昨收取接口给的 prec（官方昨收，除权日也对）。失败抛异常，由调用方降级。
    """
    sym = f"{quote_prefix(code, market)}{code}"
    with httpx.Client(headers=HEADERS, timeout=timeout, follow_redirects=True) as c:
        resp = c.get(TENCENT_MINUTE_DAYS_URL, params={"code": sym})
    body = json_or_explain(resp, "腾讯分钟 ")
    node = (body.get("data") or {}).get(sym) or {}
    out: Dict[date, Tuple[Optional[float], List[MinuteBar]]] = {}
    for dd in node.get("data") or []:
        bars = _parse_tencent_minute_day(dd.get("date"), dd.get("data"))
        if bars:
            out[bars[0].dt.date()] = (_num_or_none(dd.get("prec")), bars)
    return out


BOARD_TRENDS_URL = "https://push2his.eastmoney.com/api/qt/stock/trends2/get"


def fetch_board_minutes(board_code: str, timeout: int = 8) -> Tuple[Optional[float], List[MinuteBar]]:
    """
    东财板块指数当天的 1 分钟价（买入识别看板块分时用，2026-11-23）：(昨收, bars)，bar.dt = 分钟结束时刻。
    push2his trends2，secid=90.BKxxxx；2026-11-23 实测 BK0447 互联网服务 241 根、preClose 有值。
    开盘前 ndays=1 给的是空数组。失败抛异常，由调用方降级成「缺少板块分时」。
    """
    with httpx.Client(headers=HEADERS, timeout=timeout, follow_redirects=True) as c:
        resp = c.get(BOARD_TRENDS_URL, params={
            "fields1": "f1,f2,f3,f4,f5,f6,f7,f8", "fields2": "f51,f53", "ut": "fa5fd1943c7b386f172d6893dbfba10b",
            "iscr": "0", "iscca": "0", "secid": f"90.{board_code}", "ndays": "1"})
    data = (json_or_explain(resp, "东财板块分时 ").get("data") or {})
    bars: List[MinuteBar] = []
    for line in data.get("trends") or []:
        parts = str(line).split(",")
        if len(parts) < 2:
            continue
        try:
            dt = datetime.strptime(parts[0], "%Y-%m-%d %H:%M")
        except ValueError:
            continue
        px = _num_or_none(parts[1])
        if px and px > 0:
            bars.append(MinuteBar(dt=dt, close=px))
    return _num_or_none(data.get("preClose")), bars


def fetch_minute_bars_sina(code: str, market: int, scale: int = 1, datalen: int = 1023,
                           timeout: int = 10) -> List[MinuteBar]:
    """
    新浪分钟 K（有 OHLC），按时间升序。scale=1 约 4 天多，scale=5 约 22 个交易日。
    dt = bar 结束时刻；volume 是股。失败抛异常，由调用方降级。
    """
    sym = f"{quote_prefix(code, market)}{code}"
    with httpx.Client(headers=SINA_HEADERS, timeout=timeout, follow_redirects=True) as c:
        resp = c.get(SINA_MINUTE_KLINE_URL, params={
            "symbol": sym, "scale": scale, "ma": "no", "datalen": datalen})
    rows = json_or_explain(resp, "新浪分钟K ")
    out: List[MinuteBar] = []
    for r in rows or []:
        try:
            dt = datetime.strptime(str(r.get("day", "")), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
        close = _num_or_none(r.get("close"))
        if not close or close <= 0:
            continue
        out.append(MinuteBar(dt=dt, close=close, open=_num_or_none(r.get("open")),
                             high=_num_or_none(r.get("high")), low=_num_or_none(r.get("low")),
                             volume=_num_or_none(r.get("volume")), amount=_num_or_none(r.get("amount"))))
    out.sort(key=lambda b: b.dt)
    return out
