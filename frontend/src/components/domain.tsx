import { msg, useLocale } from '@/lib/i18n'
import { useEffect } from 'react'
import { Fragment, useContext, useState, type ReactNode } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { createPortal } from 'react-dom'
import { Link } from '@tanstack/react-router'
import { AlertCircle } from 'lucide-react'
import { ArtifactRecovery } from '@/components/artifact-recovery'
import { ApiError } from '@/lib/api'
import { PageHeaderPortalContext } from '@/components/page-header-context'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from '@/components/ui/breadcrumb'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { cn } from '@/lib/utils'
import {
  descriptionSummary,
  formatMetric,
  formatScalar,
  humanLabel,
  metricDefinitions,
  type MetricKey,
} from '@/lib/format'
import type { MetricSummary } from '@/lib/schemas'
import { marketMetricClass } from '@/lib/market-colors'

export type PageBreadcrumb = { label: string; href?: string }

/** 通栏指标沿用细线网格，数值单位和缺失原因由调用方提供。 */
export function MetricStrip({
  items,
  compact = false,
}: {
  compact?: boolean
  items: Array<{
    label: string
    value: ReactNode
    title?: string
    tone?: 'positive' | 'negative' | 'neutral'
  }>
}) {
  useLocale()
  if (compact)
    return (
      <div
        className="grid grid-cols-2 border-y border-border sm:grid-cols-3 xl:grid-cols-6"
        aria-label={msg('common.keyPerformanceMetrics')}
      >
        {items.map((item, index) => (
          <div
            key={item.label}
            title={item.title}
            className={cn(
              'min-w-0 px-3 py-2',
              index > 0 && 'border-t border-border sm:border-t-0',
              index % 2 === 1 && 'border-l border-border',
              index % 3 !== 0 && 'sm:border-l sm:border-border',
              index >= 3 && 'sm:border-t sm:border-border xl:border-t-0',
              index > 0 && 'xl:border-l xl:border-border',
            )}
          >
            <div className="truncate text-xs text-muted-foreground">{item.label}</div>
            <div
              className={cn(
                'mt-0.5 font-mono text-lg font-semibold tracking-tight tabular-nums',
                item.tone === 'positive' && 'text-market-up',
                item.tone === 'negative' && 'text-market-down',
              )}
            >
              {item.value}
            </div>
          </div>
        ))}
      </div>
    )
  return (
    <div className="grid grid-cols-2 border-y sm:grid-cols-3 xl:auto-cols-fr xl:grid-flow-col xl:grid-cols-none">
      {items.map((item) => (
        <div key={item.label} className="min-w-0 border-r px-4 py-3 last:border-r-0" title={item.title}>
          <div className="text-xs text-muted-foreground">{item.label}</div>
          <div
            className={cn(
              'mt-1 break-words font-mono text-lg font-semibold tabular-nums',
              item.tone === 'positive' && 'text-market-up',
              item.tone === 'negative' && 'text-market-down',
            )}
          >
            {item.value}
          </div>
        </div>
      ))}
    </div>
  )
}

/** 站内面包屑交给路由器，查询参数、片段及原生新标签行为随链接保留。 */
function PageBreadcrumbLink({ href, children }: { href: string; children: ReactNode }) {
  if (!href.startsWith('/') || href.startsWith('//')) {
    return (
      <BreadcrumbLink className="max-w-48 truncate" href={href}>
        {children}
      </BreadcrumbLink>
    )
  }
  const target = new URL(href, 'https://qrs.local')
  return (
    <BreadcrumbLink
      className="max-w-48 truncate"
      render={
        <Link
          to={target.pathname}
          search={Object.fromEntries(target.searchParams)}
          hash={target.hash.slice(1)}
          activeOptions={{ exact: true }}
          preload="intent"
        />
      }
    >
      {children}
    </BreadcrumbLink>
  )
}

