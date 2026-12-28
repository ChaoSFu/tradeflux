"""板块人气聚合。比较只使用当日记录，绝不读当前板块配置填历史。"""
from collections import defaultdict
from math import prod

from ..models.market_index import SectorIndexDaily
from ..models.popularity import PopularityStockSectorDaily
from ..models.stock import Stock, StockDailySnapshot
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
    for field, label in (("pct_change", "当日强度核心"), ("amount", "量能核心")):
        valid = [s for s in members if s.get(field) is not None]
        if len(valid) >= 3 and len(valid) >= 0.8 * len(members):
            leader = min(valid, key=lambda s: (-s[field], s["rank"], s["code"]))
            if leader[field] > 0:
                labels[leader["code"]].append(label)
    for s in members:
        if s["rank"] <= 50 and (s.get("appearances_5d") or 0) >= 3:
            labels[s["code"]].append("持续核心")
    return dict(labels)


def _migration(key, group, old, *, today, yesterday, known_today, known_yesterday, conflicts,
               include_codes=False):
    before = set(s["code"] for s in (old or {}).get("members", ()))
    after = set(s["code"] for s in (group or {}).get("members", ()))
    both = today & yesterday
    base = {"status": "unavailable", "reason": None, "lifecycle": None,
            "coverage_today": len(known_today) if today else None,
            "coverage_previous": len(known_yesterday) if yesterday else None,
            "entered": None, "exited": None, "membership_added": None, "membership_removed": None,
            "membership_unknown": None, "rank_change": None, "weight_change": None, "count_change": None}
    if key == UNCLASSIFIED:
        return {**base, "reason": "unclassified"}
    if not today or not yesterday or not known_today or not known_yesterday:
        return {**base, "reason": "missing_archive"}
    if key in conflicts:
        return {**base, "reason": "identity_changed"}
    if not (group or old)["index_code"]:
        return {**base, "reason": "unmatched"}
    missing = ((before & both) - known_today) | ((after & both) - known_yesterday)
    # 缺失样本只能标部分可比；0 只必须有足够的归属覆盖才能确认。
    confirmed = known_today == today and known_yesterday == yesterday
    added = (after - before) & both & known_yesterday
    removed = (before - after) & both & known_today
    return {**base, "status": "confirmed" if confirmed else "partial",
            **({"entered_codes": sorted(after - yesterday), "exited_codes": sorted(before - today)}
               if include_codes else {}),
            "reason": None if confirmed else "incomplete_coverage",
            "lifecycle": ("emerging" if not old else "gone" if not group else "continuing")
            if confirmed else None,
            "entered": len(after - yesterday), "exited": len(before - today),
            "membership_added": len(added), "membership_removed": len(removed),
            "membership_unknown": len(missing),
            "weight_change": (group or {}).get("popularity", 0) - (old or {}).get("popularity", 0),
            "count_change": len(after) - len(before),
            "rank_change": old["popularity_rank"] - group["popularity_rank"]
            if confirmed and group and old and not conflicts else None}


def _identity_conflicts(groups, older):
    """同名换代码或同代码改名，不将其当成新题材或退潮。"""
    by_name = defaultdict(set)
    for key, group in [*groups.items(), *older.items()]:
        if key != UNCLASSIFIED:
            by_name[group["name"]].add(key)
    return ({key for keys in by_name.values() if len(keys) > 1 for key in keys}
            | {key for key in groups.keys() & older.keys() if groups[key]["name"] != older[key]["name"]})


def _relative_moves(db, day, sessions, index_codes, stock_codes):
    """严格使用已结算的同窗日收益；缺一天就不计算，不拿累计涨幅字段代替。"""
    windows = {n: sessions[-n:] for n in (5, 10) if len(sessions) >= n and sessions[-1] == day}
    if not (windows and index_codes and stock_codes):
        return {}, {}
    span = set().union(*windows.values())
    equity = db.query(Stock.code, StockDailySnapshot.date, StockDailySnapshot.pct_change).join(
        StockDailySnapshot, StockDailySnapshot.stock_id == Stock.id).filter(
        Stock.code.in_(stock_codes), StockDailySnapshot.date.in_(span), StockDailySnapshot.is_settled.is_(True))
    sectors = db.query(SectorIndexDaily.sector_code, SectorIndexDaily.date, SectorIndexDaily.pct_change).filter(
        SectorIndexDaily.sector_code.in_(index_codes), SectorIndexDaily.date.in_(span))

    def calculate(rows):
        prices = defaultdict(dict)
        for code, d, pct in rows:
            if pct is not None and -100 < pct < 100:
                prices[code][d] = pct
        result = {}
        for code, values in prices.items():
            for n, days in windows.items():
                if all(d in values for d in days):
                    result.setdefault(code, {})[n] = 100 * (prod(1 + values[d] / 100 for d in days) - 1)
        return result

    return calculate(equity), calculate(sectors)


