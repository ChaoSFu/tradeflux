import { useMemo } from 'react'
import { useQuery } from '@tanstack/react-query'
import { fetchLeaderCycle } from '@/api/stocks'
import { shownState } from '@/lib/lifecycle'

/**
 * code → 今天的生命周期状态。只有高标池的票有；在池里但重算不出周期的给 NO_CYCLE
 * （跟「数据不足」分开，两者都归「未分类」）。
 *
 * **还没取到、或者取失败，返回 null**：调用方别把「没取到」当成「不在高标池」显示出去。
 *
 * queryKey 跟 LeaderCyclePanel / 首页生命周期卡共用，同一份缓存，不多打接口。
 * 2026-12-08 从 StockPool.tsx 抽出来，板块展开表、板块情绪页、个股详情一起用。
 */
export function useLifecycleStates(): Map<string, string> | null {
  const { data } = useQuery({
    queryKey: ['leader-cycle'],
    queryFn: () => fetchLeaderCycle(),
    staleTime: 10 * 60 * 1000,
  })
  return useMemo(() => {
    if (!data) return null
    const m = new Map<string, string>()
    // shownState：盘前当日判不出时退回 last_valid_state（见 lib/lifecycle）
    for (const r of [...(data.running ?? []), ...(data.broken ?? [])]) m.set(r.code, shownState(r))
    for (const u of data.unresolved ?? []) m.set(u.code, 'NO_CYCLE')
    return m
  }, [data])
}