export function PageHeader({
  title,
  description,
  actions,
  breadcrumbs,
}: {
  title: string
  description?: string
  actions?: ReactNode
  breadcrumbs?: PageBreadcrumb[]
}) {
  const localeChoice = useLocale()
  useEffect(() => {
    document.title = title + ' · QRS'
  }, [localeChoice, title])
  const target = useContext(PageHeaderPortalContext)
  if (!target) return null
  const path = breadcrumbs?.length ? breadcrumbs : [{ label: title }]
  const items = path.filter((item, index) => index === path.length - 1 || item.href)
  return createPortal(
    <div className="flex min-w-0 flex-1 items-center justify-between gap-3">
      <div className="min-w-0">
        <Breadcrumb>
          <BreadcrumbList className="flex-nowrap overflow-hidden">
            {items.map((item, index) => (
              <Fragment key={item.href ?? index}>
                {index > 0 && <BreadcrumbSeparator />}
                {
                  <BreadcrumbItem className="min-w-0">
                    {item.href && index < items.length - 1 ? (
                      <PageBreadcrumbLink href={item.href}>{item.label}</PageBreadcrumbLink>
                    ) : (
                      <BreadcrumbPage className="max-w-64 truncate font-semibold">
                        {item.label}
                      </BreadcrumbPage>
                    )}
                  </BreadcrumbItem>
                }
              </Fragment>
            ))}
          </BreadcrumbList>
        </Breadcrumb>
        {description && (
          <p className="hidden truncate text-xs leading-4 text-muted-foreground sm:block">{description}</p>
        )}
      </div>
      {actions && <div className="shrink-0">{actions}</div>}
    </div>,
    target,
  )
}

export function Section({
  title,
  description,
  children,
  className,
}: {
  title: string
  description?: string
  children: ReactNode
  className?: string
}) {
  return (
    <section className={cn('min-w-0 max-w-full border-t pt-5', className)}>
      <div className="mb-4">
        <h2 className="font-semibold">{title}</h2>
        {description && <p className="mt-1 text-sm text-muted-foreground">{description}</p>}
      </div>
      {children}
    </section>
  )
}

export function EmptyState({ children }: { children: ReactNode }) {
  return <div className="py-12 text-center text-sm text-muted-foreground">{children}</div>
}

/** 页面与按需分区共用居中的读取提示，宽度随当前内容容器保持一致。 */
export function LoadingState({ children }: { children: ReactNode }) {
  return (
    <div
      role="status"
      data-slot="loading-state"
      className="w-full py-12 text-center text-sm text-muted-foreground"
    >
      {children}
    </div>
  )
}

export function QueryError({ error, label }: { error: Error | null; label?: string }) {
  useLocale()
  const client = useQueryClient()
  const queries = error
    ? client.getQueryCache().findAll({
        predicate: (query) => query.state.error === error,
      })
    : []
  const background = queries.some((query) => query.state.data !== undefined)
  if (error instanceof ApiError && error.warmArtifact)
    return <ArtifactRecovery runId={error.warmArtifact.run_id} />
  return error ? (
    <div className="flex items-start gap-2 border-l-2 border-destructive px-4 py-3 text-sm text-destructive">
      <AlertCircle className="mt-0.5 size-4 shrink-0" />
      <span title={label ? error.message : undefined}>
        {background ? msg('common.refreshFailed') : ''}
        {label ?? error.message}
        {label && error instanceof ApiError && `（HTTP ${error.status}）`}
      </span>
      {queries.length > 0 && (
        <Button
          variant="outline"
          size="sm"
          onClick={() => void client.refetchQueries({ predicate: (query) => queries.includes(query) })}
        >
          {msg('common.retry')}
        </Button>
      )}
    </div>
  ) : null
}

export function StatusBadge({ status }: { status: string }) {
  const variant =
    status === 'failed' ||
    status === 'DEGRADED' ||
    status === 'degraded' ||
    status === 'CORRUPT' ||
    status === 'disconnected' ||
    status === 'cancelled' ||
    status === 'rehydrate_failed'
      ? 'destructive'
      : 'secondary'
  const className =
    status === 'completed' || status === 'passed'
      ? 'bg-emerald-500/12 text-emerald-700 dark:text-emerald-400'
      : status === 'partial' ||
          status === 'needs_review' ||
          status === 'cold' ||
          status === 'cooling' ||
          status === 'rehydrating'
        ? 'bg-amber-500/12 text-amber-700 dark:text-amber-400'
        : undefined
  return (
    <Badge variant={variant} className={className}>
      {humanLabel(status)}
    </Badge>
  )
}

