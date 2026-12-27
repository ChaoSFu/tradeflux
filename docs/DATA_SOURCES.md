# 数据源与接口清单

记录本项目实际用到、以及评估过但没用的外部行情接口，**含逐字段实测核实结果**。
新需求要挖数据时先翻这里，别重新逆向一遍。

> 铁律：**改代码前先 dump 原始响应。** 本仓库踩过一次——我读了自己解析器的输出
> 就断言"次数拿不到"，实际原始 payload 里全都有。看解析结果不等于看数据源。

---

## 一、当前在用

### 1.1 K 线（主力）：同花顺官方 fuyao 全市场日K dump

```
GET https://fuyao.aicubes.cn/api/dump/market-dumps/daily-k-10d/download-url
Header: X-api-key: <key>
```

全市场 5,545 只 × 最近 10 个交易日，一个 Parquet，约 1 MB，下载 9 秒。
**替代了逐股拉 K 线的几百次请求**（实测命中 178/182）。

- 返回的是 S3 预签名链接，**只活 5 分钟**，不能缓存 URL
- 列：`thscode / currency / interval / adjusted / date_ms / open_price /
  high_price / low_price / close_price / volume / turnover`
- `adjusted` 固定 `none`（**未复权**）——这对涨停判定是好事，涨停按当日实际成交价算
- **没有换手率**
- 收盘后生成。2026-08-26 实测 17:34 已有当日数据，数值与实时行情逐只核对全对
- 其它两个 dump：`daily-k`（10 年全量）、`adjustment-factors`（复权因子）

代码：`app/services/fuyao_dump.py`

### 1.1b 10 年全量存档：`daily-k`（2026-09-11 接入）

跟 10 日 dump 同一个下载端点，kind 换成 `daily-k`。**不天天下**：长期放在
`backend/data/fuyao/daily-k.parquet`（已 gitignore；不放 /tmp——重启和 tmpfiles 会清）。

服务器实测（`scripts/probe_full_dump.py`）：
- 172MB，下载 341 秒（0.5MB/s）；10,275,240 行，2016-09-12 起，5,560 只票
- **只有 2 个 row group**（parquet-mr / Spark 写的），最大一块 763 万行，按 (代码, 日期) 全局有序
- 整块解码的上界约 681MB——**不能 read_table / to_pylist**（照 `load_bars` 的读法要 4.6GB，
  `dump_max_date` 只读一列也要约 470MB）
- 逐页流式读完一遍：2 秒，RSS 多 121MB。`app/services/fuyao_archive.py` 只用这一种读法，
  存档覆盖到哪天只读 footer 统计

用途：`scripts/full_dump.py heal` 给库里关注的股票补最近 65 个交易日的历史缺口，
跟 10 日 dump 补历史走**同一个写入函数**（`snapshot_history.insert_history_bars`）。
`status` 看存档覆盖到哪天，`refresh` 重下（可续传）。

### 1.2 区间涨幅：fuyao 单只历史 K 线

```
GET https://fuyao.aicubes.cn/api/a-share/prices/historical
    ?thscode=600519.SH&interval=1d&start=<ms>&end=<ms>&adjust=forward
```

- **每次只能一个 thscode，不接受逗号**（比腾讯还差，别拿它替逐股拉取）
- `interval` 当前**只支持 `1d`**，没有分钟级
- 这里用 `adjust=forward` 前复权：区间收益问"持有这段赚了多少"，必须含除权除息调整。
  跟 dump 的未复权是两个问题的不同答案，不是不一致
- 实测 12 并发 × 24 次全部 `code=0`，无 4001、无丢包——**那只是某一次的突发实测**：
  生产日志里区间涨幅补全几乎每天有 1~12 只回 `code=429`（2026-09-11 查），见下方「fuyao 的坑」

### 1.3 fuyao 其它可用端点（已核实存在，尚未接入）

| 端点 | 说明 |
|---|---|
| `/api/a-share/calendar/trading-days` | 近一年交易日序列，无入参 —— 可还掉"没有独立交易日历"这笔技术债 |
| `/api/a-share/special-data/limit-up-pool` | 涨停池，字段与东财基本对应，可做备份源 |
| `/api/a-share/special-data/limit-break-pool` | 炸板池，**带换手率** |
| `/api/a-share/special-data/limit-up-ladder` | 涨停梯队 |
| `/api/a-share/special-data/dragon-tiger-list` | 龙虎榜 |
| `/api/a-share/auction/snapshot` | 集合竞价，**带竞价换手率** |
| `/api/a-share/valuations/snapshot` | 只有 PE/PB/PS/PCF，**没有流通股本**，推不出换手率 |
| `/api/meta/tickers/search` / `list` | 代码表（快照接口不返回中文名，要靠它解析）|

**fuyao 的坑**：
- HTTP 状态码恒为 200，业务结果看信封 `code` 字段。只看 status code 会把错误当成功
- `data.timestamp` **不是市场时间**——收盘后仍跟着墙上时钟走（18:03→18:04→18:05 实测）。
  **不能拿它判断"今天收盘了没有"**
