/**
 * 生命周期状态的**唯一**展示口径 —— 中文名、分组、以及「当日判不出时显示什么」。
 *
 * 2026-09-06 抽出来的。在此之前这套逻辑有两份：LeaderCyclePanel 一份、
 * StockPool 一份。结果是同一份数据在「强势股」tab 显示核心观察 8 只、在
 * 「全部」tab 显示未分类 59 只——因为我修 `last_valid_state` 回退时只改了前者。
 *
 * 这是本仓库第 N 次「同一个事实两套判定」。判定规则本身在后端（price_v1_1 是
 * 个透明状态机），前端只做展示映射，那也必须只有一份。
 */
import type { LeaderCycleItem, LifecycleState } from '@/api/stocks'
import type { Stock } from '@/types'

export const LIFECYCLE_ZH: Record<string, string> = {
  STREAKING: '连板中',
  BROKEN: '刚断板',
  REPAIRING: '修复中',
  CROSS_SUCCESS: '穿越成功',
  CROSS_WEAKENING: '成功后走弱',
  CROSS_FAILED: '修复失败',
  FADED: '周期结束',
  UNKNOWN: '数据不足',
  NO_CYCLE: '无有效周期',
}

/**
 * 用来分组和展示的状态。
 *
 * **盘前跑日更时，当日 bar 不是收盘终值，状态机按设计一律给 UNKNOWN**——那条
 * 规则是对的（盘中价不该推动跨日生命周期）。但界面不该因此把已知的也丢掉，
 * 所以退回 `last_valid_state`（后端一直保留着）。
 *
 * **这不是拿旧值冒充新值**：`isStale()` 会让调用方标出「昨收」和具体日期，
 * 而「今天还没收盘」本来就不该改变昨天的结论。
 */
export function shownState(
  r: Pick<LeaderCycleItem, 'lifecycle_state' | 'last_valid_state'>,
): LifecycleState {
  return (r.lifecycle_state && r.lifecycle_state !== 'UNKNOWN'
    ? r.lifecycle_state
    : (r.last_valid_state ?? 'UNKNOWN'))
}

/** 显示的是不是「截至上一个已结算交易日」的旧结论 */
export const isStale = (
  r: Pick<LeaderCycleItem, 'lifecycle_state' | 'last_valid_state'>,
) => r.lifecycle_state === 'UNKNOWN' && !!r.last_valid_state

// ── 分组 ───────────────────────────────────────────────────────────────────
export type CoreGroup = 'core' | 'waiting' | 'dropped' | 'pending'

export const GROUP_OF: Record<string, CoreGroup> = {
  REPAIRING: 'core',
  CROSS_SUCCESS: 'core',
  STREAKING: 'waiting',
  BROKEN: 'waiting',
  CROSS_WEAKENING: 'dropped',
  CROSS_FAILED: 'dropped',
  FADED: 'dropped',
  UNKNOWN: 'pending',
  NO_CYCLE: 'pending',
}

export const GROUP_META: Record<CoreGroup, { label: string; hint: string }> = {
  core: {
    label: '核心观察',
    hint: '第一次转强（修复中）+ 已完成二波结构（穿越成功）。'
      + '这里只是观察名单，买点由人确认',
  },
  waiting: {
    label: '待观察',
    hint: '还没进场：仍在连板中，或刚断板、结构未演化',
  },
  dropped: {
    label: '已剔除',
    hint: '已从核心池剔除：成功后走弱 / 修复失败 / 周期结束',
  },
  pending: {
    label: '数据待核',
    hint: '今天的价格事实不足以判断，或本地重算不出 ≥4 连板周期',
  },
}

export const groupOf = (st: string | null | undefined): CoreGroup =>
  GROUP_OF[st ?? 'UNKNOWN'] ?? 'pending'

/** 按展示口径分组一批股票 */
export function groupByLifecycle<T extends Pick<LeaderCycleItem,
  'lifecycle_state' | 'last_valid_state'>>(rows: T[]): Record<CoreGroup, T[]> {
  const g: Record<CoreGroup, T[]> = { core: [], waiting: [], dropped: [], pending: [] }
  rows.forEach((r) => g[groupOf(shownState(r))].push(r))
  return g
}

/** 生命周期推进方向。分段、排序都用它，不另维护第二个顺序表 */
export const STATE_ORDER: LifecycleState[] = [
  'STREAKING', 'BROKEN', 'REPAIRING', 'CROSS_SUCCESS',
  'CROSS_WEAKENING', 'CROSS_FAILED', 'FADED', 'UNKNOWN', 'NO_CYCLE',
]

// ── 个股分组标签 ───────────────────────────────────────────────────────────
/**
 * 一只票在列表里挂什么分组标签。板块展开表、板块情绪页、强势股池、个股详情**共用这一份**。
 *
 * 2026-12-08：板块展开表的「分组」列原来是 涨停 / 震荡 / 走弱 / 破位 / 跌停龙头，按
 * `Stock.phase`（收盘价在哪条均线下面，单日快照）+ 今天涨跌停分。强势股池页 09-04 就换成了
 * 生命周期，那张表漏了。现在统一：
 *
 *   在高标池        → 今天的生命周期状态（判不出 → 未分类）
 *   不在高标池      → 今天涨停 / 跌停；都不是 →「不在高标池」
 *
 * 生命周期在前、涨跌停在后：一只高标今天涨停，标签写它的状态（涨停在今日涨幅那列已经看得到）。
 * 强势股池页的 tab 是两个轴都进（见那边的 stockGroupKeys），单个标签只取第一个。
 */
