"""
2026-11-27：被封的主要是取 K 线的接口；prompt 是批量接口，一次任务 20 次以内（用户 2026-11-26 定）。

  ① 选股 prompt 每次任务的调用上限：满了这一问不发、抛 PromptError 的子类（调用方照「没拿到」走兜底）
  ② fuyao dump 没接上的股票：只差当日那根的不再逐只拉 K 线；真缺历史的按日期问 prompt；补不上的才逐只拉
外部接口一律换成假的，不碰网络。
"""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from app.services import prompt_api as P
from app.services.eastmoney_fetcher import build_kline_bar

D3 = date(2026, 11, 25)


def _weekdays(a: date, b: date):
    out, d = [], a
    while d <= b:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


CAL = _weekdays(date(2026, 8, 1), D3)


def dated_item(code, d, *, o=10.0, h=10.5, lo=9.8, c=10.2, chg=2.0):
    """按日期问回来的一行，列名照 2026-11-26 实测：开高低收、涨跌幅、量额都带那一天。"""
    t = "{" + d.isoformat() + "}"
    return {"SECURITY_CODE": code, "SECURITY_SHORT_NAME": f"股{code}", "MARKET_SHORT_NAME": "SH",
            f"OPEN_PRICE<140>{t}": f"{o:.2f}", f"PEAK_PRICE<140>{t}": f"{h:.2f}",
            f"BOTTOM_PRICE<140>{t}": f"{lo:.2f}", f"NEWEST_PRICE<140>{t}": f"{c:.2f}",
            f"CHG{t}": f"{chg:.2f}", f"VOLUME{t}": "1200000", f"TRADING_VOLUMES{t}": "1.2亿",
            # 此刻的、不带日期的列也会一起回来，解析时不能拿它们
            "NEWEST_PRICE": "99.00", "CHG": "-5.00", "PEAK_PRICE<140>": "99.00"}


def bar(d, close=10.0):
    return build_kline_bar(dt=d, open_p=close, close_p=close, high_p=close, low_p=close, pct=0.0,
                           turnover=None, prev_close=close, volume=1e6, amount=1e7)


class _Log:
    def __init__(self):
        self.lines = []

    def info(self, m):
        self.lines.append(m)

    warning = info


class _Resp:
    status_code, text, content = 200, "{}", b"{}"

    def raise_for_status(self):
        pass

    def json(self):
        return {"data": {"result": {"total": 0, "dataList": []}}}


@pytest.fixture(autouse=True)
def _no_task():
    P.finish_task()
    yield
    P.finish_task()


# ═══ ① 每次任务的调用上限 ═════════════════════════════════════════════════════

class TestTaskBudget:
    def test_满了就不发_没开任务不限(self, monkeypatch):
        sent = []
        monkeypatch.setattr(P.httpx, "post", lambda *a, **k: sent.append(1) or _Resp())
        P.start_task("日更", limit=2)
        P.search("强势池")
        P.search("涨跌停")
        with pytest.raises(P.PromptBudgetExceeded):
            P.search("股票代码是600001或600002；流通市值；最新价")
        assert len(sent) == 2, "超额那一问不能发出去"
        t = P.task_status()
        assert t["used"] == 2 and t["refused"] == ["按代码问 2 只（流通市值；最新价）"] and P.task_left() == 0
        assert P.finish_task()["used"] == 2
        before = P.calls_total()
        for _ in range(3):
            P.search("网站上的按钮")
        assert len(sent) == 5 and P.calls_total() == before + 3 and P.task_left() is None

    def test_超额是PromptError_调用方照没拿到走兜底(self, monkeypatch):
        """所有调用方本来就接 PromptError；超额不需要另写一条路。"""
        from app.services.eastmoney_fetcher import fetch_turnover_top_stocks
        monkeypatch.setattr(P.httpx, "post", lambda *a, **k: _Resp())
        P.start_task("日更", limit=0)
        assert issubclass(P.PromptBudgetExceeded, P.PromptError)
        assert fetch_turnover_top_stocks("成交额排序前60") == []


