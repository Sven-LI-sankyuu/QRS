/** 部署详情按概况、表现、图表、仓位、诊断、活动与审计纵向排列。 */
import { keepPreviousData, useQuery } from '@tanstack/react-query'
import { useParams } from '@tanstack/react-router'
import {
  CollapsibleSection,
  DescriptionTable,
  EmptyState,
  PageHeader,
  QueryError,
  RecordTable,
  Section,
} from '@/components/domain'
import { DeploymentResult } from '@/components/deployment-result'
import { DeploymentControl } from '@/components/deployment-control'
import { Events, Candidates, Reports } from '@/components/deployment-activity'
import { DataTable } from '@/components/data-table'
import { Badge } from '@/components/ui/badge'
import { api } from '@/lib/api'
import { formatNumber, formatScalar } from '@/lib/format'
import { lifecycleLabels, gateLabels, healthLabels } from '@/lib/deployment-labels'
import type { BrokerView, DeploymentStatus } from '@/lib/deployment-schemas'

function ReleaseAudit({ view }: { view: BrokerView }) {
  const id = view.deployment_id!
  const releases = useQuery({
    queryKey: ['deployment-releases', id],
    queryFn: ({ signal }) => api.deploymentReleases(id, signal),
    staleTime: 30000,
  })
  return (
    <div className="space-y-5">
      <DescriptionTable
        rows={[
          ['部署身份', id],
          ['来源实验', formatScalar(view.instance?.source_experiment_id)],
          ['观察版本', view.view_id],
          ['账户事实时间', view.as_of ?? '尚无'],
        ]}
      />
      <DataTable
        columns={[
          {
            accessorKey: 'release_id',
            header: 'Release',
            cell: ({ row }) => row.original.release_id,
          },
          {
            accessorKey: 'source_experiment_id',
            header: '来源实验',
            cell: ({ row }) => row.original.source_experiment_id ?? '—',
          },
          {
            accessorKey: 'deployment_hook',
            header: '部署钩子',
            cell: ({ row }) => row.original.deployment_hook ?? '—',
          },
          {
            id: 'policy',
            header: '执行权限',
            cell: ({ row }) => {
              const policy = row.original.execution_policy
              return [
                `订单${policy.allow_order_submission ? '允许' : '关闭'}`,
                `人工启用${policy.require_human_arm ? '要求' : '免除'}`,
              ].join('；')
            },
          },
          { accessorKey: 'created_at', header: '创建时间' },
          { accessorKey: 'workspace_commit', header: '工作区提交', cell: ({ row }) => row.original.workspace_commit?.slice(0, 12) ?? '未记录' },
          { accessorKey: 'sha256', header: '冻结发布摘要' },
        ]}
        data={releases.data ?? []}
      />
      <QueryError error={releases.error} />
      <details className="border-t pt-3">
        <summary className="cursor-pointer text-sm font-medium">部署登记参数</summary>
        <RecordTable value={view.instance ?? {}} />
      </details>
      {view.extensions.map((extension) => (
        <CollapsibleSection title={extension.title} key={extension.key}>
          <DescriptionTable
            rows={extension.fields.map((field) => [field.label, formatScalar(field.value)])}
          />
        </CollapsibleSection>
      ))}
    </div>
  )
}

/** 公开分区只读取服务端声明的材料，不启动账户控制或工作区历史查询。 */
function PublishedDeployment({ status }: { status: DeploymentStatus }) {
  const id = status.deployment_id
  const sections = status.capabilities.public_sections ?? []
  const observation = useQuery({
    queryKey: ['published-observation', id, status.view_revision],
    queryFn: ({ signal }) => api.publishedObservation(id, signal),
    enabled: sections.includes('observation'),
  })
  const performance = useQuery({
    queryKey: ['published-performance', id, status.data_revision],
    queryFn: ({ signal }) => api.publishedPerformance(id, status.data_revision, signal),
    enabled: sections.includes('performance'),
  })
  const releases = useQuery({
    queryKey: ['published-releases', id, status.data_revision],
    queryFn: ({ signal }) => api.publishedReleases(id, signal),
    enabled: sections.includes('releases'),
  })
  const facts = performance.data
  const view = observation.data
  return (
    <div className="space-y-6">
      <QueryError error={observation.error ?? performance.error ?? releases.error} />
      {view && <Section title="部署观察">
        <DescriptionTable rows={[
          ['观察版本', view.view_id], ['交易日', formatScalar(view.session_date)],
          ['账户事实时间', formatScalar(view.as_of)], ['生成时间', view.generated_at],
        ]} />
      </Section>}
      {facts && <Section title="策略表现">
        <DescriptionTable rows={[
          ['期初权益', facts.initial_equity == null ? '—' : `${formatNumber(facts.initial_equity)} ${facts.currency}`],
          ['最新权益', facts.equity == null ? '—' : `${formatNumber(facts.equity)} ${facts.currency}`],
          [facts.return_verified ? '收益率' : '权益变化', facts.change_percent == null ? '—' : `${formatNumber(facts.change_percent)}%`],
          ['事实时间', formatScalar(facts.as_of)],
        ]} />
      </Section>}
      {releases.data && <Section title="发布记录">
        <DataTable columns={[
          { accessorKey: 'release_id', header: 'Release' },
          { accessorKey: 'created_at', header: '创建时间' },
          { accessorKey: 'sha256', header: '冻结发布摘要' },
        ]} data={releases.data} />
      </Section>}
    </div>
  )
}

