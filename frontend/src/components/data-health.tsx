/** 调度器和待处理问题共用本机状态投影，不重复读取配置和行情。 */
import type { ReactElement } from 'react'
import { ArrowRight } from 'lucide-react'
import { AlertItem, AlertSheet } from '@/components/alert-sheet'
import { Button } from '@/components/ui/button'
import type { components } from '@/lib/api-types.generated'
import { useMessages } from '@/lib/i18n'
import { formatBeijingTime } from '@/lib/format'
import { Badge } from '@/components/ui/badge'

type Issue = components['schemas']['Issue']

export function DataIssueSheet({
  issues,
  trigger,
  onViewLogs,
}: {
  issues: Issue[]
  trigger: ReactElement
  onViewLogs?: () => void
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
    <AlertSheet
      count={issues.length}
      trigger={trigger}
      action={
        onViewLogs && (
          <Button variant="link" size="sm" className="h-auto p-0 text-xs" onClick={onViewLogs}>
            {msg('data.updateLogs')}
            <ArrowRight />
          </Button>
        )
      }
    >
      {issues.map((item) => (
        <AlertItem
          key={item.feed_id + '/' + item.code}
          title={item.feed_id === 'scheduler' ? msg('data.schedulerStatus') : item.feed_id}
          detail={reasons[item.code] ?? msg('common.updateFailed')}
        >
          <code className="block font-mono text-xs text-muted-foreground">{item.code}</code>
        </AlertItem>
      ))}
    </AlertSheet>
  )
}

export function DataHealth({
  issues,
  scheduler,
  enabled,
}: {
  issues?: Issue[]
  scheduler?: { status: string; heartbeat_at: string | null }
  enabled: boolean
}) {
  const msg = useMessages()
  return (
    <div className="flex flex-wrap items-center gap-3">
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
        <DataIssueSheet
          issues={issues}
          trigger={
            <Button variant="ghost" size="sm" className="ml-auto text-destructive">
              {msg('data.attention')} · {issues.length}
              <ArrowRight />
            </Button>
          }
        />
      )}
    </div>
  )
}
