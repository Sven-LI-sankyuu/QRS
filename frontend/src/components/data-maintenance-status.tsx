import { msg, useLocale } from '@/lib/i18n'
/** 数据页与看盘复用维护阶段及对应的证据展示。 */
import { Badge } from '@/components/ui/badge'
import { formatBeijingTime } from '@/lib/format'
import type { MaintenancePhase, MaintenanceService } from '@/lib/market-watch-schemas'

const maintenancePhaseLabels = {
  get ready() {
    return msg('data.maintenanceComplete')
  },
  get refreshing() {
    return msg('data.updating')
  },
  get waiting_for_data() {
    return msg('data.waitingForUpstreamData')
  },
  get retry_wait() {
    return msg('common.awaitingRetry')
  },
  get failed() {
    return msg('data.maintenanceFailed')
  },
} satisfies Record<MaintenancePhase, string>
const failureReasons = {
  get historical_revision_requires_rebuild() {
    return msg('data.providerRevisedHistoricalDataVerifyBeforeRebuilding')
  },
  get upstream_data_unavailable() {
    return msg('data.upstreamDataIsIncomplete')
  },
} satisfies Record<NonNullable<NonNullable<MaintenanceService['last_failure']>['reason_code']>, string>

export function DataMaintenanceStatus({
  service,
  maintainedTarget,
}: {
  service: MaintenanceService | null
  maintainedTarget: string | null
}) {
  useLocale()
  if (!service) return <span className="text-muted-foreground">{msg('data.noMaintenanceRecords')}</span>
  return (
    <div className="space-y-1 text-xs">
      <div className="flex flex-wrap items-center gap-2">
        <Badge variant={service.phase === 'failed' ? 'destructive' : 'secondary'}>
          {maintenancePhaseLabels[service.phase]}
        </Badge>
        {service.freshness === 'stale' && (
          <span className="text-amber-700 dark:text-amber-400">{msg('data.maintenanceRecordOutOfDate')}</span>
        )}
      </div>
      <p className="text-muted-foreground">
        {msg('data.latestRecord', {
          v0: formatBeijingTime(service.heartbeat_at),
          v1: maintainedTarget && msg('data.target', { v0: maintainedTarget }),
        })}
      </p>
      {service.last_attempt_at && (
        <p className="text-muted-foreground">
          {msg('data.lastAttempt', { v0: formatBeijingTime(service.last_attempt_at) })}
        </p>
      )}
      {service.last_failure && (
        <p className="text-destructive">
          {msg('data.lastFailure', {
            v0: service.last_failure.at && ` ${formatBeijingTime(service.last_failure.at)}`,
            v1: ' ',
          })}
          {service.last_failure.reason_code
            ? failureReasons[service.last_failure.reason_code]
            : service.last_failure.type}
        </p>
      )}
      {service.next_retry_at && service.freshness === 'fresh' && (
        <p className="text-muted-foreground">
          {msg('data.retryScheduled', { v0: formatBeijingTime(service.next_retry_at) })}
        </p>
      )}
    </div>
  )
}