- QPS 上限文档没写，只有错误码 `4001 频率超限 | 超过约定 QPS`
- **文档之外还有 `429 request limit exceeded`**，两个端点都见过（2026-09-11）：
  - `market-dumps/{kind}/download-url`：几秒内连着问第二次会 429，跟问哪个 dump 无关
    （探针两轮）。**但日更里 429 之后 1.5 秒重试，两次都过了**——窗口很短
  - `prices/historical`：区间涨幅 12 并发补全，**几乎每天有 1~12 只 429**，日志里是
    `未补到 N 只：xxxxxx(code=429 request limit exceeded)`
  - 窗口多长、是否按 key 跨端点共享——都还没测出来。**读代码推不出来**：039231c 曾据此
    认定「1.5 秒后重试必然还是 429」而取消了 dump 的重试，被生产日志推翻，已撤回
- `daily-k`（10 年全量）：2026-09-10 生成版 **172MB**
- 计费/免费额度文档全无，需在 <https://fuyao.aicubes.cn/admin> 自查
- **交易日历会漏天**：2026-09-07 拉的那份没有 09-04（那天明明开市）。缓存只在跨天时刷新，
  漏掉的那天会让所有按日历判「相邻」的地方在两边断开——龙版传媒 08-31~09-07 的 6 连板被数成 4 板。
  现在 `trading_calendar.get_trading_days` 每次都用上证日线把漏掉的交易日补上（只补不删）
- **日K dump / 10 年存档里停牌期间没有行**：这正是认停牌的依据（`suspension_service.suspended_days_from_rows`）

**停牌股的实时行情**（2026-09-15 核实）：腾讯对停牌股照样给一条行情，现价 = 昨收、成交量 0、
日期是今天。所以「价格 <= 0 算停牌」拦不住它；2026-09-15 之前收盘后的行情兜底会据此造出一根
「涨跌 0、成交量 0」的假 bar（龙版传媒 09-09~09-11）。现在 `kline_bar_from_quote` 见零成交
就不补，日更收盘那一跑把它记进停牌日表

### 1.4 实时行情 / 市场时间：腾讯

```
GET https://qt.gtimg.cn/q=sh600000,sz000001      # 批量，GBK，~ 分隔约90字段
GET https://web.ifzq.gtimg.cn/appstock/app/fqkline/get?param=sh600000,day,,,65,qfq
Header: Referer: https://finance.qq.com/
```

字段下标（0-based，2026-08 实测核对）：`1`名称 `2`代码 `3`现价 `4`昨收 `5`今开
`30`行情时间戳 `YYYYMMDDHHMMSS` `33`最高 `34`最低 `36`成交量(手) `37`成交额(万)
`38`换手率 `44`流通市值(亿) `45`总市值(亿)

- **字段 30 是唯一可信的"市场时间"来源**：收盘后停在最后一笔（16:14:52）不再走，
  `bar_is_settled()` 靠它判断"这个交易日收盘了没有"。fuyao 的 timestamp 做不到这点
- 腾讯 K 线接口**盘中就发当日那根未收盘的 bar**（新浪不发）——这是 2026-08-26
  "盘中价冒充收盘价"事故的直接成因
- `qfq` 前复权。停牌期间没有 bar，序列出现跳空是正常的不是缺数据

### 1.5 新浪（K线兜底）

```
GET https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_=/CN_MarketDataService.getKLineData?symbol=sh600000&scale=240&ma=no&datalen=65
GET https://hq.sinajs.cn/list=sh600000
Header: Referer: https://finance.sina.com.cn
```

- 响应是 `/*注释*/` 开头再跟 JSONP，**不是纯 JSON**（诊断脚本为此误报过一次）
- **盘中不发当日 bar**，收盘后才有
- `volume` 单位是**股**，腾讯和东财是**手**
- 不复权

### 1.6 东财：涨停池 / 炸板池

```
GET https://push2ex.eastmoney.com/getTopicZTPool?ut=7eea3edcaed734bea9cbfc24409ed989&dpt=wz.ztzt&Pageindex=0&pagesize=600&sort=fbt:asc&date=20260826
GET https://push2ex.eastmoney.com/getTopicZBPool?...（同上，炸板）
Header: Referer: https://quote.eastmoney.com/
```

**必须带 `ut`**，不带则 `data` 为空对象。**带 `date` 参数，能查历史。**

字段（2026-08-25/26 两次实测，与腾讯行情逐只交叉验证）：

| 字段 | 含义 | 核实 |
|---|---|---|
| `c` / `n` | 代码 / 名称 | 名称可能带空格（`金 螳 螂`），要 strip |
| `m` | 市场 0=深 1=沪 | 与本仓库 market 约定一致 |
| `p` | 最新价 **×1000** | 11450 → 11.45 ✓ |
| `ztp` | 涨停价 **×1000** | 11960 → 11.96（昨收10.87×1.1）✓ |
| `zdp` | 涨跌幅 % | 5.336 ✓ |
| `hs` | **换手率 %** | 10.851，与腾讯完全一致 ✓ |
| `amount` | 成交额（元） | 1218008048 → 12.18亿 ✓ |
| `ltsz` / `tshare` | 流通市值 / 总市值（元） | 11585169540 → 115.85亿 ✓ |
| `lbc` | 连板数 | |
| `zttj` | `{'days':N,'ct':M}` 即"N天M板" | |
| `fbt` / `lbt` | 首次 / 最终封板时间，**HHMMSS 整数** | 92500 = 09:25:00，上午只有5位，不能左填充当字符串处理 |
| `zbc` | 当日炸板次数 | |
| `zf` | 振幅 %（**仅炸板池有**） | |
| `hybk` | 东财行业板块名（仅参考，不用于归组） | |

