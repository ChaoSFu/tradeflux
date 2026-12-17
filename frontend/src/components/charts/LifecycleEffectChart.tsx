import { useCallback, useMemo, useState } from 'react'
import {
  ComposedChart, Area, Bar, Line, XAxis, YAxis, CartesianGrid, Tooltip,
  ResponsiveContainer, ReferenceLine,
} from 'recharts'
import { format } from 'date-fns'
import { cn } from '@/utils/cn'
import { LIFECYCLE_ZH } from '@/lib/lifecycle'
import type { LifecycleSeriesPoint, LifecycleTodayEstimate } from '@/api/stocks'
import type { LimitMoveTrendPoint, MarketHistoryPoint } from '@/types'

/**
 * 逐日赚钱效应,按**生命周期状态**分组。
 *
 * 每一条线读作:「昨天处于该状态的票,今天平均涨了多少」。
 *
 * 换掉了旧的四条(昨日涨停龙头/震荡/走弱/破位)——那四组按 `Stock.phase` 分,
 * 只是"收盘价在哪条均线下面"的单日快照,一只刚断板正在修复的票和一只连跌十天
 * 的老龙都可能被叫「震荡龙头」。
 *
 * **均值不是中位数**:这条线要跟「强势股均涨幅」那条可比,而那条一直是均值。
 */
/** 顺序按生命周期推进方向（跟 STATE_ORDER 一致），不是按颜色好看 */
export const LIFECYCLE_LINES: { state: string; color: string; dash?: string }[] = [
  { state: 'STREAKING',       color: '#FF4560' },
  { state: 'BROKEN',          color: '#FB923C', dash: '5 2' },
  { state: 'REPAIRING',       color: '#F59E0B', dash: '4 2' },
  { state: 'CROSS_SUCCESS',   color: '#E879F9' },
  { state: 'CROSS_WEAKENING', color: '#5EA6FF', dash: '3 3' },
  { state: 'CROSS_FAILED',    color: '#26C281', dash: '2 4' },
  { state: 'FADED',           color: '#737A96', dash: '1 3' },
]

/**
 * 默认亮着的三条：刚断板 → 修复中 → 穿越成功（用户 2026-09-11 定）。
 *
 * 这三条是断板之后的同一条链路：断了、在修、修成了。每天要看的就是这条链路上
 * 每一环今天赚不赚钱。基线「强势股均涨幅」也默认收起——七条全开会糊成一团。
 * 其余的点图例就能加回来，**只是默认收起，不是没有**。
 */
export const LIFECYCLE_DEFAULT_ON = new Set(['BROKEN', 'REPAIRING', 'CROSS_SUCCESS'])
const LINES = LIFECYCLE_LINES
const DEFAULT_ON = LIFECYCLE_DEFAULT_ON
const C_MAIN = '#5EA6FF'
const L_MAIN = '强势股均涨幅'
/**
 * 叠加跌停家数（2026-11-17 用户要的）：跟涨跌停分析页「历史走势」、顶栏「跌停 · 极端做空」
 * 同一份数（本系统判定、非 ST）。画成柱子、走右轴——单位是「只」，跟左边的涨幅 % 不能共用
 * 一根轴。2026-11-30 起默认显示（用户要的），点图例可以收起。
 *
 * 2026-12-17 加了涨停家数（用户要的）：同一个接口同一份口径，柱子在「跌停 / 涨停」之间切换，
 * 一次只画一种。**默认跌停、不记上次的选择**——每次打开都从跌停开始。
 */
type LimitKind = 'down' | 'up'
const LIMIT_META: Record<LimitKind, { label: string; short: string; color: string; tick: string; text: string }> = {
  down: { label: '跌停家数', short: '跌停', color: '#26C281', tick: '#4B8F6E', text: 'text-down' },
  up:   { label: '涨停家数', short: '涨停', color: '#FF4560', tick: '#B5525F', text: 'text-up' },
}
/** 柱子的 dataKey / 显隐 key，固定不随切换变：切到涨停不会把「收起」状态弄丢 */
const K_LIMIT = '__limit'
const zh = (st: string) => LIFECYCLE_ZH[st] ?? st

/**
 * 震荡组（2026-11-30 用户定）：刚断板、修复中、成功后走弱、修复失败。
 * 刚断板 / 修复中当天没有成员时，那一点不再按 0 画（0 体现不了那天的赚亏效应），改用震荡组均值——
 * 昨天处于这四个状态的**全部**票、今天的平均涨幅。四组成员互不重叠，所以就是按 n 加权的各组均值。
 * 震荡组也一只都没有时才退回 0。替代的点图上画空心圈、悬停写明，不冒充那一组的真实值。
 */
const OSC_STATES = ['BROKEN', 'REPAIRING', 'CROSS_WEAKENING', 'CROSS_FAILED']
const OSC_FALLBACK = new Set(['BROKEN', 'REPAIRING'])

