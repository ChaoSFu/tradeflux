import { useMemo, useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useNavigate } from 'react-router-dom'
import { fetchPopularityOverview } from '@/api/popularity'
import { Card } from '@/components/ui/card'
import { LoadingSpinner } from '@/components/common/LoadingSpinner'
import {
  POPULARITY_SORTS, SectorDetailPanel, SectorRow, sortTurnoverGroups, StockDetailTable,
  TurnoverSortControl, UpDownBar, pctColor, pctSign, yi, type PopularitySortKey,
} from '@/components/common/RankedSectorEffect'
import type { PopularityStock } from '@/types'

const FILTERS = ['全部', 'Top20', 'Top50', '新进', '持续活跃'] as const

export default function PopularityOverview() {
  const navigate = useNavigate()
  const { data, isLoading, isError } = useQuery({
    queryKey: ['popularity-overview'],
    queryFn: fetchPopularityOverview,
  })
  const [sortKey, setSortKey] = useState<PopularitySortKey>('popularity')
  const [expandedSector, setExpandedSector] = useState<string | null>(null)
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState<typeof FILTERS[number]>('全部')
  const groups = useMemo(() => sortTurnoverGroups(data?.sector_groups ?? [], sortKey), [data, sortKey])
  const stocksBySector = useMemo(() => {
    const result = new Map<string, PopularityStock[]>()
    for (const stock of data?.stocks ?? []) {
      const key = stock.sector_code && stock.sector_name ? stock.sector_code : 'unclassified'
      const members = result.get(key)
      if (members) members.push(stock)
      else result.set(key, [stock])
    }
    return result
  }, [data])
  const stockByCode = useMemo(() => new Map((data?.stocks ?? []).map((s) => [s.code, s.metrics])), [data])
  const onClickStock = (code: string) => navigate(`/stocks/${code}`)

  if (isLoading) return <LoadingSpinner />
  if (isError || !data?.date) {
    return <div className="card p-8 text-center text-text-muted text-sm">
      {isError ? '人气榜读取失败，请刷新重试' : `${data?.target_date ?? ''} 暂无完整人气榜归档，等待盘后日更或补齐`}
    </div>
  }

  const expandedGroup = groups.find((g) => g.code === expandedSector)
  const coverage = data.quote_coverage
  const effects = [
    ['当日 Top200', data.effects?.top200], ['当日 Top50', data.effects?.top50],
    ['当日 Top20', data.effects?.top20], ['上一交易日 Top200 的当日反馈', data.effects?.previous],
  ] as const
  const visible = data.stocks.filter((s) => {
    const q = search.trim()
    if (q && !s.code.includes(q) && !s.name.includes(q)) return false
    if (filter === 'Top20') return s.rank <= 20
    if (filter === 'Top50') return s.rank <= 50
    if (filter === '新进') return s.is_new === true
    if (filter === '持续活跃') return (s.appearances_5d ?? 0) >= 3
    return true
  })
  return (
    <div className="space-y-4 animate-fade-in">
      <Card title="基础数据概览">
        {data.target_date && data.date !== data.target_date && (
          <p role="status" className="mb-2 text-xs text-warn">{data.target_date} 的完整榜单未归档，以下展示 {data.date}。</p>
        )}
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {[
            ['归档日期', data.date], ['上榜只数', data.stocks.length],
            ['已知成交额', `${yi(data.total_amount ?? null)} · ${coverage?.amount ?? 0}/${data.stocks.length} 只`],
            ['较上一交易日', data.new_count == null ? '未知' : `新进 ${data.new_count} · 退出 ${data.exit_count}`],
          ].map(([label, value]) => (
            <div key={label} className="rounded border border-bg-border px-3 py-2">
              <p className="text-xs text-text-muted">{label}</p><p className="mt-1 text-sm font-medium">{value}</p>
            </div>
          ))}
        </div>
        {data.close_confirmed !== true && <p className="mt-2 text-xs text-text-muted">该归档未记录收盘采集确认。</p>}
      </Card>
      <Card title="人气股赚钱效应">
        <p className="mb-2 text-xs text-text-muted">按有效行情等权统计；停牌和缺失不算平盘。昨榜反馈固定上一交易日完整名单，退出榜单的股票也纳入。</p>
        <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
          {effects.map(([label, stat]) => (
            <div key={label} className="space-y-1 rounded border border-bg-border px-3 py-2">
              <p className="text-xs font-medium">{label}</p>
              {!stat ? <p className="text-xs text-text-muted">上一交易日无完整归档，反馈未知</p> : <>
                <p className="text-xs font-mono">
                  均值 <span className={pctColor(stat.avg)}>{pctSign(stat.avg)}</span>
                  <span className="ml-2">中位 <span className={pctColor(stat.median)}>{pctSign(stat.median)}</span></span>
                </p>
                <UpDownBar up={stat.up} flat={stat.flat} down={stat.down} />
                <p className="text-xs text-text-muted">
                  {stat.valid ? `${stat.up} 涨 / ${stat.flat} 平 / ${stat.down} 跌 · 上涨 ${stat.up_pct}%` : '无有效行情'}
                </p>
                <p className={`text-xs ${stat.valid < 0.8 * stat.total ? 'text-warn' : 'text-text-muted'}`}>
                  样本 {stat.valid}/{stat.total}{stat.suspended ? ` · 停牌 ${stat.suspended}` : ''}
                  {stat.valid < 0.8 * stat.total ? ' · 覆盖偏低' : ''}
                </p>
              </>}
            </div>
          ))}
        </div>
      </Card>
      <Card
        title={`人气板块效应 (${groups.length})`}
        action={<TurnoverSortControl value={sortKey} onChange={setSortKey} options={POPULARITY_SORTS} />}
      >
        <p className="text-xs text-text-muted mb-2">
          {data.date} · 按归档主板块分组 · 归类 {data.classified_count}/{data.stocks.length} · 板块人气由 TradeFlux 计算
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
          stockByCode={stockByCode}
          onClose={() => setExpandedSector(null)}
          onClickStock={onClickStock}
        />
      )}
      <Card title="人气股明细">
        <div className="mb-2 flex flex-wrap items-center gap-2">
          <input aria-label="搜索股票" placeholder="搜索代码或名称" value={search} onChange={e => setSearch(e.target.value)}
            className="rounded border border-bg-border bg-bg-elevated px-2 py-1 text-xs" />
          {FILTERS.map(key => (
            <button key={key} type="button" aria-pressed={filter === key} onClick={() => setFilter(key)}
              className={`rounded px-2 py-1 text-xs ${filter === key ? 'bg-accent/15 text-accent' : 'text-text-secondary'}`}>
              {key}
            </button>
          ))}
        </div>
        {data.history_days < 5 && (
          <p className="text-xs text-text-muted mb-2">近 5 个交易日已归档 {data.history_days} 天，未确认的历史指标显示 —</p>
        )}
        <div className="max-h-[560px] overflow-y-auto">
          {visible.length ? <StockDetailTable stocks={visible} stockByCode={stockByCode} showSector showPopularity onClickStock={onClickStock} />
            : <p className="py-4 text-center text-xs text-text-muted">
              {filter === '新进' && data.new_count == null ? '上一交易日无完整榜单' :
                filter === '持续活跃' && data.history_days < 5 ? '近五个交易日归档不足' : '没有符合条件的股票'}
            </p>}
        </div>
      </Card>
    </div>
  )
}
