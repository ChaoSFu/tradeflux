import { useState, useEffect, useRef } from 'react'
import { NavLink } from 'react-router-dom'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import {
  triggerUpdate, fetchUpdateStatus,
  triggerSyncBoards, fetchSyncBoardsStatus,
  fetchSchedulerStatus, fetchLastUpdateStatus,
  fetchJobDurations,
} from '@/api/admin'
import type { UpdateStatus, SchedulerStatus, LastUpdateStatus, JobDurationKey } from '@/api/admin'

// 秒数格式化成"30秒"/"1分5秒"这种展示文案
function formatSecs(secs: number): string {
  const s = Math.round(secs)
  return s >= 60 ? `${Math.floor(s / 60)}分${s % 60}秒` : `${s}秒`
}
import {
  Download, CheckCircle, XCircle,
  ChevronDown, ChevronUp, Settings2, Layers, AlertTriangle, SlidersHorizontal,
  LogIn, LogOut, User, Lock, RefreshCw, Stethoscope,
} from 'lucide-react'
import { fetchAuditReport } from '@/api/dataAudit'
import { SourceLimitNotice, SOURCE_LIMITS_QUERY_KEY, useSourceLimits } from '@/components/common/SourceLimitNotice'
import { cn } from '@/utils/cn'
import { useAuthStore } from '@/store/auth'
import { LoginModal } from '@/components/auth/LoginModal'

// ── 单个任务日志抽屉 ──────────────────────────────────────────────────────────

interface JobPanelProps {
  label: string
  icon: React.ReactNode
  status: UpdateStatus | null
  isRunning: boolean
  isDone: boolean
  isError: boolean
  onTrigger: () => void
  description: string
  estimatedTime: string
  locked?: boolean  // 未登录时锁定
  onLockedClick?: () => void  // 点击「需要登录」→ 弹出登录框
}

