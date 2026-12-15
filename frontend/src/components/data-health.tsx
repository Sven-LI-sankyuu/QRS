/** 调度器和待处理问题共用本机状态投影，不重复读取配置和行情。 */
import type { components } from '@/lib/api-types.generated'
import { useMessages } from '@/lib/i18n'
import { formatBeijingTime } from '@/lib/format'
import { Badge } from '@/components/ui/badge'

export function DataHealth({
  issues,
  scheduler,
  enabled,
}: {
  issues?: components['schemas']['Issue'][]
  scheduler?: { status: string; heartbeat_at: string | null }
  enabled: boolean
}) {
  const msg = useMessages()
  const reasons: Record<string, string> = {
    HISTORICAL_REVISION_CONFLICT: msg('data.conflict'),
    SCHEDULER_HEARTBEAT_STALE: msg('data.schedulerStopped'),
    FEED_LAGGING: msg('data.dataDelayed'),
    FEED_NEVER_PUBLISHED: msg('data.noData'),
    MANIFEST_INVALID: msg('data.invalidManifest'),
    AUDIT_REQUIRED: msg('data.needsAudit'),
    AUTH_ERROR: msg('data.checkAccess'),
    ACQUISITION_INCOMPLETE: msg('data.awaitingContinuation'),
  }
  return (
    <div className="space-y-3">
      {scheduler && (
        <div className="flex flex-wrap items-center gap-3 text-sm">
          <h2 className="font-semibold">{msg('data.schedulerStatus')}</h2>
          <Badge variant={enabled && scheduler.status !== 'running' ? 'destructive' : 'secondary'}>
            {scheduler.status === 'running'
              ? msg('data.schedulerRunning')
              : enabled
                ? msg('data.schedulerStopped')
                : msg('data.accessDisabled')}
          </Badge>
          {scheduler.heartbeat_at && (
            <span className="text-xs text-muted-foreground">
              {msg('data.schedulerHeartbeat')} · {formatBeijingTime(scheduler.heartbeat_at)}
            </span>
          )}
        </div>
      )}
      {!!issues?.length && (
        <details className="rounded-lg border p-3 text-sm">
          <summary className="cursor-pointer font-medium text-destructive">
            {msg('data.attention')} · {issues.length}
          </summary>
          <ul className="mt-3 divide-y">
            {issues.map((item) => (
              <li key={item.feed_id + '/' + item.code} className="grid gap-1 py-2 break-all sm:grid-cols-3">
                <span>{item.feed_id === 'scheduler' ? msg('data.schedulerStatus') : item.feed_id}</span>
                <span>{reasons[item.code] ?? msg('common.updateFailed')}</span>
                <code className="text-xs text-muted-foreground">{item.code}</code>
              </li>
            ))}
          </ul>
        </details>
      )}
    </div>
  )
}
