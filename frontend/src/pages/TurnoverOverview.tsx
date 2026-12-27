import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { fetchTurnoverOverview } from '@/api/turnover'
import { fetchStocksByCodes } from '@/api/stocks'
import { Card } from '@/components/ui/card'
import { LoadingSpinner } from '@/components/common/LoadingSpinner'
import { useSectorTags } from '@/hooks/useSectorTags'
import {
  TURNOVER_SORTS, TurnoverSortControl, sortTurnoverGroups, SectorRow, UpDownBar, SectorDetailPanel,
  StockDetailTable, pctColor, pctSign, yi, type TurnoverSortKey,
} from '@/components/common/RankedSectorEffect'
import { cn } from '@/utils/cn'
import { Coins, Sparkles } from 'lucide-react'
import type { TurnoverStock, Stock } from '@/types'

export default function TurnoverOverview() {
  const navigate = useNavigate()
  const { data, isLoading } = useQuery({ queryKey: ['turnover-overview'], queryFn: () => fetchTurnoverOverview() })
  const { byName: sectorTagsByName } = useSectorTags()
  const [sortKey, setSortKey] = useState<TurnoverSortKey>('effect')
  const [expandedSector, setExpandedSector] = useState<string | null>(null)

  const sectorPctByName = useMemo(() => {
    const m = new Map<string, number>()
    sectorTagsByName.forEach((tag, name) => m.set(name, tag.pct_today))
    return m
  }, [sectorTagsByName])

  const sortedGroups = useMemo(
    () => sortTurnoverGroups(data?.sector_groups ?? [], sortKey, sectorPctByName),
    [data, sortKey, sectorPctByName],
  )

  // 板块名 → 成员股（用于点击板块行展开成员列表，同强势股概览点击展开逻辑）
  const stocksBySectorName = useMemo(() => {
    const m = new Map<string, TurnoverStock[]>()
    for (const s of data?.stocks ?? []) {
      if (!s.sector_name) continue
      if (!m.has(s.sector_name)) m.set(s.sector_name, [])
      m.get(s.sector_name)!.push(s)
    }
    return m
  }, [data])

  const toggleSector = (name: string) =>
    setExpandedSector((prev) => (prev === name ? null : name))

  // 按代码批量补全强势股字段（连板/涨停/涨幅/龙头分/风险分）——只有曾进入强势股池/涨
  // 跌停名单的股票在 Stock 表里才有记录，覆盖率有限，缺失的成员表格显示 —
  const turnoverCodes = useMemo(
    () => [...(data?.stocks ?? [])].map((s) => s.code).sort(),
    [data],
  )
  const { data: enrichResp } = useQuery({
    queryKey: ['turnover-stock-enrich', turnoverCodes],
    queryFn: () => fetchStocksByCodes(turnoverCodes),
    enabled: turnoverCodes.length > 0,
  })
  const stockByCode = useMemo(() => {
    const m = new Map<string, Stock>()
    for (const s of enrichResp?.items ?? []) m.set(s.code, s)
    return m
  }, [enrichResp])

  // 整体赚钱效应涨跌分布（同强势股概览 Dashboard 的整体赚钱效应卡片口径），
  // 只统计涨/平/跌，不含涨停/跌停——本页是成交额前N选股，非涨跌停/龙头池，
  // 缺乏板块特定涨停阈值（主板10%/创业板科创板20%/北交所30%），不做臆测。
  const overallCounts = useMemo(() => {
    const stocks = data?.stocks ?? []
    const up = stocks.filter((s) => s.pct_change > 0).length
    const down = stocks.filter((s) => s.pct_change < 0).length
    return { up, down, flat: stocks.length - up - down }
  }, [data])

  if (isLoading || !data) return <LoadingSpinner />

  if (!data.date) {
    return (
      <div className="card p-8 text-center text-text-muted text-sm">
        {data.errors[0] || '暂无成交额数据'}
      </div>
    )
  }

  return (
    <div className="space-y-4 animate-fade-in">
      <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
        <Card>
          <p className="text-xs text-text-muted mb-1">数据日期</p>
          <p className="text-lg font-bold text-text-primary">{data.date}</p>
        </Card>
        <Card>
          <p className="text-xs text-text-muted mb-1">上榜只数</p>
          <p className="text-lg font-bold text-text-primary">{data.stocks.length}</p>
        </Card>
        <Card>
          <p className="text-xs text-text-muted mb-1 flex items-center gap-1"><Coins className="w-3 h-3" />总成交额</p>
          <p className="text-lg font-bold text-text-primary font-mono">{yi(data.total_amount)}</p>
        </Card>
        <Card>
          <p className="text-xs text-text-muted mb-1 flex items-center gap-1"><Sparkles className="w-3 h-3" />今日新进</p>
          <p className="text-lg font-bold text-accent">{data.new_count} 只</p>
        </Card>
      </div>

      {data.errors.length > 0 && (
        <div className="card p-3 text-sm text-warn border border-warn/30">
          {data.errors.join('；')}
        </div>
      )}

      {/* ── 整体赚钱效应（成交额前N选股口径），展示逻辑同强势股概览「赚钱效应」卡片 ── */}
      <Card title="赚钱效应">
        <div className="flex flex-wrap items-start gap-6">
          <div>
            <p className="text-xs text-text-muted mb-1">当日均涨幅</p>
            <span className={cn('text-3xl font-mono font-bold', pctColor(data.overall_avg_pct))}>
              {pctSign(data.overall_avg_pct)}
            </span>
          </div>
          <div className="flex-1 min-w-[200px]">
            <div className="flex justify-between text-xs mb-1.5">
              <span className="text-up">↑ {overallCounts.up} 涨</span>
              <span className="text-text-muted">{overallCounts.flat} 平</span>
              <span className="text-down">{overallCounts.down} 跌 ↓</span>
            </div>
            <UpDownBar up={overallCounts.up} flat={overallCounts.flat} down={overallCounts.down} />
            <div className="flex gap-3 mt-2 text-xs text-text-muted">
              <span>共 {data.stocks.length} 只上榜股</span>
            </div>
          </div>
        </div>
      </Card>

      <Card
        title={`成交额板块效应 (${sortedGroups.length})`}
        action={sortedGroups.length > 0 ? <TurnoverSortControl value={sortKey} onChange={setSortKey} options={TURNOVER_SORTS} /> : undefined}
      >
        {sortedGroups.length > 0 ? (
          <div className="space-y-1 max-h-72 overflow-y-auto pr-1">
            {sortedGroups.map((g) => (
              <SectorRow
                key={g.name}
                group={g}
                sectorPctToday={sectorPctByName.get(g.name)}
                active={expandedSector === g.name}
                onClick={() => toggleSector(g.name)}
              />
            ))}
          </div>
        ) : (
          <div className="text-center text-text-muted text-sm py-6">暂无板块数据</div>
        )}
      </Card>

      {/* ── 展开的板块成员详情（点击板块行展开，展示逻辑同强势股概览 SectorSection）── */}
      {expandedSector && (() => {
        const groupData = sortedGroups.find((g) => g.name === expandedSector)
        const stocks = stocksBySectorName.get(expandedSector)
        if (!groupData || !stocks) return null
        return (
          <SectorDetailPanel
            group={groupData}
            stocks={stocks}
            tagData={sectorTagsByName.get(expandedSector)}
            stockByCode={stockByCode}
            onClose={() => setExpandedSector(null)}
            onClickStock={(code) => navigate(`/stocks/${code}`)}
          />
        )
      })()}

      <Card title="成交额明细">
        <div className="max-h-[560px] overflow-y-auto">
          <StockDetailTable
            stocks={data.stocks}
            stockByCode={stockByCode}
            showSector
            onClickStock={(code) => navigate(`/stocks/${code}`)}
          />
        </div>
      </Card>
    </div>
  )
}
