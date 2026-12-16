import { msg, useLocale } from '@/lib/i18n'
/** 将异常放入顶栏下方的零高度宿主，抽屉和收起动作均不改变正文尺寸。 */
import { useContext } from 'react'
import { createPortal } from 'react-dom'
import { AlertCircle, ArrowUpRight, X } from 'lucide-react'
import { AlertRibbonPortalContext } from '@/components/page-header-context'
import { Button } from '@/components/ui/button'
import { AlertItem, AlertSheet } from '@/components/alert-sheet'
import type { Overview } from '@/lib/schemas'
import { issueText } from '@/lib/deployment-labels'
import { cn } from '@/lib/utils'

export function AlertRibbon({
  alerts,
  collapsed,
  onCollapse,
}: {
  alerts: Overview['alerts']
  collapsed: boolean
  onCollapse: () => void
}) {
  useLocale()
  const target = useContext(AlertRibbonPortalContext)
  if (!target || !alerts.length || collapsed) return null
  const errors = alerts.filter((item) => item.severity === 'error').length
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
        {issueText(alerts[0])}
      </span>
      <AlertSheet
        count={alerts.length}
        trigger={
          <Button variant="ghost" size="sm" className="h-7 shrink-0">
            {msg('common.viewAll', { v0: alerts.length })}
          </Button>
        }
      >
        {alerts.map((item) => (
          <AlertItem key={item.issue_id} title={item.title} severity={item.severity} detail={issueText(item)}>
            <div className="flex flex-wrap gap-4">
              <a href={item.target_path} className="inline-flex items-center gap-1 text-xs hover:underline">
                {item.related_path ? msg('common.viewJob') : msg('common.viewDetails')}
                <ArrowUpRight className="size-3" />
              </a>
              {item.related_path && (
                <a href={item.related_path} className="inline-flex items-center gap-1 text-xs hover:underline">
                  {msg('common.viewQuotes')} <ArrowUpRight className="size-3" />
                </a>
              )}
            </div>
          </AlertItem>
        ))}
      </AlertSheet>
      <Button variant="ghost" size="icon-sm" aria-label={msg('common.dismissAlerts')} onClick={onCollapse}>
        <X />
      </Button>
    </div>,
    target,
  )
}