class TestDatedBar:
    def test_按日期问的开高低收都从带那天的列取(self):
        r = P.parse_row_on(dated_item("600001", D3, o=10, h=11, lo=9.5, c=10.5, chg=5.0), D3)
        assert (r["open"], r["high"], r["low"], r["price"], r["pct_change"]) == (10, 11, 9.5, 10.5, 5.0)
        assert r["volume"] == 1.2e6 and r["amount"] == 1.2e8 and r["data_date"] == D3

    def test_问法每个字段都带日期(self):
        f = P.bar_fields_on(D3)
        for w in ("开盘价", "最高价", "最低价", "收盘价", "涨跌幅", "成交量", "成交额"):
            assert f"2026年11月25日{w}" in f


# ═══ ② dump 没接上：先 prompt，补不上的才逐只拉 K 线 ════════════════════════════

class TestFillGapsFromPrompt:
    @pytest.fixture
    def du(self):
        from scripts import daily_update as du
        return du

    def _setup(self, monkeypatch, rows_for=None, fail=False):
        calls = []

        def fake(codes, fields=None, on=None):
            calls.append((list(codes), on))
            if fail:
                raise P.PromptError("接口挂了")
            ok = rows_for(on) if rows_for else set(codes)
            return {c: P.parse_row_on(dated_item(c, on), on) for c in codes if c in ok}
        monkeypatch.setattr(P, "fetch_codes", fake)
        return calls

    def _infos(self, *codes):
        return [SimpleNamespace(code=c, is_st=False, market=1) for c in codes]

    def test_只差当日那根的不问_缺两天的按日期问_缺太多的走K线(self, du, monkeypatch):
        calls = self._setup(monkeypatch)
        hist = {"A": [bar(date(2026, 11, 24))],          # 历史到上一交易日：只差当日那根
                "B": [bar(date(2026, 11, 20))],          # 缺 11-23、11-24
                "C": [bar(date(2026, 11, 10))]}          # 缺 10 天：多半是停牌，一个 K 线请求就拿全
        out = {}
        rest, only_today, filled = du._fill_history_gaps_from_prompt(
            self._infos("A", "B", "C"), hist, out, D3, CAL, reserve=0, log=_Log())
        assert [i.code for i in rest] == ["C"]
        assert only_today == {"A", "B"}
        assert calls == [(["B"], date(2026, 11, 23)), (["B"], date(2026, 11, 24))]
        assert [b.date for b in out["B"]] == [date(2026, 11, 23), date(2026, 11, 24)] == \
               [b.date for b in filled["B"]]
        assert out["B"][-1].close_price == 10.2, "取带那天的收盘价，不是此刻的 99"
        assert "A" not in out

    def test_一百只一问(self, du, monkeypatch):
        calls = self._setup(monkeypatch)
        codes = [f"6{i:05d}" for i in range(150)]
        hist = {c: [bar(date(2026, 11, 21 - 1))] for c in codes}     # 都缺 11-23、11-24
        rest, _, filled = du._fill_history_gaps_from_prompt(
            self._infos(*codes), hist, {}, D3, CAL, reserve=0, log=_Log())
        assert not rest and len(filled) == 150
        assert [len(c) for c, _ in calls] == [100, 50, 100, 50]

    def test_要给后面必需的查询留够次数(self, du, monkeypatch):
        calls = self._setup(monkeypatch)
        monkeypatch.setattr(P, "task_left", lambda: 4)
        log = _Log()
        rest, only_today, _ = du._fill_history_gaps_from_prompt(
            self._infos("B"), {"B": [bar(date(2026, 11, 20))]}, {}, D3, CAL, reserve=4, log=log)
        assert calls == [] and [i.code for i in rest] == ["B"] and only_today == set()
        assert "没问完" in log.lines[-1]

    def test_没日历分不清缺哪天_全部走K线(self, du, monkeypatch):
        calls = self._setup(monkeypatch)
        rest, only_today, _ = du._fill_history_gaps_from_prompt(
            self._infos("A"), {"A": [bar(date(2026, 11, 24))]}, {}, D3, None, reserve=0, log=_Log())
        assert calls == [] and [i.code for i in rest] == ["A"] and not only_today

    def test_接口失败或只补了一部分_交给K线_补上的先放着(self, du, monkeypatch):
        self._setup(monkeypatch, rows_for=lambda d: {"B"} if d == date(2026, 11, 23) else set())
        out = {}
        rest, only_today, filled = du._fill_history_gaps_from_prompt(
            self._infos("B"), {"B": [bar(date(2026, 11, 20))]}, out, D3, CAL, reserve=0, log=_Log())
        assert [i.code for i in rest] == ["B"] and not filled and "B" not in only_today
        assert [b.date for b in out["B"]] == [date(2026, 11, 23)]

        calls = self._setup(monkeypatch, fail=True)
        rest, _, _ = du._fill_history_gaps_from_prompt(
            self._infos("B"), {"B": [bar(date(2026, 11, 20))]}, {}, D3, CAL, reserve=0, log=_Log())
        assert [i.code for i in rest] == ["B"] and len(calls) == 1, "失败一次就不再接着问"


