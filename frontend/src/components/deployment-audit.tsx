/** 展开后读取账户限制、历史停单和已保存的执行偏差报告。 */
import { useQuery } from '@tanstack/react-query'
import { DataTable } from '@/components/data-table'
import { DescriptionTable, EmptyState, LoadingState, QueryError, RecordTable } from '@/components/domain'
import type { DeploymentStatus } from '@/lib/deployment-schemas'
import { api } from '@/lib/api'

const labels: Record<string, string> = {
  signal_drift: '信号差异', constraint_and_rounding_drift: '约束与取整',
  timing_and_slippage_drift: '时点与滑点', fee_and_financing_drift: '费用与融资',
  unexplained_residual: '未解释残差',
}

export function AccountRestrictions({ state }: { state: DeploymentStatus }) {
  const id = state.deployment_id
  const query = useQuery({ queryKey: ['account-restrictions', id, state.data_revision, state.execution_gate],
    queryFn: ({ signal }) => api.accountControl(id, signal), staleTime: 30000 })
  const value = query.data
  return <div className="space-y-4">
    <QueryError error={query.error} />
    {query.isLoading && <LoadingState>正在读取账户记录…</LoadingState>}
    {value && <><DescriptionTable rows={[
      ['账户', value.account_digest.slice(0, 8)], ['作用范围', '同一账户的新增订单'],
      ['当前停单锁', value.kill_switch.state === 'halted' ? '已停单' : '已解除'],
      ['当前下单限制', state.execution_gate.block_reasons.map(reason => reason.message).join('、') || '无'],
      ['额度对应发布', value.limits_release ?? '无活动发布记录'],
      ['已核验风控额度', value.risk_limits ? <RecordTable value={value.risk_limits} /> : '尚无匹配活动发布的额度证据'],
      ['受影响部署', value.affected_deployments.map(row => row.name).join('、')],
    ]} />
    <DataTable columns={[
      {accessorKey:'action', header:'账户操作'}, {accessorKey:'at', header:'时间'},
      {accessorKey:'operator', header:'操作者'}, {accessorKey:'reason', header:'触发原因'},
    ]} data={value.history.map(event => ({ action: event.state === 'halted' ? '停止新增订单' : '解除停单',
      at: event.state === 'halted' ? event.triggered_at : event.resumed_at, operator: event.operator, reason: event.reason }))} emptyText="尚无账户停单记录。" />
    </>}
  </div>
}

export function ExecutionDiff({ state }: { state: DeploymentStatus }) {
  const id = state.deployment_id
  const query = useQuery({ queryKey: ['execution-diff', id, state.data_revision],
    queryFn: ({ signal }) => api.shadowDiff(id, signal), staleTime: 30000 })
  const report = query.data
  return <div className="space-y-4">
    <QueryError error={query.error} />
    {query.isLoading && <LoadingState>正在读取已有报告…</LoadingState>}
    {report && (report.status === 'determined' ? <>
      <DescriptionTable rows={[
        ['归因方法', '实际执行与同条件回放比较'], ['范围', '部署已记录的执行'],
        ['期间', [report.scope_start ?? '记录起点', report.scope_end ?? '记录终点'].join(' 至 ')],
        ['总差异', [report.total_difference, report.currency].filter(Boolean).join(' ')],
      ]} />
      <DataTable columns={[{accessorKey:'name',header:'归因项'}, {accessorKey:'value',header:report.currency ?? '账户币种金额'}]}
        data={Object.entries(report.components ?? {}).map(([key, value]) => ({name: labels[key] ?? key, value}))} />
    </> : <EmptyState>{report.status === 'missing_report' ? '尚无已保存的执行偏差报告。' :
      report.status === 'not_applicable' ? '纯账户观察不适用策略执行归因。' : '证据不足：' + (report.reason ?? '报告未提供原因')}</EmptyState>)}
    {report?.reports?.map((entry, index) => <RecordTable key={index} value={entry} />)}
  </div>
}
