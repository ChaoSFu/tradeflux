from datetime import date, datetime, timezone
from email.utils import format_datetime

import httpx
import pytest

from app.services import prompt_api, sector_prompt


DAY = date(2026, 12, 25)
CODE = "BK1104"


def payload():
    row = {
        "SECURITY_CODE": CODE, "MARKET_NUM": "90",
        "NEWEST_PRICE": "1596.78", "CHG": "-2.16", "OPEN_PRICE{2026-12-25}": "1631.94",
        "PEAK_PRICE": "1649.80", "BOTTOM_PRICE": "1595.08", "VOLUME": "78.85亿",
        "TRADING_VOLUMES": "1268.54亿", "TURNOVER_RATE": "4.92", "MVVAL": "3.32万亿",
    }
    cols = [{"key": key, "dateMsg": "2026.12.25", "unit": "股" if key == "VOLUME" else ""}
            for key in row]
    return {"code": "100", "data": {
        "quoteTime": "2026-12-25 15:39:57", "indicatorDataReady": True,
        "result": {"total": 1, "columns": cols, "dataList": [row]},
    }}


def test_board_and_stock_share_transport_without_changing_stock_request(monkeypatch):
    calls = []

    def post(url, *, headers, json, timeout):
        calls.append((url, headers, json))
        return httpx.Response(200, json=payload(), request=httpx.Request("POST", url))

    monkeypatch.setattr(prompt_api.httpx, "post", post)
    monkeypatch.setattr(prompt_api, "_throttle", lambda **kwargs: None)
    prompt_api.start_task("test", limit=2)
    try:
        assert prompt_api.search(CODE)["total"] == 1
        assert prompt_api.search_board_quotes([CODE, "BK0812"])["code"] == "100"
        with pytest.raises(prompt_api.PromptBudgetExceeded):
            prompt_api.search_board_quotes([CODE])
    finally:
        prompt_api.finish_task()

    stock, board = calls
    assert stock[0] == prompt_api.URL and stock[1]["curpage"] == "stockResult"
    assert stock[2]["xcId"] == prompt_api.XC_ID
    assert board[0] == prompt_api.BOARD_URL and board[1]["curpage"] == "bkResult"
    assert "xcId" not in board[2] and board[2]["pageNo"] == 1 and board[2]["pageSize"] == 100
    assert board[2]["keyWordNew"].startswith("板块代码是BK1104或BK0812；开盘价")


@pytest.mark.parametrize("status,retry_after,minutes", [
    (403, "", 30),
    (429, "2700", 45),
    (503, format_datetime(datetime.fromtimestamp(1_783_000_000 + 3600, timezone.utc), usegmt=True), 60),
])
def test_prompt_rate_limit_shared_across_runs(monkeypatch, tmp_path, status, retry_after, minutes):
    now = [1_783_000_000.0]
    monkeypatch.setattr(prompt_api.time, "time", lambda: now[0])
    monkeypatch.setattr(prompt_api, "LOCK_PATH", str(tmp_path / "prompt.lock"))
    monkeypatch.setattr(prompt_api, "_local_cooldown", 0)
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return httpx.Response(status if len(calls) == 1 else 200, json=payload(),
                              headers={"Retry-After": retry_after}, request=httpx.Request("POST", url))

    monkeypatch.setattr(prompt_api.httpx, "post", post)
    before = prompt_api.calls_total()
    with pytest.raises(prompt_api.PromptUnavailable, match=f"HTTP {status}.*{minutes} 分钟"):
        prompt_api.search_board_quotes([CODE])
    monkeypatch.setattr(prompt_api, "_local_cooldown", 0)  # 模拟另一个进程只看共享文件
    prompt_api.start_task("new process")
    try:
        with pytest.raises(prompt_api.PromptUnavailable, match="本次未发请求"):
            prompt_api.search("强势池")
        assert calls == [prompt_api.BOARD_URL] and prompt_api.calls_total() == before + 1
        assert prompt_api.task_status()["used"] == 0
        now[0] += minutes * 60 + 1
        assert prompt_api.search("强势池")["total"] == 1
    finally:
        prompt_api.finish_task()


