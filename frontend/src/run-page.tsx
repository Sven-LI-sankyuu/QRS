import { msg, useLocale } from '@/lib/i18n'
import { experimentBreadcrumbs } from '@/lib/breadcrumbs'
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
  useLocale()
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
        title={msg('terms.run')}
        breadcrumbs={
          experiment.data
            ? experimentBreadcrumbs(experiment.data, runId)
            : [{ label: msg('terms.experimentResult'), href: '/experiments' }, { label: runId }]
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
                    ? msg('experiment.recalculatingWithTheFrozenConfigurationThePage')
                    : msg('experiment.resultsWereReleasedToFreeDiskSpace')}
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
                  {msg('experiment.recalculate')}
                </Button>
              )}
            </div>
          )}
          <DescriptionTable
            rows={[
              [
                msg('experiment.experiment'),
                <Link
                  className="hover:underline"
                  to="/experiments/$experimentId"
                  params={{ experimentId: run.data.experiment_id }}
                >
                  {run.data.experiment_id}
                </Link>,
              ],
              [msg('experiment.runId'), <code>{run.data.run_id}</code>],
              [msg('experiment.created2'), formatDate(run.data.created_at)],
              [msg('experiment.started'), formatDate(run.data.started_at)],
              [msg('experiment.finished'), formatDate(run.data.finished_at)],
              [msg('experiment.retryOf'), run.data.retry_of ?? '—'],
              [msg('experiment.failureStage'), String(run.data.failure_stage ?? '—')],
              [msg('experiment.error'), run.data.error ?? '—'],
            ]}
          />
          <Section title={msg('experiment.runLog')}>
            {logs.data ? (
              <>
                <pre className="max-h-96 overflow-auto whitespace-pre-wrap break-words text-xs">
                  {logs.data.text}
                </pre>
                {logs.data.truncated && (
                  <p className="text-sm text-muted-foreground">
                    {msg('experiment.longLogFirst100000CharactersShown')}
                  </p>
                )}
              </>
            ) : (
              <Button variant="outline" onClick={() => setShowLogs(true)}>
                {msg('experiment.loadRunLog')}
              </Button>
            )}
            <QueryError error={logs.error as Error | null} />
          </Section>
          <Section title={msg('experiment.resolvedConfiguration')}>
            <RecordTable value={run.data.resolved_config} />
          </Section>
          <Section title={msg('experiment.resultArtifacts')}>
            {run.data.manifest?.files.length ? (
              <div className="overflow-x-auto">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>{msg('experiment.file')}</TableHead>
                      <TableHead className="text-right">{msg('experiment.rows')}</TableHead>
                      <TableHead className="text-right">{msg('experiment.size')}</TableHead>
                      <TableHead>{msg('experiment.contentDigest')}</TableHead>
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
              <EmptyState>{msg('experiment.noArtifactManifestForThisRun')}</EmptyState>
            )}
          </Section>
        </>
      )}
      <QueryError error={(run.error ?? experiment.error ?? rehydrate.error) as Error | null} />
    </>
  )
}
