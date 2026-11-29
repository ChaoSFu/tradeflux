import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { Star, X } from 'lucide-react'
import { fetchPopularCores, type PopularCore, type WatchItem } from '@/api/marketRecap'
import { LIFECYCLE_ZH } from '@/lib/lifecycle'
import { cn } from '@/utils/cn'
import { EventBadge, sourceTag } from './CorePoolPanel'
import { NUM, SortLabel, StockLink, fmtPct, pctCls, useClickSort } from './shared'

/**
 * 我的重点观察池列表（2026-11-30 用户提：照「市场人气核心池」做成列表，补关联股数和关联股平均涨幅，
 * 默认按关联股数排）。
 *
 * 两份数据拼：
 *  · 观察池本身（复盘页那一份，盘中也有）：今日 / 5D / 20D / 成交额 / 涨停、关联股数、关联股平均涨幅、加入日期
 *  · 人气核心池（跟上面那张表同一次请求）：辨识度依据、当前状态、今日事件、60D、涨停次数、连板、高板、涨停次日均。
 *    这份只在收盘后有（盘中接口不给）——拿不到时这几列是「—」，不影响上面那些
 */
type Key = 'pct' | 'pct_5d' | 'pct_20d' | 'pct_60d' | 'lu10' | 'lu20' | 'lu60' | 'board' | 'high'
  | 'amount' | 'premium' | 'relations' | 'rel_avg' | 'added'
type Row = { w: WatchItem; c: PopularCore | undefined }

function val(r: Row, k: Key): number | null {
  const f = r.w.facts, c = r.c
  switch (k) {
    case 'pct': return f?.pct ?? c?.pct_change ?? null
    case 'pct_5d': return f?.pct_5d ?? c?.pct_change_5d ?? null
    case 'pct_20d': return f?.pct_20d ?? c?.pct_change_20d ?? null
    case 'pct_60d': return c?.pct_change_60d ?? null
    case 'lu10': return c?.limit_up_days_10d ?? null
    case 'lu20': return c?.limit_up_days_20d ?? null
    case 'lu60': return c?.limit_up_days_60d ?? f?.limit_up_days_60d ?? null
    case 'board': return c?.current_board ?? (f?.is_limit_up ? f.board_count ?? 1 : null)
    case 'high': return c?.historical_max_board ?? null
    case 'amount': return f?.amount_yi ?? c?.amount ?? null
    case 'premium': return c?.limit_up_next_avg_pct ?? null
    case 'relations': return r.w.relations
    case 'rel_avg': return r.w.related_avg_pct ?? null
    case 'added': return Date.parse(r.w.added_date)
  }
}