function JobPanel({
  label, icon, status, isRunning, isDone, isError,
  onTrigger, description, estimatedTime, locked = false, onLockedClick,
}: JobPanelProps) {
  const [showLog, setShowLog] = useState(false)
  const logRef = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (logRef.current) logRef.current.scrollTop = logRef.current.scrollHeight
  }, [status?.log_lines])

  return (
    <div className="border-b border-bg-border/30 last:border-0">
      {/* 任务头部 */}
      <div className="flex items-start gap-3 px-4 py-3">
        <div className={cn(
          'mt-0.5 shrink-0',
          isRunning ? 'text-accent animate-spin' : isDone ? 'text-up' : isError ? 'text-down' : 'text-text-muted',
        )}>
          {isRunning ? <RefreshCw className="w-3.5 h-3.5" /> :
           isDone    ? <CheckCircle className="w-3.5 h-3.5" /> :
           isError   ? <XCircle className="w-3.5 h-3.5" /> :
           icon}
        </div>

        <div className="flex-1 min-w-0">
          <div className="flex items-center justify-between gap-2">
            <span className="text-xs font-semibold text-text-primary">{label}</span>
            <span className="text-[10px] text-text-muted shrink-0">{estimatedTime}</span>
          </div>
          <p className="text-[10px] text-text-muted mt-0.5 leading-relaxed">{description}</p>

          {/* 状态消息 */}
          {status?.message && (
            <p className={cn(
              'text-[10px] mt-1 truncate',
              isError ? 'text-down' : isRunning ? 'text-accent' : 'text-text-secondary',
            )}>
              {status.message}
            </p>
          )}

          {/* 上次运行时间 + 耗时 */}
          {status?.started_at && (
            <p className="text-[10px] text-text-muted mt-0.5">
              {(() => {
                const start = new Date(status.started_at)
                const timeStr = start.toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
                if (status.finished_at) {
                  const end = new Date(status.finished_at)
                  const secs = Math.round((end.getTime() - start.getTime()) / 1000)
                  const dur = secs >= 60 ? `${Math.floor(secs / 60)}分${secs % 60}秒` : `${secs}秒`
                  return `上次运行 ${timeStr}，耗时 ${dur}`
                }
                return `开始于 ${timeStr}`
              })()}
            </p>
          )}
        </div>

        {/* 操作按钮 */}
        <div className="flex items-center gap-1 shrink-0">
          {status && status.status !== 'idle' && (
            <button
              onClick={() => setShowLog(v => !v)}
              className="p-1 rounded text-text-muted hover:text-text-primary hover:bg-bg-elevated transition-colors"
              title={showLog ? '收起日志' : '查看日志'}
            >
              {showLog ? <ChevronUp className="w-3 h-3" /> : <ChevronDown className="w-3 h-3" />}
            </button>
          )}
          {locked ? (
            <button
              onClick={onLockedClick}
              className="flex items-center gap-1 text-[10px] px-2 py-1 rounded text-warn bg-warn/10 border border-warn/30 hover:bg-warn/20 transition-colors"
              title="点击登录后即可手动触发"
            >
              <Lock className="w-3 h-3" />
              需要登录
            </button>
          ) : (
            <button
              onClick={onTrigger}
              disabled={isRunning}
              className={cn(
                'text-[10px] px-2 py-1 rounded transition-colors font-medium whitespace-nowrap',
                isRunning
                  ? 'bg-bg-elevated text-text-muted cursor-not-allowed'
                  : isDone
                    ? 'bg-up/15 text-up border border-up/30 hover:bg-up/25'
                    : isError
                      ? 'bg-down/15 text-down border border-down/30 hover:bg-down/25'
                      : 'bg-accent/15 text-accent border border-accent/30 hover:bg-accent/25',
              )}
            >
              {isRunning ? '运行中…' : isDone ? '再次运行' : isError ? '重试' : '立即运行'}
            </button>
          )}
        </div>
      </div>

      {/* 日志抽屉 */}
      {showLog && status && (
        <div
          ref={logRef}
          className="max-h-48 overflow-y-auto font-mono text-[10px] text-text-muted px-4 pb-3 space-y-0.5"
          style={{ background: 'rgba(0,0,0,0.2)' }}
        >
          {status.log_lines.length === 0 ? (
            <div className="py-2">等待输出…</div>
          ) : (
            status.log_lines.map((line, i) => (
              <div key={i} className={cn(
                'leading-relaxed',
                line.includes('✅') || line.includes('成功') ? 'text-up' :
                line.includes('❌') || line.includes('失败') ? 'text-down' :
                line.includes('⚠')                          ? 'text-warn' :
                line.startsWith('  ')                       ? 'text-text-muted' : 'text-text-secondary',
              )}>
                {line}
              </div>
            ))
          )}
        </div>
      )}
    </div>
  )
}

// ── 数据更新入口（整合按钮 + 下拉面板）────────────────────────────────────────

