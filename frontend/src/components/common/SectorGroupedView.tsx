/**
 * SectorGroupedView — 板块分组卡片视图（搜索 + 个股数过滤 + 排序 + 折叠卡片）
 *
 * 由 SectorEmotion（情绪板块，全部/强势股/涨跌停过滤）使用：
 * 传入不同的 stocks 全集即可，布局与交互完全一致。
 */
import { useMemo, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { LoadingRows } from '@/components/common/LoadingSpinner'
import { Search, ChevronDown, ChevronUp } from 'lucide-react'
import { cn } from '@/utils/cn'
import type { Stock } from '@/types'
import {
  type SectorGroup,
  buildSectorGroups, getSectorAvgPct,
  SectorSection,
} from '@/components/common/SectorSection'
import { useLifecycleStates } from '@/hooks/useLifecycleStates'
import { OUT_GROUPS, isActiveGroup, stockGroupKey } from '@/lib/lifecycle'
import { useSectorTags } from '@/hooks/useSectorTags'
import { PhaseLifecycleBar } from '@/components/common/PhaseLifecycleBar'

type SortKey = 'total' | 'limit_up' | 'limit_down' | 'up' | 'down' | 'active' | 'out' | 'avg_pct'

/**
 * 「未出局 / 已出局」按**今天**的生命周期数（跟展开表分组列显示的一致）：
 * 已出局 = 修复失败、周期结束；未出局 = 其余判得出状态的高标。不在高标池的两边都不算。
 * 2026-12-08 换掉按 `Stock.phase` 数的「震荡 / 走弱 / 破位」。
 */
function getSectorStat(sg: SectorGroup, key: SortKey, life: Map<string, string>): number {
  switch (key) {
    case 'total':       return sg.stocks.length
    case 'avg_pct':     return getSectorAvgPct(sg.stocks)
    case 'limit_up':    return sg.stocks.filter((s) => s.today_is_limit_up).length
    case 'limit_down':  return sg.stocks.filter((s) => s.today_is_limit_down).length
    case 'up':          return sg.stocks.filter((s) => (s.today_pct_change ?? 0) > 0).length
    case 'down':        return sg.stocks.filter((s) => (s.today_pct_change ?? 0) < 0).length
    case 'active':      return sg.stocks.filter((s) => isActiveGroup(stockGroupKey(s, life))).length
    case 'out':         return sg.stocks.filter((s) => OUT_GROUPS.has(stockGroupKey(s, life))).length
  }
}

const EMPTY_LIFE = new Map<string, string>()

function loadMinStocks(key: string): number {
  try {
    const v = parseInt(localStorage.getItem(key) ?? '', 10)
    return isNaN(v) || v < 1 ? 3 : v
  } catch { return 3 }
}

export function SectorGroupedView({
  stocks,
  isLoading,
  minStorageKey,
  unitLabel = '个股',
  headerExtra,
  lifecycle = false,
}: {
  stocks: Stock[]
  isLoading: boolean
  minStorageKey: string
  /** 头部计数 / 过滤器的单位文案，如「强势股」「个股」 */
  unitLabel?: string
  /** 顶栏额外控件（如全部/强势股/涨跌停过滤器） */
  headerExtra?: React.ReactNode
  /** 顶部显示「板块生命周期分布」条，并可点选按阶段过滤（计数仅限本页可显示板块） */
  lifecycle?: boolean
}) {
  const { byName: sectorTagsByName } = useSectorTags()
  const navigate = useNavigate()
  const [search, setSearch] = useState('')
  const [collapsed, setCollapsed] = useState<Set<string>>(new Set())
  const [phase, setPhase] = useState<number | null>(null)
  const [minStocks, setMinStocksState] = useState<number>(() => loadMinStocks(minStorageKey))
  const [sortKey, setSortKey] = useState<SortKey>('avg_pct')
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc')

  const life = useLifecycleStates() ?? EMPTY_LIFE
  const SORT_DEFS: { key: SortKey; label: string; title?: string }[] = [
    { key: 'avg_pct',     label: '赚钱效应' },
    { key: 'total',       label: unitLabel },
    { key: 'limit_up',    label: '涨停' },
    { key: 'limit_down',  label: '跌停' },
    { key: 'up',          label: '上涨' },
    { key: 'down',        label: '下跌' },
    { key: 'active',      label: '未出局', title: '按高标里没出局的只数排（连板中 / 刚断板 / 修复中 / 穿越成功 / 成功后走弱）' },
    { key: 'out',         label: '已出局', title: '按高标里已出局的只数排（修复失败 / 周期结束）' },
  ]

  const setMinStocks = (v: number) => {
    setMinStocksState(v)
    try { localStorage.setItem(minStorageKey, String(v)) } catch { /* ignore */ }
  }

  const handleSortClick = (key: SortKey) => {
    if (sortKey === key) setSortDir((d) => (d === 'desc' ? 'asc' : 'desc'))
    else { setSortKey(key); setSortDir('desc') }
  }

  // 本页可显示的板块（个股≥N + 搜索 + 排序，未应用阶段过滤）——用于分布条计数
  const baseGroups = useMemo(() => {
    let g = buildSectorGroups(stocks)
    g = g.filter((sg) => sg.stocks.length >= minStocks)
    if (search.trim()) {
      const q = search.trim().toLowerCase()
      g = g
        .map((sg) => ({ ...sg, stocks: sg.stocks.filter((s) => s.name.includes(q) || s.code.includes(q)) }))
        .filter((sg) => sg.stocks.length > 0 || sg.name.toLowerCase().includes(q))
    }
    g = [...g].sort((a, b) => {
      const av = getSectorStat(a, sortKey, life)
      const bv = getSectorStat(b, sortKey, life)
      if (av !== bv) return sortDir === 'desc' ? bv - av : av - bv
      return b.stocks.length - a.stocks.length
    })
    return g
  }, [stocks, minStocks, search, sortKey, sortDir, life])

  // 阶段过滤（来自分布条点击）：按板块自身 phase
  const groups = useMemo(
    () => (phase == null ? baseGroups : baseGroups.filter((sg) => sectorTagsByName.get(sg.name)?.phase === phase)),
    [baseGroups, phase, sectorTagsByName],
  )

  const displayableNames = useMemo(() => baseGroups.map((g) => g.name), [baseGroups])

  const displayedStockCount = useMemo(() => {
    const ids = new Set<number>()
    for (const sg of groups) for (const s of sg.stocks) ids.add(s.id)
    return ids.size
  }, [groups])

  const toggleCollapse = (name: string) =>
    setCollapsed((prev) => {
      const next = new Set(prev)
      next.has(name) ? next.delete(name) : next.add(name)
      return next
    })

  return (
    <div className="space-y-3 animate-fade-in">
      {/* 板块生命周期分布（计数仅限本页可显示板块，可点选过滤） */}
      {lifecycle && (
        <PhaseLifecycleBar selected={phase} onSelect={setPhase} sectorNames={displayableNames} />
      )}

      {/* Top bar */}
      <div className="flex items-center gap-2 flex-wrap">
        <div className="relative">
          <Search className="absolute left-2.5 top-1/2 -translate-y-1/2 w-3.5 h-3.5 text-text-muted" />
          <input
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="搜索股票或板块..."
            className="bg-bg-card border border-bg-border rounded pl-8 pr-3 py-1.5 text-sm text-text-primary focus:outline-none focus:border-accent/50 w-52"
          />
        </div>

        <div className="flex items-center rounded border border-bg-border overflow-hidden text-xs">
          <span className="px-2.5 py-1.5 text-text-muted whitespace-nowrap bg-bg-elevated/50">{unitLabel}≥</span>
          <input
            type="number"
            min={1}
            value={minStocks}
            onChange={(e) => {
              const v = parseInt(e.target.value, 10)
              if (!isNaN(v) && v >= 1) setMinStocks(v)
            }}
            className="w-12 py-1.5 text-center bg-transparent border-l border-bg-border/60 font-mono text-accent focus:outline-none"
          />
          <span className="px-1.5 py-1.5 text-text-muted/85 whitespace-nowrap">只</span>
        </div>

        {headerExtra}

        <div className="text-xs text-text-muted ml-auto">
          {groups.length} 个板块 · {displayedStockCount} 只{unitLabel}
        </div>
      </div>

      {/* Sort bar */}
      <div className="flex items-center gap-1 flex-wrap">
        <span className="text-xs text-text-muted/80 whitespace-nowrap mr-0.5">排序:</span>
        {SORT_DEFS.map(({ key, label, title }) => {
          const active = sortKey === key
          return (
            <button
              key={key}
              title={title}
              onClick={() => handleSortClick(key)}
              className={cn(
                'flex items-center gap-0.5 px-2 py-1 rounded text-xs transition-colors whitespace-nowrap border',
                active
                  ? 'bg-accent/12 text-accent border-accent/30'
                  : 'text-text-muted hover:text-text-secondary hover:bg-bg-elevated border-transparent',
              )}
            >
              {label}
              {active && (sortDir === 'desc'
                ? <ChevronDown className="w-3 h-3 shrink-0" />
                : <ChevronUp className="w-3 h-3 shrink-0" />
              )}
            </button>
          )
        })}
      </div>

      {/* Groups */}
      {isLoading ? (
        <div className="card p-4"><LoadingRows /></div>
      ) : groups.length === 0 ? (
        <div className="text-center text-text-muted py-16 text-sm">暂无数据</div>
      ) : (
        <div className="space-y-2">
          {groups.map((sg) => (
            <SectorSection
              key={sg.name}
              group={sg}
              collapsed={collapsed.has(sg.name)}
              onToggle={() => toggleCollapse(sg.name)}
              onClickStock={(code) => navigate(`/stocks/${code}`)}
            />
          ))}
        </div>
      )}
    </div>
  )
}
