/** 运行告警共用右侧告警抽屉。只复制当前语言的固定指令，不带入账户、日志或外部错误原文。 */
import { useState, type ReactElement, type ReactNode } from 'react'
import { Check, Copy } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Sheet, SheetContent, SheetFooter, SheetHeader, SheetTitle, SheetTrigger } from '@/components/ui/sheet'
import { useMessages } from '@/lib/i18n'
import { ViewTabs } from '@/components/view-tabs'

function AgentPrompt({ text }: { text: string }) {
  const msg = useMessages()
  const [feedback, setFeedback] = useState(false)
  const [result, setResult] = useState<{ feedback: boolean; copied: boolean }>()
  const copied = result?.feedback === feedback ? result.copied : undefined
  const extra = feedback ? msg('common.alertFeedbackPrompt', { v0: 'Sven-LI-sankyuu/QRS' }) : ''

  async function copy() {
    try {
      await navigator.clipboard.writeText(extra ? `${text}\n${extra}` : text)
      setResult({ feedback, copied: true })
    } catch {
      setResult({ feedback, copied: false })
    }
  }

  return (
    <SheetFooter className="shrink-0 p-3">
      <div className="flex h-36 flex-col rounded-xl border bg-card/95 px-3 py-2.5 shadow-xs">
        {copied === false ? (
          <div role="alert" className="mb-1 text-xs text-destructive">{msg('common.alertPromptManual')}</div>
        ) : (
          <div className="mb-1 font-mono text-[10px] leading-4 tracking-[0.16em] text-muted-foreground">
            SEND TO MY AGENT
          </div>
        )}
        <div
          tabIndex={feedback ? 0 : undefined}
          className="min-h-0 flex-1 overflow-y-auto overscroll-contain rounded-sm text-sm leading-5 focus-visible:ring-2 focus-visible:ring-ring"
        >
          <div className="select-all">
            <p>{text}</p>
            {extra && <p className="opacity-75">{extra}</p>}
          </div>
        </div>
        <div className="mt-1.5 flex shrink-0 items-center justify-between gap-2 border-t pt-1.5">
          <label className="inline-flex cursor-pointer items-center gap-2 text-xs">
            <Checkbox
              checked={feedback}
              onCheckedChange={(value) => {
                setFeedback(value)
                setResult(undefined)
              }}
            />
            {msg('common.includeAlertFeedback')}
          </label>
          <Button onClick={copy} size="sm">
            {copied ? <Check /> : <Copy />}
            <span aria-live="polite">{copied ? msg('common.copied') : msg('common.copyAlertPrompt')}</span>
          </Button>
        </div>
      </div>
    </SheetFooter>
  )
}

export type AlertEntry = {
  id: string
  phase: 'current' | 'review' | 'history'
  members: string[]
  title: string
  severity: 'error' | 'warning'
  detail: string
  children?: ReactNode
}

export function AlertSheet({
  trigger,
  alerts,
  action,
}: {
  trigger: ReactElement
  alerts: AlertEntry[]
  action?: ReactNode
}) {
  const msg = useMessages()
  const [selected, setSelected] = useState<string>()
  const tabs = [
    { value: 'current', label: msg('common.alertCurrent') },
    { value: 'review', label: msg('common.alertReview') },
    { value: 'history', label: msg('common.alertHistory') },
  ].map((tab) => ({ ...tab, rows: alerts.filter((item) => item.phase === tab.value) }))
  const active = tabs.find((tab) => tab.value === selected) ?? tabs.find((tab) => tab.rows.length)
  const prompt = msg('common.alertPrompt')
  if (!active) return trigger
  return (
    <Sheet>
      <SheetTrigger render={trigger} />
      <SheetContent
        side="right"
        aria-describedby={undefined}
        className="gap-0 data-[side=right]:w-full data-[side=right]:sm:max-w-md"
      >
        <SheetHeader className="shrink-0 flex-row flex-wrap items-center justify-between gap-2 border-b px-5 pr-14">
          <SheetTitle>{msg('common.alertAlerts')}</SheetTitle>
          {action}
        </SheetHeader>
        <div className="px-5">
          <ViewTabs value={active.value} onChange={setSelected} options={tabs.map((tab) => ({
            value: tab.value, label: tab.label + ' ' + tab.rows.length,
          }))} />
        </div>
        <ul className="min-h-0 flex-1 divide-y overflow-y-auto overscroll-contain px-5">
          {active.rows.map((item) => (
            <AlertItem key={item.id} {...item} />
          ))}
        </ul>
        <AgentPrompt key={prompt} text={prompt} />
      </SheetContent>
    </Sheet>
  )
}

function AlertItem({ title, severity, phase, detail, children }: AlertEntry) {
  const msg = useMessages()
  return (
    <li className="space-y-2 py-4 [overflow-wrap:anywhere]">
      <div className="flex items-start justify-between gap-3">
        <span className="font-medium">{title}</span>
        {phase === "current" && (
          <span
            className={
              severity === 'error' ? 'shrink-0 text-destructive' : 'shrink-0 text-amber-600 dark:text-amber-400'
            }
          >
            {severity === 'error' ? msg('common.error') : msg('common.warning')}
          </span>
        )}
      </div>
      <p className="whitespace-pre-wrap text-sm leading-relaxed text-muted-foreground">{detail}</p>
      {children}
    </li>
  )
}
