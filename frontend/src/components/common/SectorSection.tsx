/**
 * Shared SectorSection component — used by both SectorPool page and Dashboard.
 * Renders a collapsible sector card with its full stock table.
 */
import { useState, useMemo, useCallback } from 'react'
import { Star, ChevronDown, ChevronUp } from 'lucide-react'
import { cn } from '@/utils/cn'
import type { Stock } from '@/types'
import { useSectorTags } from '@/hooks/useSectorTags'
import { SectorRankTags, LeaderTag, RegulatoryTag, YesterdayLimitTag, SevereTargetTag, OneWordBoardTag } from '@/components/common/SectorTags'
import { useLeaderUniverseMaxes, getLeaderTags } from '@/hooks/useLeaderUniverseMaxes'
import { useRegulatoryStatus } from '@/hooks/useRegulatoryStatus'
import { useSevereTargets } from '@/hooks/useSevereTargets'
import { useLifecycleStates } from '@/hooks/useLifecycleStates'
import { STOCK_GROUP_META, STOCK_GROUP_ORDER, stockGroupKey, stockGroupRank, type StockGroupKey } from '@/lib/lifecycle'
import { StockGroupTag } from '@/components/common/StockGroupTag'

// ─── Group helpers ────────────────────────────────────────────────────────────
/**
 * 分组 = 生命周期（规则和颜色在 lib/lifecycle，跟强势股池页同一份）。
 *
 * 2026-12-08 换掉 涨停 / 震荡 / 走弱 / 破位 / 跌停龙头 —— 那五组按 `Stock.phase`
 * （收盘价在哪条均线下面的单日快照）+ 今天涨跌停分，说不出结构走到哪一步。
 */
const EMPTY_LIFE = new Map<string, string>()

/**
 * 默认顺序（没点列头时）：生命周期推进顺序 → 连续连板 → 今日涨幅；点了分布标签的那组置顶。
 * **不再拿龙头分排**（自造的黑箱分数），所以 ★ 也跟着这个顺序走。
 */
export function sortByLifecycle(stocks: Stock[], life: Map<string, string>,
                                pinned: StockGroupKey | null = null): Stock[] {
  const g = new Map(stocks.map((s) => [s.id, stockGroupKey(s, life)]))
  return [...stocks].sort((a, b) => {
    const ga = g.get(a.id)!, gb = g.get(b.id)!
    if (pinned) {
      if (ga === pinned && gb !== pinned) return -1
      if (gb === pinned && ga !== pinned) return  1
    }
    const rankDiff = stockGroupRank(ga) - stockGroupRank(gb)
    if (rankDiff !== 0) return rankDiff
    const boardDiff = (b.today_board_count ?? 0) - (a.today_board_count ?? 0)
    if (boardDiff !== 0) return boardDiff
    return (b.today_pct_change ?? -999) - (a.today_pct_change ?? -999)
  })
}

export function getSectorAvgPct(stocks: Stock[]): number {
  const vals = stocks
    .map((s) => s.today_pct_change)
    .filter((v): v is number => v != null)
  if (!vals.length) return 0
  return vals.reduce((a, b) => a + b, 0) / vals.length
}

// ─── 成员表列排序 ───────────────────────────────────────────────────────────

export type StockSortKey =
  | 'today_board_count' | 'limit_up_days_10d' | 'limit_up_days_20d' | 'limit_up_days_60d'
  | 'board_count_60d' | 'pct_change_10d' | 'pct_change_20d' | 'pct_change_60d'
  | 'leader_score' | 'risk_score' | 'today_pct_change'

export function SortTh({ label, col, sortKey, sortDir, onSort, className }: {
  label: string
  col: StockSortKey
  sortKey: StockSortKey | null
  sortDir: 'asc' | 'desc'
  onSort: (k: StockSortKey) => void
  className?: string
}) {
  const active = sortKey === col
  return (
    <th className={cn('px-2 py-1.5 font-medium whitespace-nowrap text-right select-none', className)}>
      <button
        onClick={(e) => { e.stopPropagation(); onSort(col) }}
        className={cn(
          'inline-flex items-center gap-0.5 ml-auto transition-colors hover:text-text-primary',
          active ? 'text-accent' : 'text-text-secondary/70',
        )}
      >
        {label}
        {active && (sortDir === 'desc' ? <ChevronDown className="w-3 h-3" /> : <ChevronUp className="w-3 h-3" />)}
      </button>
    </th>
  )
}

