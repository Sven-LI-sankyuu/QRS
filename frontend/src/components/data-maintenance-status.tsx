/** 数据页与看盘复用维护阶段及对应的证据展示。 */
import { Badge } from '@/components/ui/badge'
import { formatBeijingTime } from '@/lib/format'
import type { MaintenancePhase, MaintenanceService } from '@/lib/market-watch-schemas'

const maintenancePhaseLabels = {
  ready: '维护完成',
  refreshing: '更新中',
  waiting_for_data: '等待上游数据',
  retry_wait: '等待重试',
  failed: '维护失败',
} satisfies Record<MaintenancePhase, string>
const failureReasons = {
  historical_revision_requires_rebuild: '供应商修订历史数据，需要核对后重建',
  upstream_data_unavailable: '上游尚未提供完整的目标数据',
} satisfies Record<NonNullable<NonNullable<MaintenanceService['last_failure']>['reason_code']>, string>

export function DataMaintenanceStatus({
  service,
  maintainedTarget,
}: {
  service: MaintenanceService | null
  maintainedTarget: string | null
}) {
  if (!service) return <span className="text-muted-foreground">暂无维护记录</span>
  return (
    <div className="space-y-1 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant={service.phase === 'failed' ? 'destructive' : 'secondary'}>
          {maintenancePhaseLabels[service.phase]}
        </Badge>
        {service.freshness === 'stale' && (
          <span className="text-amber-700 dark:text-amber-400">维护记录已过期</span>
        )}
      </div>
      <p className="text-muted-foreground">
        最近记录 {formatBeijingTime(service.heartbeat_at)}
        {maintainedTarget && ` · 对应目标 ${maintainedTarget}`}
      </p>
      {service.last_attempt_at && (
        <p className="text-muted-foreground">最近尝试 {formatBeijingTime(service.last_attempt_at)}</p>
      )}
      {service.last_failure && (
        <p className="text-destructive">
          最近失败{service.last_failure.at && ` ${formatBeijingTime(service.last_failure.at)}`} ·{' '}
          {service.last_failure.reason_code
            ? failureReasons[service.last_failure.reason_code]
            : service.last_failure.type}
        </p>
      )}
      {service.next_retry_at && service.freshness === 'fresh' && (
        <p className="text-muted-foreground">计划重试 {formatBeijingTime(service.next_retry_at)}</p>
      )}
    </div>
  )
}
