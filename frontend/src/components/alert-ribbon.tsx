/** 放在 PageHeader 的操作区。展开时将横幅送到顶栏下方，收起后原位保留入口。 */
import { useContext, useState, type ReactNode } from 'react'
import { createPortal } from 'react-dom'
import { AlertCircle, X } from 'lucide-react'
import { AlertRibbonPortalContext } from '@/components/page-header-context'
import { Button } from '@/components/ui/button'
import { AlertSheet, type AlertEntry } from '@/components/alert-sheet'
import { useMessages } from '@/lib/i18n'
import { cn } from '@/lib/utils'

export function AlertRibbon({
  alerts: all,
  complete = true,
  action,
}: {
  alerts: AlertEntry[]
  complete?: boolean
  action?: ReactNode
}) {
  const msg = useMessages()
  const alerts = all.filter((item) => item.phase === "current")
  const target = useContext(AlertRibbonPortalContext)
  const [dismissed, setDismissed] = useState<string[]>([])
  const keys = alerts.map((item) => item.id + "/" + item.severity + "/" + item.members.join(","))
  // 只有完整快照才能确认问题解除。新一轮异常、级别变化均重新展开。
  if (complete && dismissed.some((key) => !keys.includes(key))) {
    setDismissed(dismissed.filter((key) => keys.includes(key)))
  }
  if (!target || !all.length) return null
  if (!alerts.length) {
    const review = all.filter((item) => item.phase === "review").length
    return (
      <AlertSheet alerts={all} action={action} trigger={
        <Button variant="outline" size="sm">
          {review ? msg("common.alertReview") + " " + review : msg("common.alertHistory")}
        </Button>
      } />
    )
  }
  const errors = alerts.filter((item) => item.severity === 'error').length
  if (keys.every((key) => dismissed.includes(key))) {
    return (
      <Button
        variant="outline"
        size="sm"
        onClick={() => setDismissed([])}
        className={errors ? 'text-destructive' : 'text-amber-700 dark:text-amber-400'}
      >
        <AlertCircle />
        {msg('common.issues', { v0: alerts.length })}
      </Button>
    )
  }
  return createPortal(
    <div
      role="status"
      data-testid="alert-ribbon"
      className={cn(
        'flex h-10 w-full min-w-0 max-w-full items-center gap-2 border-b px-4 text-xs backdrop-blur-md',
        errors
          ? 'border-destructive/20 bg-destructive/5 text-destructive'
          : 'border-amber-500/25 bg-amber-50/90 text-amber-800 dark:bg-background/95 dark:text-amber-400',
      )}
    >
      <AlertCircle className="size-4 shrink-0" />
      <span className="shrink-0 font-medium">
        {errors > 0 && msg('common.errors', { count: errors })}
        {errors > 0 && errors < alerts.length && ' / '}
        {errors < alerts.length && msg('common.warnings', { count: alerts.length - errors })}
      </span>
      <span className="min-w-0 flex-1 truncate">
        <span className="hidden sm:inline">{alerts[0].title} · </span>
        {alerts[0].detail}
      </span>
      <AlertSheet
        alerts={all}
        action={action}
        trigger={
          <Button variant="ghost" size="sm" className="h-7 shrink-0">
            {msg('common.viewAll', { v0: alerts.length })}
          </Button>
        }
      />
      <Button variant="ghost" size="icon-sm" aria-label={msg('common.dismissAlerts')} onClick={() => setDismissed(keys)}>
        <X />
      </Button>
    </div>,
    target,
  )
}