炸板池**没有 `lbt`**——它收盘就是没封住，本来就没有"最终封板"。

> 2026-08-26 教训：这些字段一直都在，我们的 `parse_zb_pool_row` 却只取了 7 个。
> 后来为了补字段差点去接一个新接口，dump 原始响应才发现现成的就够。

### 1.7 东财：涨停原因（可选补充，覆盖不全）

```
GET https://datacenter.eastmoney.com/securities/api/data/v1/get
    ?reportName=RPT_PCHOT_LIMITLIST_HSDETIAL&...
```

- `SSLIMITUP_TIME` 是**最终封板时间**不是首次涨停时间（41/41 全等于 `lbt`，0 例等于 `fbt`）
- **只有 48 行而涨停池有 65 行，漏 17 只**（含真实涨停的 002821）
- 所以只能当"原因补充"，**绝不能用它决定今天谁涨停了**
- `LIMIT_CONTENT` 里的换行是字面量 `\n` 不是真换行；末尾固定带 AI 免责声明（保留，去掉反而误导）

### 1.8 东财：条件选股（候选池召回的根）

人气前 200 榜单同样走条件选股：正常两页，必须验证股票代码唯一、名次覆盖 1–200、排名字段属于目标日，
通过后原子替换残缺快照。完整榜重复日更时不再请求榜单。日更先保障核心候选池和当日 K 线，
再归档人气榜；尾段行情修复先读结算快照及 StockDayFact（成交额从亿元转元），有剩余预算才加最多一批。
页面、数据体检与复盘导出均只读本地。历史补榜可运行 `.venv/bin/python -m scripts.backfill_popularity --date YYYY-MM-DD`；
历史补榜不套用当前板块关系，也不把未确认的采集时点标作收盘。昨榜反馈只认前一完整交易日的固定样本，
暂无本地同日结算行情的样本保留为未知。

V3：榜单已带回的概念/行业仅在可确认的当日收盘采集时保存到 `popularity_stock_sector_daily`；
旧榜不重抓概念，不套用今日关系。主板块与概念模式共用同一份榜单。已结算个股快照、个股日事实、
已应用的收盘大市值批次和昨序列反馈均可复用。

V4：`popularity_quote_daily` 独立保存人气补齐的局部收盘行情（成交额元），不更新共享
`stock_day_facts`。旧局部行不改、不删，可在原共享取数已有的批次内用空余名额补全，不单独为旧行发请求。
`popularity_request_daily` 按目标交易日及请求类型记录实际发送、失败、预算/冷却拦截状态。
同一目标日的行情补齐最多实发一次，日更和手动回填共用（优先昨榜涨幅）；榜单完整不重抓，
未完整榜每个北京时间自然日最多尝试两页。从可选历史补数预算中预留榜单两页，不提高任务 20 次总上限。
实际回填必须明确指定 `--date YYYY-MM-DD`，多日可重复指定（最多五日）。
`.venv/bin/python -m scripts.backfill_popularity --check` 默认按本地日历和数据检查最近已收盘交易日，
不会因为当天缺榜而跳过该日，也不发外部请求；日历滞后且无法确认最新交易日时会注明本地回退日期。

板块迁移以归档快照为准，状态分为确认、部分可比和不可比。两日均全量归类才确认新出现/消失；
部分归类只报告已观测差异，并区分新进/退榜和归属变动。名称和代码身份变动不当成热度变化。
关注状态只用于页面过滤，不改全榜排名。核心股有齐全的结算日收益和板块日收益时，按相同窗口复合计算
5/10 日相对板块收益；任何缺口都不近似。
核心溢价只在 Top20 与 Top200 涨幅覆盖均达 80% 时提供；跌超 5% 比例按有效涨幅样本计算。
目前没有同口径的全市场等权平均基准，不用指数或中位数替代。

「股池 Prompt 配置」可查看、修改或恢复人气榜模板。目标日期由 `{date}` 展开；官方前 200、
涨跌幅、量额口径所需的成交额、换手率及所属概念保留，可调整字段顺序或去掉所属行业。
保存只写本地配置；下一次遇到未完整归档的交易日才使用，仍走共用限流、冷却和 20 次任务预算。

```
GET https://np-tjxg-g.eastmoney.com/api/smart-tag/stock/v3/pw/search-code
```

自然语言选股。强势池 / 涨跌停池 / 成交额榜 / 板块核心召回全靠它。
**fuyao 没有任何等价物**——它挂了，dump 再快也没用，因为不知道该关注哪些股票。

- 返回 `DURATION_LIMIT_UP` 是**"曾触及涨停"含炸板**的次数（603580：收盘涨停15次 +
  触及未封4次 = 19），跟我们本地按收盘价算的口径不同，展示文案必须写明"含炸板"
