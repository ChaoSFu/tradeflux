"""
外部接口健康统计（2026-12-01）：把各任务结尾打的 `[api-stats] {json}` 行汇总起来，看接口失败情况。

那一行由 app/services/api_call_counter.json_line 打：日更、大市值同步 / 修复 / 补数、板块同步每跑一次一行，
网站进程每小时整点一行（只进 journal，不进 logs/）。同一行常被写进两处（日更子进程自己写文件，
定时任务又把 stdout 转进同一个文件和 journal），按行里的 id 去重。

用法（在 backend 目录）：
  .venv/bin/python -m scripts.api_health --days 7
  # 连网站进程一起看（它的汇总只在 journal 里）：
  sudo journalctl -u tradeflux --since "7 days ago" -o cat | .venv/bin/python -m scripts.api_health --days 7 --journal -

输出四张表：按服务器总览、按任务 × 服务器（带「出过失败的趟数」）、按天 × 服务器（只列出过失败的）、按时段。
时段 / 日期按任务结束时间算（网站那行算它覆盖的上一个小时），日更一趟十几分钟，时段只是个大概。
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import unicodedata
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BACKEND_DIR not in sys.path:
    sys.path.insert(0, BACKEND_DIR)

from app.services.api_call_counter import HOST_LABEL, PROMPT_HOST, PROMPT_LABEL  # noqa: E402

MARK = "[api-stats] "
_DEC = json.JSONDecoder()


def parse_line(line: str) -> Optional[dict]:
    """一行日志里有 `[api-stats] {json}` 就解析出来（前面带什么时间戳 / 标签都行），否则 None。"""
    i = line.find(MARK)
    if i < 0:
        return None
    try:
        rec, _ = _DEC.raw_decode(line[i + len(MARK):].strip())
    except ValueError:
        return None
    if not isinstance(rec, dict) or "hosts" not in rec or "at" not in rec:
        return None
    try:
        rec["_at"] = datetime.fromisoformat(rec["at"])
    except (TypeError, ValueError):
        return None
    # 网站那行是整点打的「上一个小时」的汇总，算到它覆盖的那个小时
    rec["_slot"] = rec["_at"] - timedelta(hours=1) if str(rec.get("task", "")).startswith("网站") else rec["_at"]
    return rec


def collect(lines: Iterable[str], since: datetime, seen: Optional[set] = None) -> List[dict]:
    """解析 + 按时间过滤 + 按 id 去重。"""
    seen = set() if seen is None else seen
    out = []
    for ln in lines:
        rec = parse_line(ln)
        if rec is None or rec["_slot"] < since:
            continue
        rid = rec.get("id")
        if rid:
            if rid in seen:
                continue
            seen.add(rid)
        out.append(rec)
    return out


def _log_files(log_dir: str, since: datetime) -> List[str]:
    # 修改时间早于起点的文件里不可能有起点之后的行
    cutoff = since.timestamp()
    return sorted(p for p in glob.glob(os.path.join(log_dir, "*.log*"))
                  if os.path.isfile(p) and os.path.getmtime(p) >= cutoff)


def _read(path: str) -> Iterable[str]:
    with open(path, encoding="utf-8", errors="replace") as f:
        yield from f


# ── 汇总 ──────────────────────────────────────────────────────────────

def _new():
    return {"calls": 0, "fails": Counter(), "max_ms": 0, "total_ms": 0}


def _add(acc: dict, v: dict) -> None:
    acc["calls"] += int(v.get("calls") or 0)
    acc["fails"].update({k: int(n) for k, n in (v.get("fails") or {}).items()})
    acc["max_ms"] = max(acc["max_ms"], int(v.get("max_ms") or 0))
    acc["total_ms"] += int(v.get("total_ms") or 0)
    for key, sub in v.get("endpoints", {}).items():
        _add(acc.setdefault("endpoints", {}).setdefault(key, _new()), sub)


def aggregate(records: List[dict]) -> dict:
    by_host: Dict[str, dict] = defaultdict(_new)
    by_task: Dict[str, dict] = defaultdict(lambda: {"runs": 0, "hosts": defaultdict(lambda: {**_new(), "bad_runs": 0})})
    by_day: Dict[str, Dict[str, dict]] = defaultdict(lambda: defaultdict(_new))
    by_hour: Dict[int, dict] = defaultdict(_new)
    for r in records:
        task = str(r.get("task") or "?")
        t = by_task[task]
        t["runs"] += 1
        day = r["_slot"].date().isoformat()
        hour = r["_slot"].hour
        for host, v in (r.get("hosts") or {}).items():
            _add(by_host[host], v)
            _add(t["hosts"][host], v)
            if sum((v.get("fails") or {}).values()):
                t["hosts"][host]["bad_runs"] += 1
            _add(by_day[day][host], v)
            _add(by_hour[hour], v)
    return {"host": by_host, "task": by_task, "day": by_day, "hour": by_hour}


# ── 输出 ──────────────────────────────────────────────────────────────

def _width(s: str) -> int:
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)


def _table(head: List[str], rows: List[List[str]], text_last: bool = False) -> List[str]:
    """第一列（和 text_last 时最后一列）左对齐，其余是数字、右对齐。中文按两格宽算。没有行就只写一句，不出空表头。"""
    if not rows:
        return ["没有外部调用"]
    ws = [max([_width(h)] + [_width(r[i]) for r in rows]) for i, h in enumerate(head)]

    def fmt(cells):
        out = []
        for i, c in enumerate(cells):
            pad = " " * (ws[i] - _width(c))
            left = i == 0 or (text_last and i == len(cells) - 1)
            out.append(c + pad if left else pad + c)
        return "  ".join(out).rstrip()

    return [fmt(head), fmt(["-" * w for w in ws])] + [fmt(r) for r in rows]


def _label(host: str) -> str:
    lab = HOST_LABEL.get(host)
    return f"{lab}（{host}）" if lab else host


def _rate(f: int, n: int) -> str:
    return f"{f / n * 100:.1f}%" if n else "—"


def _kinds(c: Counter) -> str:
    return "、".join(f"{k} {n}" for k, n in c.most_common()) or "—"


def _fails(v: dict) -> int:
    return sum(v["fails"].values())


def report(agg: dict, records: List[dict], since: datetime) -> List[str]:
    out: List[str] = []
    if not records:
        return [f"{since:%Y-%m-%d} 起没有找到 [api-stats] 行（这条日志 2026-12-01 才开始打；网站进程的要用 --journal 读 journal）"]
    first = min(r["_at"] for r in records)
    last = max(r["_at"] for r in records)
    tasks = Counter(str(r.get("task") or "?") for r in records)
    total = sum(v["calls"] for v in agg["host"].values())
    fails = sum(_fails(v) for v in agg["host"].values())
    out.append(f"外部接口健康统计：{first:%m-%d %H:%M} ~ {last:%m-%d %H:%M}，{len(records)} 条汇总"
               f"（{'、'.join(f'{k} {n}' for k, n in tasks.most_common())}）")
    out.append(f"共调用 {total} 次，失败 {fails} 次（{_rate(fails, total)}）")

    out += ["", "■ 按服务器（失败率从高到低）"]
    rows = []
    for host, v in sorted(agg["host"].items(), key=lambda kv: (-(_fails(kv[1]) / kv[1]["calls"] if kv[1]["calls"] else 0), -kv[1]["calls"])):
        avg = v["total_ms"] / v["calls"] / 1000 if v["calls"] else 0
        rows.append([_label(host), str(v["calls"]), str(_fails(v)), _rate(_fails(v), v["calls"]),
                     f"{avg:.1f}s", f"{v['max_ms'] / 1000:.1f}s", _kinds(v["fails"])])
    out += _table(["服务器", "调用", "失败", "失败率", "平均", "最慢", "失败类型"], rows, text_last=True)

    if agg["host"].get(PROMPT_HOST, {}).get("endpoints"):
        out += ["", "■ 选股接口按天（均已计入域名总量；— 表示无调用或旧日志无明细）"]

        def usage(v):
            return f"{_fails(v)}/{v['calls']}" if v else "—"

        rows = []
        for day, hosts in sorted(agg["day"].items()):
            host = hosts.get(PROMPT_HOST)
            if host:
                subs = host.get("endpoints", {})
                rows.append([day, usage(host)] + [usage(subs.get(k)) for k in PROMPT_LABEL])
        out += _table(["日期（失败/调用）", "选股域名总量", *PROMPT_LABEL.values()], rows)

    out += ["", "■ 按任务 × 服务器（出过失败的趟数 = 这个服务器至少失败一次的那几趟）"]
    for task, t in sorted(agg["task"].items(), key=lambda kv: -kv[1]["runs"]):
        if not t["hosts"]:
            # 比如大市值同步 --if-missing：今天已有快照，直接跳过，一次外部调用都没有
            out.append(f"  {task}：{t['runs']} 趟，没有外部调用")
            continue
        out.append(f"  {task}：{t['runs']} 趟")
        rows = []
        for host, v in sorted(t["hosts"].items(), key=lambda kv: -kv[1]["calls"]):
            rows.append(["  " + _label(host), str(v["calls"]), str(_fails(v)), _rate(_fails(v), v["calls"]),
                         f"{v['bad_runs']}/{t['runs']}", f"{v['max_ms'] / 1000:.1f}s", _kinds(v["fails"])])
        out += ["  " + ln for ln in _table(["服务器", "调用", "失败", "失败率", "出过失败的趟数", "最慢", "失败类型"], rows,
                                           text_last=True)]

    bad_hosts = [h for h, v in sorted(agg["host"].items(), key=lambda kv: -_fails(kv[1])) if _fails(v)]
    out += ["", "■ 按天 × 服务器（失败/调用，只列出过失败的服务器）"]
    if not bad_hosts:
        out.append("  没有失败")
    else:
        rows = []
        for day in sorted(agg["day"]):
            hosts = agg["day"][day]
            rows.append([day] + [f"{_fails(hosts[h])}/{hosts[h]['calls']}" if h in hosts else "—" for h in bad_hosts])
        out += _table(["日期"] + [HOST_LABEL.get(h, h) for h in bad_hosts], rows)

    out += ["", "■ 按时段（任务结束的那个小时；网站那行算它覆盖的小时）"]
    rows = [[f"{h:02d}:00", str(v["calls"]), str(_fails(v)), _rate(_fails(v), v["calls"]), _kinds(v["fails"])]
            for h, v in sorted(agg["hour"].items())]
    out += _table(["时段", "调用", "失败", "失败率", "失败类型"], rows, text_last=True)
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="外部接口健康统计（读各任务的 [api-stats] 行）")
    ap.add_argument("--days", type=int, default=7, help="看最近几天（含今天），默认 7")
    ap.add_argument("--log-dir", default=os.path.join(BACKEND_DIR, "logs"), help="日志目录，默认 backend/logs")
    ap.add_argument("--journal", help="再读一份 journal 导出（文件路径，或 - 读标准输入）：网站进程的汇总只在 journal 里")
    args = ap.parse_args(argv)

    since = datetime.combine(date.today() - timedelta(days=max(args.days, 1) - 1), datetime.min.time())
    seen: set = set()
    records: List[dict] = []
    for p in _log_files(args.log_dir, since):
        records += collect(_read(p), since, seen)
    if args.journal:
        src = sys.stdin if args.journal == "-" else open(args.journal, encoding="utf-8", errors="replace")
        try:
            records += collect(src, since, seen)
        finally:
            if src is not sys.stdin:
                src.close()
    for ln in report(aggregate(records), records, since):
        print(ln)
    return 0


if __name__ == "__main__":
    sys.exit(main())
