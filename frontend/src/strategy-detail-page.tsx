import { msg, useLocale } from '@/lib/i18n'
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
import { strategiesQuery, strategyQuery } from '@/lib/page-queries'
import { formatScalar, humanLabel } from '@/lib/format'

export function StrategyDetailPage() {
  useLocale()
  const { strategyId } = useParams({ from: '/strategies/$strategyId' })
  const query = useQuery(strategyQuery(strategyId))
  // 定义可先读目录；历史实验、参数和部署只能取本次完整详情。
  const catalog = useQuery({
    ...strategiesQuery,
    enabled: query.isPending,
    select: (rows) => rows.find((row) => row.strategy_id === strategyId),
  })
  const detail = query.data
  const strategy = detail ?? (query.isPending ? catalog.data : undefined)
  const parameterRows = Object.entries(detail?.parameter_schema.properties ?? {})
  const backtests = detail?.experiments.filter((item) => item.mode === 'backtest') ?? []
  const research = detail?.experiments.filter((item) => item.mode === 'research') ?? []
  const otherExperiments =
    detail?.experiments.filter((item) => item.mode !== 'backtest' && item.mode !== 'research') ?? []
  return (
    <>
      <PageHeader
        title={strategy?.name ?? msg('experiment.strategyDetails')}
        breadcrumbs={[
          { label: msg('terms.strategyLibrary'), href: '/strategies' },
          { label: strategy?.name ?? msg('experiment.strategyDetails') },
        ]}
        actions={
          strategy && (
            <>
              <Lineage kind="strategy" identity={strategyId} />
              <StatusBadge status={strategy.completed_run_count > 0 ? 'completed' : 'registered'} />
            </>
          )
        }
      />
      {query.isPending && !strategy ? (
        <LoadingState>{msg('experiment.loadingStrategy')}</LoadingState>
      ) : (
        strategy && (
          <>
            <DescriptionTable
              columns={2}
              rows={[
                ...(detail?.definition_version
                  ? ([
                      [
                        msg('common.registeredVersion'),
                        <code>{detail?.definition_version.slice(0, 12)}</code>,
                      ],
                    ] as [string, React.ReactNode][])
                  : []),
                [msg('common.stableId'), <code>{strategy.strategy_id}</code>],
                [
                  msg('common.function'),
                  <Badge variant="secondary">{humanLabel(strategy.strategy_functional_kind)}</Badge>,
                ],
                [
                  msg('experiment.businessTags'),
                  <Badge variant="outline">{humanLabel(strategy.strategy_business_family)}</Badge>,
                ],
                [msg('experiment.supportedMarkets'), <TagList values={strategy.compatibility.markets} />],
                [msg('experiment.assetTypes'), <TagList values={strategy.compatibility.asset_types} />],
                [msg('experiment.dataFrequency'), <TagList values={strategy.compatibility.frequencies} />],
                [msg('experiment.runMode'), <TagList values={strategy.compatibility.modes} />],
                [msg('experiment.dataRequirements'), <TagList values={strategy.data_requirements} />],
              ]}
            />
            <DescriptionTable
              rows={[
                [
                  msg('experiment.strategyRationale'),
                  <DescriptionText key={strategy.description} text={strategy.description} />,
                ],
              ]}
            />
            {detail ? (
              <>
                {(strategy.compatibility.modes.includes('backtest') || backtests.length > 0) && (
                  <Section title={msg('experiment.relatedBacktests')}>
                    {backtests.length ? (
                      <AssociatedExperiments mode="backtest" experiments={backtests} />
                    ) : (
                      <EmptyState>{msg('experiment.noBacktestsForThisStrategy')}</EmptyState>
                    )}
                  </Section>
                )}
                {(strategy.compatibility.modes.includes('research') || research.length > 0) && (
                  <Section title={msg('common.relatedFactorExperiments')}>
                    {research.length ? (
                      <AssociatedExperiments mode="research" experiments={research} />
                    ) : (
                      <EmptyState>{msg('experiment.noFactorExperimentsForThisStrategy')}</EmptyState>
                    )}
                  </Section>
                )}
                {otherExperiments.length > 0 && (
                  <Section title={msg('experiment.historicalTradingExperiments')}>
                    <AssociatedExperiments mode="backtest" experiments={otherExperiments} />
                  </Section>
                )}
                <Section title={msg('experiment.relatedDeployments')}>
                  <DeploymentTable deployments={detail.deployments} hideStrategyColumn />
                </Section>
                <Section title={msg('common.parameterDefinitions')}>
                  <div className="overflow-x-auto">
                    <Table className="min-w-[640px]">
                      <TableHeader>
                        <TableRow>
                          <TableHead>{msg('common.parameter')}</TableHead>
                          <TableHead>{msg('common.description')}</TableHead>
                          <TableHead>{msg('common.type')}</TableHead>
                          <TableHead>{msg('common.default')}</TableHead>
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
                  <ParameterSchemaDetails schema={detail.parameter_schema} />
                </Section>
              </>
            ) : (
              <LoadingState>{msg('experiment.loadingStrategy')}</LoadingState>
            )}
          </>
        )
      )}
      <QueryError error={query.error as Error | null} />
    </>
  )
}