export function TagList({ values }: { values: string[] }) {
  return (
    <div className="flex flex-wrap gap-1.5">
      {values.map((value) => (
        <Badge variant="outline" key={value}>
          {humanLabel(value)}
        </Badge>
      ))}
    </div>
  )
}

/** 在详情表中保留说明的段落和换行；长文按需展开，窄屏允许长链接换行。 */
export function DescriptionText({ text }: { text: string }) {
  useLocale()
  const [expanded, setExpanded] = useState(false)
  const long = text.trim().length > 400
  const first = descriptionSummary(text)
  const preview = first.length > 320 ? `${first.slice(0, 320)}…` : first
  return (
    <div className="min-w-0 space-y-2">
      <p className="whitespace-pre-wrap break-words leading-7 [overflow-wrap:anywhere]">
        {long && !expanded ? preview : text}
      </p>
      {long && (
        <Button
          type="button"
          size="sm"
          variant="ghost"
          aria-expanded={expanded}
          onClick={() => setExpanded((value) => !value)}
        >
          {expanded ? msg('common.collapse') : msg('common.showFullText')}
        </Button>
      )}
    </div>
  )
}

/** 按需查看复合参数的子字段说明，与顶层参数使用同一份正式定义。 */
export function ParameterSchemaDetails({ schema }: { schema: Record<string, unknown> }) {
  useLocale()
  const definitions = Object.entries(
    (schema.$defs as Record<string, Record<string, unknown>> | undefined) ?? {},
  ).filter(([, value]) => value.properties)
  if (!definitions.length) return null
  return (
    <details className="mt-5 min-w-0">
      <summary className="cursor-pointer text-sm font-medium">{msg('common.nestedParameters')}</summary>
      <div className="mt-4 space-y-5">
        {definitions.map(([name, definition]) => (
          <div key={name}>
            <p className="mb-2 whitespace-pre-wrap text-sm text-muted-foreground">
              {String(definition.description ?? name)}
            </p>
            <div className="overflow-x-auto">
              <Table className="min-w-[640px]">
                <TableHeader>
                  <TableRow>
                    <TableHead>{msg('common.parameter')}</TableHead>
                    <TableHead>{msg('common.description')}</TableHead>
                    <TableHead>{msg('common.default')}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {Object.entries(definition.properties as Record<string, Record<string, unknown>>).map(
                    ([fieldName, field]) => (
                      <TableRow key={fieldName}>
                        <TableCell>
                          <code>{fieldName}</code>
                        </TableCell>
                        <TableCell className="min-w-64 max-w-xl whitespace-normal">
                          {formatScalar(field.description)}
                        </TableCell>
                        <TableCell>{formatScalar(field.default)}</TableCell>
                      </TableRow>
                    ),
                  )}
                </TableBody>
              </Table>
            </div>
          </div>
        ))}
      </div>
    </details>
  )
}

