import { issueText, statementStatus } from '@/lib/deployment-labels'
import { msg, useLocale } from '@/lib/i18n'
import { AlertRibbon } from '@/components/alert-ribbon'
import type { AlertEntry } from '@/components/alert-sheet'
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
import { DeploymentQueryScope, deploymentReviewOptions } from '@/lib/deployment-query'
import { formatBeijingTime, formatNumber, formatScalar } from '@/lib/format'
import { lifecycleLabels, gateLabels, healthLabels } from '@/lib/deployment-labels'
import type { BrokerView, DeploymentStatus } from '@/lib/deployment-schemas'

function SessionReadiness({ report }: { report: NonNullable<DeploymentStatus['readiness']> }) {
  useLocale()
  const messages: Record<string, string> = {
    unscheduled: msg('deployment.readiness.unscheduled'),
    lookup: msg('deployment.readiness.lookup'),
    clock: msg('deployment.readiness.clock'),
    unmatched: msg('deployment.readiness.unmatched'),
    history: msg('deployment.readiness.history'),
    observer: msg('deployment.readiness.observer'),
    retry: msg('deployment.readiness.retry'),
    gap: msg('deployment.readiness.gap'),
    through: msg('deployment.readiness.through'),
    accountTime: msg('deployment.readiness.accountTime'),
    service: msg('deployment.readiness.service'),
    activity: msg('deployment.readiness.activity'),
    title: msg('deployment.readiness.title'),
    preparing: msg('deployment.readiness.preparing'),
    entry: msg('deployment.readiness.entry'),
    outside: msg('deployment.readiness.outside'),
    rest: msg('deployment.readiness.rest'),
    closed: msg('deployment.readiness.closed'),
    unknown: msg('deployment.readiness.unknown'),
    deadline: msg('deployment.readiness.deadline'),
    window: msg('deployment.readiness.window'),
    submitted: msg('deployment.readiness.submitted'),
    expiry: msg('deployment.readiness.expiry'),
    payment: msg('deployment.readiness.payment'),
    advisory: msg('deployment.readiness.advisory'),
    firstIssue: msg('deployment.readiness.firstIssue'),
    lastRecovery: msg('deployment.readiness.lastRecovery'),
    validUntil: msg('deployment.readiness.validUntil'),
    nextCheck: msg('deployment.readiness.nextCheck'),
    resolveBy: msg('deployment.readiness.resolveBy'),
    data: msg('deployment.readiness.data'),
    strategy: msg('deployment.readiness.strategy'),
    operations: msg('deployment.readiness.operations'),
    account: msg('deployment.readiness.account'),
    collect: msg('deployment.readiness.collect'),
    prepare: msg('deployment.readiness.prepare'),
    qualify: msg('deployment.readiness.qualify'),
    input: msg('deployment.readiness.input'),
    release: msg('deployment.readiness.release'),
    authorization: msg('deployment.readiness.authorization'),
    observation: msg('deployment.readiness.observation'),
    execution: msg('deployment.readiness.execution'),
    missing: msg('deployment.readiness.missing'),
    pending: msg('deployment.readiness.pending'),
    failed: msg('deployment.readiness.failed'),
    verified: msg('deployment.readiness.verified'),
    mismatch: msg('deployment.readiness.mismatch'),
    expired: msg('deployment.readiness.expired'),
    blocked: msg('deployment.readiness.blocked'),
    stale: msg('deployment.readiness.stale'),
  }
  const label = (key: string) => messages[key] ?? key
  const secondsLeft = report.as_of && report.deadline
    ? Math.ceil((Date.parse(report.deadline) - Date.parse(report.as_of)) / 1000)
    : 0
  const account = report.checks.find((item) => item.name === 'observation')
  const history = report.checks.find((item) => item.name === 'history')
  const problems = report.checks.filter((item) => item.state !== 'verified')
  const otherProblems = problems.filter((item) => !item.advisory && item !== history && item !== account)
  const checks = [...problems, ...report.checks.filter((item) => item.state === 'verified')]
  return (
    <details className="rounded-md border px-3 py-2 text-sm" data-testid="session-readiness">
      <summary className="cursor-pointer">
        <strong>{label('title')} · {label(report.phase)}</strong>
        {account && <span className="ml-3">{label('accountTime')} {account.at && formatBeijingTime(account.at)} · {label(account.state)}</span>}
        {history && <span className="ml-3">{label(history.state === 'verified' ? 'through' : 'gap')} {history.at ? formatBeijingTime(history.at) : label(history.state)}</span>}
        {report.deadline && <span className="ml-3">{label('deadline')} {formatBeijingTime(report.deadline)}</span>}
        {secondsLeft > 0 && <span className="ml-3">{msg('deployment.readiness.remaining', { seconds: secondsLeft })}</span>}
        {otherProblems.length > 0 && (
          <span className="ml-3 text-amber-700 dark:text-amber-400">
            {otherProblems.map((item) => item.owner === 'data' ? item.name : label(item.name)).join(' · ')}
          </span>
        )}
      </summary>
      <div className="my-2 flex flex-wrap gap-x-5 gap-y-1">
        {report.entry_end && <span>{label('window')} {formatBeijingTime(report.entry_start!)} – {formatBeijingTime(report.entry_end)}</span>}
        {report.submitted_at && <span>{label('submitted')} {formatBeijingTime(report.submitted_at)}</span>}
        {report.expires_at && <span>{label('expiry')} {formatBeijingTime(report.expires_at)}</span>}
      </div>
      {checks.map((item) => (
        <div key={item.owner + item.name + (item.evidence ?? "")} className="flex flex-wrap items-baseline gap-x-3 border-t py-1">
          <span>{label(item.owner)}</span>
          <strong>{item.owner === 'data' ? item.name : label(item.name)}</strong>
          <span>{label(item.state)}</span>
          {item.advisory && <span>{label('advisory')}</span>}
          {item.first_at && <time>{label('firstIssue')} {formatBeijingTime(item.first_at)}</time>}
          {item.recovered_at && <time>{label('lastRecovery')} {formatBeijingTime(item.recovered_at)}</time>}
          {item.valid_until && <time>{label('validUntil')} {formatBeijingTime(item.valid_until)}</time>}
          {item.deadline && <time>{label('resolveBy')} {formatBeijingTime(item.deadline)}</time>}
          {item.next_check && <time>{label('nextCheck')} {formatBeijingTime(item.next_check)}</time>}
          {['lookup', 'clock', 'gap'].includes(item.name) && item.start && item.at ? (
            <time>[{formatBeijingTime(item.start)}, {formatBeijingTime(item.at)})</time>
          ) : (
            <>
              {item.at && <time>{formatBeijingTime(item.at)}</time>}
              {item.version && <code className="break-all text-xs">{item.version}</code>}
            </>
          )}
          {item.evidence && <code className="break-all text-xs text-muted-foreground">{item.evidence}</code>}
        </div>
      ))}
    </details>
  )
}