export function DataUpdateMenu({ onRequestLogin }: { onRequestLogin: () => void }) {
  const qc = useQueryClient()
  const [open, setOpen] = useState(false)
  const [toast, setToast] = useState<string | null>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const { isLoggedIn } = useAuthStore()

  // 未登录时点击「需要登录 / 去登录」→ 收起面板并弹出登录框
  const requestLogin = () => {
    setOpen(false)
    onRequestLogin()
  }

  // 最近10次实际运行耗时的滚动平均（手动+定时触发共用同一份历史，比写死的
  // 静态估算准）；面板每次打开时重新拉一次，count=0（还没有历史）时用静态
  // 估算兜底文案
  const { data: durations } = useQuery({
    queryKey: ['job-durations'],
    queryFn: fetchJobDurations,
    staleTime: 60 * 1000,
    enabled: open,
  })
  const FALLBACK_ESTIMATE: Record<JobDurationKey, string> = {
    daily_update: '约 30 秒', board_meta: '约 30 秒', board_full: '约 5-8 分钟',
  }
  const estimateFor = (key: JobDurationKey): string => {
    const stat = durations?.[key]
    if (stat?.count && stat.avg_secs != null) return `约${formatSecs(stat.avg_secs)}（近${stat.count}次均值）`
    return FALLBACK_ESTIMATE[key]
  }

  // ── 每日更新任务 ────────────────────────────────────────────────────────────
  const [updatePolling, setUpdatePolling] = useState(false)
  const [updateStatus, setUpdateStatus] = useState<UpdateStatus | null>(null)
  const [syncPolling, setSyncPolling] = useState(false)
  const sourceLimits = useSourceLimits(open || updatePolling || syncPolling)
  const sourceLimited = Boolean(sourceLimits.cooldown || sourceLimits.quota)

  useEffect(() => {
    if (!updatePolling) return
    const id = setInterval(async () => {
      try {
        const s = await fetchUpdateStatus()
        setUpdateStatus(s)
        if (s.status !== 'running') {
          setUpdatePolling(false)
          if (s.status === 'done') qc.invalidateQueries()
          else qc.invalidateQueries({ queryKey: SOURCE_LIMITS_QUERY_KEY })
          // 更新完成后刷新持久化状态
          fetchLastUpdateStatus().then(setLastUpdate).catch(() => {})
        }
      } catch { setUpdatePolling(false) }
    }, 1000)
    return () => clearInterval(id)
  }, [updatePolling, qc])

  // ── 板块同步任务 ────────────────────────────────────────────────────────────
  const [syncStatus, setSyncStatus] = useState<UpdateStatus | null>(null)
  const [schedulerStatus, setSchedulerStatus] = useState<SchedulerStatus | null>(null)
  const [lastUpdate, setLastUpdate] = useState<LastUpdateStatus | null>(null)

  // ── 挂载时拉取初始状态，若已在运行则自动启动轮询 ─────────────────────────────
  useEffect(() => {
    fetchUpdateStatus().then(s => {
      setUpdateStatus(s)
      // 页面刷新/导航回来时，若后端任务仍在运行，自动接续轮询
      if (s.status === 'running') setUpdatePolling(true)
    }).catch(() => {})
    fetchSyncBoardsStatus().then(s => {
      setSyncStatus(s)
      if (s.status === 'running') setSyncPolling(true)
    }).catch(() => {})
    fetchSchedulerStatus().then(setSchedulerStatus).catch(() => {})
    fetchLastUpdateStatus().then(setLastUpdate).catch(() => {})
  }, [])

  useEffect(() => {
    if (!syncPolling) return
    const id = setInterval(async () => {
      try {
        const s = await fetchSyncBoardsStatus()
        setSyncStatus(s)
        if (s.status !== 'running') {
          setSyncPolling(false)
          qc.invalidateQueries({ queryKey: SOURCE_LIMITS_QUERY_KEY })
          if (s.status === 'done') qc.invalidateQueries({ queryKey: ['data-audit-report'] })
        }
      } catch { setSyncPolling(false) }
    }, 1000)
    return () => clearInterval(id)
  }, [syncPolling, qc])

  // ── 关闭菜单（点击外部）────────────────────────────────────────────────────
  useEffect(() => {
    const handler = (e: MouseEvent) => {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setOpen(false)
      }
    }
    document.addEventListener('mousedown', handler)
    return () => document.removeEventListener('mousedown', handler)
  }, [])

  const showToast = (msg: string) => {
    setToast(msg)
    setTimeout(() => setToast(null), 3500)
  }

  const handleUpdate = async () => {
    if (!isLoggedIn) { showToast('请先登录后再执行数据更新'); return }
    if (updateStatus?.status === 'running') { setOpen(true); return }
    // 本地快速判断：板块同步运行中时给出提示
    if (syncStatus?.status === 'running') {
      showToast('板块同步运行中，请等待完成后再执行数据更新')
      setOpen(true)
      return
    }
    try {
      const res = await triggerUpdate(true)
      if (res.ok) {
        setUpdatePolling(true)
        setUpdateStatus({ status: 'running', started_at: null, finished_at: null, message: '启动中…', log_lines: [] })
        setOpen(true)
      } else {
        showToast(res.message)
        if (res.message.includes('运行中')) {
          const cur = await fetchUpdateStatus()
          setUpdateStatus(cur)
          setOpen(true)
          if (cur.status === 'running') setUpdatePolling(true)
        }
      }
    } catch (e: any) {
      showToast(e.message ?? '请求失败')
    }
  }

  const _doSyncBoards = async (metaOnly: boolean) => {
    if (!isLoggedIn) { showToast('请先登录后再执行板块同步'); return }
    if (syncStatus?.status === 'running') { setOpen(true); return }
    if (updateStatus?.status === 'running') {
      showToast('数据更新运行中，请等待完成后再执行板块同步')
      setOpen(true)
      return
    }
    try {
      const res = await triggerSyncBoards(metaOnly)
      if (res.ok) {
        setSyncPolling(true)
        setSyncStatus({ status: 'running', started_at: null, finished_at: null, message: '启动中…', log_lines: [] })
        setOpen(true)
      } else {
        showToast(res.message)
        if (res.message.includes('运行中')) setOpen(true)
      }
    } catch (e: any) { showToast(e.message ?? '请求失败') }
  }

  const handleSyncBoards     = () => _doSyncBoards(true)   // 行情同步（meta_only）
  const handleFullSyncBoards = () => _doSyncBoards(false)  // 全量同步

  // ── keep old body for reference: replaced by _doSyncBoards ───────────────

  const updateRunning  = updateStatus?.status === 'running'
  // 按 mode 区分：行情同步(meta) 和全量同步(full) 各自独立显示状态
  const metaSyncRunning = syncStatus?.status === 'running' && syncStatus?.mode === 'meta'
  const fullSyncRunning = syncStatus?.status === 'running' && syncStatus?.mode === 'full'
  const syncRunning     = metaSyncRunning || fullSyncRunning
  const anyRunning      = updateRunning || syncRunning

  // 按 mode 过滤状态：只给对应面板显示结果
  const metaSyncStatus = syncStatus?.mode === 'meta' || syncStatus?.status === 'idle' || !syncStatus?.mode
    ? syncStatus : null
  const fullSyncStatus = syncStatus?.mode === 'full' || syncStatus?.status === 'idle' || !syncStatus?.mode
    ? syncStatus : null

  // 最后更新：优先用持久化数据（服务重启后仍存在）
  const lastFinished = lastUpdate?.finished_at ?? updateStatus?.finished_at
  const lastResult   = lastUpdate?.status ?? updateStatus?.status
  const lastSource   = lastUpdate?.source  // 'manual' | 'scheduled'

  // 数据源 API 降级：优先取本次任务状态，回退到持久化的上次结果
  const degraded = (updateStatus?.degraded ?? lastUpdate?.degraded) ?? false
  const degradeWarnings = (updateStatus?.warnings?.length ? updateStatus.warnings : lastUpdate?.warnings) ?? []
  const lastTimeStr  = lastFinished
    ? new Date(lastFinished).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })
    : null
  const sourceLabel  = lastSource === 'scheduled' ? '定时' : lastSource === 'manual' ? '手动' : ''

  // 运行时长（秒）
  const lastDuration = (() => {
    const s = lastUpdate?.started_at
    const f = lastUpdate?.finished_at
    if (!s || !f) return null
    const sec = Math.round((new Date(f).getTime() - new Date(s).getTime()) / 1000)
    return sec >= 60 ? `${Math.floor(sec / 60)}分${sec % 60}秒` : `${sec}秒`
  })()

  // 下次调度时间
  const nextRunStr = schedulerStatus?.next_run
    ? new Date(schedulerStatus.next_run).toLocaleString('zh-CN', {
        month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit',
      })
    : null

  return (
    <div className="relative flex items-center gap-2" ref={menuRef}>
      {/* 最后更新时间 + 来源 + 结果（运行中也保持显示） */}
      {lastTimeStr && (
        <div className={cn(
          'flex items-center gap-1 text-[10px] px-2 py-0.5 rounded border',
          lastResult === 'done'
            ? 'text-up border-up/30 bg-up/5'
            : lastResult === 'error'
              ? 'text-down border-down/30 bg-down/5'
              : 'text-text-muted border-bg-border',
        )}>
          {lastResult === 'done'
            ? <CheckCircle className="w-3 h-3" />
            : lastResult === 'error'
              ? <XCircle className="w-3 h-3" />
              : null
          }
          <span>{sourceLabel && `${sourceLabel} `}{lastTimeStr}</span>
          {lastDuration && (
            <span className="opacity-60">· {lastDuration}</span>
          )}
        </div>
      )}

      {/* 数据源 API 降级告警（常驻可见，提示数据可能不完整/过时） */}
      {sourceLimited && (
        <button
          type="button"
          onClick={() => setOpen(true)}
          className="flex items-center gap-1 rounded border border-warn/40 bg-warn/10 px-2 py-0.5 text-[10px] text-warn hover:bg-warn/20"
          aria-expanded={open}
          title="查看影响范围和最早重试时间"
        >
          <AlertTriangle className="w-3 h-3" aria-hidden="true" />
          {sourceLimits.cooldown ? '选股限流' : '板块选股达限'}
        </button>
      )}
      {degraded && !anyRunning && (
        <div
          className="flex items-center gap-1 text-[10px] px-2 py-0.5 rounded border text-warn border-warn/40 bg-warn/10 cursor-help"
          title={degradeWarnings.join('\n') || '部分数据源 API 降级，数据可能不完整或过时'}
        >
          <AlertTriangle className="w-3 h-3" />
          <span>数据降级</span>
        </div>
      )}

      {/* 调度器下次执行时间（运行中也保持显示） */}
      {nextRunStr && schedulerStatus?.running && (
        <div className="flex items-center gap-1 text-[10px] px-2 py-0.5 rounded border text-text-muted border-bg-border">
          <RefreshCw className="w-2.5 h-2.5" />
          <span>定时 {nextRunStr}</span>
        </div>
      )}

      {/* Toast 提示 */}
      {toast && (
        <div className="absolute right-0 top-full mt-1.5 z-50 max-w-xs px-3 py-2 rounded-lg border border-warn/40 bg-bg-card shadow-lg text-xs text-warn">
          {toast}
        </div>
      )}

      {/* 触发按钮 */}
      <button
        onClick={() => setOpen(v => !v)}
        className={cn(
          'flex items-center gap-1.5 px-2.5 py-1 rounded text-xs font-medium transition-all border',
          anyRunning
            ? 'bg-accent/10 text-accent border-accent/30'
            : updateStatus?.status === 'done' || syncStatus?.status === 'done'
              ? 'bg-up/10 text-up border-up/30'
              : 'bg-bg-elevated text-text-secondary border-bg-border hover:text-text-primary hover:bg-bg-border',
        )}
      >
        {anyRunning
          ? <RefreshCw className="w-3 h-3 animate-spin" />
          : <Download className="w-3 h-3" />
        }
        {anyRunning ? '更新中…' : '更新数据'}
        <ChevronDown className={cn('w-3 h-3 transition-transform', open && 'rotate-180')} />
      </button>

      {/* 下拉面板 */}
      {open && (
        <div className="absolute right-0 top-full mt-1.5 z-50 w-[360px] rounded-lg border border-bg-border bg-bg-card shadow-xl overflow-hidden">
          {/* 面板标题 */}
          <div className="px-4 py-2.5 border-b border-bg-border/50 bg-bg-elevated/50">
            <p className="text-xs font-semibold text-text-primary">数据更新</p>
            <p className="text-[10px] text-text-muted mt-0.5">
              两个入口相互独立，可单独触发；建议每周运行一次板块同步
            </p>
          </div>

          {/* 未登录：登录引导横幅 */}
          {!isLoggedIn && (
            <div className="px-4 py-2.5 border-b border-warn/30 bg-warn/10 flex items-center gap-2">
              <Lock className="w-3.5 h-3.5 text-warn shrink-0" />
              <p className="text-[11px] text-warn flex-1 leading-relaxed">
                手动更新为管理能力，登录后才能触发；下方状态与日志可正常查看
              </p>
              <button
                onClick={requestLogin}
                className="shrink-0 text-[11px] px-2.5 py-1 rounded bg-accent/15 text-accent border border-accent/30 hover:bg-accent/25 transition-colors font-medium"
              >
                去登录
              </button>
            </div>
          )}

          {sourceLimited && (
            <div className="mx-3 my-2">
              <SourceLimitNotice limits={sourceLimits} />
            </div>
          )}

          {/* 数据源降级告警明细 */}
          {degraded && (
            <div className="px-4 py-2.5 border-b border-warn/30 bg-warn/10">
              <div className="flex items-center gap-1.5 text-warn">
                <AlertTriangle className="w-3.5 h-3.5" />
                <span className="text-xs font-semibold">数据源 API 降级</span>
              </div>
              <ul className="mt-1 space-y-0.5">
                {degradeWarnings.map((w, i) => (
                  <li key={i} className="text-[10px] text-warn/90 leading-relaxed">· {w}</li>
                ))}
              </ul>
              <p className="text-[10px] text-text-muted mt-1.5 leading-relaxed">
                当前涨跌停/强势池数据可能不完整或过时，请勿据此直接做交易判断；建议数据源恢复后重跑更新。
              </p>
            </div>
          )}

          {/* 每日数据更新 */}
          <JobPanel
            label="每日数据更新"
            icon={<Download className="w-3.5 h-3.5" />}
            status={updateStatus}
            isRunning={updateRunning}
            isDone={updateStatus?.status === 'done'}
            isError={updateStatus?.status === 'error'}
            onTrigger={handleUpdate}
            description="选股 API 获取候选股 → K线计算 → 更新强势池 → 刷新板块统计 → 写入复盘 → 大盘趋势数据同步 → 涨停明细归档 → 弱转强雷达板块快照/候选池发现/候选状态刷新。每日收盘后运行。"
            estimatedTime={estimateFor('daily_update')}
            locked={!isLoggedIn}
            onLockedClick={requestLogin}
          />

          {/* 板块行情同步（每日） */}
          <JobPanel
            label="板块行情同步"
            icon={<Layers className="w-3.5 h-3.5" />}
            status={metaSyncStatus}
            isRunning={metaSyncRunning}
            isDone={syncStatus?.mode === 'meta' && syncStatus?.status === 'done'}
            isError={syncStatus?.mode === 'meta' && syncStatus?.status === 'error'}
            onTrigger={handleSyncBoards}
            description="每日收盘后运行，更新板块涨跌幅/换手率/市值等行情数据（定时任务自动执行）。"
            estimatedTime={estimateFor('board_meta')}
            locked={!isLoggedIn}
            onLockedClick={requestLogin}
          />

          {/* 板块全量同步（每周） */}
          <JobPanel
            label="板块全量同步"
            icon={<Layers className="w-3.5 h-3.5" />}
            status={fullSyncStatus}
            isRunning={fullSyncRunning}
            isDone={syncStatus?.mode === 'full' && syncStatus?.status === 'done'}
            isError={syncStatus?.mode === 'full' && syncStatus?.status === 'error'}
            onTrigger={handleFullSyncBoards}
            description="每周六自动运行一次（也可手动触发），同步成份股数量及个股板块关联，兜底捕获日常同步覆盖不到的变化。"
            estimatedTime={estimateFor('board_full')}
            locked={!isLoggedIn}
            onLockedClick={requestLogin}
          />

          {/* 耗时参考 */}
          <div className="px-4 py-2 bg-bg-elevated/30 border-t border-bg-border/30">
            <p className="text-[10px] text-text-muted leading-relaxed">
              <span className="text-text-secondary font-medium">耗时参考</span>（基于日志实测）：
              拉取行情 ~23s · K线 ~40s · 板块同步 ~50s · 其余步骤 &lt;2s
            </p>
          </div>
        </div>
      )}
    </div>
  )
}

