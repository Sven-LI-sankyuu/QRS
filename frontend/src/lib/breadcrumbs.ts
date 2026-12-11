/** 实验与执行记录共用可访问的归属路径，不触发额外目录请求。 */
export type BreadcrumbItem = { label: string; href?: string }
type ExperimentNavigation = {
  experiment_id: string
  name: string
  mode: string
  strategy_id: string | null
  strategy_name: string
  strategy_detail_available: boolean
  factors: Array<{ factor_id: string; name: string }>
}

export function experimentOwner(experiment: ExperimentNavigation): BreadcrumbItem & { href: string } {
  if (experiment.strategy_id && !experiment.strategy_detail_available) return { label: '策略库', href: '/strategies' }
  if (experiment.strategy_id) return {
    label: experiment.strategy_name,
    href: `/strategies/${encodeURIComponent(experiment.strategy_id)}`,
  }
  if (experiment.factors.length === 1) return {
    label: experiment.factors[0].name,
    href: `/factors/${encodeURIComponent(experiment.factors[0].factor_id)}`,
  }
  return { label: '因子库', href: '/factors' }
}

export function experimentBreadcrumbs(experiment: ExperimentNavigation, runId?: string): BreadcrumbItem[] {
  return [
    { label: experiment.mode === 'research' ? '因子统计实验' : '策略回测实验', href: `/experiments?mode=${experiment.mode}` },
    experimentOwner(experiment),
    { label: experiment.name, ...(runId ? { href: `/experiments/${encodeURIComponent(experiment.experiment_id)}` } : {}) },
    ...(runId ? [{ label: runId }] : []),
  ]
}
