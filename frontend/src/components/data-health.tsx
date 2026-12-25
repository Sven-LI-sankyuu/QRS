/** 调度器和待处理问题共用本机状态投影，不重复读取配置和行情。 */
import type { ReactElement } from 'react'
import { ArrowRight } from 'lucide-react'
import { AlertRibbon } from '@/components/alert-ribbon'
import { SheetClose } from '@/components/ui/sheet'
import { AlertSheet } from '@/components/alert-sheet'
import { Button } from '@/components/ui/button'
import { useDataAlerts, alertEntries } from '@/lib/alerts'
import { useMessages } from '@/lib/i18n'
import { formatBeijingTime } from '@/lib/format'
import { Badge } from '@/components/ui/badge'

export function DataIssueSheet({
  market,
  trigger,
  onViewLogs,
}: {
  market?: string
  trigger?: ReactElement
  onViewLogs?: () => void
}) {
  const msg = useMessages()
  const query = useDataAlerts(market)
  const alerts = alertEntries(query.data ?? [])
  if (query.isError) return <span role="alert">{msg('common.alertUnavailable')}</span>
  const action = onViewLogs && (
    <SheetClose render={<Button variant="link" size="sm" className="h-auto p-0 text-xs" onClick={onViewLogs} />}>
      {msg('data.updateLogs')}
      <ArrowRight />
    </SheetClose>
  )
  return trigger
    ? <AlertSheet alerts={alerts} trigger={trigger} action={action} />
    : <AlertRibbon alerts={alerts} action={action} />
}

export function DataHealth({
  scheduler,
  enabled,
}: {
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
    </div>
  )
}
