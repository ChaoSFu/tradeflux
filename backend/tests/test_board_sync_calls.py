"""
板块同步少打接口（2026-11-29）。生产 11-25 起每天 15:30 板块列表都拿不到，11-29 实测 push2 / push2delay 的
板块列表 502、push2his 断连；而原来：
  · 板块列表拿不到照样把三类各试 3 次，全量时再发 921 个打同一个接口的成份股数量请求
  · 定时日更拉两遍板块列表（子进程一遍、网站进程一遍），F10 每趟把 475 只全拉
用户定：列表一类都拿不到就停；成份股数量只拉关注板块、低并发；F10 只拉新面孔；
库里已经是最新收盘的数据就不拉（对不上才拉，周末也一样）。外部接口一律换成假的。
"""
from contextlib import contextmanager
from datetime import date, datetime, timedelta

import pytest

from app.models.market_index import SectorIndexDaily
from app.models.sector import Sector, StockSectorRelation
from app.models.stock import Stock, StockDailySnapshot
from app.services import eastmoney_fetcher as ef
from app.services import prompt_api, sector_prompt
from scripts import sync_boards as sb

FRI = date(2026, 11, 27)
SAT_CLOCK = datetime(2026, 11, 27, 15, 0, 3, tzinfo=ef.SH_TZ)       # 周末市场时钟停在周五收盘


@pytest.fixture
def env(db, monkeypatch):
    calls = {"list": [], "count": []}

    @contextmanager
    def warmed(**k):
        yield None
    monkeypatch.setattr(sb, "_warmed_client", warmed)
    monkeypatch.setattr(ef, "probe_market_now", lambda: SAT_CLOCK)
    monkeypatch.setattr(sb.time, "sleep", lambda s: None)
    state = {"list": "ok", "count_ok": True}

    def fake_list(fs, label, client=None):
        calls["list"].append(label)
        if state["list"] == "failed":
            return [], "failed"
        return [{"f12": "BK0001", "f14": "甲", "f3": 1.5, "f2": 1000.0}], "ok"
    monkeypatch.setattr(sb, "_fetch_boards_by_fs", fake_list)

    def fake_count(code, client=None):
        calls["count"].append(code)
        return 30 if state["count_ok"] else -1
    monkeypatch.setattr(sb, "_fetch_board_stock_count", fake_count)
    monkeypatch.setattr(sector_prompt, "fetch_close_batch", lambda *a: pytest.fail("意外的板块选股请求"))
    return calls, state


def _watched(db, n, pct=1.5, with_bar=True, bar_pct=None):
    for i in range(n):
        code = f"BK{i + 1:04d}"
        db.add(Sector(code=code, name=f"板块{i}", is_watched=True, pct_change_30d=pct))
        if with_bar:
            db.add(SectorIndexDaily(sector_code=code, date=FRI, close=1000.0,
                                    pct_change=pct if bar_pct is None else bar_pct))
    db.commit()


class TestQuotesCurrent:
    def test_点位齐且涨幅对得上才算最新(self, db):
        _watched(db, 3)
        ok, why = sb._quotes_current(db, FRI)
        assert ok and "3 个" in why

    def test_缺点位不算(self, db):
        _watched(db, 2)
        db.add(Sector(code="BK0099", name="没点位", is_watched=True))
        db.commit()
        ok, why = sb._quotes_current(db, FRI)
        assert not ok and "1 个关注板块还没有" in why

    def test_点位是收盘的_涨幅还挂着早上的不算(self, db):
        """早上 09:27 列表拉到了（集合竞价涨幅），收盘后被掐、点位是 push2his 补的。"""
        _watched(db, 2, pct=0.3, bar_pct=1.5)
        ok, why = sb._quotes_current(db, FRI)
        assert not ok and "对不上" in why

    def test_东财没有指数日线的不算缺(self, db):
        from app.services.data_audit_service import record_no_data_codes
        _watched(db, 2)
        db.add(Sector(code="BK0099", name="无指数", is_watched=True))
        db.commit()
        record_no_data_codes(db, ["BK0099"], FRI)
        assert sb._quotes_current(db, FRI)[0]