- `INTERVAL_CHG` 是**真实复合区间收益**，跟 `Stock.pct_change_Nd` 那个"日涨幅简单
  相加"的近似不是一回事（603580近60日：真实 204.85% vs 相加 123.14%，差 80 个点）
- 任一分页失败则整体判不可用，**绝不返回部分结果**
- 不返回"东财如何理解 Prompt"之类的字段，数学型条件必须本地二次校验

### 1.9 其它在用

| 用途 | 端点 |
|---|---|
| 大盘分时 | `push2his.eastmoney.com/api/qt/stock/trends2/get` |
| 涨跌家数分布 | `quotederivates.eastmoney.com/datacenter/updowndistribution`（沪000002+深399002+京899050 三市求和）|
| 板块成分股行情 | `push2delay.eastmoney.com/api/qt/clist/get` |
| F10 核心题材 / 板块关联 | `emweb.securities.eastmoney.com/PC_HSF10/CoreConception/PageAjax` |
| 监管异动 | `datacenter.eastmoney.com`（RPT 报表）+ `dycalchis.eastmoney.com/price-anomaly/list` |
| 上证收盘 / 滚动市盈率 | `www.csindex.com.cn/csindex-home/perf/index-perf` |

---

### 1.10 东财：连板天梯（权威梯队，2026-09-03 接入）

```
GET https://datacenter.eastmoney.com/securities/api/data/v1/get
    ?source=SECURITIES&client=APP
    &reportName=RPT_INTSELECTION_MONITORHIS
    &columns=SECUCODE,SECURITY_CODE,SECURITY_NAME_ABBR,N_CLASS
    &filter=(TRADE_DATE='2026-09-01')(@N_CLASS<>"NULL")(IS_ST="0")
```

- `N_CLASS` = 连板数。**`TRADE_DATE` 是入参，任意历史日期都能取**——这是它最大的价值
- 只返回 **2 板及以上**，不含首板
- `IS_ST="0"` 服务端已排除 ST；但**不排除退市整理期股票**，"退"字股要自己剔
  （2026-07-17 实测：东财最高 5 板，那只是 920305「云创退」，0.40 元的退市股）
- **也不排除北交所**。北交所 30% 涨跌幅，3 连板 = +120%，跟主板 +33% 不可比，
  混进同一个「最高连板」指标会让曲线失去意义，同样要自己剔
- `code=9201「返回数据为空」` 是"那天没有"的明确信号，跟请求失败分开了。
  但**收盘后不是立即发布**：09-03 收盘后仍返回 9201，所以"返回空且我们有连板记录"
  要判为"疑似未发布"而不是"确实没有"
- 它**会漏**（见坑 11），不能当唯一真理

代码：`app/services/limit_up_detail_fetcher.fetch_limit_up_ladder()`

### 1.11 东财：板块指数 K 线（RS_sector 基准）

```
GET https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=90.BK0832&klt=101...
```

- `secid` = `"90." + Sector.code`，实测 BK0832 工业互联网可取 **300 根**
  （2025-06-16 ~ 2026-09-03）
- **不能走 `fetch_index_kline()`**：那个函数是腾讯优先的（为 5 个固定指数定的），
  而腾讯根本没有 BK 板块码，会先拿到畸形数据再在兜底里抛
  `'list' object has no attribute 'get'`——**不是"板块拉不到"，是走错了路**
- push2his 限流很凶（见坑 13）：2026-09-12 实测约 2 秒一个、连取 20 个就被掐，至少封
  二十分钟，**浏览器也一样**（不是请求头 / 参数的问题）；生产服务器的出口则被它长期拒绝。
  所以只用于一次性回填，走「本机慢速导出 → 服务器收件箱 → 页面导入」的固定流程（见
  `docs/DATA_AUDIT.md` 第五节，缺哪些板块由数据体检列出）；日常增量走 clist，零新增请求：
  `f2` 收盘点位（09-03 起）、`f17/f15/f16` 开高低 + `f5/f6` 量额（09-13 起。09-11 收盘后跟
  push2his 日 K 逐字段核对，65 个板块 × 6 个字段 0 处不一致；`f6` 单位是元）。09-13 之前那几天
  只有收盘，空字段由 `import_sector_klines` 从导出文件补（收盘对得上才补，已有值不覆盖）。
  读这张表的：板块趋势 / 主升板块雷达（`docs/SECTOR_MAINLINE.md`）

**当日收盘兜底**：`POST https://np-tjxg-g.eastmoney.com/api/smart-tag/bkc/v3/pw/search-code`。
网页的 `type=bk` 对应 API 路径的 `bkc`，和个股版共用节流，无需 Cookie 或页面查询 ID。
实测问句「板块代码是BK1104或BK0812；开盘价、最高价、最低价、收盘价、涨跌幅、成交量、成交额」
可以合并到每批 100 个代码。Clist 结束后，只查缺收盘点位的关注板块，单轮最多 4 次，失败即停；
定时日更还受个股选股剩余预算限制。板块选股的量是股，入库除以 100 对齐日线的手；
其成交量、成交额、总市值可能已按万或亿舍入，已有日线不会被覆盖。