def sector_views(db, day, sessions, by_day, complete_days, stocks, strength_sessions=(), *,
                 include_migration_codes=False, verify_previous=False, previous_date=None, live_members=None):
    concept_rows = memberships(db, sessions)
    if live_members is not None:
        concept_rows[day].clear()
        for member in live_members:
            if member.sector_type == "concept" and member.source == "ranking":
                concept_rows[day][member.stock_code].append(member)
    index_codes = ({s["sector_code"] for s in stocks if s["sector_code"]}
                   | {r.sector_code for rows in concept_rows[day].values() for r in rows if r.sector_code})
    index = dict(db.query(SectorIndexDaily.sector_code, SectorIndexDaily.pct_change).filter(
        SectorIndexDaily.date == day, SectorIndexDaily.sector_code.in_(index_codes)))
    stock_returns, sector_returns = _relative_moves(db, day, strength_sessions, index_codes,
                                                   {s["code"] for s in stocks if not s["suspended"]})
    views = {}
    for mode in ("primary", "concept"):
        daily = {}
        populations = {}
        coverage = {}
        known = {}
        unmatched = 0
        for d in sessions:
            if d not in complete_days:
                continue
            sample = stocks if d == day else [{"code": r.stock_code, "rank": r.rank, "sector_code": r.sector_code,
                                                "sector_name": r.sector_name} for r in by_day[d]]
            daily[d] = _groups(sample, mode, concept_rows[d])
            populations[d] = {s["code"] for s in sample}
            coverage[d] = len(sample) - daily[d].get(UNCLASSIFIED, {}).get("count", 0)
            known[d] = populations[d] - {s["code"] for s in daily[d].get(UNCLASSIFIED, {}).get("members", ())}
            if mode == "concept" and d == day:
                unmatched = sum(bool(rows) and all(not r.sector_code for r in rows)
                                for code, rows in concept_rows[d].items() if code in populations[d])
        groups = daily.get(day, {})
        prev = previous_date if verify_previous else sessions[-2] if len(sessions) > 1 else None
        older = daily.get(prev, {})
        conflicts = _identity_conflicts(groups, older)
        comparisons = {key: _migration(key, groups.get(key), older.get(key),
                                       today=populations.get(day, set()), yesterday=populations.get(prev, set()),
                                       known_today=known.get(day, set()), known_yesterday=known.get(prev, set()),
                                       conflicts=conflicts, include_codes=include_migration_codes)
                       for key in sorted(groups.keys() | older.keys())}
        left_groups = [{**{k: v for k, v in g.items() if k != "members"}, "count": 0,
                        "popularity": 0, "popularity_rank": None, "migration": comparisons[key],
                        "top20_count": 0, "top50_count": 0, "valid_count": 0, "up_count": 0,
                        "flat_count": 0, "down_count": 0, "sector_pct": index.get(g["index_code"]),
                        "core_labels": {}}
                       for key, g in older.items()
                       if key not in groups and comparisons[key]["lifecycle"] == "gone"]
        comparisons_only = [{"code": key, "name": g["name"], "index_code": g["index_code"],
                             "is_watched": g["is_watched"], "migration": comparisons[key]}
                            for key, g in older.items() if key not in groups and key != UNCLASSIFIED
                            and comparisons[key]["lifecycle"] != "gone"]
        for g in groups.values():
            members = g.pop("members")
            key = g["code"]
            changes = [s["pct_change"] for s in members if s["pct_change"] is not None]
            amounts = [s["amount"] for s in members if s["amount"] is not None]
            up, down = sum(p > 0 for p in changes), sum(p < 0 for p in changes)
            n = len(changes)
            avg = sum(changes) / n if n else None
            labels = _core_labels(members) if key != UNCLASSIFIED else {}
            base = sector_returns.get(g["index_code"], {})
            strength = {code: {w: round(stock_returns[code][w] - benchmark, 2)
                               for w, benchmark in base.items() if w in stock_returns[code]}
                        for code in labels if code in stock_returns}
            g.update(
                sector_pct=index.get(g["index_code"]), member_codes=[s["code"] for s in members],
                avg_pct_change=round(avg, 2) if avg is not None else None,
                up_count=up, down_count=down, flat_count=n-up-down, valid_count=n,
                total_amount=sum(amounts) if amounts else None,
                bias=_classify_bias(avg, up/n, down/n) if n >= 3 and n >= 0.8 * len(members) else "mixed",
                new_count=sum(s.get("is_new") is True for s in members),
                top20_count=sum(s["rank"] <= 20 for s in members),
                top50_count=sum(s["rank"] <= 50 for s in members),
                core_labels=labels, core_strength={code: values for code, values in strength.items() if values},
                migration=comparisons[key],
                trend=[{"date": d.isoformat(), "rank": point["popularity_rank"],
                        "weight": point["popularity"], "count": point["count"],
                        "classified": coverage.get(d)}
                       if key != UNCLASSIFIED and (point := daily.get(d, {}).get(key)) is not None
                       else {"date": d.isoformat(), "rank": None, "weight": None, "count": None,
                             "classified": coverage.get(d)}
                       for d in sessions],
            )
        views[mode] = {"classified": coverage.get(day, 0), "unmatched": unmatched,
                       "groups": list(groups.values()), "departed": left_groups,
                       "comparisons_only": comparisons_only}
    return views
