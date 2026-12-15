import { msg, useLocale } from '@/lib/i18n'
/** 冻结明细按服务器页读取，显式保留错误、空样本及分页范围。 */
import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { EmptyState, LoadingState, QueryError } from '@/components/domain'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Button } from '@/components/ui/button'
import { api } from '@/lib/api'
import { formatNumber, formatBeijingTime, humanLabel } from '@/lib/format'
import type { FactorContext } from '@/lib/factor-report'
import type { FactorRunView } from '@/lib/schemas'
import { marketMetricClass } from '@/lib/market-colors'

type View = 'values' | 'periods' | 'quantiles' | 'relations' | 'combination' | 'events'
type Options = Parameters<typeof api.factorView>[2]

export function FactorDetailTable({
  context,
  view,
  options,
  columns,
}: {
  context: FactorContext
  view: View
  options: Options
  columns: Array<[string, string]>
}) {
  useLocale()
  const [offset, setOffset] = useState(0)
  const filters = { ...options, offset, limit: 100 }
  const query = useQuery({
    queryKey: ['factor-detail', context.runId, context.scope, view, filters],
    queryFn: ({ signal }) => api.factorView(context.runId, view, filters, signal, context.scope),
    retry: false,
    staleTime: Number.POSITIVE_INFINITY,
  })
  const page = query.data
  if (!page)
    return (
      <>
        <QueryError error={query.error as Error | null} />
        {query.isPending && <LoadingState>{msg('factor.loadingDetails')}</LoadingState>}
      </>
    )
  const rows = page[view] as Array<Record<string, unknown>>
  return (
    <div className="min-w-0 space-y-3">
      {rows.length ? (
        <div
          className="max-h-96 overflow-auto [&>[data-slot=table-container]]:overflow-visible"
          role="region"
          aria-label={msg('factor.details', { v0: humanLabel(view) })}
          tabIndex={0}
        >
          <Table>
            <TableHeader className="sticky top-0 z-10 bg-background">
              <TableRow>
                {columns.map(([key, label]) => (
                  <TableHead
                    key={key}
                    className={rows.some((row) => typeof row[key] === 'number') ? 'text-right' : undefined}
                  >
                    {label}
                    {key.endsWith('_at') || key === 'fit_cutoff' ? msg('factor.beijingTime') : ''}
                  </TableHead>
                ))}
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((row, index) => (
                <TableRow key={index}>
                  {columns.map(([key]) => (
                    <TableCell
                      key={key}
                      title={row[key] == null ? undefined : String(row[key])}
                      className={
                        typeof row[key] === 'number'
                          ? `text-right font-mono tabular-nums ${marketMetricClass(key, row[key])}`
                          : 'max-w-72 whitespace-normal'
                      }
                    >
                      {display(key, row[key])}
                    </TableCell>
                  ))}
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      ) : (
        <EmptyState>{msg('factor.noDetailsForThisSegment')}</EmptyState>
      )}
      <PageControls page={page} onChange={setOffset} />
    </div>
  )
}

function display(key: string, value: unknown): string {
  if (value == null) return '—'
  if (typeof value === 'number') return formatNumber(value, Number.isInteger(value) ? 0 : 6)
  if (key === 'instrument_id') return String(value).slice(String(value).indexOf(':') + 1)
  if (key.endsWith('_at') || key === 'fit_cutoff') return formatBeijingTime(String(value))
  return humanLabel(String(value))
}

function PageControls({ page, onChange }: { page: FactorRunView; onChange: (offset: number) => void }) {
  useLocale()
  const end = page.offset + page.returned_rows
  return (
    <div className="flex flex-wrap items-center justify-between gap-3 text-xs text-muted-foreground">
      <span>
        {msg('factor.rowsOf', { v0: page.total_rows ? page.offset + 1 : 0, v1: end, v2: page.total_rows })}
      </span>
      <div className="flex gap-2">
        <Button
          size="sm"
          variant="outline"
          disabled={page.offset === 0}
          onClick={() => onChange(Math.max(0, page.offset - 100))}
        >
          {msg('common.previousPage')}
        </Button>
        <Button
          size="sm"
          variant="outline"
          disabled={end >= page.total_rows}
          onClick={() => onChange(page.offset + 100)}
        >
          {msg('common.nextPage')}
        </Button>
        <Button
          size="sm"
          variant="outline"
          disabled={end >= page.total_rows}
          onClick={() => onChange(Math.floor((page.total_rows - 1) / 100) * 100)}
        >
          {msg('factor.lastPage')}
        </Button>
      </div>
    </div>
  )
}
