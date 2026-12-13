import { msg, useLocale } from '@/lib/i18n'
/** 网页与飞书采用相同报告合同，页面提供可展开的完整摘要预览。 */
import { BrokerPositionChart } from '@/components/broker-position-chart'
import { TradingChart } from '@/components/trading-chart'
import { DescriptionTable, EmptyState } from '@/components/domain'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { DeploymentReport } from '@/lib/deployment-schemas'
import { marketMetricClass } from '@/lib/market-colors'

export function TradingReportContent({ report }: { report: DeploymentReport }) {
  useLocale()
  const issues = report.source_refs.filter((row) => row.scope === 'notification-health-gate' && row.module)
  return (
    <div className="space-y-5">
      <p className="whitespace-pre-wrap text-sm text-muted-foreground">
        {msg('deployment.dataThrough', { v0: report.summary, v1: report.as_of })}
      </p>
      <DescriptionTable
        columns={2}
        rows={report.metrics.map((row) => [
          row.label,
          <span className={marketMetricClass(row.key ?? '', row.raw_value)}>
            {`${row.value ?? '—'} ${row.unit ?? ''}`}
          </span>,
        ])}
      />
      {issues.length > 0 && (
        <div>
          <h3 className="mb-2 text-sm font-medium">{msg('deployment.allIssues', { v0: issues.length })}</h3>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>{msg('deployment.module')}</TableHead>
                <TableHead>{msg('common.reason')}</TableHead>
                <TableHead>{msg('deployment.occurredAt')}</TableHead>
                <TableHead>{msg('deployment.impact')}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {issues.map((row, index) => (
                <TableRow key={index}>
                  <TableCell>{String(row.module)}</TableCell>
                  <TableCell className="whitespace-normal">{String(row.reason ?? row.state ?? '')}</TableCell>
                  <TableCell>{String(row.occurred_at ?? '')}</TableCell>
                  <TableCell className="whitespace-normal">{String(row.impact ?? '')}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      )}
      {report.line_charts.map((chart) => (
        <div key={chart.title}>
          <h3 className="mb-2 text-sm font-medium">
            {chart.title}（{chart.unit}）
          </h3>
          <p className="mb-3 text-xs text-muted-foreground">
            {msg('deployment.sourcePointsDisplayed', {
              v0: chart.description,
              v1: chart.source_count,
              v2: chart.points.length,
            })}
          </p>
          <TradingChart
            intraday
            height={260}
            percentage={chart.unit === '%'}
            series={[
              {
                name: chart.title,
                color: '#3b82f6',
                data: chart.points.map((point) => ({ date: point.at, value: point.value })),
              },
            ]}
          />
        </div>
      ))}
      {report.chart.length > 0 && (
        <div>
          <h3 className="mb-2 text-sm font-medium">{report.chart_title}</h3>
          {report.chart_measure && report.chart_unit ? (
            <BrokerPositionChart rows={report.chart} currency={report.chart_unit} />
          ) : (
            <EmptyState>{msg('deployment.chartMeasureOrUnitMissingFromOriginal')}</EmptyState>
          )}
        </div>
      )}
      {report.tables.map((table) => (
        <div key={table.title}>
          <h3 className="mb-2 text-sm font-medium">{table.title}</h3>
          {!table.rows.length ? (
            <EmptyState>{msg('deployment.noRecords')}</EmptyState>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  {table.columns.map((column) => (
                    <TableHead key={column}>{column}</TableHead>
                  ))}
                </TableRow>
              </TableHeader>
              <TableBody>
                {table.rows.map((row, index) => (
                  <TableRow key={index}>
                    {row.map((value, column) => (
                      <TableCell
                        className={`whitespace-normal ${marketMetricClass(table.column_keys?.[column] ?? '', table.raw_rows?.[index]?.[column])}`}
                        key={column}
                      >
                        {value}
                      </TableCell>
                    ))}
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </div>
      ))}
    </div>
  )
}