class TestBoardMetadata:
    def test_库里已是最新收盘_不拉列表_成份股数量照拉(self, db, env):
        calls, _ = env
        _watched(db, 2)
        sb.sync_board_metadata(db, update_stock_count=True)
        assert calls["list"] == []
        assert sorted(calls["count"]) == ["BK0001", "BK0002"]

    def test_对不上就拉_force也拉(self, db, env):
        calls, _ = env
        _watched(db, 1, pct=0.3, bar_pct=1.5)
        sb.sync_board_metadata(db, update_stock_count=False)
        assert calls["list"] == ["概念板块", "行业板块", "地区板块"]
        calls["list"].clear()
        sb.sync_board_metadata(db, update_stock_count=False, force=True)
        assert calls["list"] == ["概念板块", "行业板块", "地区板块"]

    def test_盘中照拉(self, db, env, monkeypatch):
        calls, _ = env
        _watched(db, 1)
        monkeypatch.setattr(ef, "probe_market_now",
                            lambda: datetime(2026, 11, 30, 10, 0, tzinfo=ef.SH_TZ))
        sb.sync_board_metadata(db, update_stock_count=False)
        assert len(calls["list"]) == 3

    def test_第一类第1页就拿不到_后面不试_成份股数量不拉(self, db, env):
        calls, state = env
        _watched(db, 1, pct=0.3, bar_pct=1.5)
        state["list"] = "failed"
        sb.sync_board_metadata(db, update_stock_count=True)
        assert calls["list"] == ["概念板块"] and calls["count"] == []

    def test_只补关注板块缺点位_保留原区间和成份股数据(self, db, env, monkeypatch):
        _watched(db, 1)
        db.add(Sector(code="BK0002", name="乙", is_watched=True, turnover_rate=2.1,
                      stock_count=30, pct_change_20d=5.1))
        db.add(Sector(code="BK0003", name="丙"))
        db.commit()
        _, state = env
        state["list"] = "partial"

        def fetch(codes, day):
            assert codes == ["BK0002"] and day == FRI
            return {"BK0002": {"f2": 1400, "f3": -1.23, "f6": 12e8, "f20": 50e8}}

        monkeypatch.setattr(sector_prompt, "fetch_close_batch", fetch)
        sb.sync_board_metadata(db, update_stock_count=False)
        bar = db.query(SectorIndexDaily).filter_by(sector_code="BK0002").one()
        assert (bar.date, bar.close, bar.pct_change, bar.amount) == (FRI, 1400, -1.23, 12e8)
        sector = db.query(Sector).filter_by(code="BK0002").one()
        assert (sector.amount, sector.total_market_cap, sector.pct_change_30d) == (12, 50, -1.23)
        assert (sector.turnover_rate, sector.pct_change_20d, sector.stock_count) == (2.1, 5.1, 30)
        assert sb._index_missing == 0
        sb.sync_board_metadata(db, update_stock_count=False)
        assert env[0]["list"] == ["概念板块", "行业板块", "地区板块"]  # 重跑无需请求

    def test_只补剩余预算内的批次_失败即停(self, db, env, monkeypatch):
        _, state = env
        state["list"] = "failed"
        _watched(db, 3, with_bar=False)
        monkeypatch.setattr(prompt_api, "CODES_PER_QUERY", 1)
        calls = []

        def fetch(codes, day):
            calls.append(codes)
            if codes == ["BK0001"]:
                return {"BK0001": {"f2": 1000, "f3": 0}}
            raise prompt_api.PromptError("HTTP 502")

        monkeypatch.setattr(sector_prompt, "fetch_close_batch", fetch)
        sb.sync_board_metadata(db, update_stock_count=False, prompt_max_batches=0)
        assert calls == []
        sb.sync_board_metadata(db, update_stock_count=False, prompt_max_batches=3)
        assert calls == [["BK0001"], ["BK0002"]]
        assert sb._index_missing == 2

    def test_成份股数量只拉关注板块_开头连着失败就停(self, db, env):
        calls, state = env
        _watched(db, 30)
        db.add(Sector(code="BK9000", name="不关注", is_watched=False))
        db.commit()
        state["count_ok"] = False
        sb.sync_board_metadata(db, update_stock_count=True)
        assert "BK9000" not in calls["count"]
        assert len(calls["count"]) <= sb._COUNT_FAIL_FAST + sb._COUNT_WORKERS, "连着失败 10 个之后，排着的不再发"


class TestRelationsOnlyNew:
    @pytest.fixture
    def seeded(self, db):
        a = Sector(code="BK0001", name="甲", is_watched=True)
        db.add(a)
        old = Stock(code="600001", name="老面孔", in_strong_pool=True)
        new = Stock(code="600002", name="新面孔", in_strong_pool=True)
        lonely = Stock(code="600003", name="板块都不在关注里", in_strong_pool=True)
        db.add_all([old, new, lonely])
        db.flush()
        for st in (old, new, lonely):
            db.add(StockDailySnapshot(stock_id=st.id, date=FRI, close_price=10.0))
        db.add(StockSectorRelation(stock_id=old.id, sector_id=a.id))
        db.commit()
        return a

    def test_日更只拉没关联的_拉过的一周内不再拉(self, db, seeded, monkeypatch):
        asked = []
        monkeypatch.setattr(sb, "fetch_stock_bk_codes",
                            lambda code, client=None: asked.append(code) or
                            (["BK0001"] if code == "600002" else ["BK9999"]))
        r = sb.sync_stock_sector_relations(db, only_new=True)
        assert sorted(asked) == ["600002", "600003"] and r["relations_added"] == 1
        asked.clear()
        sb.sync_stock_sector_relations(db, only_new=True)
        assert asked == [], "600002 已有关联；600003 刚拉过、所属板块都不在关注里，一周内不再拉"

    def test_全量照旧全拉(self, db, seeded, monkeypatch):
        asked = []
        monkeypatch.setattr(sb, "fetch_stock_bk_codes",
                            lambda code, client=None: asked.append(code) or ["BK0001"])
        sb.sync_stock_sector_relations(db)
        assert sorted(asked) == ["600001", "600002", "600003"]


def test_定时日更不再在网站进程里拉第二遍板块列表(monkeypatch, tmp_path):
    from app import scheduler
    import scripts.sync_boards as sbm
    monkeypatch.setattr(sbm, "run_sync_boards", lambda **k: pytest.fail("不该再拉一遍"))
    monkeypatch.setattr("app.services.daily_update_runner.run_daily_update_subprocess",
                        lambda *a, **k: {"degraded": False, "warnings": []})
    monkeypatch.setattr("app.routers.admin.record_job_duration", lambda *a, **k: None)
    monkeypatch.setattr("app.services.data_audit_service.run_audit_subprocess", lambda *a, **k: 0)
    monkeypatch.setattr(scheduler, "_catch_up_sector_index", lambda *a, **k: None)
    monkeypatch.setattr(scheduler, "_sync_large_cap", lambda *a, **k: None)
    scheduler._do_update(str(tmp_path / "x.log"), FRI)
