import { useMemo, useState } from 'react'
import { Badge } from '@/components/ui/badge'
import { SectorTag, SectorRankTags, OverflowBadge } from '@/components/common/SectorTags'
import type { SectorTagData } from '@/hooks/useSectorTags'
import { cn } from '@/utils/cn'
import { Sparkles, TrendingUp, TrendingDown, Minus, ChevronDown, ChevronUp, Star } from 'lucide-react'
import type { PopularitySectorGroup, PopularityStock, RankedStockMetrics, TurnoverSectorGroup, TurnoverStock } from '@/types'

type RankedSectorGroup = TurnoverSectorGroup | PopularitySectorGroup
type RankedStock = TurnoverStock | PopularityStock
export type TurnoverSortKey = 'effect' | 'sector_pct' | 'amount' | 'count'
export type PopularitySortKey = TurnoverSortKey | 'popularity'
type SortOption<K> = { key: K; label: string; title: string }
export const TURNOVER_SORTS: SortOption<TurnoverSortKey>[] = [
  { key: 'effect',     label: '效应', title: '按赚钱效应（成员均涨幅）排序' },
  { key: 'sector_pct', label: '涨幅', title: '按板块涨幅（板块指数今日涨幅）排序' },
  { key: 'amount',     label: '成交额', title: '按成交额排序' },
  { key: 'count',      label: '只数', title: '按板块只数排序' },
]
export const POPULARITY_SORTS: SortOption<PopularitySortKey>[] = [
  { key: 'popularity', label: '人气', title: '按板块上榜股的人气权重之和排序' },
  ...TURNOVER_SORTS,
]

export function sortTurnoverGroups<T extends RankedSectorGroup>(
  list: T[], key: PopularitySortKey, sectorPctByName?: ReadonlyMap<string, number>,
): T[] {
  const value = (group: T) => {
    switch (key) {
      case 'sector_pct':
        return 'sector_pct' in group ? group.sector_pct : sectorPctByName?.get(group.name) ?? group.avg_pct_change
      case 'amount': return group.total_amount
      case 'count': return group.count
      case 'popularity': return 'popularity' in group ? group.popularity : null
      default: return group.avg_pct_change
    }
  }
  return [...list].sort((a, b) => {
    const unclassified = Number('code' in a && a.code === 'unclassified') - Number('code' in b && b.code === 'unclassified')
    return unclassified || (value(b) ?? -Infinity) - (value(a) ?? -Infinity) || 0
  })
}

export function TurnoverSortControl<K extends PopularitySortKey = TurnoverSortKey>({
  value, onChange, options,
}: { value: K; onChange: (key: K) => void; options: readonly SortOption<K>[] }) {
  return (
    <div className="flex items-center gap-0.5">
      {options.map((o) => (
        <button
          key={o.key}
          title={o.title}
          aria-pressed={value === o.key}
          onClick={() => onChange(o.key)}
          className={cn(
            'px-1.5 py-0.5 rounded text-xs transition-colors',
            value === o.key ? 'bg-accent/15 text-accent font-medium' : 'text-text-muted hover:text-text-secondary',
          )}
        >
          {o.label}
        </button>
      ))}
    </div>
  )
}
export const yi = (v: number | null) => v == null ? '—' : `${(v / 1e8).toFixed(1)}亿`
export const pctColor = (v: number | null) => v == null ? 'text-text-muted' : v > 0 ? 'text-up' : v < 0 ? 'text-down' : 'text-text-secondary'
export const pctSign = (v: number | null) => v == null ? '—' : v >= 0 ? `+${v.toFixed(2)}%` : `${v.toFixed(2)}%`

const BIAS_LABEL: Record<TurnoverSectorGroup['bias'], string> = {
  bullish: '看多',
  bearish: '看空',
  mixed: '分歧',
}
const BIAS_ICON: Record<TurnoverSectorGroup['bias'], typeof TrendingUp> = {
  bullish: TrendingUp,
  bearish: TrendingDown,
  mixed: Minus,
}
const BIAS_COLOR: Record<TurnoverSectorGroup['bias'], string> = {
  bullish: 'text-up bg-up-dim',
  bearish: 'text-down bg-down-dim',
  mixed: 'text-text-muted bg-bg-elevated',
}
// 展开面板强调色（同 SectorSection 的 GROUP_META 配色惯例：红=看多/涨，绿=看空/跌）
const BIAS_ACCENT: Record<TurnoverSectorGroup['bias'], string> = {
  bullish: '#FF4560',
  bearish: '#26C281',
  mixed: '#94A3B8',
}