function ReleaseAudit({ view }: { view: BrokerView }) {
  useLocale()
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
          [msg('deployment.deploymentId'), id],
          [
            msg('deployment.sourceExperiment'),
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
          [msg('deployment.observationVersion'), view.view_id],
          [
            msg('deployment.accountTimeBeijing'),
            view.as_of ? formatBeijingTime(view.as_of) : msg('deployment.noneYet'),
          ],
        ]}
      />
      <QueryError error={releases.error} />
      {releases.isPending && <LoadingState>{msg('deployment.loadingReleases')}</LoadingState>}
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
              header: msg('deployment.sourceExperiment'),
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
              header: msg('deployment.deploymentHooks'),
              cell: ({ row }) => row.original.deployment_hook ?? '—',
            },
            {
              id: 'policy',
              header: msg('deployment.executionPermissions'),
              cell: ({ row }) => {
                const policy = row.original.execution_policy
                return [
                  msg('deployment.orders', {
                    v0: policy.allow_order_submission ? msg('deployment.allowed') : msg('deployment.off'),
                  }),
                  msg('deployment.manualActivation', {
                    v0: policy.require_human_arm ? msg('deployment.required') : msg('deployment.waived'),
                  }),
                ].join('；')
              },
            },
            {
              accessorKey: 'created_at',
              header: msg('deployment.createdBeijing'),
              cell: ({ row }) => formatBeijingTime(row.original.created_at),
            },
            {
              accessorKey: 'workspace_commit',
              header: msg('deployment.workspaceCommit'),
              cell: ({ row }) => row.original.workspace_commit?.slice(0, 12) ?? msg('common.notRecorded'),
            },
            { accessorKey: 'sha256', header: msg('deployment.releaseDigest') },
          ]}
          data={releases.data ?? []}
        />
      )}
      <details className="border-t pt-3">
        <summary className="cursor-pointer text-sm font-medium">
          {msg('deployment.registeredDeploymentParameters')}
        </summary>
        <RecordTable value={view.instance ?? {}} />
      </details>
      {view.extensions.map((extension) => (
        <CollapsibleSection
          title={
            extension.key === 'market_health'
              ? msg('deployment.market.title')
              : extension.key === 'account_statement_sync'
                ? msg('deployment.accountStatements')
                : extension.title
          }
          key={extension.key}
        >
          <DescriptionTable
            rows={extension.fields.map((field) => [
              extension.key === 'market_health'
                ? marketField(field.key, field.label)
                : extension.key === 'account_statement_sync'
                  ? statementField(field.key, field.label)
                  : field.label,
              extension.key === 'account_statement_sync' && field.status
                ? statementStatus(field.status)
                : formatScalar(field.value),
            ])}
          />
        </CollapsibleSection>
      ))}
    </div>
  )
}