function oscAvg(values: LifecycleSeriesPoint['values']): { avg: number; n: number } | null {
  let sum = 0, n = 0
  for (const st of OSC_STATES) {
    const v = values[st]
    if (v && v.n > 0 && v.avg != null) { sum += v.avg * v.n; n += v.n }
  }
  return n ? { avg: Math.round((sum / n) * 100) / 100, n } : null
}

interface Row {
  date: string
  [k: string]: string | number | null
}

export function LifecycleEffectChart({ series, history, todayEstimate, limitTrend }: {
  series: LifecycleSeriesPoint[]
  history: MarketHistoryPoint[]
  /** 未收盘时的当日估算。**它不在 series 里**——盘中价不能进跨日统计 */
  todayEstimate?: LifecycleTodayEstimate | null
  /** 每日涨跌停家数（/stocks/limit-moves/trend），跌停数 / 涨停数二选一做叠加 */
  limitTrend?: LimitMoveTrendPoint[]
}) {
  // 默认收起 DEFAULT_ON 之外的线，基线也收起；涨跌停柱默认显示。用 zh(state) 作 key，跟图例/dataKey 一致
  const [hidden, setHidden] = useState<Set<string>>(
    () => new Set([L_MAIN, ...LINES.filter((l) => !DEFAULT_ON.has(l.state)).map((l) => zh(l.state))]))
  const toggle = useCallback((k: string) => setHidden((p) => {
    const n = new Set(p); n.has(k) ? n.delete(k) : n.add(k); return n
  }), [])
  const [limitKind, setLimitKind] = useState<LimitKind>('down')
  const lm = LIMIT_META[limitKind]
  // 点「跌停 / 涨停」就是要看那组柱子：柱子收着的话顺手打开
  const pickLimit = useCallback((k: LimitKind) => {
    setLimitKind(k)
    setHidden((p) => { if (!p.has(K_LIMIT)) return p; const n = new Set(p); n.delete(K_LIMIT); return n })
  }, [])

  // 只画实际出现过的状态。**没出现过就不给图例**——一条永远空着的线，
  // 跟"这个状态今天是 0"看起来一样
  // 估算点也算「出现过」：只有它有数据的状态，图例上也该给得出来
  const present = useMemo(
    () => LINES.filter((l) => series.some((p) => p.values[l.state])
                          || !!todayEstimate?.values[l.state]),
    [series, todayEstimate])

  const rows = useMemo<Row[]>(() => {
    const avgByDate = new Map(history.map((h) => [h.date.slice(0, 10), h.strong_pool_avg_pct]))
    const limitByDate = new Map((limitTrend ?? []).map((t) =>
      [t.date.slice(0, 10), limitKind === 'down' ? t.limit_down_count : t.limit_up_count]))
    // 估算点拼在末尾。**它是另一种东西**（盘中价 vs 收盘价），所以带个标记，
    // tooltip 上要说出来——不说就是拿盘中价冒充当日结果
    const all: (LifecycleSeriesPoint & { __est?: true })[] =
      todayEstimate ? [...series, { ...todayEstimate, __est: true as const }] : series
    return all.map((p) => {
      const r: Row = { date: format(new Date(p.trade_date), 'MM/dd') }
      r.__est = ('__est' in p && p.__est) ? 1 : 0
      r[L_MAIN] = avgByDate.get(p.trade_date) ?? null
      // 没有那天的涨跌停数就是 null（不画柱子），不当 0
      r[K_LIMIT] = limitByDate.get(p.trade_date) ?? null
      const osc = oscAvg(p.values)
      for (const l of present) {
        // 当天没有该状态的票：刚断板 / 修复中用震荡组均值顶上（见 OSC_STATES），其余照旧按 0 画。
        // 数据层不撒谎：后端那边"没有该状态"就是没有这个 key，这里只是展示层填值，n 一起带进
        // tooltip——n0 就是"当天这组没人"，__fb 记着用的是震荡组多少只票的均值
        const v = p.values[l.state]
        const k = zh(l.state)
        if (!v && OSC_FALLBACK.has(l.state) && osc) {
          r[k] = osc.avg
          r[`${k}__fb`] = osc.n
        } else {
          r[k] = v?.avg ?? 0
        }
        r[`${k}__n`] = v?.n ?? 0
      }
      return r
    })
  }, [series, history, present, todayEstimate, limitTrend, limitKind])
  const hasLimit = !!limitTrend?.length
  const limitOff = !hasLimit || hidden.has(K_LIMIT)

  if (!series.length) {
    return <div className="h-64 flex items-center justify-center text-text-muted text-sm">
      暂无逐日数据
    </div>
  }

  return (
    <div>
      <div className="h-64">
        <ResponsiveContainer width="100%" height="100%">
          <ComposedChart data={rows} margin={{ top: 8, right: 8, left: 0, bottom: 0 }}>
            <defs>
              <linearGradient id="gradLifeMain" x1="0" y1="0" x2="0" y2="1">
                <stop offset="5%" stopColor={C_MAIN} stopOpacity={0.25} />
                <stop offset="95%" stopColor={C_MAIN} stopOpacity={0} />
              </linearGradient>
            </defs>
            <CartesianGrid strokeDasharray="3 3" stroke="#262D40" vertical={false} />
            <XAxis dataKey="date" tick={{ fill: '#737A96', fontSize: 10 }}
                   axisLine={false} tickLine={false}
                   interval="preserveStartEnd" minTickGap={28} />
            <YAxis tick={{ fill: '#737A96', fontSize: 10 }} axisLine={false}
                   tickLine={false} width={44}
                   tickFormatter={(v: number) => `${v > 0 ? '+' : ''}${v.toFixed(0)}%`} />
            {/* 涨跌停家数的右轴：只在叠加时出现，刻度颜色跟当前柱子走 */}
            <YAxis yAxisId="ld" orientation="right" tick={{ fill: lm.tick, fontSize: 10 }} axisLine={false}
                   tickLine={false} width={30} allowDecimals={false} hide={limitOff} />
            <ReferenceLine y={0} stroke="#3A4258" />
            <Bar yAxisId="ld" dataKey={K_LIMIT} name={lm.label} fill={lm.color} fillOpacity={0.4} barSize={6}
                 isAnimationActive={false} hide={limitOff} />
            {/* offset 拉开一点、允许溢出绘图区：贴着光标画会正好压在刚才
                悬停的那几条线上 */}
            <Tooltip content={<Tip present={present} limitKind={limitKind} />} offset={24}
                     allowEscapeViewBox={{ x: false, y: true }}
                     wrapperStyle={{ zIndex: 30 }} />
            <Area type="monotone" dataKey={L_MAIN} stroke={C_MAIN} fill="url(#gradLifeMain)"
                  strokeWidth={2} dot={false} activeDot={{ r: 4 }} connectNulls
                  hide={hidden.has(L_MAIN)} />
            {present.map((l) => (
              // 空组已经在上面填好了，这里不会再有 null；connectNulls 保留
              // 只是为了万一后端某天真给出 null 时不画一段假的。
              // 用震荡组均值顶上的点画空心圈：一眼看得出那天这组其实没人
              <Line key={l.state} type="monotone" dataKey={zh(l.state)} stroke={l.color}
                    strokeWidth={1.5} strokeDasharray={l.dash}
                    dot={(props: { cx?: number; cy?: number; index?: number; payload?: Row }) => {
                      const fb = props.payload?.[`${zh(l.state)}__fb`]
                      return fb != null && props.cx != null && props.cy != null
                        ? <circle key={`fb-${l.state}-${props.index}`} cx={props.cx} cy={props.cy} r={3}
                                  fill="#0B0F19" stroke={l.color} strokeWidth={1.5} />
                        : <g key={`nd-${l.state}-${props.index}`} />
                    }}
                    activeDot={{ r: 3 }} connectNulls={false}
                    hide={hidden.has(zh(l.state))} />
            ))}
          </ComposedChart>
        </ResponsiveContainer>
      </div>

      <div className="flex flex-wrap justify-center gap-x-4 gap-y-1 pt-1">
        {[{ key: L_MAIN, label: L_MAIN, color: C_MAIN, area: true },
          ...present.map((l) => ({ key: zh(l.state), label: zh(l.state), color: l.color, dash: l.dash, area: false })),
          ...(hasLimit ? [{ key: K_LIMIT, label: lm.label, color: lm.color, area: false, bar: true }] : [])]
          .map((it) => {
            const off = hidden.has(it.key)
            const btn = (
              <button key={it.key} onClick={() => toggle(it.key)}
                      className={cn('flex items-center gap-1.5 text-xs select-none transition-opacity',
                        off ? 'opacity-25 hover:opacity-50' : 'hover:opacity-75')}
                      title={off ? `显示 ${it.label}` : `隐藏 ${it.label}`}>
                <svg width="20" height="10" className="shrink-0">
                  {'bar' in it
                    ? <rect x="7" y="1" width="6" height="9" fill={it.color} fillOpacity={0.5} />
                    : <line x1="0" y1="5" x2="20" y2="5" stroke={it.color} strokeWidth={2}
                            strokeDasharray={'dash' in it ? it.dash : undefined} />}
                </svg>
                <span className="text-text-secondary">{it.label}</span>
              </button>
            )
            if (!('bar' in it)) return btn
            // 柱子图例后面跟一对「跌停 / 涨停」：点图例是收起 / 显示，点这对是换柱子
            return (
              <span key={it.key} className="flex items-center gap-1.5">
                {btn}
                <span className="flex rounded border border-bg-border overflow-hidden text-[11px] leading-4">
                  {(['down', 'up'] as const).map((k) => (
                    <button key={k} onClick={() => pickLimit(k)}
                            title={`柱子显示${LIMIT_META[k].label}`}
                            className={cn('px-1.5 select-none transition-colors',
                              limitKind === k
                                ? (k === 'down' ? 'bg-down/20 text-down' : 'bg-up/20 text-up')
                                : 'text-text-muted hover:text-text-secondary')}>
                      {LIMIT_META[k].short}
                    </button>
                  ))}
                </span>
              </span>
            )
          })}
      </div>
    </div>
  )
}