def test_board_window_counts_requests_even_across_task_restarts(monkeypatch, tmp_path):
    now = [1_783_000_000.0]
    monkeypatch.setattr(prompt_api.time, "time", lambda: now[0])
    monkeypatch.setattr(prompt_api, "LOCK_PATH", str(tmp_path / "prompt.lock"))
    monkeypatch.setattr(prompt_api, "_local_cooldown", 0)
    monkeypatch.setattr(prompt_api, "MIN_INTERVAL_S", 0)
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return httpx.Response(502 if len(calls) == 1 else 200, json=payload(),
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(prompt_api.httpx, "post", post)
    with pytest.raises(prompt_api.PromptError, match="502"):
        prompt_api.search_board_quotes([CODE])
    for _ in range(7):
        prompt_api.search_board_quotes([CODE])
    prompt_api.start_task("new run")
    try:
        with pytest.raises(prompt_api.PromptBudgetExceeded, match="近 30 分钟已达 8 次"):
            prompt_api.search_board_quotes([CODE])
        assert len(calls) == 8 and prompt_api.task_status()["used"] == 0
        assert prompt_api.search("强势池")["total"] == 1   # 只限制板块额度
        now[0] += 1800
        assert prompt_api.search_board_quotes([CODE])["code"] == "100"
        assert len(calls) == 10
    finally:
        prompt_api.finish_task()


def test_source_limits_endpoint_reports_cooldown_and_quota_without_sending(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.routers.admin import router

    now = [1_783_000_000.0]
    monkeypatch.setattr(prompt_api.time, "time", lambda: now[0])
    lock = tmp_path / "prompt.lock"
    monkeypatch.setattr(prompt_api, "LOCK_PATH", str(lock))
    monkeypatch.setattr(prompt_api, "_local_cooldown", 0)
    monkeypatch.setattr(prompt_api, "BOARD_WINDOW_LIMIT", 1)
    calls = []

    def post(url, **kwargs):
        calls.append(url)
        return httpx.Response(429, headers={"Retry-After": "3600"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(prompt_api.httpx, "post", post)
    app = FastAPI()
    app.include_router(router)
    with TestClient(app) as client:
        endpoint = "/admin/source-limits"
        empty = client.get(endpoint)
        assert empty.status_code == 200
        assert empty.json() == {"cooldown_until": None, "board_quota": {
            "used": 0, "limit": 1, "window_seconds": 1800, "retry_at": None,
        }}
        assert not lock.exists()

        with pytest.raises(prompt_api.PromptUnavailable):
            prompt_api.search_board_quotes([CODE])
        monkeypatch.setattr(prompt_api, "_local_cooldown", 0)  # 网站进程不共享内存
        status = client.get(endpoint).json()
        assert datetime.fromisoformat(status["cooldown_until"]).timestamp() == now[0] + 3600
        assert status["board_quota"]["used"] == 1
        assert datetime.fromisoformat(status["board_quota"]["retry_at"]).timestamp() == now[0] + 1800

        now[0] += 1800
        status = client.get(endpoint).json()
        assert status["cooldown_until"] and status["board_quota"]["retry_at"] is None
        now[0] += 1800
        assert client.get(endpoint).json() == empty.json()
        assert calls == [prompt_api.BOARD_URL]


def test_only_requested_codes_and_valid_fields(monkeypatch):
    p = payload()
    result = p["data"]["result"]
    result["dataList"].append({**result["dataList"][0], "SECURITY_CODE": "BK9999"})
    next(col for col in result["columns"] if col["key"] == "TURNOVER_RATE")["dateMsg"] = "2026.12.24"
    monkeypatch.setattr(prompt_api, "search_board_quotes", lambda codes: p)
    quotes = sector_prompt.fetch_close_batch([CODE, "BK0812"], DAY)
    assert set(quotes) == {CODE} and quotes[CODE].pop("f8") is None
    assert quotes[CODE] == pytest.approx({
        "f2": 1596.78, "f3": -2.16, "f17": 1631.94, "f15": 1649.80, "f16": 1595.08,
        "f5": 78_850_000, "f6": 126_854_000_000, "f20": 3_320_000_000_000,
    })


@pytest.mark.parametrize("change", [
    lambda p: p.update(code="201"),
    lambda p: p["data"].update(indicatorDataReady=False),
    lambda p: p["data"].update(quoteTime="2026-12-24 15:39:57"),
    lambda p: p["data"].update(quoteTime="2026-12-25 14:59:59"),
    lambda p: p["data"].pop("quoteTime"),
    lambda p: p["data"]["result"]["columns"][2].update(dateMsg=None),
    lambda p: p["data"]["result"]["dataList"].append(p["data"]["result"]["dataList"][0]),
])
def test_reject_unverified_snapshots(monkeypatch, change):
    p = payload()
    change(p)
    monkeypatch.setattr(prompt_api, "search_board_quotes", lambda codes: p)
    with pytest.raises(prompt_api.PromptError):
        sector_prompt.fetch_close_batch([CODE], DAY)