/** 公开分区只读取服务端声明的材料，不启动账户控制或工作区历史查询。 */
function PublishedDeployment({ status }: { status: DeploymentStatus }) {
  useLocale()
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
      {!sections.length && (
        <EmptyState>{msg('deployment.noAccountObservationsOrPerformancePublished')}</EmptyState>
      )}
      {facts && (
        <Section title={msg('deployment.entireAccount')}>
          <DescriptionTable
            rows={[
              [
                msg('deployment.openingEquity'),
                facts.initial_equity == null
                  ? '—'
                  : `${formatNumber(facts.initial_equity)} ${facts.currency}`,
              ],
              [
                msg('deployment.latestEquity'),
                facts.equity == null ? '—' : `${formatNumber(facts.equity)} ${facts.currency}`,
              ],
              [
                msg('terms.cumulativeReturn'),
                (!facts.return_verified && facts.return_status !== 'partial') || facts.change_percent == null
                  ? '—'
                  : `${formatNumber(facts.change_percent)}%`,
              ],
              [
                msg('deployment.returnsVerifiedThrough'),
                facts.return_session_date ?? msg('deployment.pendingVerification'),
              ],
              [msg('deployment.accountTime'), formatScalar(facts.as_of)],
            ]}
          />
        </Section>
      )}
      {view && (
        <Section title={msg('deployment.deploymentMonitoring')}>
          <DescriptionTable
            rows={[
              [msg('deployment.observationVersion'), view.view_id],
              [msg('terms.tradingDay'), formatScalar(view.session_date)],
              [msg('deployment.accountTime'), formatScalar(view.as_of)],
              [msg('deployment.generated'), view.generated_at],
            ]}
          />
        </Section>
      )}
      {sections.includes('releases') && (
        <CollapsibleSection title={msg('deployment.releaseHistory')} onOpenChange={setShowReleases}>
          <QueryError error={releases.error} />
          <DataTable
            columns={[
              { accessorKey: 'release_id', header: 'Release' },
              {
                accessorKey: 'created_at',
                header: msg('deployment.createdBeijing'),
                cell: ({ row }) => formatBeijingTime(row.original.created_at),
              },
              { accessorKey: 'sha256', header: msg('deployment.releaseDigest') },
            ]}
            data={releases.data ?? []}
          />
        </CollapsibleSection>
      )}
    </div>
  )
}