export function WatchPoolTable({ pool, date, readOnly, busy, onToggleDeep, onRemove, onResearch }: {
  pool: WatchItem[]
  date: string
  readOnly: boolean
  busy: string | null
  onToggleDeep: (w: WatchItem) => void
  onRemove: (w: WatchItem) => void
  onResearch?: (code: string, name: string | null) => void
}) {
  // 跟「市场人气核心池」同一个 queryKey：同一页上只请求一次。盘中这个接口报错（只给收盘后的），不重试
  const cores = useQuery({ queryKey: ['recap-cores', date], queryFn: () => fetchPopularCores(date), retry: false })
  const byCode = useMemo(() => new Map((cores.data?.items ?? []).map((i) => [i.stock_code, i])), [cores.data])
  const labels = cores.data?.source_labels ?? {}
  // 排序交互跟「其他关联」「板块关联」一样（点一次高→低、再点低→高、第三次恢复默认）；默认按关联股数从多到少
  const { sort, clickSort, ordered } = useClickSort<Key>()
  const byRel = pool.map((w) => ({ w, c: byCode.get(w.code) }))
    .sort((a, b) => b.w.relations - a.w.relations || (b.w.related_avg_pct ?? -999) - (a.w.related_avg_pct ?? -999))
  const rows: Row[] = ordered(byRel, val)

  // 普通函数不是组件：写成组件的话每次渲染都是新类型，表头会整排重新挂载
  const th = (k: Key, label: string, title?: string) => (
    <th key={k} className="px-2 py-1 text-right font-medium whitespace-nowrap" title={title}>
      <SortLabel label={label} col={k} sort={sort} onClick={clickSort} />
    </th>
  )
  return (
    <div className="overflow-auto max-h-[520px]">
      <table className="w-full text-xs [&_td]:whitespace-nowrap">
        <thead className="sticky top-0 bg-bg-card z-10">
          <tr className="text-text-muted border-b border-bg-border">
            {/* 列顺序（2026-11-30 用户定）：股票、今日、关联股、关联股均涨、涨停次日均，后面照原来的顺序 */}
            <th className="px-2 py-1 text-left font-medium">股票</th>
            {th('pct', '今日')}
            {th('relations', '关联股', '关联股只数（按股票去重）。默认按它从多到少排')}
            {th('rel_avg', '关联股均涨', '关联股（按股票去重）当天涨跌幅的简单平均；没有当天涨跌幅的不算，悬停看算了几只')}
            {th('premium', '涨停次日均', '有记录的涨停，次一交易日收盘涨跌幅的平均值（带样本数）。样本少时只有描述意义')}
            <th className="px-2 py-1 text-left font-medium" title="凭什么进人气核心池；不在当天的池子里就只有「我的观察」">辨识度依据</th>
            <th className="px-2 py-1 text-left font-medium" title="生命周期（当前结构）">当前状态</th>
            <th className="px-2 py-1 text-left font-medium">今日事件</th>
            {th('pct_5d', '5D')}
            {th('pct_20d', '20D')}
            {th('pct_60d', '60D')}
            {th('lu10', '10日涨停')}
            {th('lu20', '20日涨停')}
            {th('lu60', '60日涨停')}
            {th('board', '连板')}
            {th('high', '60日高板')}
            {th('amount', '成交额')}
            {th('added', '加入', '加入观察的日期')}
            <th className="px-2 py-1" />
          </tr>
        </thead>
        <tbody>
          {rows.map(({ w, c }) => {
            const f = w.facts
            const board = val({ w, c }, 'board')
            return (
              <tr key={w.code} className={cn('border-b border-bg-border/50 last:border-0 align-top', w.deep && 'bg-purple-400/5')}>
                <td className="px-2 py-1">
                  <div className="flex items-center gap-1">
                    <button disabled={readOnly || busy === w.code} title={w.deep ? '取消深入研究' : '标为深入研究'}
                            onClick={() => onToggleDeep(w)}>
                      <Star className={cn('w-3.5 h-3.5', w.deep ? 'fill-purple-300 text-purple-300' : 'text-text-muted')} />
                    </button>
                    <StockLink code={w.code} name={w.name} hasDetail={f?.has_detail ?? true} />
                  </div>
                  {c && <div className="text-[10px] text-text-muted pl-[18px]">{c.board}{c.is_st ? ' · ST' : ''}{c.sector ? ` · ${c.sector}` : ''}</div>}
                </td>
                <td className={cn('px-2 py-1 text-right', NUM, pctCls(val({ w, c }, 'pct')))}>{fmtPct(val({ w, c }, 'pct'))}</td>
                <td className={cn('px-2 py-1 text-right', NUM, w.relations ? 'text-text-primary' : 'text-text-muted')}>{w.relations}</td>
                <td className={cn('px-2 py-1 text-right', NUM, pctCls(w.related_avg_pct))}
                    title={w.relations ? `${w.relations} 只关联股里 ${w.related_with_pct ?? 0} 只有当天涨跌幅` : undefined}>
                  {fmtPct(w.related_avg_pct)}
                </td>
                <td className={cn('px-2 py-1 text-right', NUM, pctCls(c?.limit_up_next_avg_pct))}>
                  {c?.limit_up_next_avg_pct == null ? '—' : <>{fmtPct(c.limit_up_next_avg_pct)}<span className="text-[10px] text-text-muted ml-0.5">{c.limit_up_next_samples}次</span></>}
                </td>
                <td className="px-2 py-1 whitespace-normal max-w-[16rem]">
                  <div className="flex flex-wrap gap-0.5">
                    {(c?.selection_sources ?? []).map((s, k) => (
                      <span key={k} title={s.scope} className="px-1 rounded bg-bg-elevated text-[10px] text-text-secondary">{sourceTag(s, labels)}</span>
                    ))}
                    {!c && <span className="text-text-muted">—</span>}
                  </div>
                </td>
                <td className="px-2 py-1 text-text-secondary">{c?.lifecycle_state ? LIFECYCLE_ZH[c.lifecycle_state] ?? c.lifecycle_state : <span className="text-text-muted">—</span>}</td>
                <td className="px-2 py-1"><div className="flex flex-wrap gap-0.5">{(c?.events ?? []).map((t) => <EventBadge key={t} t={t} />)}</div></td>
                {(['pct_5d', 'pct_20d', 'pct_60d'] as const).map((k) => {
                  const v = val({ w, c }, k)
                  return <td key={k} className={cn('px-2 py-1 text-right', NUM, pctCls(v))}>{fmtPct(v)}</td>
                })}
                {(['lu10', 'lu20', 'lu60'] as const).map((k) => (
                  <td key={k} className={cn('px-2 py-1 text-right', NUM)}>{val({ w, c }, k) ?? '—'}</td>
                ))}
                <td className={cn('px-2 py-1 text-right', NUM, board ? 'text-up' : 'text-text-muted')}>{board || '—'}</td>
                <td className={cn('px-2 py-1 text-right', NUM)}>{val({ w, c }, 'high') ?? '—'}</td>
                <td className={cn('px-2 py-1 text-right text-text-secondary', NUM)}>
                  {val({ w, c }, 'amount') != null ? `${(val({ w, c }, 'amount') as number).toFixed(1)}亿` : '—'}
                </td>
                <td className={cn('px-2 py-1 text-right text-text-muted', NUM)}>{w.added_date.slice(5)}</td>
                <td className="px-2 py-1 text-right">
                  <div className="flex items-center justify-end gap-1.5">
                    {onResearch && (
                      <button onClick={() => onResearch(w.code, w.name)} className="text-[11px] text-purple-300 hover:underline">关联研究</button>
                    )}
                    {!readOnly && (
                      <button disabled={busy === w.code} title="移出观察池（之前那些天的记录保留；它的观察池同板块自动关联一起删）"
                              onClick={() => onRemove(w)} className="text-text-muted hover:text-down"><X className="w-3 h-3" /></button>
                    )}
                  </div>
                </td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}