/** 涨（红）、平（灰）、跌（绿）的分布条。 */
export function UpDownBar({ up, flat, down }: { up: number; flat: number; down: number }) {
  const total = up + flat + down
  if (total === 0) return <div className="h-2 rounded-full bg-bg-elevated w-full" />
  return (
    <div className="flex h-2 rounded-full overflow-hidden w-full gap-px">
      {up > 0 && <div className="bg-up rounded-l-full" style={{ width: `${(up / total) * 100}%` }} />}
      {flat > 0 && <div className="bg-text-secondary/50" style={{ width: `${(flat / total) * 100}%` }} />}
      {down > 0 && <div className="bg-down rounded-r-full" style={{ width: `${(down / total) * 100}%` }} />}
    </div>
  )
}

/** 板块行：展示逻辑同强势股概览 SectorEffectCard/SectorRow（板块名/涨跌分布条/涨幅/只数/效应，点击展开成员），
 *  额外插入成交额（本页核心指标）与看多/看空/分歧信号标签。 */
export function SectorRow({
  group, sectorPctToday, active, onClick,
}: {
  group: RankedSectorGroup
  sectorPctToday?: number
  active?: boolean
  onClick?: () => void
}) {
  const BiasIcon = BIAS_ICON[group.bias]
  const hasEffect = group.avg_pct_change != null
  const sample = 'valid_count' in group ? group.valid_count : null
  const weakSample = sample != null && (sample < 3 || sample < 0.8 * group.count)
  const indexPct = 'sector_pct' in group ? group.sector_pct : sectorPctToday ?? group.avg_pct_change
  const popularityTitle = 'popularity' in group
    ? `板块人气 ${group.popularity_rank == null ? '不排名' : '第 ' + group.popularity_rank} · ${group.popularity} 分 · 上榜 ${group.count} 只 · Top50 ${group.top50_count} 只 · 涨幅样本 ${group.valid_count}/${group.count}${group.is_watched ? ' · 归档时已关注' : ''}`
    : undefined
  return (
    <button
      onClick={onClick}
      aria-expanded={Boolean(active)}
      className={cn(
        'w-full flex items-center gap-3 px-2 py-1.5 rounded transition-colors text-left',
        active ? 'bg-accent/10 ring-1 ring-accent/30' : 'hover:bg-bg-elevated',
      )}
    >
      <div className={cn('shrink-0 flex items-center gap-1', 'popularity' in group ? 'w-44' : 'w-28')} title={popularityTitle}>
        {'popularity_rank' in group && group.popularity_rank != null && (
          <span className="text-[10px] text-text-muted">#{group.popularity_rank}</span>
        )}
        <SectorTag name={group.name} />
        {'migration' in group && group.migration?.rank_change != null && group.migration.rank_change !== 0 && (
          <span className={cn('text-[10px]', pctColor(group.migration.rank_change))}>
            {group.migration.rank_change > 0 ? '↑' : '↓'}{Math.abs(group.migration.rank_change)}
          </span>
        )}
        {group.new_count > 0 && (
          <Badge variant="accent" className="gap-0.5 shrink-0">
            <Sparkles className="w-2.5 h-2.5" />{group.new_count}
          </Badge>
        )}
      </div>
      <div className={cn('flex items-center gap-1 text-xs font-medium px-1.5 py-0.5 rounded shrink-0', BIAS_COLOR[group.bias])}>
        <BiasIcon className="w-3 h-3" /> {!hasEffect ? '无行情' : weakSample ? `样本 ${sample}/${group.count}` : BIAS_LABEL[group.bias]}
      </div>
      <div className="flex-1 min-w-[60px]">
        <UpDownBar up={group.up_count} flat={group.flat_count} down={group.down_count} />
      </div>
      <span className="text-sm font-mono font-medium w-20 text-right shrink-0 whitespace-nowrap text-text-primary">
        {yi(group.total_amount)}
      </span>
      <span className={cn('text-sm font-mono font-medium w-16 text-right shrink-0', pctColor(indexPct))} title={indexPct == null ? '板块指数涨幅未知' : undefined}>
        {indexPct == null ? '未知' : pctSign(indexPct)}
      </span>
      <span className="text-xs text-text-muted w-20 text-center shrink-0 font-mono">
        {hasEffect ? (
          <>
            <span className="text-up">{group.up_count}</span>
            <span className="text-text-muted/60 mx-0.5">/</span>
            <span className="text-text-muted">{group.flat_count}</span>
            <span className="text-text-muted/60 mx-0.5">/</span>
            <span className="text-down">{group.down_count}</span>
          </>
        ) : '—'}
      </span>
      <span className={cn('text-sm font-mono font-medium w-16 text-right shrink-0', pctColor(group.avg_pct_change))}>
        {pctSign(group.avg_pct_change)}
      </span>
      {active
        ? <ChevronUp className="w-3.5 h-3.5 text-accent shrink-0" />
        : <ChevronDown className="w-3.5 h-3.5 text-text-muted/40 shrink-0" />
      }
    </button>
  )
}

