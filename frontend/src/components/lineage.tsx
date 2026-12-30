import { msg, useLocale } from '@/lib/i18n'
/** 按冻结身份归组。同一因子值可用于多次回测，回放关系始终挂在实际来源运行下。 */
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { GitFork } from 'lucide-react'
import { api } from '@/lib/api'
import { runtimeConfig } from '@/lib/runtime-config'
import { QueryError } from '@/components/domain'
import { Button } from '@/components/ui/button'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'

type Row = Awaited<ReturnType<typeof api.lineage>>[number]
type Props = { kind: 'run' | 'strategy' | 'deployment'; identity: string; inline?: boolean }

function RunLink({ id, name, run, selection }: {
  id: string
  name?: string | null
  run?: string | null
  selection?: Row['source_selection']
}) {
  const search = selection
    ? { run: run ?? undefined, output: selection.output, stage: selection.stage, label: selection.label }
    : { run: run ?? undefined }
  return (
    <Link
      className="text-primary hover:underline"
      to="/experiments/$experimentId"
      params={{ experimentId: id }}
      search={search}
      title={[id, run].filter(Boolean).join(' · ')}
    >
      {name || id}
      {selection && <span className="ml-1">{selection.output} · {selection.label}</span>}
      {name && <span className="ml-1 font-mono text-muted-foreground">#{id.slice(-4)}</span>}
      {run && <span className="ml-1 font-mono text-muted-foreground">/{run.slice(-6)}</span>}
    </Link>
  )
}

function groupLinks(rows: Row[], kind: Props['kind'], identity: string) {
  const sources = new Map<string, Row>()
  const versions = new Set<string>()
  const strategies = new Map<string, Map<string, Row>>()
  const deployments = new Set<string>()
  const runs = new Set<string>()
  for (const row of rows) {
    if (row.version) versions.add(row.version)
    if (row.source_run && row.source_experiment && !(kind === 'run' && row.source_run === identity)) {
      sources.set(row.source_run, row)
    }
    if (!row.strategy) continue
    const group = strategies.get(row.strategy) ?? new Map<string, Row>()
    // 只有实验级绑定时仍保留每个部署，不暗示某次运行参与了回放。
    group.set(row.run ?? JSON.stringify([row.experiment, row.deployments]), row)
    strategies.set(row.strategy, group)
    if (row.run && !(kind === 'run' && row.run === identity)) runs.add(row.run)
    for (const id of row.deployments) {
      if (kind !== 'deployment' || id !== identity) deployments.add(id)
    }
  }
  const counts = [
    sources.size && sources.size + msg('factor.sources'),
    versions.size && versions.size + msg('factor.rawVersions'),
    kind !== 'strategy' && strategies.size && strategies.size + msg('factor.strategies'),
    runs.size && runs.size + msg('factor.backtests'),
    deployments.size && deployments.size + msg('factor.deployments'),
  ].filter(Boolean)
  return { sources, versions, strategies, summary: counts.join(' · ') }
}

export function Lineage({ kind, identity, inline = false }: Props) {
  useLocale()
  const query = useQuery({
    queryKey: ['lineage', kind, identity],
    queryFn: ({ signal }) => api.lineage(kind, identity, signal),
    enabled: runtimeConfig().allow_review,
  })
  if (query.error) return <QueryError error={query.error} />
  if (!query.data?.length) return null
  const { sources, versions, strategies, summary } = groupLinks(query.data, kind, identity)
  if (!summary) return null
  const content = (
    <nav
      aria-label={msg('factor.runSource')}
      className="grid gap-3 text-xs leading-5 [overflow-wrap:anywhere]"
    >
      {!!sources.size && (
        <section>
          <h4 className="font-semibold">{msg('factor.upstreamSources')}</h4>
          {[...sources].map(([run, row]) => (
            <div key={run}>
              <RunLink id={row.source_experiment!} name={row.source_name} run={run} selection={row.source_selection} />
            </div>
          ))}
        </section>
      )}
      {!!versions.size && (
        <section>
          <h4 className="font-semibold">{msg('factor.publishedRawValues')}</h4>
          {[...versions].map((version) => (
            <div key={version} className="flex flex-wrap justify-between gap-x-2" title={version}>
              <span>{version.split('@')[0]}</span>
              <code className="max-w-full select-all text-muted-foreground">
                {inline ? version.split('@')[1] : 'rev-…' + version.slice(-6)}
              </code>
            </div>
          ))}
        </section>
      )}
      {!!strategies.size && (
        <section>
          <h4 className="font-semibold">
            {kind === 'deployment'
              ? msg('factor.sourceStrategiesAndRuns')
              : sources.size && kind === 'run'
                ? msg('factor.strategiesAndDeployments')
                : msg('factor.downstreamStrategiesAndRuns')}
          </h4>
          {[...strategies].map(([strategy, group]) => (
            <div key={strategy} className="mt-1 grid gap-1">
              {kind !== 'strategy' && (
                <Link
                  className="font-medium text-primary hover:underline"
                  to="/strategies/$strategyId"
                  params={{ strategyId: strategy }}
                >
                  {strategy}
                </Link>
              )}
              {[...group].map(([key, row]) => (
                <div key={key} className="grid gap-0.5 border-l pl-2">
                  {row.experiment && !(kind === 'run' && row.run === identity) && (
                    <RunLink id={row.experiment} name={row.experiment_name} run={row.run} />
                  )}
                  {kind === 'deployment' && row.frequency && (
                    <span>
                      {msg('factor.replayInterval', {
                        v0: row.frequency === '4h' ? msg('common.4hFrom1HBars') : row.frequency,
                      })}
                    </span>
                  )}
                  {row.deployments.map((id) => (
                    <div key={id}>
                      {!(kind === 'deployment' && id === identity) && (
                        <Link
                          className="text-primary hover:underline"
                          to="/deployments/$deploymentId"
                          params={{ deploymentId: id }}
                        >
                          {msg('factor.deployment', { v0: id })}
                        </Link>
                      )}
                      {row.releases
                        ?.filter((item) => item.deployment === id)
                        .map(({ release, fixed, comparison }) => (
                          <div key={release}>
                            {fixed ? msg('factor.fixedReplay') : msg('factor.referenceBacktest')} · {release}
                            {!!comparison?.difference_keys.length &&
                              msg('factor.recheckPending') + comparison.difference_keys.join('、')}
                            {Object.entries(comparison?.declared_differences ?? {}).map(([key, impact]) => (
                              <span key={key}>
                                {' '}
                                · {key} {impact}
                              </span>
                            ))}
                          </div>
                        ))}
                    </div>
                  ))}
                </div>
              ))}
            </div>
          ))}
        </section>
      )}
    </nav>
  )
  if (inline) return content
  return (
    <Popover>
      <PopoverTrigger
        render={<Button variant="outline" size="sm" className="h-7 max-w-full gap-1 px-2 text-xs" />}
      >
        <GitFork className="size-3.5" />
        {msg('factor.lineage')}
        <span className="hidden xl:inline">（{summary}）</span>
      </PopoverTrigger>
      <PopoverContent align="end" className="max-h-[75dvh] w-[min(28rem,92vw)] overflow-auto">
        <div className="mb-2 border-b pb-2 text-xs text-muted-foreground">{summary}</div>
        {content}
      </PopoverContent>
    </Popover>
  )
}