# ═══ ④ 连续超时熔断（2026-12-01）════════════════════════════════════════════

class TestTimeoutBreaker:
    """生产 12-01 23:00：三次选股请求都等满 15 秒超时。同一趟任务里连续 3 次超时就判定不通，后面直接走兜底。"""

    def _post(self, monkeypatch, outcomes):
        import httpx
        sent = []

        def post(*a, **k):
            sent.append(1)
            o = outcomes.pop(0)
            if o == "timeout":
                raise httpx.ReadTimeout("The read operation timed out")
            if o == "502":
                raise httpx.HTTPStatusError("502", request=None, response=None)
            return _Resp()
        monkeypatch.setattr(P.httpx, "post", post)
        return sent

    def test_连续3次超时就熔断_后面不发也不占额度(self, monkeypatch, capsys):
        sent = self._post(monkeypatch, ["timeout"] * 3)
        P.start_task("日更", limit=20)
        for _ in range(3):
            with pytest.raises(P.PromptError):
                P.search("x")
        with pytest.raises(P.PromptUnavailable):
            P.search("股票代码是600001；最新价")
        assert len(sent) == 3, "熔断之后那一问没发出去"
        t = P.task_status()
        assert t["tripped"].startswith("连续 3 次超时") and t["skipped"] == 1 and t["used"] == 3
        assert "判定这趟不通" in capsys.readouterr().out

    def test_成功或别的错误把连续数清零(self, monkeypatch):
        self._post(monkeypatch, ["timeout", "timeout", "ok", "timeout", "502", "timeout", "timeout"])
        P.start_task("日更", limit=20)
        for _ in range(7):
            try:
                P.search("x")
            except P.PromptError:
                pass
        assert P.task_status()["tripped"] is None

    def test_没开任务不熔断(self, monkeypatch):
        sent = self._post(monkeypatch, ["timeout"] * 5)
        for _ in range(5):
            with pytest.raises(P.PromptError):
                P.search("x")
        assert len(sent) == 5


class TestDumpProgress:
    """生产 12-01 23:00：下载链接回了响应头、正文一个字节都没来，近 10 分钟日志一行都没有。"""

    def test_下载期间定时打进度_停住也看得出(self, monkeypatch, tmp_path, capsys):
        import time as _t
        from app.services import fuyao_dump as fd

        class _Resp:
            headers = {"content-length": str(3 * 65536)}

            def raise_for_status(self):
                pass

            def iter_bytes(self, n):
                yield b"x" * 65536
                _t.sleep(0.35)               # 停住：这段时间里计时线程照样要打进度
                yield b"x" * 65536
                yield b"x" * 65536

        class _Ctx:
            def __enter__(self):
                return _Resp()

            def __exit__(self, *a):
                return False

        class _Client:
            def __init__(self, *a, **k):
                pass

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def stream(self, *a, **k):
                return _Ctx()

        monkeypatch.setattr(fd.httpx, "Client", _Client)
        monkeypatch.setattr(fd, "PROGRESS_EVERY", 0.1)
        n = fd._download_once("https://example.invalid/x", tmp_path / "x.parquet", timeout=180)
        out = capsys.readouterr().out
        assert n == 3 * 65536
        assert "下载打包数据…" in out and "下载打包数据结束" in out
        assert "秒没有新数据" in out, "停住的那段要说出来"
