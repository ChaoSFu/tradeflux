"""
涨停板块雷达接口测试（2026-08-25新增）。

2026-11-30 旧版页面的「刷新」按钮下线，刷新相关的用例一起删了；这里只剩两个只读接口。
"""
from datetime import date, time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.database import get_db
from app.models.limit_up_detail import LimitUpDailyDetail
from app.models.sector import Sector, StockSectorRelation
from app.models.stock import Stock
from app.routers import limit_up_radar

TODAY = date(2026, 8, 25)

# 这些用例只造1只涨停，测的是接口行为不是板块门槛，统一关掉门槛
_NO_FILTER = {"min_limit_up": 0, "min_board_height": 0}


@pytest.fixture
def client(db):
    app = FastAPI()
    app.include_router(limit_up_radar.router)
    app.dependency_overrides[get_db] = lambda: db
    return TestClient(app)


def _seed_sector_with_limit_up(db):
    sec = Sector(code="中药", name="中药", is_watched=True, phase=3)
    db.add(sec); db.flush()
    anchor = Stock(code="600664", name="哈药股份", market="SH", limit_up_days_60d=6)
    attacker = Stock(code="002412", name="汉森制药", market="SZ", limit_up_days_10d=2)
    db.add_all([anchor, attacker]); db.flush()
    db.add_all([
        StockSectorRelation(stock_id=anchor.id, sector_id=sec.id, is_leader=True),
        StockSectorRelation(stock_id=attacker.id, sector_id=sec.id),
    ])
    db.add(LimitUpDailyDetail(
        stock_id=attacker.id, stock_code="002412", stock_name="汉森制药",
        trade_date=TODAY, board_count=2, first_limit_time=time(9, 45),
        last_limit_time=time(9, 45), seal_amount=1.17e8, pct_change=10.0,
        limit_reason="创新药+业绩增长", source="eastmoney", source_trade_date=TODAY,
        refreshed_at=__import__("datetime").datetime(2026, 8, 25, 14, 32, 18),
    ))
    db.commit()
    return sec


def test_get_radar_returns_sectors_with_core_and_freshness(db, client):
    _seed_sector_with_limit_up(db)
    r = client.get("/limit-up-radar", params={**_NO_FILTER, "date": "2026-08-25"})
    assert r.status_code == 200
    body = r.json()

    assert body["trade_date"] == "2026-08-25"
    assert body["refreshed_at"] == "2026-08-25T14:32:18"   # 页面必须能显示抓取时刻
    assert body["source"] == "eastmoney"
    assert body["summary"]["limit_up_count"] == 1

    card = body["sectors"][0]
    assert card["sector_name"] == "中药"
    assert card["today_limit_up_stocks"][0]["code"] == "002412"
    assert card["today_limit_up_stocks"][0]["limit_reason"] == "创新药+业绩增长"
    # 今天没涨停的板块龙头必须还在
    assert [c["code"] for c in card["core_stocks"]] == ["600664"]


def test_include_core_false_drops_core_section(db, client):
    _seed_sector_with_limit_up(db)
    body = client.get("/limit-up-radar", params={**_NO_FILTER, "date": "2026-08-25", "include_core": "false"}).json()
    assert body["sectors"][0]["core_stocks"] == []


def test_core_thresholds_are_overridable_via_query(db, client):
    _seed_sector_with_limit_up(db)
    # 把60日门槛提到7，哈药(6次)就只剩"板块龙头"这一条召回理由
    body = client.get("/limit-up-radar", params={**_NO_FILTER, "date": "2026-08-25", "core_60d_min": 7}).json()
    core = body["sectors"][0]["core_stocks"][0]
    assert core["core_roles"] == ["SECTOR_LEADER"]


def test_date_defaults_to_latest_day_with_data(db, client):
    _seed_sector_with_limit_up(db)
    body = client.get("/limit-up-radar", params=_NO_FILTER).json()
    assert body["trade_date"] == "2026-08-25"


def test_empty_day_returns_empty_not_500(db, client):
    body = client.get("/limit-up-radar", params={"date": "2026-01-01"}).json()
    assert body["sectors"] == []
    assert body["summary"]["limit_up_count"] == 0
    assert body["refreshed_at"] is None


def test_group_mode_primary_is_accepted(db, client):
    sec = _seed_sector_with_limit_up(db)
    st = db.query(Stock).filter(Stock.code == "002412").one()
    st.primary_sector_id = sec.id
    db.commit()
    body = client.get("/limit-up-radar", params={**_NO_FILTER, "date": "2026-08-25", "group_mode": "primary"}).json()
    assert [s["sector_name"] for s in body["sectors"]] == ["中药"]


def test_invalid_group_mode_is_rejected(db, client):
    assert client.get("/limit-up-radar", params={"group_mode": "随便写"}).status_code == 422


_D = {"date": "2026-08-25"}


class TestSummaryOnly:
    """
    **汇总和明细分开取。**

    2026-09-07 实测：`?include_core=true` 完整载荷 670KB / 1.31s，是「涨跌停分析」
    首屏最大的一笔开销；而那张板块表只用汇总列，明细是点开某一行才看的——为了
    一次点开把 40 个板块的明细全拉过来。

    这里的风险不是少给数据，是**剥的时候把汇总也剥错**：封板率、最高板、首封、
    核心均幅全都由那三张明细表算出来，所以只能算完再剥，不能提前跳过构建。
    """

    def test_剥掉明细后汇总字段一个不少(self, db, client):
        _seed_sector_with_limit_up(db)
        full = client.get("/limit-up-radar", params={**_NO_FILTER, **_D}).json()
        lite = client.get("/limit-up-radar",
                          params={**_NO_FILTER, **_D, "include_stock_lists": "false"}).json()
        assert full["sectors"], "先得有板块，否则这条测试什么都没测"

        strip = {"today_limit_up_stocks", "broken_stocks", "core_stocks"}
        for a, b in zip(full["sectors"], lite["sectors"]):
            assert {k: v for k, v in a.items() if k not in strip} == \
                   {k: v for k, v in b.items() if k not in strip}, \
                "汇总字段全部由明细算出来，剥的时候不能顺手算错一个"
        assert full["summary"] == lite["summary"]

    def test_明细表确实空了(self, db, client):
        _seed_sector_with_limit_up(db)
        lite = client.get("/limit-up-radar",
                          params={**_NO_FILTER, **_D, "include_stock_lists": "false"}).json()
        for c in lite["sectors"]:
            assert c["today_limit_up_stocks"] == []
            assert c["broken_stocks"] == []
            assert c["core_stocks"] == []

    def test_默认仍然带明细(self, db, client):
        """旧页面一行没改，默认必须跟以前完全一样。"""
        _seed_sector_with_limit_up(db)
        c = client.get("/limit-up-radar", params={**_NO_FILTER, **_D}).json()["sectors"][0]
        assert c["today_limit_up_stocks"], "默认口径变了会静默改掉旧页面"

    def test_单板块接口给完整明细(self, db, client):
        _seed_sector_with_limit_up(db)
        sid = (client.get("/limit-up-radar", params={**_NO_FILTER, **_D})
               .json()["sectors"][0]["sector_id"])
        one = client.get(f"/limit-up-radar/sectors/{sid}", params=_D).json()
        assert one["sector_id"] == sid and one["today_limit_up_stocks"]

    def test_没有涨停的板块给404不给空壳(self, db, client):
        _seed_sector_with_limit_up(db)
        assert client.get("/limit-up-radar/sectors/999999",
                          params=_D).status_code == 404, \
            "返回一个空板块，看的人会以为它今天真的没涨停"
