from datetime import date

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
    monkeypatch.setattr(prompt_api, "_throttle", lambda: None)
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