interface TipProps {
  active?: boolean
  label?: string
  payload?: { dataKey: string; value: number | null; color: string; payload: Row }[]
  present: { state: string }[]
  limitKind: LimitKind
}

function Tip({ active, label, payload, present, limitKind }: TipProps) {
  if (!active || !payload?.length) return null
  const row = payload[0].payload
  const lm = LIMIT_META[limitKind]
  const lim = payload.find((p) => p.dataKey === K_LIMIT)
  payload = payload.filter((p) => p.dataKey !== K_LIMIT)
  // **按赚钱效应从大到小。** 图例顺序是生命周期推进方向，那是为了看懂"这条线是
  // 哪一档"；而悬停时要回答的是"这天谁涨得最多"，两件事排序依据不同。
  // 空值沉底——「那天这组没有成员」不是「最低」
  const rows = [...payload].sort((a, b) => {
    const av = a.value, bv = b.value
    if (av === null && bv === null) return 0
    if (av === null) return 1
    if (bv === null) return -1
    return bv - av
  })
  return (
    // 背景必须是**实心**的：这块浮在折线上面，透出来就看不清了。
    // 这里原来写的是 `bg-bg-surface`——tailwind 配置里根本没有 surface 这个色阶，
    // 那个类什么都不生成，于是 tooltip 一直是全透明的，线直接从底下穿过去。
    // 同一个不存在的类当时还写在另外四处（V2 头部/侧栏、KPI 格子），一并改掉了。
    <div className="bg-bg-elevated border border-bg-border rounded px-2.5 py-1.5
                    text-[11px] space-y-0.5 shadow-xl shadow-black/50">
      <div className="text-text-primary font-medium">
        {label}
        {row.__est === 1 && (
          <span className="ml-1.5 text-warn font-normal">盘中估算 · 未收盘</span>
        )}
      </div>
      {rows.map((p) => {
        const n = row[`${p.dataKey}__n`]
        const fb = row[`${p.dataKey}__fb`]
        return (
          <div key={p.dataKey} className="flex items-center gap-1.5 whitespace-nowrap">
            <span className="w-1.5 h-1.5 rounded-full shrink-0"
                  style={{ background: p.color }} />
            <span className="text-text-secondary">{p.dataKey}</span>
            <span className="font-mono tabular-nums ml-auto"
                  style={{ color: (p.value ?? 0) >= 0 ? '#FF4560' : '#26C281' }}>
              {p.value === null ? '—' : `${p.value > 0 ? '+' : ''}${p.value.toFixed(2)}%`}
            </span>
            {/* **n 一起给。** n=1 那天是一只票的涨幅，画成线跟 n=20 一样权威；
                n0 是"当天这组没人"，图上那个 0 不是"不赚不亏" */}
            {typeof fb === 'number' ? (
              <span className="font-mono text-warn/70"
                    title="这天这组没有成员，用震荡组（刚断板 + 修复中 + 成功后走弱 + 修复失败）全部票的平均涨幅顶上">
                无成员·震荡均值 n{fb}
              </span>
            ) : typeof n === 'number' && (
              <span className={cn('font-mono',
                n === 0 ? 'text-warn/70' : 'text-text-muted/70')}>
                {n === 0 ? '无成员' : `n${n}`}
              </span>
            )}
          </div>
        )
      })}
      {present.length === 0 && <div className="text-text-muted">没有分状态数据</div>}
      {lim && (
        <div className="flex items-center gap-1.5 whitespace-nowrap border-t border-bg-border pt-0.5 mt-0.5">
          <span className="w-1.5 h-2 shrink-0" style={{ background: lm.color, opacity: 0.6 }} />
          <span className="text-text-secondary">{lm.label}</span>
          <span className={cn('font-mono tabular-nums ml-auto', lm.text)}>{lim.value == null ? '—' : `${lim.value} 只`}</span>
          {row.__est === 1 && lim.value != null && <span className="text-warn/80">盘中</span>}
        </div>
      )}
    </div>
  )
}