调用量按实际 HTTP 请求统计。日更和手动板块同步的日志会列出选股域名总量及个股/板块明细，
在 backend 目录执行 `.venv/bin/python -m scripts.api_health --days 7` 可查看按天汇总。
同一服务器上的定时和手动任务共用板块选股滚动配额：任意 30 分钟最多发 8 次。
收到 HTTP 403 / 429，或带 `Retry-After` 的 503，个股和板块共用跨进程冷却；至少等待 30 分钟，
服务器要求更久则按其要求等待。冷却拦下的请求不占预算，也不计为外部调用。
页面顶栏的「选股限流」或「板块选股达限」可点开查看影响范围和最早重试时间，「数据体检」的
「板块指数日线」缺口卡片也会显示同样的提示。页面查询只读本机保护状态，不会访问东方财富。

落库前同时核对市场已收盘、响应 `quoteTime` 及行情列 `dateMsg`。历史日期写进问句
仍可能返回最新行情，所以这条路不用于历史回填，也不维护板块目录、成份股数量或关联。

代码：`app/services/eastmoney_fetcher.fetch_sector_kline()` /
`app/services/sector_index_service.py` / `app/services/sector_prompt.py`

## 二、评估过但**没有采用**

### 2.1 东财 stockextenddata typelist（2026-08-26 评估，未采用）

```
GET https://stockextenddata.eastmoney.com/api/typelist/get?Fl=0,1,...,37&Ty=4&Ft=&St=0&Sf=4&Vl=1&NFt=3
Header: Referer/Origin: https://emrnweb.eastmoney.com/
        ut: 76ca1a6049d1e54cb4370684a433ac390a80a351
        cid: web + 几个空 header（dn; / st; / uid;）—— 缺了返回 Rc=102、data 为 null
```

对应页面：<https://emrnweb.eastmoney.com/ztzt/Monitor?date=2026-08-25&tabIndex=1>

`Ty=4` 是炸板池（2026-08-26 返回 20 行，与 `getTopicZBPool` 完全一致）。
字段是数字键，已用腾讯行情逐个解码：

| 键 | 含义 | 键 | 含义 |
|---|---|---|---|
| 0 | `市场.代码` | 16 | 首封时间 HHMMSS |
| 1 | 名称 | 17 | 终封时间 |
| 3 | 最新价 **×100** | 27 | 成交额（元）|
| 4 | 涨跌幅 ×100 | 28 | 流通市值（元）|
| 5 / 8 | 连板数 / 连板文本 | 31 | 最后开板时间 |
| 6 / 7 | 板块代码 / 名称 | 32 | 炸板次数 |
| **9** | **换手率 ×100** | 33 | 涨停价 ×100 |
| 14 | 交易日 | 37 | 成交量（手）|

**不采用的原因**：字段是 `getTopicZBPool` 的子集，还少了振幅；**没有 date 参数**
（查不了历史）；依赖写死的 `ut` token 和几个非常规空 header。换过去是净亏。

留在这里是因为 `Ty` 换个值可能是别的池子（涨停/跌停/首板…），将来需要时可以从
这个入口继续挖。

### 2.2 同花顺网页版 hq 接口（2026-08-26 评估，未采用）

```
GET https://d.10jqka.com.cn/v6/line/hs_600519/01/last.js       # single_kline
GET .../multi_last_snapshot                                     # 批量快照，~99 codes/次，带换手率
```

- 不需要 cookie；市场 ID 非标准（16=沪，32/33/34=深，144=北）
- **没有 `multi_kline`**：从前端 JS bundle 里提取过完整端点表，只有
  `multi_last_snapshot` 带 `multi_` 前缀，所有 K 线端点都是 `single_*`
- 另有 `common_hq_aggr_cache` 命名空间（更快：0.19s vs 0.47s，10 并发 20/20）

不采用：`single_kline` 一次一只且不带换手率，`multi_last_snapshot` 的能力腾讯已有，
换过去要重写一套非标准市场 ID 映射，不划算。

### 2.3 前端跨域代理（2026-08-26 评估，明确否决）

设想：浏览器直连东财，结果回传后端。所有东财端点确实都带 CORS 头，技术上可行。

否决理由：**帮不到定时任务**（用户不开页面时照样要跑）；把限流从服务器 IP 转嫁到
用户自己家里的 IP（"这样我没法看盘了"）；后端会变成接受不可信客户端数据写入
交易决策库。

---

## 三、通用约定与反复踩过的坑

1. **失败与"确实没有"必须能分开。** 全仓库反复踩：`turnover_rate=0.0` 冒充"换手率0%"、
   炸板池拉取失败返回 `[]` 被当成"今天没炸板"于是删了 20 条已有数据、
   `fetch_interval_returns` 失败返回 `None` 分不清"请求挂了"和"上市不满60天"。
   规则：**拿不到写 `None` 或抛异常，`0`/`[]` 只表示真实的零。**

2. **"返回了"不等于"拿到了"。** 新浪盘中会返回 K 线但缺当天那根。
   凡是要求某一天的数据，必须校验那一天真的在返回里（`require_date`）。