/** 强势股字段（连板/涨停/涨幅/龙头分/风险分）不是所有成交额上榜股都有——只有曾进入
 *  强势股池/涨跌停名单的股票才在 Stock 表里留有记录，纯大盘股常年没有。缺失时显示 —，
 *  不臆测。 */
function numOrDash(v: number | null | undefined, suffix = '') {
  return v != null ? `${v}${suffix}` : <span className="text-text-muted/50">—</span>
}
function pctOrDash(v: number | null | undefined) {
  if (v == null) return <span className="text-text-muted/50">—</span>
  return <span className={cn(v > 0 ? 'text-up' : v < 0 ? 'text-down' : 'text-text-muted')}>{pctSign(v)}</span>
}

// ─── 成员表列排序（同强势股概览 SectorSection 的 SortTh 交互）─────────────────
type TurnoverStockSortKey =
  | 'today_board_count' | 'limit_up_days_10d' | 'limit_up_days_20d'
  | 'pct_change_10d' | 'pct_change_20d' | 'pct_change_60d'
  | 'leader_score' | 'risk_score' | 'amount' | 'pct_change' | 'turnover_rate'
  | 'rank' | 'rank_change' | 'appearances_5d'

function sortValueFor(s: RankedStock, full: RankedStockMetrics | undefined, key: TurnoverStockSortKey): number | null {
  switch (key) {
    case 'rank': return s.rank
    case 'rank_change': return 'rank_change' in s ? s.rank_change : null
    case 'appearances_5d': return 'appearances_5d' in s ? s.appearances_5d : null
    case 'amount': return s.amount
    case 'pct_change': return s.pct_change
    case 'turnover_rate': return s.turnover_rate ?? null
    case 'today_board_count': return full?.today_board_count ?? null
    case 'limit_up_days_10d': return full?.limit_up_days_10d ?? null
    case 'limit_up_days_20d': return full?.limit_up_days_20d ?? null
    case 'pct_change_10d': return full?.pct_change_10d ?? null
    case 'pct_change_20d': return full?.pct_change_20d ?? null
    case 'pct_change_60d': return full?.pct_change_60d ?? null
    case 'leader_score': return full?.leader_score ?? null
    case 'risk_score': return full?.risk_score ?? null
  }
}

