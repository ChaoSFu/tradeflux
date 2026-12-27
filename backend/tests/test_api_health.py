"""外部接口调用计数（成败 / 耗时）+ scripts/api_health 统计（2026-12-01）。"""
import json
from datetime import datetime, timedelta

import httpx
import pytest

from app.services import api_call_counter as acc
from scripts import api_health


@pytest.fixture
def counter():
    """装上计数器，测完把 httpx.Client.send 还原，别影响别的测试。"""
    orig_send, orig_installed = httpx.Client.send, acc._installed
    acc._installed = False
    acc.reset()
    acc.install()
    yield acc
    httpx.Client.send = orig_send
    acc._installed = orig_installed
    acc.reset()


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_counter_classifies_outcomes(counter):
    def handler(req):
        if req.url.path == "/handshake":
            raise httpx.ConnectTimeout("_ssl.c:989: The handshake operation timed out", request=req)
        if req.url.path == "/connect":
            raise httpx.ConnectTimeout("timed out", request=req)
        if req.url.path == "/read":
            raise httpx.ReadTimeout("timed out", request=req)
        if req.url.path == "/drop":
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.", request=req)
        if req.url.path == "/503":
            return httpx.Response(503)
        if req.url.path == "/404":
            return httpx.Response(404)
        return httpx.Response(200, json={})

    with _client(handler) as c:
        for path in ("/ok", "/ok", "/handshake", "/connect", "/read", "/drop", "/503", "/404"):
            try:
                c.get(f"https://push2ex.eastmoney.com{path}")
            except httpx.HTTPError:
                pass
        c.get("https://qt.gtimg.cn/q")

    st = counter.stats()
    assert st["push2ex.eastmoney.com"]["calls"] == 8
    assert st["push2ex.eastmoney.com"]["fails"] == {
        "握手超时": 1, "连接超时": 1, "读超时": 1, "对方断开": 1, "HTTP 5xx": 1, "HTTP 4xx": 1}
    assert st["qt.gtimg.cn"] == {"calls": 1, "fails": {}, "max_ms": st["qt.gtimg.cn"]["max_ms"],
                                 "total_ms": st["qt.gtimg.cn"]["total_ms"]}
    assert counter.snapshot() == {"push2ex.eastmoney.com": 8, "qt.gtimg.cn": 1}  # 老接口照旧


def test_counter_reraises_original_error(counter):
    def handler(req):
        raise httpx.ReadTimeout("timed out", request=req)

    with _client(handler) as c, pytest.raises(httpx.ReadTimeout):
        c.get("https://np-tjxg-g.eastmoney.com/api")
    assert counter.stats()["np-tjxg-g.eastmoney.com"]["fails"] == {"读超时": 1}


def test_prompt_endpoints_are_counted_inside_host_total(counter):
    from app.services.prompt_api import BOARD_URL, URL

    with _client(lambda req: httpx.Response(429 if "bkc" in req.url.path else 200)) as c:
        c.post(BOARD_URL)
        c.post(URL)
        c.get(f"https://{acc.PROMPT_HOST}/other")
    st = counter.take()
    prompt = st[acc.PROMPT_HOST]
    assert prompt["calls"] == 3 and prompt["fails"] == {"HTTP 429": 1}
    assert prompt["endpoints"]["stock"]["calls"] == 1
    assert prompt["endpoints"]["bkc"]["calls"] == 1
    assert prompt["endpoints"]["bkc"]["fails"] == {"HTTP 429": 1}
    assert counter.stats() == {}
    assert "板块选股：1 次，失败 1（HTTP 429 1）" in "\n".join(counter.lines(st=st))

    line = counter.json_line("日更板块同步", st)
    recs = api_health.collect([line, line], datetime(2026, 1, 1))
    report = "\n".join(api_health.report(api_health.aggregate(recs), recs, datetime(2026, 1, 1)))
    assert "共调用 3 次，失败 1 次" in report
    assert "选股接口按天" in report and "1/3" in report and "0/1" in report and "1/1" in report