3. **同一个市场事实只能有一套判定函数。** 已抽出 8 个：`build_kline_bar()`、
   `exact_limit_price()`、`bar_is_settled()`、`thscode_suffix()`、`quote_prefix()`、
   `market_int()`、`compute_rs_sector_from_vendor()`、`board_streaks()` /
   `max_board_in_window()`。不同数据源走同一条判定，否则同一只股票会因为"这根 bar
   从哪来"得出不同的涨停结论。

   **八次里没有一次是设计时就想到的**，每次都是先分叉、再由生产数据暴露。所以现在
   的默认姿势反过来：写一个"数一数连板/算一算涨停价"的循环之前，先搜一遍有没有人
   算过同一件事。允许存在第二个实现，它迟早会跟第一个分叉。

4. **一个数据源的权威性只在它真正覆盖的范围内成立。** 涨跌停选股 API 不含 ST 股，
   拿它的"没返回"推断"ST 股没涨停"是错的。

5. **时间戳要看清是市场时间还是响应时间。** 腾讯字段 30 是市场时间（收盘后不动），
   fuyao 的 `data.timestamp` 是响应时间（一直在走）。判断"收盘了没有"只能用前者。

6. **诊断工具报假警比不报还糟。** 诊断脚本第一版拿东财 Referer 去打新浪被跳转页
   挡掉、又把新浪 K 线的 `/*注释*/` 前缀误判成非 JSON，白白让人去查不存在的问题。

7. **改代码前先 dump 原始响应。**（见文首）

8. **要一个"没有的"字段时，先把现有请求的完整响应打出来看一遍。**
   2026-09-03 要给高标龙头生命周期补成交量、成交额、相对强度、换手率四项，
   最初判定为"数据缺失、需要接新接口"。逐个查证后**四项全部零新增请求**：

   | 以为要新接口 | 实际在哪 |
   |---|---|
   | 成交量 / 成交额 | fuyao dump 的 parquet **本来就有** `volume`/`turnover` 两列，`load_bars` 的 `read_table` 只选了 6 列；腾讯 K 线每行 `row[5]` 也被解析器直接丢掉 |
   | rs_market | `IndexDailySnapshot` 已有 5 指数 × 120 根完整历史 |
   | rs_sector | `Sector.pct_change_5d/10d/20d/60d`（f109/f160/f110/f24，2026-11-02 更正）每天在同步 |
   | 换手率 | 涨停池**和炸板池**的 `ltsz`（流通市值）÷ 收盘价 = 流通股本 |

   同一份文档第 1.1 节早就列着 dump 的完整列名。**写在文档里的经验，不主动去查
   还是会重蹈。** 这条要当默认排查顺序，不是"想起来再说"。

9. **两个数据源不一致时，先假设是自己错。**
   2026-09-03 强势池按 `PeakBoard60D>=4` 收窄后，东财返回 61 只、本地重算只有 47 只
   符合。第一反应是"东财理解错了 prompt"——**实测 14 只差异里 11 只是我们自己算错的**
   （`_snapshots_to_klinebars` 在快照缺口处取错前收，把正确的 `is_limit_up=True`
   改成了 False，连板数系统性偏低）。剩下 3 只用腾讯 K 线独立重算确认确实没到 4 板，
   才是真正的口径差异。

10. **内部一致性检查证明不了正确性，必须有独立外部源。**
    `verify_board_history.py` 只对"库里已标记 board_count>=3"的记录重拉 K 线对账，
    是**自指的**——它能证伪"我们说有、实际没有"，却完全看不见"实际有、我们没记"。
    2026-08-06 那天它报「0 分歧」，而东财连板天梯是 10 板、我们只有 5 板，
    整段行情的最高点漏掉了，校验却全绿。
    真正补上这个盲区的是东财连板天梯（`RPT_INTSELECTION_MONITORHIS`，见 1.10）。

11. **权威源也会漏。** 上一条那个天梯接口实测至少 3 例真实连板股没收录
    （002827 08-04、600272 08-12、600540 09-02），每例都用腾讯按交易所精确涨停价
    核对过——收盘价分毫不差等于涨停价。所以修数据时用**三源裁决**：
    我们的值 × 东财天梯 × 腾讯K线重算，两源一致才动，三方不同就如实报冲突不动数据。

12. **"功能做完了"和"数据真的到了"是两回事。**
    接入成交量时，同一个功能连续三次"接了一半"：先是造好 `compute_turnover_rate()`
    没在快照里调用；再是三条取数路径（dump / 腾讯 / DB重建）只接了两条，而日志里
    「DB重建 230 只」说明绝大多数走的正是漏掉那条；最后还漏了行情兜底和历史行回填。
    **每一段单独看都对，断的是端到端的链条，而单元测试全绿。**
    抓到它们的是生产上一条覆盖率查询：

    ```sql
    SELECT date, count(*) 行数, count(volume) 有量,
           count(*) FILTER (WHERE volume_source='dump') 来自dump
    FROM stock_daily_snapshots WHERE date >= CURRENT_DATE - 12
    GROUP BY date ORDER BY date DESC;
    ```

    这类"数据实际到没到"的断言比测代码更有价值。接完任何新字段都该跑一次。

