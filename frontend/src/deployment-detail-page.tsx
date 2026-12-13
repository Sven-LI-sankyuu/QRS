import { Lineage } from '@/components/lineage'
import { useState } from 'react'
/** 部署详情按概况、表现、图表、仓位、诊断、活动与审计纵向排列。 */
import { Button } from '@/components/ui/button'
import { useQuery } from '@tanstack/react-query'
import { Link, useParams } from '@tanstack/react-router'
import {
  CollapsibleSection,
  DescriptionTable,
  EmptyState,
  LoadingState,
  PageHeader,
  QueryError,
  RecordTable,
  Section,
} from '@/components/domain'
import { DeploymentResult, DeploymentDiagnostics, DeploymentContract } from '@/components/deployment-result'
import { AccountRestrictions, ExecutionDiff } from '@/components/deployment-audit'
import { Events, Candidates, Reports } from '@/components/deployment-activity'
import { DataTable } from '@/components/data-table'
import { Badge } from '@/components/ui/badge'
import { api } from '@/lib/api'
import { formatBeijingTime, formatNumber, formatScalar } from '@/lib/format'
import { lifecycleLabels, gateLabels, healthLabels } from '@/lib/deployment-labels'
import type { BrokerView, DeploymentStatus } from '@/lib/deployment-schemas'

function ReleaseAudit({ view }: { view: BrokerView }) {
  const id = view.deployment_id!
  const releases = useQuery({
    queryKey: ['deployment-releases', id, view.view_id],
    queryFn: ({ signal }) => api.deploymentReleases(id, signal),
    staleTime: 30000,
  })
  return (
    <div className="space-y-5">
      <DescriptionTable
        rows={[
          ['部署身份', id],
          [
            '来源实验',
            typeof view.instance?.source_experiment_id === 'string' && view.instance.source_experiment_id ? (
              <Link
                className="text-primary underline"
                to="/experiments/$experimentId"
                params={{ experimentId: view.instance.source_experiment_id }}
              >
                {view.instance.source_experiment_id}
              </Link>
            ) : (
              '—'
            ),
          ],
          ['观察版本', view.view_id],
          ['账户事实时间（北京）', view.as_of ? formatBeijingTime(view.as_of) : '尚无'],
        ]}
      />
      <QueryError error={releases.error} />
      {releases.isPending && <LoadingState>正在读取发布记录…</LoadingState>}
      {releases.data && !releases.error && (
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
              cell: ({ row }) =>
                row.original.source_experiment_id ? (
                  <Link
                    className="text-primary underline"
                    to="/experiments/$experimentId"
                    params={{ experimentId: row.original.source_experiment_id }}
                  >
                    {row.original.source_experiment_id}
                  </Link>
                ) : (
                  '—'
                ),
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
            {
              accessorKey: 'created_at',
              header: '创建时间（北京）',
              cell: ({ row }) => formatBeijingTime(row.original.created_at),
            },
            {
              accessorKey: 'workspace_commit',
              header: '工作区提交',
              cell: ({ row }) => row.original.workspace_commit?.slice(0, 12) ?? '未记录',
            },
            { accessorKey: 'sha256', header: '冻结发布摘要' },
          ]}
          data={releases.data ?? []}
        />
      )}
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
  const [showReleases, setShowReleases] = useState(false)
  const releases = useQuery({
    queryKey: ['published-releases', id, status.data_revision],
    queryFn: ({ signal }) => api.publishedReleases(id, signal),
    enabled: showReleases && sections.includes('releases'),
  })
  const facts = performance.data
  const view = observation.data
  return (
    <div className="space-y-6">
      <QueryError error={observation.error ?? performance.error} />
      {!sections.length && <EmptyState>尚无已公开的账户观察或绩效。</EmptyState>}
      {facts && (
        <Section title="整账户表现">
          <DescriptionTable
            rows={[
              [
                '期初权益',
                facts.initial_equity == null
                  ? '—'
                  : `${formatNumber(facts.initial_equity)} ${facts.currency}`,
              ],
              ['最新权益', facts.equity == null ? '—' : `${formatNumber(facts.equity)} ${facts.currency}`],
              [
                '累计收益率',
                (!facts.return_verified && facts.return_status !== 'partial') || facts.change_percent == null
                  ? '—'
                  : `${formatNumber(facts.change_percent)}%`,
              ],
              ['收益核验截至', facts.return_session_date ?? '待核验'],
              ['账户事实时间', formatScalar(facts.as_of)],
            ]}
          />
        </Section>
      )}
      {view && (
        <Section title="部署观察">
          <DescriptionTable
            rows={[
              ['观察版本', view.view_id],
              ['交易日', formatScalar(view.session_date)],
              ['账户事实时间', formatScalar(view.as_of)],
              ['生成时间', view.generated_at],
            ]}
          />
        </Section>
      )}
      {sections.includes('releases') && (
        <CollapsibleSection title="发布记录" onOpenChange={setShowReleases}>
          <QueryError error={releases.error} />
          <DataTable
            columns={[
              { accessorKey: 'release_id', header: 'Release' },
              {
                accessorKey: 'created_at',
                header: '创建时间（北京）',
                cell: ({ row }) => formatBeijingTime(row.original.created_at),
              },
              { accessorKey: 'sha256', header: '冻结发布摘要' },
            ]}
            data={releases.data ?? []}
          />
        </CollapsibleSection>
      )}
    </div>
  )
}

