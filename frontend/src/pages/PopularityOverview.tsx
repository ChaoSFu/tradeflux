import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { fetchPopularityOverview } from '@/api/popularity'
import { fetchStocksByCodes } from '@/api/stocks'
import { Card } from '@/components/ui/card'
import { LoadingSpinner } from '@/components/common/LoadingSpinner'
import {
  POPULARITY_SORTS, SectorDetailPanel, SectorRow, sortTurnoverGroups, StockDetailTable,
  TurnoverSortControl, type PopularitySortKey,
} from '@/components/common/RankedSectorEffect'
import { useSectorTags } from '@/hooks/useSectorTags'
import type { PopularityStock } from '@/types'

export default function PopularityOverview() {
  const navigate = useNavigate()
  const { data, isLoading, isError } = useQuery({
    queryKey: ['popularity-overview'],
    queryFn: fetchPopularityOverview,
  })
  const { byCode: sectorTags } = useSectorTags()
  const [sortKey, setSortKey] = useState<PopularitySortKey>('popularity')
  const [expandedSector, setExpandedSector] = useState<string | null>(null)
  const groups = useMemo(() => sortTurnoverGroups(data?.sector_groups ?? [], sortKey), [data, sortKey])
  const stocksBySector = useMemo(() => {
    const result = new Map<string, PopularityStock[]>()
    for (const stock of data?.stocks ?? []) {
      if (!stock.sector_code) continue
      const members = result.get(stock.sector_code)
      if (members) members.push(stock)
      else result.set(stock.sector_code, [stock])
    }
    return result
  }, [data])
  const codes = useMemo(() => (data?.stocks ?? []).map((s) => s.code).sort(), [data])
  const { data: enrich } = useQuery({
    queryKey: ['popularity-stock-enrich', codes],
    queryFn: () => fetchStocksByCodes(codes),
    enabled: codes.length > 0,
  })
  const stockByCode = useMemo(() => new Map((enrich?.items ?? []).map((s) => [s.code, s])), [enrich])
  const onClickStock = (code: string) => navigate(`/stocks/${code}`)

  if (isLoading) return <LoadingSpinner />
  if (isError || !data?.date) {
    return <div className="card p-8 text-center text-text-muted text-sm">
      {isError ? '人气榜读取失败，请刷新重试' : '暂无人气榜归档，等待盘后日更'}
    </div>
  }

  const expandedGroup = groups.find((g) => g.code === expandedSector)
  const coverage = data.quote_coverage
  return (
    <div className="space-y-4 animate-fade-in">
      <Card
        title={`人气板块效应 (${groups.length})`}
        action={<TurnoverSortControl value={sortKey} onChange={setSortKey} options={POPULARITY_SORTS} />}
      >
        <p className="text-xs text-text-muted mb-2">
          {data.date} · 东方财富个股人气榜前 200 · 按已关注板块汇总 · 板块人气由 TradeFlux 计算
        </p>
        {coverage && [coverage.pct_change, coverage.amount, coverage.turnover_rate].some((n) => n < coverage.total) && (
          <p className="text-xs text-warn mb-2">
            行情覆盖 · 涨幅 {coverage.pct_change}/{coverage.total} · 成交额 {coverage.amount}/{coverage.total} · 换手率 {coverage.turnover_rate}/{coverage.total}
          </p>
        )}
        {groups.length > 0 ? (
          <div className="space-y-1 max-h-72 overflow-y-auto pr-1">
            {groups.map((group) => (
              <SectorRow
                key={group.code}
                group={group}
                active={expandedSector === group.code}
                onClick={() => setExpandedSector((prev) => prev === group.code ? null : group.code)}
              />
            ))}
          </div>
        ) : <div className="text-center text-text-muted text-sm py-6">暂无已关注板块数据</div>}
      </Card>
      {expandedGroup && (
        <SectorDetailPanel
          key={expandedGroup.code}
          group={expandedGroup}
          stocks={stocksBySector.get(expandedGroup.code) ?? []}
          tagData={sectorTags.get(expandedGroup.code)}
          stockByCode={stockByCode}
          onClose={() => setExpandedSector(null)}
          onClickStock={onClickStock}
        />
      )}
      <Card title="人气股明细">
        {data.history_days < 5 && (
          <p className="text-xs text-text-muted mb-2">近 5 个交易日已归档 {data.history_days} 天，未确认的历史指标显示 —</p>
        )}
        <div className="max-h-[560px] overflow-y-auto">
          <StockDetailTable stocks={data.stocks} stockByCode={stockByCode} showSector showPopularity onClickStock={onClickStock} />
        </div>
      </Card>
    </div>
  )
}
