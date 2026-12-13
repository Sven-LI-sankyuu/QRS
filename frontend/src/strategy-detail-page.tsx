import { Lineage } from '@/components/lineage'
import { DeploymentTable } from '@/components/deployment-table'
import { AssociatedExperiments } from '@/components/associated-experiments'
import { useQuery } from '@tanstack/react-query'
import { useParams } from '@tanstack/react-router'
import {
  LoadingState,
  DescriptionTable,
  DescriptionText,
  EmptyState,
  PageHeader,
  ParameterSchemaDetails,
  QueryError,
  Section,
  StatusBadge,
  TagList,
} from '@/components/domain'
import { Badge } from '@/components/ui/badge'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api } from '@/lib/api'
import { formatScalar, humanLabel } from '@/lib/format'

export function StrategyDetailPage() {
  const { strategyId } = useParams({ from: '/strategies/$strategyId' })
  const query = useQuery({
    queryKey: ['strategy', strategyId],
    queryFn: ({ signal }) => api.strategy(strategyId, signal),
    staleTime: 5 * 60_000,
  })
  const strategy = query.data
  const parameterRows = Object.entries(strategy?.parameter_schema.properties ?? {})
  const backtests = strategy?.experiments.filter((item) => item.mode === 'backtest') ?? []
  const research = strategy?.experiments.filter((item) => item.mode === 'research') ?? []
  const otherExperiments =
    strategy?.experiments.filter((item) => item.mode !== 'backtest' && item.mode !== 'research') ?? []
  return (
    <>
      <PageHeader
        title={strategy?.name ?? '策略详情'}
        breadcrumbs={[{ label: '策略库', href: '/strategies' }, { label: strategy?.name ?? '策略详情' }]}
        actions={
          strategy && (
            <>
              <Lineage kind="strategy" identity={strategyId} />
              <StatusBadge status={strategy.completed_run_count > 0 ? 'completed' : 'registered'} />
            </>
          )
        }
      />
      {query.isPending ? (
        <LoadingState>正在读取策略定义…</LoadingState>
      ) : (
        strategy && (
          <>
            <DescriptionTable
              columns={2}
              rows={[
                ...(strategy.definition_version
                  ? ([['登记版本', <code>{strategy.definition_version.slice(0, 12)}</code>]] as [
                      string,
                      React.ReactNode,
                    ][])
                  : []),
                ['稳定标识', <code>{strategy.strategy_id}</code>],
                [
                  '功能类型',
                  <Badge variant="secondary">{humanLabel(strategy.strategy_functional_kind)}</Badge>,
                ],
                [
                  '业务标签',
                  <Badge variant="outline">{humanLabel(strategy.strategy_business_family)}</Badge>,
                ],
                ['兼容市场', <TagList values={strategy.compatibility.markets} />],
                ['资产类型', <TagList values={strategy.compatibility.asset_types} />],
                ['数据频率', <TagList values={strategy.compatibility.frequencies} />],
                ['运行模式', <TagList values={strategy.compatibility.modes} />],
                ['数据要求', <TagList values={strategy.data_requirements} />],
              ]}
            />
            <DescriptionTable
              rows={[
                ['策略思想', <DescriptionText key={strategy.description} text={strategy.description} />],
              ]}
            />
            {(strategy.compatibility.modes.includes('backtest') || backtests.length > 0) && (
              <Section title="关联回测实验">
                {backtests.length ? (
                  <AssociatedExperiments mode="backtest" experiments={backtests} />
                ) : (
                  <EmptyState>这个策略还没有回测实验。</EmptyState>
                )}
              </Section>
            )}
            {(strategy.compatibility.modes.includes('research') || research.length > 0) && (
              <Section title="关联因子统计实验">
                {research.length ? (
                  <AssociatedExperiments mode="research" experiments={research} />
                ) : (
                  <EmptyState>这个策略还没有因子统计实验。</EmptyState>
                )}
              </Section>
            )}
            {otherExperiments.length > 0 && (
              <Section title="历史交易实验">
                <AssociatedExperiments mode="backtest" experiments={otherExperiments} />
              </Section>
            )}
            <Section title="关联部署">
              <DeploymentTable deployments={strategy.deployments} hideStrategyColumn />
            </Section>
            <Section title="参数定义">
              <div className="overflow-x-auto">
                <Table className="min-w-[640px]">
                  <TableHeader>
                    <TableRow>
                      <TableHead>参数</TableHead>
                      <TableHead>说明</TableHead>
                      <TableHead>类型</TableHead>
                      <TableHead>默认值</TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {parameterRows.map(([name, raw]) => {
                      const field = raw as Record<string, unknown>
                      return (
                        <TableRow key={name}>
                          <TableCell>
                            <code>{name}</code>
                          </TableCell>
                          <TableCell className="min-w-64 max-w-xl whitespace-normal">
                            {formatScalar(field.description)}
                          </TableCell>
                          <TableCell>{formatScalar(field.type)}</TableCell>
                          <TableCell className="font-mono">
                            {formatScalar(field.default ?? strategy.default_parameters[name])}
                          </TableCell>
                        </TableRow>
                      )
                    })}
                  </TableBody>
                </Table>
              </div>
              <ParameterSchemaDetails schema={strategy.parameter_schema} />
            </Section>
          </>
        )
      )}
      <QueryError error={query.error as Error | null} />
    </>
  )
}
