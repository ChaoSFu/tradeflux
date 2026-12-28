import client from './client'
import type { PopularityOverviewResponse, PopularityStock } from '@/types'

export const fetchPopularityOverview = (asOf?: string) =>
  client.get<PopularityOverviewResponse>('/popularity/overview', { params: { as_of: asOf } }).then((r) => r.data)

type PopularitySummary = Pick<PopularityOverviewResponse, 'date' | 'effects' | 'new_count' | 'exit_count' | 'close_confirmed' | 'target_feedback' | 'core_premium' | 'sector_moves'>

export const fetchPopularitySummary = (asOf: string) =>
  client.get<PopularitySummary>('/popularity/summary', { params: { as_of: asOf } }).then((r) => r.data)

export type PopularityStockSnapshot = Pick<PopularityStock, 'code' | 'name' | 'rank' | 'sector_name' | 'amount' | 'pct_change' | 'turnover_rate'>
  & { date: string; rank_change: number | null; calendar_behind: boolean
      windows: Record<5 | 20, { covered: number; sessions: number; appearances: number }>
      trend: { date: string; rank: number | null; status: 'ranked' | 'unranked' | 'missing' }[] }

export const fetchPopularityStock = (code: string) =>
  client.get<PopularityStockSnapshot>(`/popularity/stocks/${code}`).then((r) => r.data)