// ── 数据体检入口：有可补的缺口时亮红点 ─────────────────────────────────────────
// 报告由每次日更后的体检生成，公开只读；这里 5 分钟拉一次，跟页面共用同一份缓存

function DataHealthLink() {
  const { data } = useQuery({
    queryKey: ['data-audit-report'],
    queryFn: fetchAuditReport,
    refetchInterval: 5 * 60_000,
    staleTime: 60_000,
  })
  const todo = data?.summary?.todo ?? 0
  return (
    <NavLink
      to="/data-health"
      title={todo ? `数据体检：${todo} 项待处理` : '数据体检'}
      className={({ isActive }) => cn(
        'relative p-1.5 rounded transition-colors',
        isActive ? 'text-accent bg-accent/10' : 'text-text-muted hover:text-text-primary hover:bg-bg-elevated',
      )}
    >
      <Stethoscope className="w-3.5 h-3.5" />
      {todo > 0 && (
        <span className="absolute -top-0.5 -right-1 min-w-[14px] h-[14px] px-0.5 rounded-full bg-danger text-[9px] font-semibold leading-[14px] text-white text-center">
          {todo}
        </span>
      )}
    </NavLink>
  )
}

// ── Header ────────────────────────────────────────────────────────────────────

export function Header({ title }: { title: string }) {
  const { isLoggedIn, username, logout } = useAuthStore()
  const [showLogin, setShowLogin] = useState(false)

  return (
    <header className="h-14 flex items-center justify-between px-6 border-b border-bg-border bg-bg-card shrink-0">
      <h1 className="text-sm font-semibold text-text-primary">{title}</h1>

      {showLogin && <LoginModal onClose={() => setShowLogin(false)} />}

      {/* 市场阶段/情绪温度/仓位建议这套摘要此前在Header和下面的MarketStateBar
          里各展示一遍，纯视觉重复——同源数据只需要在MarketStateBar完整展示
          一次，Header只保留标题/更新状态/配置/登录这些页面级控制，不重复
          结论（2026-08-25按用户要求清理，backend字段/MarketState模型不动，
          只是Header这一层不再重复渲染）。 */}
      <div className="flex items-center gap-3">
        <DataUpdateMenu onRequestLogin={() => setShowLogin(true)} />

        {/* 数据体检是管理功能：没登录看不到（跟板块配置一样），接口本身也要登录 */}
        {isLoggedIn && <DataHealthLink />}

        {isLoggedIn && (
          <NavLink
            to="/sector-config"
            title="板块配置"
            className={({ isActive }) => cn(
              'p-1.5 rounded transition-colors',
              isActive ? 'text-accent bg-accent/10' : 'text-text-muted hover:text-text-primary hover:bg-bg-elevated',
            )}
          >
            <Settings2 className="w-3.5 h-3.5" />
          </NavLink>
        )}

        {(
          <NavLink
            to="/pool-config"
            title="股池 Prompt 配置"
            className={({ isActive }) => cn(
              'p-1.5 rounded transition-colors',
              isActive ? 'text-accent bg-accent/10' : 'text-text-muted hover:text-text-primary hover:bg-bg-elevated',
            )}
          >
            <SlidersHorizontal className="w-3.5 h-3.5" />
          </NavLink>
        )}

        {/* 登录/登出 */}
        {isLoggedIn ? (
          <div className="flex items-center gap-1.5">
            <span className="flex items-center gap-1 text-xs text-text-muted">
              <User className="w-3 h-3" />
              {username}
            </span>
            <button
              onClick={logout}
              title="退出登录"
              className="p-1.5 rounded text-text-muted hover:text-down hover:bg-bg-elevated transition-colors"
            >
              <LogOut className="w-3.5 h-3.5" />
            </button>
          </div>
        ) : (
          <button
            onClick={() => setShowLogin(true)}
            className="flex items-center gap-1.5 px-2.5 py-1 rounded text-xs text-accent border border-accent/30 hover:bg-accent/10 transition-colors"
          >
            <LogIn className="w-3 h-3" />
            登录
          </button>
        )}
      </div>
    </header>
  )
}