13. **push2 和 push2his 是两个域名，不要混为一谈。**
    `push2.eastmoney.com/api/qt/clist`（列表、板块行情）实测正常——888 个板块 10 页
    8.3 秒。而 `push2his.eastmoney.com/api/qt/stock/kline`（K线历史）限流很凶，
    约十几次请求就会把 IP 打进封锁，且**连既有代码依赖的指数 K 线也一起拉不到**。
    所以设计上要让 push2his 只承担一次性回填，日常增量走 clist。

14. **窗口切片会把连板段从中间切开。** 2026-09-04：`bars[-60:]` 取"近60日"，
    603065 宿迁联盛 06-03~06-12 那段 6 连板正好横跨边界，切完数出 2 板。同一批 bar，
    `identify_leader_cycle` 扫全段报 6 板。

    **被切出来的残段不是一段更短的连板。** 2 这个数不描述任何真实的东西——既不是
    这只票的连板高度，也不是任何一段真实的连板。它还让我们误判了整批强势池的口径
    差异：东财报 ≥4、我们报 <4，一直以为是对方口径松，实际是我们在边界上把段切碎，
    方向恰好是系统性低估。

    规则：**连板段（以及任何"连续 N 天"的事件）是原子的，只要与窗口有交集就算整段。**
    代价是段起点最多比窗口早一个段长，远好过系统性低估。另外若被计入的段顶到了
    `bars[0]`，更早的涨停可能压根没拉进来，这个数只是**下界**
    （`board_count_60d_truncated`）。

    同类要检查的还有：连跌停段、连续下跌天数、任何 `xxx[-N:]` 之后再做游程统计的地方。

15. **派生状态不落进事实表。** 2026-09-04 上 Price Lifecycle v1 状态机时定死的：
    `LeaderCycleSnapshot` 继续 DAILY FACT ONLY，状态一律从历史事实 replay。

    理由跟 `RegulatoryStatusDaily`「派生事件不落库」是同一条：**阈值以后一定会改**。
    把 `CROSS_SUCCESS` 冻进历史事实表，price_v1 换成 v2 之后整段历史就变成旧口径
    数据，再也回答不了「新口径下当时该是什么状态」。replay 的代价是几十只 × 60 天，
    可以忽略；真有性能问题再加 materialized cache，不要反过来先污染事实层。

    配套的两条：口径带 `FORMULA_VERSION`，版本对不上直接报错而不是静默按旧的算；
    拍出来的常量（「连续几次」这类）做成模块级常量，换阈值时历史能整段重算。

16. **「连续 N 个交易日」不能靠「过滤后相邻」。** 同一天踩到的：状态机把不可用的
    行过滤掉之后，第 3 天和第 5 天在列表里直接相邻，于是隔着一个交易日的两次破位
    被当成「连续两日」。

    中间那天可能是**停牌**（那两侧确实是连续的交易 observation），也可能是**数据
    缺口**（那天交易了但我们没数据，不连续）。这两件事在快照层分不出来——
    `suspended_map` 目前压根没传给 `build_snapshots`。

    分不出来就保守：传入观测日历，证明不了相邻就不触发。代价是跨停牌的信号会漏一
    次，但要留意**漏报的方向**——对「退出买入池」这类规则，漏报是危险方向，所以
    price_v1 里另配了一条不依赖连续性的单日规则（收盘跌破 MA10 即走弱）兜底。

    这跟坑 14（窗口切开连板段）是同一个家族：**时间轴上的相邻关系，必须用日历
    证明，不能用数组下标推断。**

    **同一天这个错犯了三次**，一次比一次靠近底层：状态机的「连续两个
    observation」→ 快照空洞脚本的复权校验 → 最后发现它一直躺在最底层的
    `board_streaks()` 里。第三次最贵：它让 603065 被数成 6 连板（补齐空洞后
    真实是 2 板），而我据此把 `board_count_60d` 从正确的 2 改成了错误的 6，
    还推翻了一次原本正确的人工核实。

    **修完第一次之后没去搜同一模式的其它出现，是这三次里唯一可以避免的部分。**
    发现一个模式错误时，`grep` 一遍同族写法（`zip(xs, xs[1:])`、`xs[i-1]`、
    过滤后再取相邻）比修好眼前这一处更重要。

17. **`push2his.eastmoney.com` 时好时坏，原因未定 —— 而我为此下过四次错结论。**

    2026-09-06 的排查过程比结论更值得留。我先后认定过：

    | # | 结论 | 被什么推翻 |
    |---|---|---|
    | 1 | 请求太快触发限流 | 我们是单线程 2 秒间隔，**第一发就失败** |
    | 2 | keep-alive 复用了死连接 | 全新连接（不同 host，池里没得复用）照样被掐 |
    | 3 | 板块 `90.` 被单独挡 | 个股 `secid=1.600000` 同样被掐 |
    | 4 | **服务器出口 IP 被封** | 二十分钟后**开发机也 12/12 失败**，落在同一个节点上 |

    第 4 条我已经提交进仓库，还据此写了导出/导入的绕道方案。

    ## 已经确定的

    · 换参数、换 UA、加全套浏览器头、加 cookie、`--resolve` 钉节点 —— 全部无效
    · 同一时刻 push2delay / push2ex / datacenter / quote 网页 **200 正常**
    · 边缘 IP **是轮转的**，两台机器每次拿到的节点都可能不同
    · 节点 `101.226.30.221` 对两台机器都失败；开发机早前命中
      `14.103.188.89` / `120.79.123.125` 时成功（完整 300 根）

    ## 还不知道的

    是东财节点池大面积故障（碰运气），还是按来源的软拒绝而开发机早前恰好绕过。
    **两者处置完全不同**：前者靠重试+换节点，后者只能绕道。

    ## 方法上的教训（这条才是重点）

    判断"是不是被封"至少要三组对照 —— **换参数、换请求特征、换同域名的其它端点**，
    再加一条最常被忽略的：**换时间**。前四次错判里三次是对照不全就收敛，第四次是
    只在一个时间点取样。

    具体的坏习惯：拿到"A 通 B 不通"就去解释差异，却没先确认 **"A 现在还通吗"**。
    开发机二十分钟后自己就翻盘了。

