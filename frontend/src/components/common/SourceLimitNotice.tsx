import { useQuery } from '@tanstack/react-query'
import { AlertTriangle } from 'lucide-react'
import { fetchSourceLimits } from '@/api/admin'

export const SOURCE_LIMITS_QUERY_KEY = ['source-limits'] as const

export function useSourceLimits(fast = false) {
  const { data } = useQuery({
    queryKey: SOURCE_LIMITS_QUERY_KEY,
    queryFn: fetchSourceLimits,
    staleTime: 5_000,
    refetchInterval: fast ? 5_000 : 30_000,
  })
  const active = (iso?: string | null) => (iso && Date.parse(iso) > Date.now()) ? iso : null
  return { cooldown: active(data?.cooldown_until), quota: active(data?.board_quota.retry_at), usage: data?.board_quota }
}

function fmtRetry(iso: string) {
  return new Date(iso).toLocaleString('zh-CN', {
    timeZone: 'Asia/Shanghai', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
  })
}

export function SourceLimitNotice({ limits }: { limits: ReturnType<typeof useSourceLimits> }) {
  const { cooldown, quota, usage } = limits
  if (!cooldown && !quota) return null
  return (
    <div role="status" className="rounded border border-warn/40 bg-warn/10 px-3 py-2 text-[11px] leading-relaxed text-warn">
      <div className="flex items-center gap-1.5 font-semibold">
        <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
        {cooldown ? '东财选股受限，正在冷却' : '板块选股已达本地调用上限'}
      </div>
      {cooldown && <p>个股和板块选股请求已暂停；最早 {fmtRetry(cooldown)}（北京时间）可再试。</p>}
      {quota && usage && (
        <p>板块选股近 {usage.window_seconds / 60} 分钟已用 {usage.used}/{usage.limit} 次；
          最早 {fmtRetry(quota)}（北京时间）释放额度。</p>
      )}
      <p className="mt-0.5 text-text-secondary">
        板块收盘数据可能尚未补齐，请勿连续重试。此限制只影响选股接口，原板块列表和历史回填仍可独立运行。
      </p>
    </div>
  )
}