// ─── SectorGroup ──────────────────────────────────────────────────────────────

export interface SectorGroup {
  name: string
  stocks: Stock[]
}

export function buildSectorGroups(stocks: Stock[]): SectorGroup[] {
  const map = new Map<string, Stock[]>()
  for (const stock of stocks) {
    for (const sector of stock.sectors ?? []) {
      if (!map.has(sector)) map.set(sector, [])
      map.get(sector)!.push(stock)
    }
  }
  const groups: SectorGroup[] = []
  for (const [name, s] of map) {
    // 成员顺序交给 SectorSection（要用生命周期，这里拿不到）
    groups.push({ name, stocks: s })
  }
  groups.sort((a, b) =>
    b.stocks.length !== a.stocks.length
      ? b.stocks.length - a.stocks.length
      : getSectorAvgPct(b.stocks) - getSectorAvgPct(a.stocks),
  )
  return groups
}

// ─── SectorSection component ──────────────────────────────────────────────────

export function SectorSection({
  group,
  collapsed,
  onToggle,
  onClickStock,
}: {
  group: SectorGroup
  collapsed: boolean
  onToggle: () => void
  onClickStock: (code: string) => void
}) {
  const { name, stocks } = group
  const [pinnedGroup, setPinnedGroup] = useState<StockGroupKey | null>(null)
  const [sortKey, setSortKey] = useState<StockSortKey | null>(null)
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc')
  const { byName: sectorTagsByName } = useSectorTags()
  const tagData = sectorTagsByName.get(name)
  // 全市场龙头标签基准（与活跃股池「总龙头」一致），用于行内展示个股龙头标签
  const leaderMaxes = useLeaderUniverseMaxes()
  const regStatus = useRegulatoryStatus()  // code → 监管状态（警示徽章）
  const severeTargets = useSevereTargets()  // code → 还需涨幅%触发严重异动
  // code → 生命周期状态；null = 还没取到（分组列先显示 …，别当成「不在高标池」）
  const lifeLoaded = useLifecycleStates()
  const life = lifeLoaded ?? EMPTY_LIFE
  const groupOf = useMemo(() => new Map(stocks.map((s) => [s.id, stockGroupKey(s, life)])), [stocks, life])

  // 默认（未点列头）：按生命周期顺序排（见 sortByLifecycle）；点列头：按该列数值排序
  const sortedStocks = useMemo(() => {
    if (sortKey) {
      return [...stocks].sort((a, b) => {
        const av = (a[sortKey] as number | null | undefined) ?? -Infinity
        const bv = (b[sortKey] as number | null | undefined) ?? -Infinity
        return sortDir === 'desc' ? bv - av : av - bv
      })
    }
    return sortByLifecycle(stocks, life, pinnedGroup)
  }, [stocks, life, pinnedGroup, sortKey, sortDir])

  // ★ 始终取默认序首位（不随列排序、置顶改变归属）
  const leader = useMemo(() => sortByLifecycle(stocks, life)[0], [stocks, life])

  const handleSort = (k: StockSortKey) => {
    if (sortKey === k) setSortDir((d) => (d === 'desc' ? 'asc' : 'desc'))
    else { setSortKey(k); setSortDir('desc') }
  }

  const groupCounts = stocks.reduce(
    (acc, s) => { const k = groupOf.get(s.id)!; acc[k] = (acc[k] ?? 0) + 1; return acc },
    {} as Partial<Record<StockGroupKey, number>>,
  )
  // 强调色 = 人数最多那组的颜色；同样多取顺序靠前的
  const dominantGroup = STOCK_GROUP_ORDER.reduce<StockGroupKey | null>(
    (best, k) => ((groupCounts[k] ?? 0) > (best ? groupCounts[best] ?? 0 : 0) ? k : best), null)
  const accentColor = lifeLoaded && dominantGroup ? STOCK_GROUP_META[dominantGroup].color : '#8B95A5'

  const upCount   = stocks.filter((s) => (s.today_pct_change ?? 0) > 0).length
  const downCount = stocks.filter((s) => (s.today_pct_change ?? 0) < 0).length
  const avgPct    = getSectorAvgPct(stocks)

  const handleTagClick = useCallback((e: React.MouseEvent, key: StockGroupKey) => {
    e.stopPropagation()
    setPinnedGroup((prev) => (prev === key ? null : key))
  }, [])

  return (
    <div className="card overflow-hidden p-0" style={{ borderColor: `${accentColor}20` }}>
      {/* Sector header */}
      <button
        className="w-full flex items-center gap-3 px-4 py-2.5 hover:bg-bg-elevated transition-colors text-left"
        onClick={onToggle}
      >
        <div className="w-1 h-5 rounded-full shrink-0" style={{ backgroundColor: accentColor }} />
        <span className="font-semibold text-sm text-text-primary">{name}</span>
        <span
          className="text-xs font-mono px-1.5 py-0.5 rounded"
          style={{ color: accentColor, backgroundColor: `${accentColor}18` }}
        >
          {stocks.length} 只
        </span>
        {tagData && (
          <div className="flex flex-wrap gap-1">
            <SectorRankTags tagData={tagData} />
          </div>
        )}
        {leader && (
          <span className="flex items-center gap-1 text-xs text-text-muted ml-1">
            <Star className="w-3 h-3 text-dragon fill-dragon shrink-0" />
            <span className="text-dragon font-medium">{leader.name}</span>
            <span className="text-text-muted/85 font-mono">{leader.code}</span>
          </span>
        )}
        <div className="ml-auto flex items-center gap-3">
          {/* 板块级指标：今日/10/20/60日涨幅 + 强势股数 + 连板高度 */}
          {tagData && (
            <span className="hidden lg:flex items-center gap-2 text-xs font-mono">
              {([['今', tagData.pct_today], ['10日', tagData.pct_10d], ['20日', tagData.pct_20d], ['60日', tagData.pct_60d]] as const).map(([lab, v]) => (
                <span key={lab} className="text-text-muted/70">
                  {lab}
                  <span className={cn('ml-0.5', v > 0 ? 'text-up' : v < 0 ? 'text-down' : 'text-text-muted')}>
                    {v > 0 ? '+' : ''}{v.toFixed(1)}%
                  </span>
                </span>
              ))}
              <span className="text-text-secondary">强股 <span className="text-text-primary">{tagData.strong_stock_count}</span></span>
              <span className="text-text-secondary">连板 <span className="text-text-primary">{tagData.board_height}</span></span>
            </span>
          )}
          {/* 生命周期分布（点一下把这组置顶）。生命周期没取到时不出，免得全算成「不在高标池」 */}
          <span className="flex items-center gap-1.5 text-xs font-mono">
            {lifeLoaded && STOCK_GROUP_ORDER.map((key) => {
              const cnt = groupCounts[key] ?? 0
              if (!cnt) return null
              const { label, color } = STOCK_GROUP_META[key]
              const active = pinnedGroup === key
              return (
                <button
                  key={key}
                  title={active ? '再点一下取消置顶' : `把「${label}」置顶`}
                  onClick={(e) => handleTagClick(e, key)}
                  className="px-1.5 py-px rounded font-medium whitespace-nowrap transition-all"
                  style={{
                    color,
                    backgroundColor: active ? `${color}30` : `${color}18`,
                    border: `1px solid ${active ? color : `${color}30`}`,
                    boxShadow: active ? `0 0 0 1px ${color}40` : undefined,
                  }}
                >
                  {label} {cnt}
                </button>
              )
            })}
          </span>
          {/* 赚钱效应 = 成员股今日涨幅均值（区别于板块自身今日涨幅） */}
          <span className="flex items-center gap-1">
            <span className="text-text-muted/70 text-xs">赚钱效应</span>
            <span className={cn(
              'text-xs font-mono font-semibold px-1.5 py-px rounded',
              avgPct > 0 ? 'text-up bg-up/10' : avgPct < 0 ? 'text-down bg-down/10' : 'text-text-muted',
            )}>
              {avgPct > 0 ? '+' : ''}{avgPct.toFixed(2)}%
            </span>
          </span>
          {/* up/down */}
          <span className="flex items-center gap-1 text-xs font-mono">
            <span className="text-up">{upCount}涨</span>
            <span className="text-text-muted/70">/</span>
            <span className="text-down">{downCount}跌</span>
          </span>
          {collapsed
            ? <ChevronDown className="w-3.5 h-3.5 text-text-muted shrink-0" />
            : <ChevronUp   className="w-3.5 h-3.5 text-text-muted shrink-0" />
          }
        </div>
      </button>

      {/* Stock rows */}
      {!collapsed && (
        <div className="border-t border-bg-border/30">
          <table className="w-full text-xs">
            <thead>
              <tr className="border-b border-bg-border/20 bg-bg-elevated/40">
                <th className="text-left  px-4 py-1.5 text-text-secondary/70 font-medium w-8">#</th>
                <th className="text-left  px-2 py-1.5 text-text-secondary/70 font-medium w-28">股票</th>
                <th className="text-left  px-2 py-1.5 text-text-secondary/70 font-medium w-20"
                    title="高标池的票写今天的生命周期状态；不在高标池的写今天涨停 / 跌停，都不是写「不在高标池」">分组</th>
                <SortTh label="连续连板" col="today_board_count" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
                <SortTh label="10日涨停" col="limit_up_days_10d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
                <SortTh label="20日涨停" col="limit_up_days_20d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
                <SortTh label="60日涨停" col="limit_up_days_60d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
                <SortTh label="60日高板" col="board_count_60d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
                <SortTh label="10日涨幅" col="pct_change_10d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
                <SortTh label="20日涨幅" col="pct_change_20d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
                <SortTh label="60日涨幅" col="pct_change_60d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
                <SortTh label="龙头分" col="leader_score" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} className="w-14" />
                <SortTh label="风险分" col="risk_score" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} className="w-14" />
                <SortTh label="今日涨幅" col="today_pct_change" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
              </tr>
            </thead>
            <tbody>
              {sortedStocks.map((stock, idx) => {
                const grp = groupOf.get(stock.id)!
                const isLeader = stock.id === leader?.id
                return (
                  <tr
                    key={stock.id}
                    className="border-b border-bg-border/15 last:border-0 cursor-pointer hover:bg-bg-elevated transition-colors"
                    onClick={() => onClickStock(stock.code)}
                  >
                    <td className="px-4 py-2">
                      {isLeader
                        ? <Star className="w-3 h-3 text-dragon fill-dragon" />
                        : <span className="text-text-muted/80 font-mono">{idx + 1}</span>
                      }
                    </td>
                    <td className="px-2 py-2">
                      <div className={cn('font-medium flex items-center gap-1 whitespace-nowrap', isLeader ? 'text-text-primary' : 'text-text-secondary')}>
                        <span>{stock.name}</span>
                        {regStatus.get(stock.code) && <RegulatoryTag status={regStatus.get(stock.code)!} />}
                      </div>
                      <div className="font-mono text-accent/90">{stock.code}</div>
                      {(() => {
                        const lts = getLeaderTags(stock, leaderMaxes)
                        const yLu = stock.yesterday_is_limit_up, yLd = stock.yesterday_is_limit_down
                        const oneWordUp = !!stock.today_is_one_word_limit_up
                        const oneWordDown = !!stock.today_is_one_word_limit_down
                        const sev = severeTargets.get(stock.code)
                        const room = stock.severe_up_room
                        return (lts.length > 0 || yLu || yLd || oneWordUp || oneWordDown || sev || room != null) ? (
                          <div className="flex flex-wrap gap-0.5 mt-0.5">
                            <SevereTargetTag target={sev?.target_rate} approach={sev?.approach} room={room} />
                            {oneWordUp && <OneWordBoardTag dir="up" />}
                            {oneWordDown && <OneWordBoardTag dir="down" />}
                            {yLu && <YesterdayLimitTag dir="up" />}
                            {yLd && <YesterdayLimitTag dir="down" />}
                            {lts.map((t) => <LeaderTag key={t} label={t} />)}
                          </div>
                        ) : null
                      })()}
                    </td>
                    <td className="px-2 py-2">
                      {lifeLoaded ? <StockGroupTag group={grp} /> : <span className="text-text-muted/70">…</span>}
                    </td>
                    {/* 连续连板 */}
                    <td className="px-2 py-2 font-mono text-right">
                      {(() => {
                        const cnt = stock.today_board_count ?? 0
                        if (!cnt) return <span className="text-text-muted/70">—</span>
                        return <span className={cn('font-bold', cnt >= 3 ? 'text-dragon' : 'text-up')}>{cnt}板</span>
                      })()}
                    </td>
                    {/* 10日涨停 */}
                    <td className="px-2 py-2 font-mono text-right">
                      <span className={cn(
                        stock.limit_up_days_10d >= 3 ? 'text-dragon font-bold' :
                        stock.limit_up_days_10d >= 2 ? 'text-up' : 'text-text-secondary',
                      )}>{stock.limit_up_days_10d || '—'}</span>
                    </td>
                    {/* 20日涨停 */}
                    <td className="px-2 py-2 font-mono text-right">
                      <span className={cn(
                        stock.limit_up_days_20d >= 5 ? 'text-dragon font-bold' :
                        stock.limit_up_days_20d >= 3 ? 'text-up' : 'text-text-secondary',
                      )}>{stock.limit_up_days_20d || '—'}</span>
                    </td>
                    {/* 60日涨停 */}
                    <td className="px-2 py-2 font-mono text-right">
                      {stock.limit_up_days_60d > 0 ? (
                        <span className={cn(
                          stock.limit_up_days_60d >= 5 ? 'text-dragon font-bold' :
                          stock.limit_up_days_60d >= 3 ? 'text-up' : 'text-text-secondary',
                        )}>{stock.limit_up_days_60d}</span>
                      ) : <span className="text-text-muted/70">—</span>}
                    </td>
                    {/* 60日高板 */}
                    <td className="px-2 py-2 font-mono text-right">
                      <span className={cn(stock.board_count_60d >= 5 ? 'text-dragon font-bold' : 'text-text-secondary')}>
                        {stock.board_count_60d || '—'}
                      </span>
                    </td>
                    {/* 10日涨幅 */}
                    <td className="px-2 py-2 font-mono text-right">
                      {stock.pct_change_10d != null ? (
                        <span className={cn('font-medium', stock.pct_change_10d > 0 ? 'text-up' : stock.pct_change_10d < 0 ? 'text-down' : 'text-text-muted')}>
                          {stock.pct_change_10d > 0 ? '+' : ''}{stock.pct_change_10d.toFixed(1)}%
                        </span>
                      ) : <span className="text-text-muted">—</span>}
                    </td>
                    {/* 20日涨幅 */}
                    <td className="px-2 py-2 font-mono text-right">
                      {stock.pct_change_20d != null ? (
                        <span className={cn('font-medium', stock.pct_change_20d > 0 ? 'text-up' : stock.pct_change_20d < 0 ? 'text-down' : 'text-text-muted')}>
                          {stock.pct_change_20d > 0 ? '+' : ''}{stock.pct_change_20d.toFixed(1)}%
                        </span>
                      ) : <span className="text-text-muted">—</span>}
                    </td>
                    {/* 60日涨幅 */}
                    <td className="px-2 py-2 font-mono text-right">
                      {stock.pct_change_60d != null ? (
                        <span className={cn('font-medium', stock.pct_change_60d > 0 ? 'text-up' : stock.pct_change_60d < 0 ? 'text-down' : 'text-text-muted')}>
                          {stock.pct_change_60d > 0 ? '+' : ''}{stock.pct_change_60d.toFixed(1)}%
                        </span>
                      ) : <span className="text-text-muted">—</span>}
                    </td>
                    {/* 龙头分 */}
                    <td className="px-2 py-2 font-mono text-right">
                      <span className={cn(isLeader ? 'text-accent font-semibold' : 'text-text-secondary')}>
                        {stock.leader_score.toFixed(0)}
                      </span>
                    </td>
                    {/* 风险分 */}
                    <td className="px-2 py-2 font-mono text-right">
                      <span className={cn(stock.risk_score >= 50 ? 'text-down' : 'text-text-secondary')}>
                        {stock.risk_score.toFixed(0)}
                      </span>
                    </td>
                    {/* 今日涨幅 */}
                    <td className="px-2 py-2 font-mono text-right">
                      {stock.today_pct_change != null ? (
                        <span className={cn('font-bold', stock.today_pct_change > 0 ? 'text-up' : stock.today_pct_change < 0 ? 'text-down' : 'text-text-muted')}>
                          {stock.today_pct_change > 0 ? '+' : ''}{stock.today_pct_change.toFixed(2)}%
                        </span>
                      ) : <span className="text-text-muted">—</span>}
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}
