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
const shTime = (iso: string) => new Date(iso).toLocaleTimeString('zh-CN', {
  timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
})

export default function PopularityOverview() {
  const navigate = useNavigate()
  const [selectedDate, setSelectedDate] = useState('')
  const { data, isLoading, isError, isFetching, refetch } = useQuery({
    queryKey: ['popularity-overview', selectedDate],
    queryFn: () => fetchPopularityOverview(selectedDate || undefined),
  })
  // Keep the picker available while a specific historical date is loading.
  const [dateOptions, setDateOptions] = useState<string[]>([])
  const available = data?.available_dates ?? dateOptions
  const options = selectedDate && !available.includes(selectedDate) ? [selectedDate, ...available] : available
  const [sortKey, setSortKey] = useState<PopularitySortKey>('popularity')
  const [expandedSector, setExpandedSector] = useState<string | null>(null)
  const [modeSelection, setMode] = useState<'concept' | 'primary' | null>(null)
  const [watchedOnly, setWatchedOnly] = useState(true)
  const [search, setSearch] = useState('')
  const [filter, setFilter] = useState<typeof FILTERS[number]>('全部')
  const mode = modeSelection ?? (data?.sector_views?.concept.classified ? 'concept' : 'primary')
  const view = data?.sector_views?.[mode]
  const watched = view?.groups.some(g => g.is_watched) ?? false
  const groups = useMemo(() => sortTurnoverGroups((view?.groups ?? []).filter(
    g => !watchedOnly || g.is_watched || g.code === 'unclassified'), sortKey), [view, sortKey, watchedOnly])
  const stocksByCode = useMemo(() => new Map((data?.stocks ?? []).map(s => [s.code, s])), [data])
  const stockByCode = useMemo(() => new Map((data?.stocks ?? []).map((s) => [s.code, s.metrics])), [data])
  const onClickStock = (code: string) => navigate(`/stocks/${code}`)
  const datePicker = <div className="flex flex-wrap items-center gap-2">
    <select aria-label="人气榜交易日" value={selectedDate}
      onChange={e => { setDateOptions(options); setSelectedDate(e.target.value); setExpandedSector(null) }}
      className="rounded border border-bg-border bg-bg-elevated px-2 py-1 text-xs">
      <option value="">最新交易日{data?.latest_date ? ` · ${data.latest_date}` : ''}</option>
      {options.map(d => <option key={d} value={d}>{d}</option>)}
    </select>
    <button type="button" disabled={isFetching} onClick={() => refetch()}
      className="rounded border border-bg-border px-2 py-1 text-xs text-text-secondary disabled:opacity-50">刷新显示</button>
  </div>

  if (isLoading) return <Card title="人气股概览" action={datePicker}><LoadingSpinner /></Card>
  if (isError || !data) {
    return <Card title="人气股概览" action={datePicker}><div className="p-8 text-center text-text-muted text-sm">
      {isError ? '人气榜读取失败，请刷新重试' : '暂无人气榜数据'}
    </div></Card>
  }

  const intraday = data.dataset === 'intraday'
  const pctLabel = data.date ? `${data.date.slice(5)} 涨幅` : '当日涨幅'
  const expandedGroup = groups.find((g) => g.code === expandedSector)
  const coverage = data.quote_coverage
  const feedback = data.target_feedback
  const effects = [
    ['Top200', data.effects?.top200, data.date], ['Top50', data.effects?.top50, data.date],
    ['Top20', data.effects?.top20, data.date], ['昨榜固定样本反馈', feedback?.effect, feedback?.date],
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
      <Card title="基础数据概览" action={datePicker}>
        {data.target_date && data.date !== data.target_date && <p role="status" className="mb-2 text-xs text-warn">
          {data.target_date} 暂无完整榜单。{data.waiting_close ? '等待收盘归档。' :
            data.target_date === data.latest_date ? '交易时段可运行「每日数据更新」获取盘中快照。' : ''}
          可切换到历史日期，本页不会用旧榜冒充当天数据。
        </p>}
        {intraday && <p role="status" className="mb-2 text-xs text-accent">
          {data.waiting_close ? '等待收盘归档 · 保留最后一份盘中快照' : '盘中快照 · 随每日数据更新任务刷新'}
          {data.captured_at && ` · 采集于北京时间 ${shTime(data.captured_at)}`}
          {!data.waiting_close && data.live_request_limit != null && ` · 盘中已发 ${data.live_requests ?? 0}/${data.live_request_limit} 页`}
        </p>}
        {data.live_cooldown_until && <p role="status" className="mb-2 text-xs text-warn">
          东方财富选股接口冷却中，预计北京时间 {shTime(data.live_cooldown_until)} 后恢复；页面刷新不会发起选股请求。
        </p>}
        {!data.live_cooldown_until && data.live_blocked && !data.waiting_close &&
          <p role="status" className="mb-2 text-xs text-text-muted">{data.live_blocked}，不会重复请求。</p>}
        {!data.live_cooldown_until && (data.waiting_close ? data.archive_status : data.live_status) === 'failed' &&
          <p role="status" className="mb-2 text-xs text-warn">最近一次{data.waiting_close ? '收盘归档' : '盘中'}更新失败；未替换已有快照。</p>}
        {data.calendar_behind && <p role="status" className="mb-2 text-xs text-warn">
          交易日历滞后。{!data.target_date && '目标交易日暂未确认，以下仅展示既有归档。'}
        </p>}
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {[
            ['榜单日期', data.date ?? data.target_date ?? '—'], ['上榜只数', data.date ? data.stocks.length : '—'],
            ['已知成交额', `${yi(data.total_amount ?? null)} · ${coverage?.amount ?? 0}/${data.stocks.length} 只`],
            ['较上一交易日', data.new_count == null ? '未知' : `新进 ${data.new_count} · 退出 ${data.exit_count}`],
          ].map(([label, value]) => (
            <div key={label} className="rounded border border-bg-border px-3 py-2">
              <p className="text-xs text-text-muted">{label}</p><p className="mt-1 text-sm font-medium">{value}</p>
            </div>
          ))}
        </div>
        {data.date && !intraday && data.close_confirmed !== true && <p className="mt-2 text-xs text-text-muted">
          {data.archive_source === 'eastmoney_dated' ? '历史日期已由排名字段验证；未在当日确认收盘采集。' : '该归档未记录收盘采集确认。'}
        </p>}
      </Card>
      <Card title="人气股赚钱效应">
        <p className="mb-2 text-xs text-text-muted">Top 梯队取榜单日 {data.date ?? '—'}。昨榜反馈取 {feedback?.date ?? '未确认日期'} 的行情，
          固定跟踪 {feedback?.sample_date ?? '上一交易日'} 完整名单；停牌和缺失不算平盘。</p>
        {data.core_premium != null && <p className="mb-2 text-xs text-text-secondary">
          核心人气溢价（Top20 − Top200） {data.core_premium > 0 ? '+' : ''}{data.core_premium.toFixed(2)} 个百分点
        </p>}
        <div className="grid gap-2 sm:grid-cols-2 xl:grid-cols-4">
          {effects.map(([label, stat, date]) => (
            <div key={label} className="space-y-1 rounded border border-bg-border px-3 py-2">
              <p className="text-xs font-medium">{label}<span className="ml-2 text-text-muted">{date ?? '—'}</span></p>
              {!stat ? <p className="text-xs text-text-muted">无对应完整榜单，统计未知</p> : <>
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
                  {stat.missing ? ` · 缺行情 ${stat.missing}` : ''}
                  {stat.valid < 0.8 * stat.total ? ' · 可能有样本偏差' : ''}
                </p>
                <p className="text-xs text-text-muted">跌超 5%：{stat.loss_over_5_pct == null ? '—' : `${stat.loss_over_5_pct}%`}</p>
              </>}
            </div>
          ))}
        </div>
      </Card>
      <Card
        title={`人气板块效应 (${groups.length})`}
        action={<div className="flex flex-wrap justify-end gap-2">
          {(['concept', 'primary'] as const).map(key => <button key={key} type="button" aria-pressed={mode === key}
            className={`rounded px-1.5 text-xs ${mode === key ? 'bg-accent/15 text-accent' : 'text-text-muted'}`}
            onClick={() => { setMode(key); setExpandedSector(null) }}>
            {key === 'concept' ? '概念题材' : '主板块'}
          </button>)}
          {([true, false] as const).map(only => <button key={String(only)} type="button" aria-pressed={watchedOnly === only}
            className={`rounded px-1.5 text-xs ${watchedOnly === only ? 'bg-accent/15 text-accent' : 'text-text-muted'}`}
            onClick={() => { setWatchedOnly(only); setExpandedSector(null) }}>
            {only ? '已关注' : '全部板块'}
          </button>)}
          <TurnoverSortControl value={sortKey} onChange={setSortKey} options={POPULARITY_SORTS} />
        </div>}
      >
        <p className="text-xs text-text-muted mb-2">
          {data.date ?? '—'} · 归类 {view?.classified ?? 0}/{data.stocks.length} ·
          {mode === 'concept' ? '同股可归属多个题材，数量与金额不可跨题材相加' : '按榜单主板块，每股只计一次'}
        </p>
        {mode === 'concept' && !view?.classified && data.date && <p className="mb-2 text-xs text-warn">
          该日无可用概念归属快照，可切换「主板块」查看。
        </p>}
        {mode === 'concept' && !!view?.classified && watchedOnly && !watched && <p className="mb-2 text-xs text-warn">
          该日没有已关注的概念，可切换「全部板块」或「主板块」。
        </p>}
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
        ) : <div className="text-center text-text-muted text-sm py-6">当前范围暂无板块数据</div>}
      </Card>
      {expandedGroup && (
        <SectorDetailPanel
          key={expandedGroup.code}
          group={expandedGroup}
          stocks={expandedGroup.member_codes.map(code => stocksByCode.get(code)).filter((s): s is PopularityStock => !!s)}
          stockByCode={stockByCode}
          pctLabel={pctLabel}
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
          {visible.length ? <StockDetailTable stocks={visible} stockByCode={stockByCode} showSector showPopularity pctLabel={pctLabel} onClickStock={onClickStock} />
            : <p className="py-4 text-center text-xs text-text-muted">
              {!data.date ? '所选日期暂无完整榜单' : filter === '新进' && data.new_count == null ? '上一交易日无完整榜单' :
                filter === '持续活跃' && data.history_days < 5 ? '近五个交易日归档不足' : '没有符合条件的股票'}
            </p>}
        </div>
      </Card>
    </div>
  )
}