export function DeploymentDetailPage() {
  const { deploymentId: id } = useParams({ from: '/deployments/$deploymentId' })
  const status = useQuery({
    queryKey: ['deployment-status', id],
    queryFn: ({ signal }) => api.deploymentStatus(id, signal),
    refetchInterval: (query) =>
      query.state.data?.capabilities.public_sections
        ? 60_000
        : query.state.data?.observation_source === 'statement'
          ? 60_000
          : 5_000,
  })
  const published = status.data?.capabilities.public_sections != null
  const query = useQuery({
    queryKey: ['deployment-view', id, 'review'],
    queryFn: async ({ signal }) => {
      const view = await api.deploymentView(id, signal)
      return { ...view, observation_source: status.data!.observation_source, extensions: status.data!.extensions }
    },
    enabled: !!status.data && !published && status.data.revision > 0,
    gcTime: 30 * 60_000,
    staleTime: Infinity,
  })
  const state = status.data
  const badges = state && (
    <>
      <Badge>{lifecycleLabels[state.lifecycle]}</Badge>
      <Badge variant="outline">{gateLabels[state.execution_gate.state]}</Badge>
      <Badge variant={state.health.active_issues.length ? 'destructive' : 'secondary'}>
        {healthLabels[state.health.status]}
      </Badge>
    </>
  )
  const view = query.data?.deployment_id === id ? query.data : undefined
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
                ...(state.strategy_id && (!published || state.capabilities.strategy_detail)
                  ? [
                      {
                        label: state.strategy_name,
                        href: '/strategies/' + encodeURIComponent(state.strategy_id),
                      },
                    ]
                  : []),
                { label: state.name },
              ]
            : [{ label: '部署详情' }]
        }
        actions={<div className="hidden flex-wrap gap-2 sm:flex">{badges}</div>}
      />
      {state && (
        <div className="flex flex-wrap items-center gap-2 sm:hidden">
          <h1 className="w-full text-base font-semibold">{state.name}</h1>
          {badges}
        </div>
      )}
      <QueryError error={status.error ?? query.error} />
      {state && (state.health.active_issues.length > 0 || state.health.warnings.length > 0) && (
        <div className="border-l-2 border-amber-600 px-3 py-1 text-sm" data-testid="deployment-alerts">
          <p role="status">
            {[...state.health.active_issues.map((issue) => issue.message), ...state.health.warnings]
              .slice(0, 2)
              .join(' · ')}
          </p>
          <a
            className="underline"
            href="#deployment-issues"
            onClick={() => {
              const details = document.getElementById('deployment-issues')
              if (details instanceof HTMLDetailsElement) details.open = true
            }}
          >
            查看全部 {state.health.active_issues.length + state.health.warnings.length} 项
          </a>
        </div>
      )}
      {state && published && <PublishedDeployment key={id} status={state} />}
      {state && !published && state.revision === 0 && <EmptyState>尚无已发布的账户观察。</EmptyState>}

      {state && !published && view && (
        <div className="space-y-6" key={id}>
          <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
            <Lineage kind="deployment" identity={id} />
            <span>观察 {view.source_sequence} · {formatBeijingTime(view.generated_at)}</span>
            <Button size="sm" variant="outline" disabled={query.isFetching} onClick={() => void query.refetch()}>
              {state.revision > view.source_sequence ? '查看新观察' : '刷新观察'}
            </Button>
          </div>
          <DeploymentResult key={view.source_sequence} view={view} />
          <CollapsibleSection
            title={
              state.observation_source !== 'statement' && view.strategy_id
                ? '策略决策与订单成交流水'
                : '订单与成交流水'
            }
          >
            <Events view={view} />
          </CollapsibleSection>
          {state.capabilities.candidates && (
            <CollapsibleSection title="市场状态与候选标的">
              <Candidates view={view} />
            </CollapsibleSection>
          )}
          <DeploymentDiagnostics view={view} />
          {state.observation_source !== 'statement' && view.strategy_id && (
            <CollapsibleSection title="执行偏差分析">
              <ExecutionDiff state={state} />
            </CollapsibleSection>
          )}
        </div>
      )}
      {state && (state.health.active_issues.length > 0 || state.health.warnings.length > 0) && (
        <CollapsibleSection id="deployment-issues" title="当前异常记录">
          {state.health.active_issues.map((issue) => {
            const visible = Object.fromEntries(
              Object.entries(issue)
                .filter(([key, value]) => value != null && !['pending_ids', 'episode'].includes(key))
                .map(([key, value]) => [
                  key,
                  typeof value === 'string' && ['halted_at', 'checked_at', 'observed_at'].includes(key)
                    ? formatBeijingTime(value)
                    : value,
                ]),
            )
            return (
              <RecordTable
                key={issue.source + issue.code}
                value={visible}
                labels={{
                  halted_at: '停单时间（北京）',
                  checked_at: '最近账本核对（北京）',
                  evidence_gap: '缺失证据',
                  verification_interrupted: '核验中断',
                  source: '来源',
                  code: '问题代码',
                  message: '当前问题',
                  severity: '级别',
                  scope: '范围',
                  observed_at: '观察时间（北京）',
                  recovery_phase: '恢复阶段',
                }}
              />
            )
          })}
          {state.health.warnings.map((warning) => (
            <p key={warning}>{warning}</p>
          ))}
        </CollapsibleSection>
      )}
      {state && !published && (
        <CollapsibleSection title="账户下单限制与停单记录">
          <AccountRestrictions state={state} />
        </CollapsibleSection>
      )}
      {state && !published && view && (
        <div className="space-y-6">
          <CollapsibleSection title="账户快照与合同">
            <DeploymentContract view={view} />
          </CollapsibleSection>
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