/** 仅呈现本部署的已发布问题，反馈指令不携带账户和日志。 */
function deploymentAlerts(state: DeploymentStatus): AlertEntry[] {
  const { health, deployment_id, name } = state
  const entries = health.active_issues.map((issue): AlertEntry => {
    const evidence = Object.fromEntries(
      Object.entries(issue)
        .filter(([key, value]) =>
          value != null && !['message', 'severity', 'pending_ids', 'episode', 'pending_count'].includes(key),
        )
        .map(([key, value]) => [
          key,
          typeof value === 'string' && ['halted_at', 'checked_at', 'observed_at'].includes(key)
            ? formatBeijingTime(value)
            : value,
        ]),
    )
    return {
      id: JSON.stringify([deployment_id, issue.source, issue.code, issue.episode, issue.pending_ids]),
      severity: issue.severity === 'warning' || (issue.severity !== 'error' && ['stale', 'offline'].includes(health.status))
        ? 'warning'
        : 'error',
      title: name,
      detail: issueText(issue),
      children: (
        <details>
          <summary className="cursor-pointer text-xs">{msg('common.viewDetails')}</summary>
          <RecordTable
            value={evidence}
            labels={{
              halted_at: msg('deployment.orderHaltBeijing'),
              checked_at: msg('deployment.lastReconciliationBeijing'),
              evidence_gap: msg('deployment.missingEvidence'),
              verification_interrupted: msg('deployment.verificationInterrupted'),
              source: msg('common.source'),
              code: msg('deployment.issueCode'),
              scope: msg('deployment.scope2'),
              observed_at: msg('deployment.observedBeijing'),
              recovery_phase: msg('deployment.recoveryPhase'),
            }}
          />
        </details>
      ),
    }
  })
  return entries.concat(health.warnings.map((detail) => ({
    id: JSON.stringify([deployment_id, detail]),
    title: name,
    severity: 'warning' as const,
    detail,
  })))
}