def test_lines_and_json_line(counter):
    with acc._lock:
        acc._stats["push2ex.eastmoney.com"] = {"calls": 12, "fails": acc.Counter({"握手超时": 2, "读超时": 1}),
                                               "max_ms": 15000, "total_ms": 30000}
        acc._stats["qt.gtimg.cn"] = {"calls": 3, "fails": acc.Counter(), "max_ms": 200, "total_ms": 300}
    ls = counter.lines(prefix="")
    assert ls[0] == "外部接口调用：共 15 次，失败 3 次"
    assert ls[1] == "  东财涨跌停池（push2ex.eastmoney.com）12 次，失败 3（握手超时 2、读超时 1），最慢 15.0s"
    assert ls[2] == "  腾讯行情（qt.gtimg.cn）3 次，最慢 0.2s"

    line = counter.json_line("日更")
    assert line.startswith("[api-stats] ")
    rec = json.loads(line[len("[api-stats] "):])
    assert rec["task"] == "日更" and len(rec["id"]) == 12
    assert rec["hosts"]["push2ex.eastmoney.com"]["fails"] == {"握手超时": 2, "读超时": 1}
    datetime.fromisoformat(rec["at"])


def test_take_returns_and_clears(counter):
    with acc._lock:
        acc._stats["qt.gtimg.cn"] = {"calls": 3, "fails": acc.Counter({"读超时": 1}), "max_ms": 9, "total_ms": 20}
    got = counter.take()
    assert got["qt.gtimg.cn"]["calls"] == 3 and got["qt.gtimg.cn"]["fails"] == {"读超时": 1}
    assert counter.stats() == {}


def test_web_api_stats_prints_hourly_and_skips_when_idle(counter, capsys):
    from app.scheduler import _web_api_stats

    _web_api_stats()
    assert capsys.readouterr().out == ""  # 这一小时没调用就不打

    with acc._lock:
        acc._stats["push2.eastmoney.com"] = {"calls": 4, "fails": acc.Counter({"握手超时": 1}), "max_ms": 10000, "total_ms": 12000}
    _web_api_stats()
    out = capsys.readouterr().out.splitlines()
    assert out[0] == "[网站] 外部接口调用：共 4 次，失败 1 次"
    assert out[-1].startswith("[api-stats] ") and '"task":"网站（近 1 小时）"' in out[-1]
    assert counter.stats() == {}  # 打完清零


# ── scripts/api_health ────────────────────────────────────────────────

def _line(rid, task, at, hosts, prefix="[2026-12-01 15:40:00] [SCHED] "):
    return prefix + "[api-stats] " + json.dumps({"id": rid, "task": task, "at": at, "hosts": hosts},
                                                ensure_ascii=False, separators=(",", ":"))


H_BAD = {"push2ex.eastmoney.com": {"calls": 10, "fails": {"握手超时": 2}, "max_ms": 15000, "total_ms": 20000},
         "qt.gtimg.cn": {"calls": 5, "fails": {}, "max_ms": 100, "total_ms": 300}}
H_OK = {"push2ex.eastmoney.com": {"calls": 10, "fails": {}, "max_ms": 900, "total_ms": 3000}}


def test_parse_line_tolerates_prefixes_and_garbage():
    rec = api_health.parse_line("INFO:app.scheduler:" + _line("a1", "日更", "2026-12-01T15:40:00", H_OK) + "  \n")
    assert rec["task"] == "日更" and rec["_at"] == datetime(2026, 12, 1, 15, 40)
    assert api_health.parse_line("[api-stats] {broken") is None
    assert api_health.parse_line("普通日志行") is None


def test_collect_dedupes_by_id_and_filters_by_time():
    since = datetime(2026, 11, 30)
    lines = [
        _line("a1", "日更", "2026-12-01T15:40:00", H_BAD),
        _line("a1", "日更", "2026-12-01T15:40:00", H_BAD, prefix=""),  # 同一行被写进两处
        _line("b2", "日更", "2026-12-01T09:30:00", H_OK),
        _line("old", "日更", "2026-11-20T15:40:00", H_BAD),  # 窗口外
        # 网站那行整点打、算上一个小时：00:00 打的算 11-29 23 点，在窗口外
        _line("w0", "网站（近 1 小时）", "2026-11-30T00:00:00", H_OK),
        _line("w1", "网站（近 1 小时）", "2026-12-01T11:00:00", H_OK),
    ]
    recs = api_health.collect(lines, since)
    assert [r["id"] for r in recs] == ["a1", "b2", "w1"]
    assert recs[-1]["_slot"].hour == 10


