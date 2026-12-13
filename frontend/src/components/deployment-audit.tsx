import { issueText } from '@/lib/deployment-labels'
import { msg, useLocale } from '@/lib/i18n'
/** 展开后读取账户限制、历史停单和已保存的执行偏差报告。 */
import { useQuery } from '@tanstack/react-query'
import { DataTable } from '@/components/data-table'
import { DescriptionTable, EmptyState, LoadingState, QueryError, RecordTable } from '@/components/domain'
import type { DeploymentStatus } from '@/lib/deployment-schemas'
import { api } from '@/lib/api'

const labels: Record<string, string> = {
  get signal_drift() {
    return msg('deployment.signalDifferences')
  },
  get constraint_and_rounding_drift() {
    return msg('deployment.constraintsAndRounding')
  },
  get timing_and_slippage_drift() {
    return msg('deployment.timingAndSlippage')
  },
  get fee_and_financing_drift() {
    return msg('deployment.feesAndFinancing')
  },
  get unexplained_residual() {
    return msg('deployment.unexplainedResidual')
  },
}

export function AccountRestrictions({ state }: { state: DeploymentStatus }) {
  useLocale()
  const id = state.deployment_id
  const query = useQuery({
    queryKey: ['account-restrictions', id, state.data_revision, state.execution_gate],
    queryFn: ({ signal }) => api.accountControl(id, signal),
    staleTime: 30000,
  })
  const value = query.data
  return (
    <div className="space-y-4">
      <QueryError error={query.error} />
      {query.isLoading && <LoadingState>{msg('deployment.loadingAccountRecords')}</LoadingState>}
      {value && (
        <>
          <DescriptionTable
            rows={[
              [msg('deployment.account'), value.account_digest.slice(0, 8)],
              [msg('deployment.scope'), msg('deployment.newOrdersOnTheSameAccount')],
              [
                msg('deployment.orderHalt'),
                value.kill_switch.state === 'halted' ? msg('deployment.halted') : msg('deployment.released'),
              ],
              [
                msg('deployment.currentOrderLimits'),
                state.execution_gate.block_reasons.map(issueText).join('、') || msg('common.none'),
              ],
              [msg('deployment.releaseForLimits'), value.limits_release ?? msg('deployment.noActiveRelease')],
              [
                msg('deployment.verifiedRiskLimits'),
                value.risk_limits ? (
                  <RecordTable value={value.risk_limits} />
                ) : (
                  msg('deployment.noLimitsVerifiedForTheActiveRelease')
                ),
              ],
              [
                msg('deployment.affectedDeployments'),
                value.affected_deployments.map((row) => row.name).join('、'),
              ],
            ]}
          />
          <DataTable
            columns={[
              { accessorKey: 'action', header: msg('deployment.accountAction') },
              { accessorKey: 'at', header: msg('deployment.time') },
              { accessorKey: 'operator', header: msg('deployment.operator') },
              { accessorKey: 'reason', header: msg('deployment.trigger') },
            ]}
            data={value.history.map((event) => ({
              action:
                event.state === 'halted' ? msg('deployment.haltNewOrders') : msg('deployment.liftOrderHalt'),
              at: event.state === 'halted' ? event.triggered_at : event.resumed_at,
              operator: event.operator,
              reason: event.reason,
            }))}
            emptyText={msg('deployment.noAccountOrderHaltsRecorded')}
          />
        </>
      )}
    </div>
  )
}

export function ExecutionDiff({ state }: { state: DeploymentStatus }) {
  useLocale()
  const id = state.deployment_id
  const query = useQuery({
    queryKey: ['execution-diff', id, state.data_revision],
    queryFn: ({ signal }) => api.shadowDiff(id, signal),
    staleTime: 30000,
  })
  const report = query.data
  return (
    <div className="space-y-4">
      <QueryError error={query.error} />
      {query.isLoading && <LoadingState>{msg('deployment.loadingSavedReport')}</LoadingState>}
      {report &&
        (report.status === 'determined' ? (
          <>
            <DescriptionTable
              rows={[
                [
                  msg('deployment.attributionMethod'),
                  msg('deployment.actualExecutionVsReplayUnderMatchingConditions'),
                ],
                [msg('deployment.scope2'), msg('deployment.recordedDeploymentExecution')],
                [
                  msg('common.period'),
                  [
                    report.scope_start ?? msg('deployment.firstRecord'),
                    report.scope_end ?? msg('deployment.lastRecord'),
                  ].join(msg('common.to')),
                ],
                [
                  msg('deployment.totalDifference'),
                  [report.total_difference, report.currency].filter(Boolean).join(' '),
                ],
              ]}
            />
            <DataTable
              columns={[
                { accessorKey: 'name', header: msg('deployment.component') },
                {
                  accessorKey: 'value',
                  header: report.currency ?? msg('deployment.amountInAccountCurrency'),
                },
              ]}
              data={Object.entries(report.components ?? {}).map(([key, value]) => ({
                name: labels[key] ?? key,
                value,
              }))}
            />
          </>
        ) : (
          <EmptyState>
            {report.status === 'missing_report'
              ? msg('deployment.noExecutionDeviationReportSaved')
              : report.status === 'not_applicable'
                ? msg('deployment.strategyExecutionAttributionDoesNotApplyTo')
                : msg('deployment.insufficientEvidence') +
                  (report.reason ?? msg('deployment.reportGivesNoReason'))}
          </EmptyState>
        ))}
      {report?.reports?.map((entry, index) => (
        <RecordTable key={index} value={entry} />
      ))}
    </div>
  )
}
