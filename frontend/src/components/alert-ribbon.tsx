import { msg, useLocale } from '@/lib/i18n'
/** 将异常放入顶栏下方的零高度宿主，抽屉和收起动作均不改变正文尺寸。 */
import { useContext, useState } from 'react'
import { createPortal } from 'react-dom'
import { AlertCircle, ArrowUpRight, X } from 'lucide-react'
import { AlertRibbonPortalContext } from '@/components/page-header-context'
import { Button } from '@/components/ui/button'
import { Sheet, SheetContent, SheetHeader, SheetTitle } from '@/components/ui/sheet'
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
  const [open, setOpen] = useState(false)
  if (!target || !alerts.length || collapsed) return null
  const errors = alerts.filter((item) => item.severity === 'error').length
  return createPortal(
    <>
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
        <Button variant="ghost" size="sm" className="h-7 shrink-0" onClick={() => setOpen(true)}>
          {msg('common.viewAll', { v0: alerts.length })}
        </Button>
        <Button variant="ghost" size="icon-sm" aria-label={msg('common.dismissAlerts')} onClick={onCollapse}>
          <X />
        </Button>
      </div>
      <Sheet open={open} onOpenChange={setOpen}>
        <SheetContent className="overflow-y-auto" aria-describedby={undefined}>
          <SheetHeader>
            <SheetTitle>{msg('common.activeAlerts', { v0: alerts.length })}</SheetTitle>
          </SheetHeader>
          <div className="divide-y px-4 pb-4">
            {alerts.map((item) => (
              <div key={item.issue_id} className="space-y-2 py-4">
                <div className="flex items-start justify-between gap-3">
                  <span className="font-medium">{item.title}</span>
                  <span className={item.severity === 'error' ? 'text-destructive' : 'text-amber-600'}>
                    {item.severity === 'error' ? msg('common.error') : msg('common.warning')}
                  </span>
                </div>
                <p className="whitespace-pre-wrap break-words text-sm text-muted-foreground">
                  {issueText(item)}
                </p>
                <a
                  href={item.target_path}
                  onClick={() => setOpen(false)}
                  className="inline-flex items-center gap-1 text-xs hover:underline"
                >
                  {item.related_path ? msg('common.viewJob') : msg('common.viewDetails')}{' '}
                  <ArrowUpRight className="size-3" />
                </a>
                {item.related_path && (
                  <a
                    href={item.related_path}
                    className="ml-4 inline-flex items-center gap-1 text-xs hover:underline"
                  >
                    {msg('common.viewQuotes')} <ArrowUpRight className="size-3" />
                  </a>
                )}
              </div>
            ))}
          </div>
        </SheetContent>
      </Sheet>
    </>,
    target,
  )
}