export function DeploymentDetailPage() {
  useLocale()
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
  // 同一部署重置后，已打开的图表、固定分页和在途详情一起退出旧查询。
  const revision = status.data?.revision
  const [seen, setSeen] = useState({ id, revision, reset: 0 })
  if (seen.id !== id || seen.revision !== revision) {
    const reset = seen.id === id && revision !== undefined && seen.revision !== undefined && revision < seen.revision
    setSeen({ id, revision, reset: reset ? status.dataUpdatedAt : seen.id === id ? seen.reset : 0 })
  }
  const query = useQuery({
    ...deploymentReviewOptions(id, seen.reset),
    queryFn: async ({ signal }) => {
      const view = await api.deploymentView(id, signal)
      return {
        ...view,
        observation_source: status.data!.observation_source,
        extensions: status.data!.extensions,
      }
    },
    enabled: !!status.data && !published && status.data.revision > 0,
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
  const view = query.data?.deployment_id === id && revision ? query.data : undefined
  const scope = [id, seen.reset, view?.created_at].join('/')
  return (
    <>
      <PageHeader
        title={state?.name ?? msg('deployment.deploymentDetails')}
        breadcrumbs={
          state
            ? [
                {
                  label: state.environment === 'live' ? msg('terms.liveTrading') : msg('terms.paperTrading'),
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
            : [{ label: msg('deployment.deploymentDetails') }]
        }
        actions={
          <div className="flex items-center gap-2">
            <AlertRibbon key={id} alerts={state ? deploymentAlerts(state) : []} complete={status.isSuccess} />
            <div className="hidden flex-wrap gap-2 sm:flex">{badges}</div>
          </div>
        }
      />
      {state && (
        <div className="flex flex-wrap items-center gap-2 sm:hidden">
          <h1 className="w-full text-base font-semibold">{state.name}</h1>
          {badges}
        </div>
      )}
      <QueryError error={status.error ?? query.error} />
      {(status.isPending || query.isLoading) && <LoadingState>{msg('review.loading')}</LoadingState>}
      {state && published && <PublishedDeployment key={id} status={state} />}
      {state && !published && state.revision === 0 && (
        <EmptyState>{msg('deployment.noPublishedAccountObservations')}</EmptyState>
      )}

      {state && !published && view && (
        <DeploymentQueryScope value={scope} key={scope}>
          <div className="space-y-6">
            <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
              <Lineage kind="deployment" identity={id} />
              <span>
                {msg('deployment.observation', {
                  v0: view.source_sequence,
                  v1: formatBeijingTime(view.generated_at),
                })}
              </span>
              <Button
                size="sm"
                variant="outline"
                disabled={query.isFetching}
                onClick={() => void query.refetch()}
              >
                {state.revision !== view.source_sequence
                  ? msg('deployment.viewNewObservation')
                  : msg('deployment.refreshObservation')}
              </Button>
            </div>
            <DeploymentResult view={view} />
            <CollapsibleSection
              title={
                state.observation_source !== 'statement' && view.strategy_id
                  ? msg('deployment.strategyDecisionsOrdersAndFills')
                  : msg('deployment.ordersAndFills')
              }
            >
              <Events view={view} />
            </CollapsibleSection>
            {state.capabilities.candidates && (
              <CollapsibleSection title={msg('deployment.marketStateAndCandidates')}>
                <Candidates view={view} />
              </CollapsibleSection>
            )}
            <DeploymentDiagnostics view={view} />
            {state.observation_source !== 'statement' && view.strategy_id && (
              <CollapsibleSection title={msg('deployment.executionDeviation')}>
                <ExecutionDiff state={state} />
              </CollapsibleSection>
            )}
          </div>
        </DeploymentQueryScope>
      )}
      {state?.readiness && <SessionReadiness report={state.readiness} />}
      {state && !published && (
        <CollapsibleSection title={msg('deployment.accountOrderLimitsAndHalts')}>
          <AccountRestrictions state={state} />
        </CollapsibleSection>
      )}
      {state && !published && view && (
        <div className="space-y-6">
          <CollapsibleSection title={msg('deployment.accountSnapshotAndContract')}>
            <DeploymentContract view={view} />
          </CollapsibleSection>
          <CollapsibleSection title={msg('deployment.reportsAndDelivery')}>
            <Reports view={view} />
          </CollapsibleSection>
          <CollapsibleSection title={msg('deployment.executionAndReleases')}>
            <ReleaseAudit view={{ ...view, extensions: state.extensions }} />
          </CollapsibleSection>
        </div>
      )}
    </>
  )
}

function statementField(key: string | null | undefined, original: string) {
  switch (key) {
    case 'report_through':
      return msg('deployment.statementThrough')
    case 'status':
      return msg('deployment.updateState')
    case 'last_download_at':
      return msg('deployment.lastFetch')
    case 'last_success_at':
      return msg('deployment.lastPublish')
    case 'next_attempt_at':
      return msg('deployment.nextUpdate')
    default:
      return original
  }
}


function marketField(key: string | null | undefined, original: string) {
  switch (key) {
    case 'required':
      return msg('deployment.market.required')
    case 'sent':
      return msg('deployment.market.sent')
    case 'minute':
      return msg('deployment.market.minute')
    case 'history':
      return msg('deployment.market.history')
    case 'coverage':
      return msg('deployment.market.coverage')
    case 'displaced':
      return msg('deployment.market.displaced')
    case 'queue':
      return msg('deployment.market.queue')
    case 'payment':
      return msg('deployment.market.payment')
    case 'funding':
      return msg('deployment.market.funding')
    case 'bid_stop':
      return msg('deployment.market.bid_stop')
    case 'zero_size':
      return msg('deployment.market.zero_size')
    case 'conditions':
      return msg('deployment.market.conditions')
    case 'errors':
      return msg('deployment.market.errors')
    case 'updated':
      return msg('deployment.market.updated')
    default:
      return original
  }
}
