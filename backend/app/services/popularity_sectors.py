"""板块人气聚合。比较只使用当日记录，绝不读当前板块配置填历史。"""
from collections import defaultdict

from ..models.market_index import SectorIndexDaily
from ..models.popularity import PopularityStockSectorDaily
from .turnover_service import _classify_bias

UNCLASSIFIED = "unclassified"


def memberships(db, days):
    out = defaultdict(lambda: defaultdict(list))
    for r in db.query(PopularityStockSectorDaily).filter(
        PopularityStockSectorDaily.trade_date.in_(days),
        PopularityStockSectorDaily.sector_type == "concept",
        PopularityStockSectorDaily.source == "ranking",
    ):
        out[r.trade_date][r.stock_code].append(r)
    return out


def _groups(stocks, mode, concepts):
    groups = {}
    for s in stocks:
        if mode == "concept":
            pairs = [(r.membership_key, r.sector_name, r.sector_code, r.is_watched) for r in concepts.get(s["code"], ())]
        else:
            code, name = s.get("sector_code"), s.get("sector_name")
            pairs = [(code, name, code, True)] if code and name else []
        for key, name, code, watched in pairs or [(UNCLASSIFIED, "未分类", None, False)]:
            g = groups.setdefault(key, {"code": key, "name": name, "index_code": code,
                                        "is_watched": watched, "members": []})
            g["members"].append(s)
    for g in groups.values():
        g["popularity"] = sum(201 - s["rank"] for s in g["members"])
        g["count"] = len(g["members"])
    # 关注状态只供前端标示，不能参与排名，否则改一个关注设置就会造成虚假迁移。
    result = sorted(groups.values(), key=lambda g: (g["code"] == UNCLASSIFIED, -g["popularity"], g["code"]))
    for i, g in enumerate(result, 1):
        g["popularity_rank"] = i if g["code"] != UNCLASSIFIED else None
    return {g["code"]: g for g in result}


def _core_labels(members):
    if len(members) < 3:
        return {}
    labels = defaultdict(list)
    labels[min(members, key=lambda s: s["rank"])["code"]].append("人气核心")
    for field, label in (("pct_change", "强度核心"), ("amount", "量能核心")):
        valid = [s for s in members if s.get(field) is not None]
        if len(valid) >= 3 and len(valid) >= 0.8 * len(members):
            leader = min(valid, key=lambda s: (-s[field], s["rank"], s["code"]))
            if leader[field] > 0:
                labels[leader["code"]].append(label)
    for s in members:
        if s["rank"] <= 50 and (s.get("appearances_5d") or 0) >= 3:
            labels[s["code"]].append("持续核心")
    return dict(labels)


def sector_views(db, day, sessions, by_day, complete_days, stocks):
    concept_rows = memberships(db, sessions)
    index_codes = ({s["sector_code"] for s in stocks if s["sector_code"]}
                   | {r.sector_code for rows in concept_rows[day].values() for r in rows if r.sector_code})
    index = dict(db.query(SectorIndexDaily.sector_code, SectorIndexDaily.pct_change).filter(
        SectorIndexDaily.date == day, SectorIndexDaily.sector_code.in_(index_codes)))
    views = {}
    for mode in ("primary", "concept"):
        daily = {}
        populations = {}
        coverage = {}
        for d in sessions:
            if d not in complete_days:
                continue
            sample = stocks if d == day else [{"code": r.stock_code, "rank": r.rank, "sector_code": r.sector_code,
                                                "sector_name": r.sector_name} for r in by_day[d]]
            daily[d] = _groups(sample, mode, concept_rows[d])
            populations[d] = {s["code"] for s in sample}
            coverage[d] = len(sample) - daily[d].get(UNCLASSIFIED, {}).get("count", 0)
        groups = daily.get(day, {})
        prev = sessions[-2] if len(sessions) > 1 else None
        overlap = populations.get(day, set()) & populations.get(prev, set())
        old_keys = {key for key in daily.get(prev, {}) if key != UNCLASSIFIED}
        unstable = {key for key in (set(groups) | old_keys) - {UNCLASSIFIED}
                    if {s["code"] for s in groups.get(key, {}).get("members", [])} & overlap
                    != {s["code"] for s in daily.get(prev, {}).get(key, {}).get("members", [])} & overlap}
        for g in groups.values():
            members = g.pop("members")
            key = g["code"]
            now_set = {s["code"] for s in members}
            old_g = daily.get(prev, {}).get(key)
            old_set = {s["code"] for s in (old_g or {}).get("members", [])}
            # 当可见范围不全时，允许展示已有排名和点位，但不推断离榜。
            safe = (key != UNCLASSIFIED and bool(g["index_code"]) and old_g is not None
                    and coverage.get(day) == len(populations.get(day, ()))
                    and coverage.get(prev) == len(populations.get(prev, ()))
                    and key not in unstable)
            changes = [s["pct_change"] for s in members if s["pct_change"] is not None]
            amounts = [s["amount"] for s in members if s["amount"] is not None]
            up, down = sum(p > 0 for p in changes), sum(p < 0 for p in changes)
            n = len(changes)
            avg = sum(changes) / n if n else None
            g.update(
                sector_pct=index.get(g["index_code"]), member_codes=[s["code"] for s in members],
                avg_pct_change=round(avg, 2) if avg is not None else None,
                up_count=up, down_count=down, flat_count=n-up-down, valid_count=n,
                total_amount=sum(amounts) if amounts else None,
                bias=_classify_bias(avg, up/n, down/n) if n >= 3 and n >= 0.8 * len(members) else "mixed",
                new_count=sum(s.get("is_new") is True for s in members),
                top20_count=sum(s["rank"] <= 20 for s in members),
                top50_count=sum(s["rank"] <= 50 for s in members),
                core_labels=_core_labels(members) if key != UNCLASSIFIED else {},
                migration=({"rank_change": old_g["popularity_rank"] - g["popularity_rank"] if not unstable else None,
                            "weight_change": g["popularity"] - old_g["popularity"],
                            "count_change": len(now_set) - len(old_set),
                            "entered": len(now_set - populations[prev]),
                            "exited": len(old_set - populations[day])} if safe else None),
                trend=[{"date": d.isoformat(), "rank": point["popularity_rank"],
                        "weight": point["popularity"], "count": point["count"],
                        "classified": coverage.get(d)}
                       if key != UNCLASSIFIED and (point := daily.get(d, {}).get(key)) is not None
                       else {"date": d.isoformat(), "rank": None, "weight": None, "count": None,
                             "classified": coverage.get(d)}
                       for d in sessions],
            )
        views[mode] = {"classified": coverage.get(day, 0), "groups": list(groups.values())}
    return views