def test_aggregate_and_report_math():
    recs = api_health.collect([
        _line("a1", "日更", "2026-12-01T15:40:00", H_BAD),
        _line("b2", "日更", "2026-12-01T09:30:00", H_OK),
        _line("c3", "板块全量同步", "2026-11-30T15:10:00", H_OK),
    ], datetime(2026, 11, 1))
    agg = api_health.aggregate(recs)
    px = agg["host"]["push2ex.eastmoney.com"]
    assert px["calls"] == 30 and dict(px["fails"]) == {"握手超时": 2} and px["max_ms"] == 15000
    task = agg["task"]["日更"]
    assert task["runs"] == 2 and task["hosts"]["push2ex.eastmoney.com"]["bad_runs"] == 1
    assert agg["day"]["2026-12-01"]["push2ex.eastmoney.com"]["calls"] == 20
    assert agg["hour"][15]["calls"] == 25 and sum(agg["hour"][15]["fails"].values()) == 2

    text = "\n".join(api_health.report(agg, recs, datetime(2026, 11, 1)))
    assert "共调用 35 次，失败 2 次（5.7%）" in text
    assert "1/2" in text  # 日更 2 趟里 push2ex 出过失败的 1 趟
    assert "2/20" in text  # 12-01 那天 push2ex 失败 2 / 调用 20
    assert "握手超时 2" in text


def test_report_empty():
    out = api_health.report(api_health.aggregate([]), [], datetime(2026, 12, 1))
    assert "没有找到 [api-stats] 行" in out[0]


def test_main_reads_log_dir_and_journal(tmp_path, monkeypatch, capsys):
    now = datetime.now().replace(microsecond=0)
    at = (now - timedelta(minutes=5)).isoformat()
    (tmp_path / "daily_update_x.log").write_text(
        _line("f1", "日更", at, H_BAD) + "\n" + _line("f1", "日更", at, H_BAD, prefix="") + "\n", encoding="utf-8")
    journal = tmp_path / "journal.txt"
    journal.write_text(_line("f1", "日更", at, H_BAD, prefix="uvicorn: ") + "\n"
                       + _line("j1", "大市值同步", at, H_OK) + "\n", encoding="utf-8")
    assert api_health.main(["--days", "1", "--log-dir", str(tmp_path), "--journal", str(journal)]) == 0
    out = capsys.readouterr().out
    assert "2 条汇总" in out and "日更 1" in out and "大市值同步 1" in out


def test_report_task_without_calls_has_no_empty_table():
    """大市值同步 --if-missing 今天已有快照就直接跳过：那趟一次调用都没有，不出只有表头的空表。"""
    recs = api_health.collect([
        _line("a1", "日更", "2026-12-01T23:30:00", H_OK),
        _line("b2", "大市值同步", "2026-12-01T23:30:00", {}),
    ], datetime(2026, 11, 1))
    out = api_health.report(api_health.aggregate(recs), recs, datetime(2026, 11, 1))
    i = out.index("  大市值同步：1 趟，没有外部调用")
    assert not out[i + 1].strip().startswith("服务器")

    only_empty = api_health.collect([_line("c3", "大市值同步", "2026-12-01T23:30:00", {})], datetime(2026, 11, 1))
    text = api_health.report(api_health.aggregate(only_empty), only_empty, datetime(2026, 11, 1))
    assert not any(ln.strip().startswith("服务器") for ln in text) and "没有外部调用" in text


def test_labels_for_windvane_and_deviation_hosts():
    for host in ("www.csindex.com.cn", "quotederivates.eastmoney.com", "dycalchis.eastmoney.com",
                 "fuyao.aicubes.cn", "emweb.securities.eastmoney.com"):
        assert api_health._label(host) != host
