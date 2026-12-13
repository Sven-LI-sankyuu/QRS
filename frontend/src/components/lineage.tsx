/** 按实际运行展示上游原值、配方与固定回放，多个引用逐行呈现。 */
import { useQuery } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { api } from '@/lib/api'
import { runtimeConfig } from '@/lib/runtime-config'
import { QueryError } from '@/components/domain'

export function Lineage({ kind, identity }: { kind: 'run' | 'strategy' | 'deployment'; identity: string }) {
  const query = useQuery({
    queryKey: ['lineage', kind, identity],
    queryFn: ({ signal }) => api.lineage(kind, identity, signal),
    enabled: runtimeConfig().allow_review,
  })
  if (query.error) return <QueryError error={query.error} />
  if (!query.data?.length) return null
  return (
    <nav aria-label="运行来源" className="grid gap-2 text-xs">
      {query.data.map((r, index) => (
        <div
          key={index}
          className="flex flex-wrap items-center gap-2 break-all [&_a]:text-primary [&_a]:underline"
        >
          {r.source_experiment && r.source_run && (
            <Link
              to="/experiments/$experimentId"
              params={{ experimentId: r.source_experiment }}
              search={{ run: r.source_run }}
            >
              因子实验 {r.source_experiment}
            </Link>
          )}
          {r.version && <code>原值 {r.version}</code>}
          {r.strategy && (
            <Link to="/strategies/$strategyId" params={{ strategyId: r.strategy }}>
              策略 {r.strategy}
            </Link>
          )}
          {r.experiment && r.run && (
            <Link
              to="/experiments/$experimentId"
              params={{ experimentId: r.experiment }}
              search={{ run: r.run }}
            >
              运行 {r.run}
            </Link>
          )}
          {r.experiment && !r.run && (
            <Link to="/experiments/$experimentId" params={{ experimentId: r.experiment }}>
              来源实验 {r.experiment}
            </Link>
          )}
          {kind === 'deployment' && r.frequency && (
            <span>回放周期 {r.frequency === '4h' ? '4h（1h 聚合）' : r.frequency}</span>
          )}
          {r.releases?.map(({ release, deployment, fixed, comparison }) => (
            <span key={deployment + '/' + release}>
              {fixed ? '固定回放' : '参考回测'} · {deployment} / {release}
              {!!comparison?.difference_keys.length && ' · 待复验 ' + comparison.difference_keys.join('、')}
              {Object.entries(comparison?.declared_differences ?? {}).map(([key, impact]) => (
                <span key={key}> · {key} {impact}</span>
              ))}
            </span>
          ))}
          {r.deployments.map((id) => (
            <Link key={id} to="/deployments/$deploymentId" params={{ deploymentId: id }}>
              部署 {id}
            </Link>
          ))}
        </div>
      ))}
    </nav>
  )
}
