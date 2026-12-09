import { runtimeConfig } from '@/lib/runtime-config'
import { useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Link, useParams } from '@tanstack/react-router'
import { RefreshCw } from 'lucide-react'
import {
  DescriptionTable,
  EmptyState,
  PageHeader,
  QueryError,
  RecordTable,
  Section,
  StatusBadge,
} from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api } from '@/lib/api'
import { formatDate, formatNumber } from '@/lib/format'

export function RunPage() {
  const { runId } = useParams({ from: '/runs/$runId' })
  const queryClient = useQueryClient()
  const run = useQuery({
    queryKey: ['run', runId],
    queryFn: ({ signal }) => api.run(runId, signal),
    staleTime: 5_000,
    refetchInterval: (query) => (query.state.data?.artifact_state?.state === 'rehydrating' ? 1500 : false),
  })
  const rehydrate = useMutation({
    mutationFn: () => api.rehydrateRun(runId),
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: ['run', runId] })
    },
  })
  const experiment = useQuery({
    queryKey: ['experiment', run.data?.experiment_id],
    queryFn: ({ signal }) => api.experiment(run.data!.experiment_id, signal),
    enabled: Boolean(run.data?.experiment_id),
    staleTime: 30_000,
  })
  const [showLogs, setShowLogs] = useState(false)
  const logs = useQuery({
    queryKey: ['logs', runId],
    queryFn: ({ signal }) => api.logs(runId, signal),
    enabled: Boolean(run.data) && (showLogs || run.data?.status === 'failed'),
    staleTime: Number.POSITIVE_INFINITY,
  })
  return (
    <>
      <PageHeader
        title="执行记录"
        breadcrumbs={
          experiment.data
            ? [
                { label: '策略库', href: '/strategies' },
                {
                  label: experiment.data.strategy_name,
                  href: experiment.data.strategy_id ? `/strategies/${encodeURIComponent(experiment.data.strategy_id)}` : undefined,
                },
                {
                  label: experiment.data.name,
                  href: `/experiments/${encodeURIComponent(experiment.data.experiment_id)}`,
                },
                { label: runId },
              ]
            : [{ label: '实验结果', href: '/experiments' }, { label: runId }]
        }
        actions={run.data && <StatusBadge status={run.data.status} />}
      />
      {run.data && (
        <>
          {run.data.artifact_state && (
            <div className="flex flex-wrap items-center justify-between gap-3 border-l-2 border-amber-500 px-4 py-3 text-sm text-amber-700 dark:text-amber-400">
              <div>
                <div>
                  {run.data.artifact_state.state === 'rehydrating'
                    ? '正在按冻结配置重新计算结果，完成后页面会自动刷新。'
                    : '结果工件已释放以节省磁盘空间，可以按原配置重新计算。'}
                </div>
                {run.data.artifact_state.rehydrate_error && (
                  <div className="mt-1 text-destructive">{run.data.artifact_state.rehydrate_error}</div>
                )}
              </div>
              {runtimeConfig().allow_writes && (
                <Button
                  type="button"
                  variant="outline"
                  size="sm"
                  disabled={run.data.artifact_state.state === 'rehydrating' || rehydrate.isPending}
                  onClick={() => rehydrate.mutate()}
                >
                  <RefreshCw
                    className={
                      rehydrate.isPending || run.data.artifact_state.state === 'rehydrating'
                        ? 'animate-spin'
                        : ''
                    }
                  />
                  重新计算
                </Button>
              )}
            </div>
          )}
          <DescriptionTable
            rows={[
              [
                '所属实验',
                <Link
                  className="hover:underline"
                  to="/experiments/$experimentId"
                  params={{ experimentId: run.data.experiment_id }}
                >
                  {run.data.experiment_id}
                </Link>,
              ],
              ['执行标识', <code>{run.data.run_id}</code>],
              ['创建时间', formatDate(run.data.created_at)],
              ['开始时间', formatDate(run.data.started_at)],
              ['完成时间', formatDate(run.data.finished_at)],
              ['重试来源', run.data.retry_of ?? '—'],
              ['失败阶段', String(run.data.failure_stage ?? '—')],
              ['错误', run.data.error ?? '—'],
            ]}
          />
          <Section title="执行日志">
            {logs.data ? (
              <>
                <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words text-xs">
                  {logs.data.text}
                </pre>
                {logs.data.truncated && (
                  <p className="text-sm text-muted-foreground">日志较长，当前显示前 100,000 字符。</p>
                )}
              </>
            ) : (
              <Button variant="outline" onClick={() => setShowLogs(true)}>
                读取执行日志
              </Button>
            )}
            <QueryError error={logs.error as Error | null} />
          </Section>
          <Section title="解析后的配置">
            <RecordTable value={run.data.resolved_config} />
          </Section>
          <Section title="结果工件">
            {run.data.manifest?.files.length ? (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>文件</TableHead>
                      <TableHead className="text-right">行数</TableHead>
                      <TableHead className="text-right">大小</TableHead>
                      <TableHead>内容摘要</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {run.data.manifest.files.map((file) => (
                      <TableRow key={file.path}>
                        <TableCell>{file.path}</TableCell>
                        <TableCell className="text-right font-mono">{file.rows ?? '—'}</TableCell>
                        <TableCell className="text-right font-mono">
                          {formatNumber(file.bytes, 0)} B
                        </TableCell>
                        <TableCell>
                          <code className="text-xs">{file.sha256}</code>
                        </TableCell>
                      </TableRow>
                    ))}
                  </TableBody>
                </Table>
              </div>
            ) : (
              <EmptyState>该执行没有工件清单。</EmptyState>
            )}
          </Section>
        </>
      )}
      <QueryError error={(run.error ?? experiment.error ?? rehydrate.error) as Error | null} />
    </>
  )
}
