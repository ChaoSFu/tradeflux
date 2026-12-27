import client from './client'
import type { PopularityOverviewResponse, PopularityStock } from '@/types'

export const fetchPopularityOverview = () =>
  client.get<PopularityOverviewResponse>('/popularity/overview').then((r) => r.data)

type PopularitySummary = Pick<PopularityOverviewResponse, 'date' | 'effects' | 'new_count' | 'exit_count' | 'close_confirmed'>

export const fetchPopularitySummary = (asOf: string) =>
  client.get<PopularitySummary>('/popularity/summary', { params: { as_of: asOf } }).then((r) => r.data)

type PopularityStockSnapshot = Pick<PopularityStock, 'code' | 'name' | 'rank' | 'sector_name' | 'amount' | 'pct_change' | 'turnover_rate'>
  & { date: string }

export const fetchPopularityStock = (code: string) =>
  client.get<PopularityStockSnapshot>(`/popularity/stocks/${code}`).then((r) => r.data)
