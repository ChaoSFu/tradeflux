"""东方财富板块条件选股：只接收经验证的最新交易日收盘行情。"""
from datetime import date, datetime

from . import prompt_api
from .eastmoney_fetcher import SH_TZ, bar_is_settled


def fetch_close_batch(codes: list[str], day: date) -> dict[str, dict]:
    """已验证的行情，转为现有板块日线写入器使用的字段。允许部分代码无数据。"""
    payload = prompt_api.search_board_quotes(codes)
    if not isinstance(payload, dict) or str(payload.get("code")) != "100":
        code = payload.get("code") if isinstance(payload, dict) else None
        raise prompt_api.PromptError(f"板块查询没有成功返回行情（业务码 {code}）")
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("indicatorDataReady") is not True:
        raise prompt_api.PromptError("板块行情指标未就绪")
    try:
        quote_at = datetime.strptime(data.get("quoteTime"), "%Y-%m-%d %H:%M:%S").replace(tzinfo=SH_TZ)
    except (TypeError, ValueError):
        raise prompt_api.PromptError("板块行情缺少有效的 quoteTime") from None
    if quote_at.date() != day or not bar_is_settled(day, quote_at):
        raise prompt_api.PromptError(f"板块行情时间 {quote_at:%F %T} 不是 {day} 的收盘数据")

    result = data.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("columns"), list) or not isinstance(result.get("dataList"), list):
        raise prompt_api.PromptError("板块行情缺少列表或列定义")
    columns = {col["key"]: col for col in result["columns"]
               if isinstance(col, dict) and isinstance(col.get("key"), str)}
    stamp = day.strftime("%Y.%m.%d")
    if any(columns.get(key, {}).get("dateMsg") != stamp for key in ("NEWEST_PRICE", "CHG")):
        raise prompt_api.PromptError(f"板块点位/涨跌幅列未标注目标日 {day}")

    def number(row, key):
        if columns.get(key, {}).get("dateMsg") == stamp:
            return prompt_api.cn_number(row.get(key))
        return None

    expected = set(codes)
    out = {}
    seen = set()
    for row in result["dataList"]:
        if not isinstance(row, dict):
            continue
        code = str(row.get("SECURITY_CODE") or "")
        if code not in expected or str(row.get("MARKET_NUM")) != "90":
            continue
        if code in seen:
            raise prompt_api.PromptError(f"板块行情返回重复代码 {code}")
        seen.add(code)
        close, pct = number(row, "NEWEST_PRICE"), number(row, "CHG")
        if close is None or close <= 0 or pct is None:
            continue
        volume = number(row, "VOLUME")
        out[code] = {
            "f2": close, "f3": pct,
            "f17": number(row, f"OPEN_PRICE{{{day.isoformat()}}}"),
            "f15": number(row, "PEAK_PRICE"), "f16": number(row, "BOTTOM_PRICE"),
            # 条件选股给股（可能已按万/亿舍入），板块日线与 push2his 一致用手。
            "f5": volume / 100 if volume is not None and columns["VOLUME"].get("unit") == "股" else None,
            "f6": number(row, "TRADING_VOLUMES"), "f8": number(row, "TURNOVER_RATE"),
            "f20": number(row, "MVVAL"),
        }
    return out