export type StockGroupKey =
  | 'STREAKING' | 'BROKEN' | 'REPAIRING' | 'CROSS_SUCCESS'
  | 'CROSS_WEAKENING' | 'CROSS_FAILED' | 'FADED' | 'UNCLASSIFIED'
  | 'limit_up' | 'limit_down' | 'other'

export const STOCK_GROUP_META: Record<StockGroupKey, { label: string; color: string; bgColor: string }> = {
  STREAKING:       { label: '连板中',     color: '#FB7185', bgColor: 'rgba(251,113,133,0.10)' },
  BROKEN:          { label: '刚断板',     color: '#8B95A5', bgColor: 'rgba(139,149,165,0.10)' },
  REPAIRING:       { label: '修复中',     color: '#4F9CF9', bgColor: 'rgba(79,156,249,0.10)'  },
  CROSS_SUCCESS:   { label: '穿越成功',   color: '#FF7A45', bgColor: 'rgba(255,122,69,0.10)'  },
  CROSS_WEAKENING: { label: '成功后走弱', color: '#F59E0B', bgColor: 'rgba(245,158,11,0.10)'  },
  CROSS_FAILED:    { label: '修复失败',   color: '#34D399', bgColor: 'rgba(52,211,153,0.10)'  },
  FADED:           { label: '周期结束',   color: '#5B6472', bgColor: 'rgba(91,100,114,0.10)'  },
  UNCLASSIFIED:    { label: '未分类',     color: '#C084FC', bgColor: 'rgba(192,132,252,0.10)' },
  limit_up:        { label: '涨停',       color: '#FF4560', bgColor: 'rgba(255,69,96,0.10)'   },
  limit_down:      { label: '跌停',       color: '#059669', bgColor: 'rgba(5,150,105,0.12)'   },
  other:           { label: '不在高标池', color: '#64748B', bgColor: 'rgba(100,116,139,0.10)' },
}

/** 排序 / 分布标签的顺序：生命周期按推进方向（同 STATE_ORDER），再是不在高标池的 */
export const STOCK_GROUP_ORDER: StockGroupKey[] = [
  'STREAKING', 'BROKEN', 'REPAIRING', 'CROSS_SUCCESS', 'CROSS_WEAKENING', 'CROSS_FAILED', 'FADED',
  'UNCLASSIFIED', 'limit_up', 'limit_down', 'other',
]

const LIFE_TO_GROUP: Record<string, StockGroupKey> = {
  STREAKING: 'STREAKING', BROKEN: 'BROKEN', REPAIRING: 'REPAIRING',
  CROSS_SUCCESS: 'CROSS_SUCCESS', CROSS_WEAKENING: 'CROSS_WEAKENING',
  CROSS_FAILED: 'CROSS_FAILED', FADED: 'FADED',
  UNKNOWN: 'UNCLASSIFIED', NO_CYCLE: 'UNCLASSIFIED',
}

type LimitFlags = Pick<Stock, 'code' | 'today_is_limit_up' | 'today_is_limit_down'>

/**
 * 一只票属于哪些组（生命周期一个轴、今日涨跌停一个轴，互不干扰）。`other` 兜底，保证至少一个。
 * `life` 是 useLifecycleStates 给的 code → 状态。
 */
export function stockGroupKeys(stock: LimitFlags, life: Map<string, string>): StockGroupKey[] {
  const out: StockGroupKey[] = []
  const st = life.get(stock.code)
  if (st) out.push(LIFE_TO_GROUP[st] ?? 'UNCLASSIFIED')
  if (stock.today_is_limit_up) out.push('limit_up')
  if (stock.today_is_limit_down) out.push('limit_down')
  if (!out.length) out.push('other')
  return out
}

/** 单个标签：生命周期优先 */
export const stockGroupKey = (stock: LimitFlags, life: Map<string, string>): StockGroupKey =>
  stockGroupKeys(stock, life)[0]

export const stockGroupRank = (k: StockGroupKey) => STOCK_GROUP_ORDER.indexOf(k)

/**
 * 「已出局」= 修复失败、周期结束。跟后端 market_state_service.SECTOR_SCOPE_EXCLUDED_STATES
 * 同一份口径（板块赚钱效应的「未出局」开关就是去掉这两种）。
 */
export const OUT_GROUPS: ReadonlySet<StockGroupKey> = new Set<StockGroupKey>(['CROSS_FAILED', 'FADED'])

/** 「未出局」= 在高标池、状态判得出、且不是已出局 */
export const isActiveGroup = (k: StockGroupKey) =>
  STATE_ORDER.includes(k as LifecycleState) && !OUT_GROUPS.has(k)
