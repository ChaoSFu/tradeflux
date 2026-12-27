"""
外部接口调用计数（2026-11-25）：一趟日更 / 一次同步里，每个外部主机被打了几次。

用户的原则是「一个接口不要过分调用」——先得看得见。装在进程级（httpx.Client.send），
所有走 httpx 的请求（httpx.get / post 底下也是 Client.send）都按主机记一笔，任务结尾打印。

2026-12-01 加：**每次请求的结果和耗时**。失败按类型分（握手超时 / 连接超时 / 读超时 / 对方断开 / 连接失败 /
HTTP 4xx·5xx），记最慢一次。任务结尾除了给人看的几行，再打一行 `[api-stats] {json}`（带唯一 id），
scripts/api_health.py 拿它按天 × 服务器 × 失败类型统计——不用再从各模块五花八门的报错文字里猜。

装在：日更、大市值同步、板块同步（都是独立子进程）；网站进程也装（2026-12-01，每小时往 journal 打一次汇总，
见 scheduler._web_api_stats）——盘中跟踪、买入识别这些网站进程里的请求原来完全看不见。开销只是一次计时和一次计数。
没覆盖到的：不走 httpx 的请求（akshare 用 requests，只剩一个不常用的老函数）。
"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections import Counter
from datetime import datetime
from typing import Dict, List, Optional

_lock = threading.Lock()
_installed = False
# {主机: {"calls": n, "fails": Counter(类型), "max_ms": 最慢, "total_ms": 总耗时}}
_stats: Dict[str, dict] = {}

HOST_LABEL = {
    "np-tjxg-g.eastmoney.com": "东财选股 prompt",
    "push2.eastmoney.com": "东财 push2",
    "push2delay.eastmoney.com": "东财 push2delay",
    "push2his.eastmoney.com": "东财 push2his（K 线 / 分时）",
    "push2ex.eastmoney.com": "东财涨跌停池",
    "datacenter.eastmoney.com": "东财数据中心",
    "emweb.securities.eastmoney.com": "东财 F10",
    "qt.gtimg.cn": "腾讯行情",
    "web.ifzq.gtimg.cn": "腾讯 K 线 / 分钟",
    "hq.sinajs.cn": "新浪行情",
    "quotes.sina.cn": "新浪 K 线",
    "money.finance.sina.com.cn": "新浪 K 线",
    "fuyao.aicubes.cn": "fuyao 打包数据",
    "www.csindex.com.cn": "中证指数官网（风向标）",
    "quotederivates.eastmoney.com": "东财涨跌分布（风向标）",
    "dycalchis.eastmoney.com": "东财严重异动预测",
}
PROMPT_HOST = "np-tjxg-g.eastmoney.com"
_PROMPT_PATHS = {f"/api/smart-tag/{name}/v3/pw/search-code": name for name in ("stock", "bkc")}
PROMPT_LABEL = {"stock": "个股选股", "bkc": "板块选股"}


def classify(err: BaseException) -> str:
    """一次失败属于哪一类。握手超时单列：东财 push2 一家常年是「连得上、TLS 握手不回」。"""
    import httpx
    msg = str(err).lower()
    if isinstance(err, httpx.ConnectTimeout):
        return "握手超时" if "handshake" in msg else "连接超时"
    if isinstance(err, httpx.ReadTimeout):
        return "读超时"
    if isinstance(err, httpx.TimeoutException):
        return "其他超时"
    if isinstance(err, httpx.RemoteProtocolError):
        return "对方断开"
    if isinstance(err, httpx.ConnectError):
        return "握手超时" if "handshake" in msg else "连接失败"
    return type(err).__name__


def _new() -> dict:
    return {"calls": 0, "fails": Counter(), "max_ms": 0, "total_ms": 0}


def _count(st: dict, ms: int, fail: Optional[str]) -> None:
    st["calls"] += 1
    st["total_ms"] += ms
    st["max_ms"] = max(st["max_ms"], ms)
    if fail:
        st["fails"][fail] += 1


def _record(host: str, t0: float, fail: Optional[str], endpoint: Optional[str]) -> None:
    ms = int((time.perf_counter() - t0) * 1000)
    with _lock:
        st = _stats.setdefault(host, _new())
        _count(st, ms, fail)
        if endpoint:
            _count(st.setdefault("endpoints", {}).setdefault(endpoint, _new()), ms, fail)


def install() -> None:
    """幂等。之后本进程所有 httpx 同步请求都按主机计数、记结果和耗时。"""
    global _installed
    if _installed:
        return
    import httpx
    orig = httpx.Client.send

    def send(self, request, *args, **kwargs):
        try:
            host = request.url.host
            endpoint = _PROMPT_PATHS.get(request.url.path) if host == PROMPT_HOST else None
        except Exception:  # noqa: BLE001
            host, endpoint = "?", None
        t0 = time.perf_counter()
        try:
            resp = orig(self, request, *args, **kwargs)
        except Exception as e:  # noqa: BLE001 —— 只记一笔，原样往上抛
            _record(host, t0, classify(e), endpoint)
            raise
        code = getattr(resp, "status_code", 0) or 0
        fail = f"HTTP {code}" if code in (403, 429) else "HTTP 5xx" if code >= 500 else "HTTP 4xx" if code >= 400 else None
        _record(host, t0, fail, endpoint)
        return resp

    httpx.Client.send = send
    _installed = True


def snapshot() -> dict:
    """{主机: 次数}（老接口，保留）。"""
    with _lock:
        return {h: st["calls"] for h, st in _stats.items()}


def _copy(st: dict) -> dict:
    out = {**st, "fails": dict(st["fails"])}
    if "endpoints" in st:
        out["endpoints"] = {key: _copy(v) for key, v in st["endpoints"].items()}
    return out


def stats() -> Dict[str, dict]:
    with _lock:
        return {h: _copy(st) for h, st in _stats.items()}


def reset() -> None:
    with _lock:
        _stats.clear()


def take() -> Dict[str, dict]:
    """取出当前统计并清零（原子地）：网站进程每小时打一次汇总用，打和清之间进来的请求不会丢。"""
    with _lock:
        out = {h: _copy(st) for h, st in _stats.items()}
        _stats.clear()
    return out


def lines(prefix: str = "  ", st: Optional[Dict[str, dict]] = None) -> List[str]:
    """一行一个主机，按次数从多到少：「东财涨跌停池（push2ex…）12 次，失败 3（握手超时 2、读超时 1），最慢 15.0s」。"""
    st = stats() if st is None else st
    if not st:
        return [f"{prefix}外部接口调用：0 次"]
    total = sum(v["calls"] for v in st.values())
    fails = sum(sum(v["fails"].values()) for v in st.values())
    out = [f"{prefix}外部接口调用：共 {total} 次" + (f"，失败 {fails} 次" if fails else "")]
    def detail(v):
        f = sum(v["fails"].values())
        kinds = "、".join(f"{k} {n}" for k, n in sorted(v["fails"].items(), key=lambda kv: -kv[1]))
        return (f"{v['calls']} 次" + (f"，失败 {f}（{kinds}）" if f else "")
                + f"，最慢 {v['max_ms'] / 1000:.1f}s")

    for host, v in sorted(st.items(), key=lambda kv: -kv[1]["calls"]):
        out.append(f"{prefix}  {HOST_LABEL.get(host, host)}（{host}）{detail(v)}")
        for endpoint, sub in sorted(v.get("endpoints", {}).items()):
            out.append(f"{prefix}    └ {PROMPT_LABEL.get(endpoint, endpoint)}：{detail(sub)}")
    return out


def json_line(task: str, st: Optional[Dict[str, dict]] = None) -> str:
    """给 scripts/api_health.py 的一行：`[api-stats] {"id", "task", "at", "hosts"}`。id 用来去重（同一行常被写进两份日志）。"""
    return "[api-stats] " + json.dumps({
        "id": uuid.uuid4().hex[:12], "task": task, "at": datetime.now().isoformat(timespec="seconds"),
        "hosts": stats() if st is None else st,
    }, ensure_ascii=False, separators=(",", ":"))
