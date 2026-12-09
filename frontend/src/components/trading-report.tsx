/** 网页与飞书采用相同报告合同，页面提供可展开的完整摘要预览。 */
import { BrokerPositionChart } from '@/components/broker-position-chart'
import { TradingChart } from '@/components/trading-chart'
import { DescriptionTable, EmptyState } from '@/components/domain'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { DeploymentReport } from '@/lib/deployment-schemas'
import { marketMetricClass } from '@/lib/market-colors'

export function TradingReportContent({ report }: { report: DeploymentReport }) {
  const issues = report.source_refs.filter((row) => row.scope === 'notification-health-gate' && row.module)
  return (
    <div className="space-y-5">
      <p className="whitespace-pre-wrap text-sm text-muted-foreground">
        {report.summary} · 数据截至 {report.as_of}
      </p>
      <DescriptionTable
        columns={2}
        rows={report.metrics.map((row) => [
          row.label,
          <span className={marketMetricClass(row.label, row.value)}>
            {`${row.value ?? '—'} ${row.unit ?? ''}`}
          </span>,
        ])}
      />
      {issues.length > 0 && (
        <div>
          <h3 className="mb-2 text-sm font-medium">全部异常明细 · {issues.length} 项</h3>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>模块</TableHead>
                <TableHead>原因</TableHead>
                <TableHead>发生时间</TableHead>
                <TableHead>影响</TableHead>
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
            {chart.description} · 原始 {chart.source_count} 点，图中 {chart.points.length} 点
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
          <BrokerPositionChart
            rows={report.chart}
            currency={
              report.chart_title.includes('占账户权益')
                ? '%'
                : (report.metrics.find((row) => row.unit)?.unit ?? '')
            }
          />
        </div>
      )}
      {report.tables.map((table) => (
        <div key={table.title}>
          <h3 className="mb-2 text-sm font-medium">{table.title}</h3>
          {!table.rows.length ? (
            <EmptyState>无记录。</EmptyState>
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
                        className={`whitespace-normal ${marketMetricClass(table.columns[column], value)}`}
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
