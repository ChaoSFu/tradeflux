import { Outlet, useLocation } from 'react-router-dom'
import { Sidebar } from './Sidebar'
import { Header } from './Header'
import { MarketStateBar } from './MarketStateBar'

const TITLES: Record<string, string> = {
  '/': '主页 Home',
  '/market-recap': '每日复盘 Daily Recap',
  '/market-trend': '大盘趋势 Market Trend',
  '/strong': '强势股概览 Strong Overview',
  '/stocks': '活跃股池 Active Pool',
  '/watchlist': '重点监控 Regulatory Monitor',
  '/sector-config': '板块展示配置 Sector Config',
  '/pool-config': '股池 Prompt 配置 Pool Config',
  '/data-health': '数据体检 Data Health',
  '/sector-trend': '板块趋势 Sector Trend',
  '/sector-emotion': '情绪板块 Sector Emotion',
  '/sector-ranking': '板块涨幅排名 Sector Ranking',
  '/limit-moves-analysis': '涨跌停分析 Limit Moves Analysis',
  '/large-cap': '大市值概览 Large Cap Monitor',
  '/popularity': '人气股概览',
  '/weak-to-strong-radar': '弱转强雷达 Weak-to-Strong Radar',
  '/weak-to-strong-radar/guide': '实现说明 · 弱转强雷达',
}

export function Layout() {
  const { pathname } = useLocation()
  const title = TITLES[pathname] ?? TITLES[pathname.split('/').slice(0, 2).join('/')] ?? 'TradeFlux'

  return (
    <div className="flex h-screen overflow-hidden bg-bg-base">
      <Sidebar />
      <div className="flex flex-col flex-1 min-w-0 overflow-hidden">
        <Header title={title} />
        <main className="flex-1 overflow-auto p-5">
          {/* 主页是纯介绍页，不展示市场情绪条 */}
          {pathname !== '/' && <MarketStateBar />}
          <Outlet />
        </main>
      </div>
    </div>
  )
}