---

### 坑 18：把重活跑在常驻服务进程里 —— 内存峰值不会还回来

**症状（2026-09-07 生产）**：整站接口超时,`[API] timeout of 15000ms exceeded`。
但 nginx 正常(静态页 200 / 0.12s),而一个**只读一个 JSON 文件**的接口也超时。

第一次探测就把方向定死了:

```
/api/openapi.json（不碰数据库，返回 404）   404，但花了 8.7~15s
/api/leader-cycle/evidence（只读文件）      冷启 29.75s → 0.91s → 0.41s
```

一个不查库的 404 要等十几秒,**说明整个进程被占满,不是某个接口慢**。冷启慢、
热了快,是换页(swap thrash),不是计算慢。`top` 佐证:

```
%Cpu(s):  0.0 us,  6.9 sy,  24.1 id,  69.0 wa    ← 用户态 0%，69% 在等盘
kswapd0 排在 CPU 榜首
MiB Mem : 1871.0 total,    75.5 free
MiB Swap: 4096.0 total,  1983.3 used
```

**定位方法**:每 10 秒采一次 RSS,同时把该窗口内服务处理过的请求打在同一行。
RSS 跳变那一行左边就是嫌疑人。

```bash
P=$(systemctl show -p MainPID --value tradeflux); for i in $(seq 1 90); do
  R=$(ps -o rss= -p $P | awk '{printf "%.0f",$1/1024}')
  L=$(journalctl -u tradeflux --since "-10s" --no-pager -o cat | grep -o '"GET [^"]*"' \
      | sed 's/"GET //;s/ HTTP.*//' | sort -u | tr '\n' ' ')
  echo "$(date +%H:%M:%S)  ${R}MB | $L"; sleep 10
done | tee /tmp/rss.log
```

抓到的现场:

```
17:23:10  [UI] ✅ UI 手动触发，获取锁成功，开始执行
17:23:30  871MB | /api/admin/update/status
17:23:40  791MB | /api/admin/update/status
17:23:50  730MB | /api/admin/update/status
```

**那三行里唯一的请求是几十字节的状态轮询**,RSS 却在 700~870MB 之间起伏。涨的
不是接口,是它在轮询的那个东西:跑在同一个进程里的日更。

对照组(同一次采样):

| | 峰值 | 会不会自己回落 |
|---|---|---|
| 日常浏览整个应用(21 个接口) | +70MB（147→218） | — |
| 七个接口顺序各打一次 | +25MB | — |
| 三个 `page_size=500` 富化接口同时飞 | +500MB | 30 秒内回落 |
| **UI 触发日更** | **+700MB** | **跑完才回** |

**页面从来不是问题,日更才是。**

**根因**:同一件事有三条执行路径,只有一条内存是干净的 ——
`cron_daily_update.sh` 起独立进程(跑完退出,内存全归还),而 APScheduler 定时
任务和 UI「更新数据」按钮都是 `from scripts.daily_update import run_daily_update`
**在 API 进程里直接执行**。Python 不会把释放的堆痛快还给操作系统,于是常驻服务
一直背着那个峰值。

**修法**:三条路径统一走 `app/services/daily_update_runner.py` 的子进程入口。
stdout 逐行回传(比原来 `redirect_stdout` 到最后才 flush 还更实时),汇总 dict
通过 `--result-json` 交回。峰值随进程退出一起消失。

**过程中错了两次,都是同一个毛病:**

1. 「是 15:30 定时任务在跑」—— 日志显示那次因为锁被占用**跳过了**
2. 「`jitter=3600` + 重启重置 `next_run_time`,所以每次部署都重新触发」——
   `next_run` 明明指向明天,`[SCHED]` 全天只有两条
   （2026-09-16 补:那个 `jitter=3600` 根本没生效过——`add_job` 拿到的是构造好的
   `CronTrigger` 实例,多出来的 kwargs 被 `_create_trigger` 静默丢掉。这个假设
   连前提都不成立,当时却没人去量一下 `trigger.jitter`。见 `app/scheduler.py`
   的 docstring）

两次都是**对着代码推断生产行为**,而不是先量。第三次换成"把涨的那一刻抓在现场",
一轮就定位了。**读代码能生成假设,不能验证假设。**