export function MetricTable({
  metrics,
  columns = 3,
  visibleGroups,
  labelOverrides,
  availableOnly = false,
}: {
  metrics: MetricSummary | null | undefined
  columns?: 1 | 2 | 3
  visibleGroups?: Array<'performance' | 'activity' | 'cost'>
  labelOverrides?: Partial<Record<MetricKey, string>>
  availableOnly?: boolean
}) {
  useLocale()
  if (!metrics) return <EmptyState>{msg('common.noPerformanceMetrics')}</EmptyState>
  const definitions = metricDefinitions.filter(({ group, key }) => {
    const value = metrics[key]
    if (key.startsWith('native_') && value == null) return false
    return (
      (!visibleGroups || visibleGroups.includes(group)) &&
      (!availableOnly || (value != null && Number.isFinite(value)))
    )
  })
  const groups =
    columns === 3
      ? [
          definitions.filter((item) => item.group === 'performance'),
          definitions.filter((item) => item.group === 'activity'),
          definitions.filter((item) => item.group === 'cost'),
        ].filter((group) => group.length)
      : columns === 2
        ? [
            definitions.filter((_, index) => index % 2 === 0),
            definitions.filter((_, index) => index % 2 === 1),
          ]
        : [definitions]
  return (
    <div
      className={cn(
        'grid gap-x-10',
        columns === 2 && 'lg:grid-cols-2',
        columns === 3 && groups.length > 1 && 'xl:grid-cols-3',
      )}
    >
      {groups.map((group, index) => (
        <Table key={index}>
          <TableBody>
            {group.map((definition) => (
              <TableRow key={definition.key}>
                <TableCell className="whitespace-normal text-muted-foreground">
                  {labelOverrides?.[definition.key] ?? definition.label}
                </TableCell>
                <TableCell
                  className={cn(
                    'text-right font-mono font-medium tabular-nums',
                    marketMetricClass(definition.key, metrics[definition.key]),
                  )}
                >
                  {formatMetric(
                    metrics[definition.key] as number | null | undefined,
                    definition.kind,
                    metrics.currency ?? null,
                  )}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      ))}
    </div>
  )
}

export function DescriptionTable({
  rows,
  columns = 1,
}: {
  rows: Array<[string, ReactNode]>
  columns?: 1 | 2
}) {
  if (columns === 2) {
    return (
      <dl className="grid border-t md:grid-cols-2">
        {rows.map(([label, value], index) => (
          <div
            className={cn(
              'grid min-h-11 grid-cols-[7rem_minmax(0,1fr)] items-center gap-3 border-b px-2 py-2 sm:grid-cols-[9rem_minmax(0,1fr)]',
              index % 2 === 0 && 'md:border-r',
            )}
            key={index}
          >
            <dt className="text-sm text-muted-foreground">{label}</dt>
            <dd className="min-w-0 break-all text-sm">{value ?? '—'}</dd>
          </div>
        ))}
      </dl>
    )
  }
  return (
    <Table>
      <TableBody>
        {rows.map(([label, value], index) => (
          <TableRow key={index}>
            <TableCell className="w-32 whitespace-normal text-muted-foreground sm:w-52">{label}</TableCell>
            <TableCell className="whitespace-normal break-all">{value ?? '—'}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

export function RecordTable({
  value,
  labels = {},
}: {
  value: Record<string, unknown>
  labels?: Record<string, string>
}) {
  useLocale()
  const rows = Object.entries(value)
  if (!rows.length) return <EmptyState>{msg('common.noData')}</EmptyState>
  return (
    <Table>
      <TableHeader>
        <TableRow>
          <TableHead>{msg('common.field')}</TableHead>
          <TableHead>{msg('common.value')}</TableHead>
        </TableRow>
      </TableHeader>
      <TableBody>
        {rows.map(([key, item]) => (
          <TableRow key={key}>
            <TableCell className="font-mono text-xs text-muted-foreground">{labels[key] ?? key}</TableCell>
            <TableCell className="max-w-2xl whitespace-normal">
              {typeof item === 'object' && item !== null ? <NestedValue value={item} /> : formatScalar(item)}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

function NestedValue({ value }: { value: object }) {
  if (Array.isArray(value))
    return (
      <div className="space-y-1">
        {value.map((item, index) => (
          <span className="mr-2 inline-block" key={index}>
            {typeof item === 'object' && item !== null ? <NestedValue value={item} /> : formatScalar(item)}
          </span>
        ))}
      </div>
    )
  return (
    <div className="space-y-1">
      {Object.entries(value).map(([key, item]) => (
        <div className="grid grid-cols-[minmax(8rem,auto)_1fr] gap-3 text-xs" key={key}>
          <span className="font-mono text-muted-foreground">{key}</span>
          <span>
            {typeof item === 'object' && item !== null ? <NestedValue value={item} /> : formatScalar(item)}
          </span>
        </div>
      ))}
    </div>
  )
}

/** 默认折叠的领域分区，展开时才挂载重查询和图表。 */
export function CollapsibleSection({
  id,
  title,
  children,
  onOpenChange,
}: {
  id?: string
  title: string
  children: ReactNode
  onOpenChange?: (open: boolean) => void
}) {
  const [open, setOpen] = useState(false)
  return (
    <details
      id={id}
      className="min-w-0 border-t pt-5"
      onToggle={(event) => {
        const value = event.currentTarget.open
        setOpen(value)
        onOpenChange?.(value)
      }}
    >
      <summary className="cursor-pointer font-semibold">{title}</summary>
      {open && <div className="mt-4">{children}</div>}
    </details>
  )
}