export function DeploymentDetailPage() {
  const { deploymentId: id } = useParams({ from: '/deployments/$deploymentId' })
  const status = useQuery({
    queryKey: ['deployment-status', id],
    queryFn: ({ signal }) => api.deploymentStatus(id, signal),
    refetchInterval: (query) =>
      query.state.data?.capabilities.public_sections ? false :
        query.state.data?.observation_source === 'statement' ? 60_000 : 5_000,
  })
  const published = status.data?.capabilities.public_sections != null
  const query = useQuery({
    queryKey: ['deployment-view', id, status.data?.data_revision],
    queryFn: ({ signal }) => api.deploymentView(id, signal),
    enabled: !!status.data && !published && status.data.revision > 0,
    placeholderData: keepPreviousData,
    staleTime: Infinity,
  })
  const state = status.data
  const view = query.data
  return (
    <>
      <PageHeader
        title={state?.name ?? '部署详情'}
        breadcrumbs={
          state
            ? [
                {
                  label: state.environment === 'live' ? '实盘交易' : '模拟交易',
                  href: '/deployments?env=' + state.environment,
                },
                {
                  label: state.strategy_name,
                  href: state.strategy_id ? '/strategies/' + encodeURIComponent(state.strategy_id) : undefined,
                },
                { label: state.name },
              ]
            : [{ label: '部署详情' }]
        }
        actions={
          state && (
            <div className="flex flex-wrap gap-2">
              <Badge>{lifecycleLabels[state.lifecycle]}</Badge>
              <Badge variant="outline">{gateLabels[state.execution_gate.state]}</Badge>
              <Badge variant={state.health.status === 'ok' ? 'secondary' : 'destructive'}>
                {healthLabels[state.health.status]}
              </Badge>
            </div>
          )
        }
      />
      <QueryError error={status.error ?? query.error} />
      {state && !published && <DeploymentControl id={id} />}
      {state &&
        (state.health.warnings.length > 0 ||
          state.health.active_issues.length > 0 ||
          state.execution_gate.block_reasons.length > 0) && (
          <div
            className="divide-y divide-border border border-border"
            data-testid="deployment-alerts"
          >
            {state.health.active_issues.map((issue, index) => (
              <details className="border-l-2 border-l-destructive px-3 py-2 text-sm" key={index}>
                <summary className="cursor-pointer text-destructive" role="alert">
                  {issue.recovery_phase === 'waiting_session'
                    ? '网关已重连，等待下个交易时段核验'
                    : issue.message}
                </summary>
                <RecordTable value={issue} />
              </details>
            ))}
            {state.health.warnings.map((warning) => (
              <p
                role="status"
                className="border-l-2 border-l-amber-500 px-3 py-2 text-sm"
                key={warning}
              >
                {warning}
              </p>
            ))}
            {state.execution_gate.block_reasons.length > 0 && (
              <details className="px-3 py-2 text-sm">
                <summary className="cursor-pointer font-medium">下单限制</summary>
                {state.execution_gate.block_reasons.map((reason) => (
                  <p className="mt-2 text-sm" key={reason.code}>
                    {reason.message}
                  </p>
                ))}
              </details>
            )}
          </div>
        )}
      {state && published && <PublishedDeployment status={state} />}
      {state && !published && state.revision === 0 && <EmptyState>尚无已发布的账户观察。</EmptyState>}
      {state && !published && view && (
        <div className="space-y-6" key={id}>
          <DeploymentResult
            view={{
              ...view,
              observation_source: state.observation_source,
              generated_at: state.generated_at,
              extensions: state.extensions,
            }}
          />
          <div className="space-y-6">
            <CollapsibleSection title="市场状态与候选标的">
              {state.capabilities.candidates ? (
                <Candidates view={view} />
              ) : (
                <EmptyState>尚无已发布的市场状态与候选标的。</EmptyState>
              )}
            </CollapsibleSection>
            <CollapsibleSection title="策略决策与订单成交流水">
              <Events view={view} />
            </CollapsibleSection>
          </div>
          <CollapsibleSection title="报告与投递">
            <Reports view={view} />
          </CollapsibleSection>
          <CollapsibleSection title="运行与发布">
            <ReleaseAudit view={{ ...view, extensions: state.extensions }} />
          </CollapsibleSection>
        </div>
      )}
    </>
  )
}