function SortTh({ label, col, sortKey, sortDir, onSort, className }: {
  label: string
  col: TurnoverStockSortKey
  sortKey: TurnoverStockSortKey | null
  sortDir: 'asc' | 'desc'
  onSort: (k: TurnoverStockSortKey) => void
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

const MAX_VISIBLE_SECTORS = 4

/** 成员股明细表：连板/涨停/涨幅/龙头分/风险分（合并 Stock 强势股字段，缺失显示 —）+
 *  成交额/今日涨幅/换手率（TurnoverStock 自身字段，全量覆盖），列头可点击排序。
 *  「成交额明细」（全量60只，跨板块）与板块详情面板（单板块成员）共用同一张表，
 *  仅用 showSector 控制是否多展示一列板块归属——同强势股概览/活跃股池，展示该股票
 *  全部所属板块（Stock.sectors），而非成交额概览自己的单一板块归属字段。 */
export function StockDetailTable({
  stocks, stockByCode, showSector, showPopularity, onClickStock, coreLabels, coreStrength, pctLabel = '今日涨幅',
}: {
  stocks: RankedStock[]
  stockByCode: ReadonlyMap<string, RankedStockMetrics>
  showSector?: boolean
  showPopularity?: boolean
  onClickStock: (code: string) => void
  coreLabels?: Record<string, string[]>
  coreStrength?: Record<string, Partial<Record<5 | 10, number>>>
  pctLabel?: string
}) {
  const [sortKey, setSortKey] = useState<TurnoverStockSortKey | null>(showPopularity ? 'rank' : null)
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>(showPopularity ? 'asc' : 'desc')
  const handleSort = (k: TurnoverStockSortKey) => {
    if (sortKey === k) setSortDir((d) => (d === 'desc' ? 'asc' : 'desc'))
    else { setSortKey(k); setSortDir(k === 'rank' ? 'asc' : 'desc') }
  }
  const sortedStocks = useMemo(() => {
    if (!sortKey) return stocks
    return [...stocks].sort((a, b) => {
      const av = sortValueFor(a, stockByCode.get(a.code), sortKey)
      const bv = sortValueFor(b, stockByCode.get(b.code), sortKey)
      if (av == null || bv == null) return Number(av == null) - Number(bv == null)
      return sortDir === 'desc' ? bv - av : av - bv
    })
  }, [stocks, sortKey, sortDir, stockByCode])

  return (
    <div className="overflow-x-auto">
      <table className="w-full text-xs">
        <thead>
          <tr className="border-b border-bg-border/20 bg-bg-elevated sticky top-0 z-10">
            {showPopularity ? (
              <SortTh label="人气排名" col="rank" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} className="px-3" />
            ) : <th className="text-left px-3 py-1.5 text-text-secondary/70 font-medium">#</th>}
            <th className="text-left  px-2 py-1.5 text-text-secondary/70 font-medium">股票</th>
            {showSector && <th className="text-left px-2 py-1.5 text-text-secondary/70 font-medium">板块</th>}
            {showPopularity && <>
              <SortTh label="排名变化" col="rank_change" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
              <SortTh label="近5日上榜" col="appearances_5d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
            </>}
            <SortTh label="连续连板" col="today_board_count" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
            <SortTh label="10日涨停" col="limit_up_days_10d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
            <SortTh label="20日涨停" col="limit_up_days_20d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
            <SortTh label="10日涨幅" col="pct_change_10d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
            <SortTh label="20日涨幅" col="pct_change_20d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
            <SortTh label="60日涨幅" col="pct_change_60d" sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
            <SortTh label="龙头分"   col="leader_score"    sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
            <SortTh label="风险分"   col="risk_score"      sortKey={sortKey} sortDir={sortDir} onSort={handleSort} />
            <SortTh label="成交额"   col="amount"          sortKey={sortKey} sortDir={sortDir} onSort={handleSort} className="px-2" />
            <SortTh label={pctLabel} col="pct_change"      sortKey={sortKey} sortDir={sortDir} onSort={handleSort} className="px-3" />
            <SortTh label="换手率"   col="turnover_rate"   sortKey={sortKey} sortDir={sortDir} onSort={handleSort} className="px-3" />
          </tr>
        </thead>
        <tbody>
          {sortedStocks.map((s) => {
            const full = stockByCode.get(s.code)
            const rankChange = 'rank_change' in s ? s.rank_change : null
            const appearances = 'appearances_5d' in s ? s.appearances_5d : null
            const metricTitle = (key: string) => 'metric_sources' in s && s.metric_sources?.[key] === 'core_recall'
              ? '东财核心召回 · 复用同日结果；区间涨幅为复合口径' : undefined
            return (
              <tr
                key={s.code}
                onClick={() => onClickStock(s.code)}
                className="border-b border-bg-border/15 last:border-0 cursor-pointer hover:bg-bg-elevated transition-colors"
              >
                <td className={cn('px-3 py-2 text-text-muted font-mono', showPopularity && 'text-right')}>{s.rank}</td>
                <td className="px-2 py-2 whitespace-nowrap">
                  <div className="flex items-center gap-1.5">
                    <div>
                      <div className="font-mono text-accent">{s.code}</div>
                      <div className="text-text-primary font-medium">{s.name}</div>
                    </div>
                    {s.is_new && (
                      <Badge variant="accent" className="gap-0.5">
                        <Sparkles className="w-2.5 h-2.5" /> {showPopularity ? '新进' : 'NEW'}
                      </Badge>
                    )}
                    {coreLabels?.[s.code]?.map(label => <Badge key={label} variant="accent">{label}</Badge>)}
                    {coreStrength?.[s.code] && <span className="text-[10px] text-text-muted" title="个股与板块同窗日收益复合后相减">
                      {([5, 10] as const).filter(n => coreStrength[s.code][n] != null)
                        .map(n => `${n}日相对板块 ${coreStrength[s.code][n]}pp`).join(' · ')}
                    </span>}
                  </div>
                </td>
                {showSector && (
                  <td className="px-2 py-2 max-w-[220px]">
                    {full?.sectors?.length ? (
                      <div className="flex flex-wrap gap-1">
                        {full.sectors.slice(0, MAX_VISIBLE_SECTORS).map((name) => <SectorTag key={name} name={name} />)}
                        {full.sectors.length > MAX_VISIBLE_SECTORS && (
                          <OverflowBadge count={full.sectors.length - MAX_VISIBLE_SECTORS} hidden={full.sectors.slice(MAX_VISIBLE_SECTORS)} />
                        )}
                      </div>
                    ) : s.sector_name ? (
                      <SectorTag name={s.sector_name} />
                    ) : (
                      <span className="text-text-muted">未分类</span>
                    )}
                  </td>
                )}
                {showPopularity && <>
                  <td className={cn('px-2 py-2 font-mono text-right', pctColor(rankChange))} title="较上一交易日的排名变化">
                    {rankChange == null ? '—' : rankChange > 0 ? `↑${rankChange}` : rankChange < 0 ? `↓${-rankChange}` : '0'}
                  </td>
                  <td className="px-2 py-2 font-mono text-right">{numOrDash(appearances, ' 次')}</td>
                </>}
                <td className="px-2 py-2 font-mono text-right">
                  {full?.today_board_count ? (
                    <span className={cn('font-bold', full.today_board_count >= 3 ? 'text-dragon' : 'text-up')}>{full.today_board_count}板</span>
                  ) : <span className="text-text-muted/50">—</span>}
                </td>
                <td className="px-2 py-2 font-mono text-right" title={metricTitle('limit_up_days_10d')}>{numOrDash(full?.limit_up_days_10d)}</td>
                <td className="px-2 py-2 font-mono text-right" title={metricTitle('limit_up_days_20d')}>{numOrDash(full?.limit_up_days_20d)}</td>
                <td className="px-2 py-2 font-mono text-right" title={metricTitle('pct_change_10d')}>{pctOrDash(full?.pct_change_10d)}</td>
                <td className="px-2 py-2 font-mono text-right" title={metricTitle('pct_change_20d')}>{pctOrDash(full?.pct_change_20d)}</td>
                <td className="px-2 py-2 font-mono text-right" title={metricTitle('pct_change_60d')}>{pctOrDash(full?.pct_change_60d)}</td>
                <td className="px-2 py-2 font-mono text-right">
                  {numOrDash(full?.leader_score == null ? null : Math.round(full.leader_score))}
                </td>
                <td className="px-2 py-2 font-mono text-right">
                  {full?.risk_score != null ? <span className={cn(full.risk_score >= 50 ? 'text-down' : 'text-text-secondary')}>{full.risk_score.toFixed(0)}</span> : <span className="text-text-muted/50">—</span>}
                </td>
                <td className="px-2 py-2 text-right font-mono">{yi(s.amount)}</td>
                <td className="px-3 py-2 text-right font-mono">
                  <span className={cn('font-bold', pctColor(s.pct_change))}>{'suspended' in s && s.suspended ? '停牌' : pctSign(s.pct_change)}</span>
                </td>
                <td className="px-3 py-2 text-right font-mono text-text-secondary">
                  {s.turnover_rate != null ? `${s.turnover_rate.toFixed(2)}%` : '—'}
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

/** 展开的板块成员详情面板：展示逻辑同强势股概览 SectorSection（点击板块后展开的卡片）——
 *  强调色左侧竖条 + 板块名/只数/排行标签 + 龙头（本页取成交额最高股）+ 板块级多周期涨幅/强股/连板速览
 *  （复用 useSectorTags 的板块级数据，跟 SectorSection 头部同一数据源）+ 赚钱效应/涨跌只数 + 成员表
 *  （成员表按代码合并 Stock 强势股字段——连板/涨停/涨幅/龙头分/风险分，仅曾进入强势股池
 *  /涨跌停名单的股票才有，缺失显示 —；列头可点击排序，交互同 SectorSection）。 */
export function SectorDetailPanel({
  group, stocks, tagData, stockByCode, onClose, onClickStock, pctLabel,
}: {
  group: RankedSectorGroup
  stocks: RankedStock[]
  tagData?: SectorTagData
  stockByCode: ReadonlyMap<string, RankedStockMetrics>
  onClose: () => void
  onClickStock: (code: string) => void
  pctLabel?: string
}) {
  const accentColor = BIAS_ACCENT[group.bias]
  const leader = stocks[0]
  const isPopularity = 'sector_pct' in group

  return (
    <div className="card overflow-hidden p-0" style={{ borderColor: `${accentColor}20` }}>
      <button
        className="w-full flex items-center gap-3 px-4 py-2.5 hover:bg-bg-elevated transition-colors text-left"
        onClick={onClose}
      >
        <div className="w-1 h-5 rounded-full shrink-0" style={{ backgroundColor: accentColor }} />
        <span className="font-semibold text-sm text-text-primary">{group.name}</span>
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
          {tagData && (
            <span className="hidden lg:flex items-center gap-2 text-xs font-mono">
              {([['今', isPopularity ? group.sector_pct : tagData.pct_today], ['10日', tagData.pct_10d], ['20日', tagData.pct_20d], ['60日', tagData.pct_60d]] as const).map(([lab, v]) => (
                <span key={lab} className="text-text-muted/70">
                  {lab}
                  <span className={cn('ml-0.5', v === 0 ? 'text-text-muted' : pctColor(v))}>
                    {v == null ? '未知' : `${v > 0 ? '+' : ''}${v.toFixed(1)}%`}
                  </span>
                </span>
              ))}
              <span className="text-text-secondary">强股 <span className="text-text-primary">{tagData.strong_stock_count}</span></span>
              <span className="text-text-secondary">连板 <span className="text-text-primary">{tagData.board_height}</span></span>
            </span>
          )}
          <span className="flex items-center gap-1">
            <span className="text-text-muted/70 text-xs">赚钱效应</span>
            <span className={cn(
              'text-xs font-mono font-semibold px-1.5 py-px rounded',
              pctColor(group.avg_pct_change), (group.avg_pct_change ?? 0) > 0 ? 'bg-up/10' : (group.avg_pct_change ?? 0) < 0 ? 'bg-down/10' : '',
            )}>
              {pctSign(group.avg_pct_change)}
            </span>
          </span>
          <span className="flex items-center gap-1 text-xs font-mono">
            <span className="text-up">{group.up_count}涨</span>
            <span className="text-text-muted/70">/</span>
            <span className="text-down">{group.down_count}跌</span>
          </span>
          <ChevronUp className="w-3.5 h-3.5 text-text-muted shrink-0" />
        </div>
      </button>

      <div className="border-t border-bg-border/30">
        {'trend' in group && group.code !== 'unclassified' && (
          <div className="space-y-1 px-4 py-2 text-xs text-text-muted">
            <p>Top20 {group.top20_count} · Top50 {group.top50_count} · 有效涨幅 {group.valid_count}/{group.count}
              {group.index_code == null && ' · 概念名称未匹配板块代码'}
            </p>
            {group.migration && group.migration.status !== 'unavailable' ? <>
              <p className={group.migration.status === 'partial' ? 'text-warn' : undefined}>
                {group.migration.status === 'partial' ? '部分可比（仅已观测变化）' : '已确认'}
                {group.migration.lifecycle === 'emerging' && ' · 新出现板块'}
                {' · 归类 前日 '}{group.migration.coverage_previous}/200 → 当日 {group.migration.coverage_today}/200
              </p>
              <p>较前日：人气权重 {group.migration.weight_change} · 上榜数变化 {group.migration.count_change}
                {' · 真新进 '}{group.migration.entered} · 真退榜 {group.migration.exited}
                {' · 归属新增 '}{group.migration.membership_added} · 移除 {group.migration.membership_removed}
                {!!group.migration.membership_unknown && ` · 归属未知 ${group.migration.membership_unknown}`}
              </p>
            </> : <p>{group.migration?.reason === 'identity_changed'
              ? '名称或板块代码变动，不作迁移比较' : '前日归属或覆盖不可比，人气迁移未知'}</p>}
            <p>近五日快照（名次/权重/只数；归类未满标 *）：{group.trend.map(t =>
              `${t.date.slice(5)} ${t.rank == null ? '—' : `#${t.rank}/${t.weight}/${t.count}${t.classified !== 200 ? '*' : ''}`}`).join(' · ')}</p>
          </div>
        )}
        <StockDetailTable stocks={stocks} stockByCode={stockByCode} showSector showPopularity={isPopularity}
          pctLabel={pctLabel}
          coreLabels={'core_labels' in group ? group.core_labels : undefined}
          coreStrength={'core_strength' in group ? group.core_strength : undefined} onClickStock={onClickStock} />
      </div>
    </div>
  )
}
