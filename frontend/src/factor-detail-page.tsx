import { factorKind } from '@/lib/format'
import { msg, useLocale } from '@/lib/i18n'
/** 因子详情与策略详情对偶，关联结果统一进入实验。 */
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
import { AssociatedExperiments } from '@/components/associated-experiments'
import { Badge } from '@/components/ui/badge'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { api } from '@/lib/api'
import { formatScalar, humanLabel } from '@/lib/format'
export function FactorDetailPage() {
  useLocale()
  const { factorId } = useParams({ from: '/factors/$factorId' })
  const query = useQuery({
    queryKey: ['factor', factorId],
    queryFn: ({ signal }) => api.factor(factorId, signal),
    staleTime: 300000,
  })
  const factor = query.data
  return (
    <>
      <PageHeader
        title={factor?.name ?? msg('factor.factorDetails')}
        breadcrumbs={[
          { label: msg('terms.factorLibrary'), href: '/factors' },
          { label: factor?.name ?? msg('factor.factorDetails') },
        ]}
        actions={
          factor && <StatusBadge status={factor.completed_run_count > 0 ? 'completed' : 'registered'} />
        }
      />
      <QueryError error={query.error} />
      {query.isPending ? (
        <LoadingState>{msg('factor.loadingFactorDefinition')}</LoadingState>
      ) : (
        factor && (
          <>
            <DescriptionTable
              columns={2}
              rows={[
                ...(factor.definition_version
                  ? ([
                      [
                        msg('common.registeredVersion'),
                        <code>{factor.definition_version.slice(0, 12)}</code>,
                      ],
                    ] as [string, React.ReactNode][])
                  : []),
                [msg('common.stableId'), <code>{factor.factor_id}</code>],
                [
                  msg('factor.primaryCategory'),
                  <Badge variant="secondary">{factorKind(factor.primary_kind)}</Badge>,
                ],
                [msg('factor.economicTheme'), <TagList values={factor.tags.theme} />],
                [
                  msg('factor.originAndMethod'),
                  <div className="flex flex-wrap gap-2">
                    <TagList values={factor.tags.source} />
                    <TagList values={factor.tags.method} />
                  </div>,
                ],
                [
                  msg('factor.inputOutputFrequency'),
                  `${factor.input_frequency} → ${factor.output_frequency}`,
                ],
                [msg('factor.dependencies'), humanLabel(factor.dependency_scope)],
                [
                  msg('factor.fieldsAndUnits'),
                  Object.entries(factor.field_units)
                    .map(([key, value]) => `${key}: ${value}`)
                    .join('；'),
                ],
                [msg('factor.outputUnit'), factor.output_unit],
                [msg('factor.timeRules'), factor.time_rule],
                [msg('factor.currentDefinitionVersion'), factor.schema_version],
                [msg('factor.formulaSource'), factor.source_library ?? 'QRS'],
                [
                  msg('factor.dialect'),
                  String(factor.source_metadata.language ?? factor.source_library ?? 'python'),
                ],
                ...(factor.source_library
                  ? ([
                      [msg('factor.sourceVersion'), String(factor.source_metadata.version)],
                      [msg('factor.sourceMeaning'), String(factor.source_metadata.semantics_version)],
                      [
                        msg('factor.numericalBackend'),
                        (factor.source_metadata.execution_backends as string[]).join(' / '),
                      ],
                    ] as [string, string][])
                  : []),
                [msg('factor.sourceLocation'), <code>{factor.module_path.replaceAll('.', '/')}.py</code>],
              ]}
            />
            <DescriptionTable
              rows={[
                [
                  msg('factor.factorDescription'),
                  <DescriptionText key={factor.factor_id} text={factor.description} />,
                ],
                [msg('factor.formula'), <code>{factor.formula}</code>],
              ]}
            />
            {(['research', 'backtest'] as const).map((mode) => {
              const experiments = factor.experiments.filter((row) => row.mode === mode)
              if (mode === 'backtest' && !experiments.length) return null
              return (
                <Section
                  key={mode}
                  title={
                    mode === 'research'
                      ? msg('common.relatedFactorExperiments')
                      : msg('factor.relatedStrategyBacktests')
                  }
                >
                  {experiments.length ? (
                    <AssociatedExperiments mode={mode} experiments={experiments} />
                  ) : (
                    <EmptyState>{msg('factor.noRelatedExperiments')}</EmptyState>
                  )}
                </Section>
              )
            })}
            <Section title={msg('common.parameterDefinitions')}>
              <div className="space-y-5">
                <div className="overflow-x-auto">
                  <Table className="min-w-[720px]">
                    <TableHeader>
                      <TableRow>
                        <TableHead>{msg('common.parameter')}</TableHead>
                        <TableHead>{msg('common.description')}</TableHead>
                        <TableHead>{msg('common.type')}</TableHead>
                        <TableHead>{msg('common.default')}</TableHead>
                        <TableHead>{msg('factor.constraints')}</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {Object.entries(
                        (factor.parameter_schema.properties as
                          | Record<string, Record<string, unknown>>
                          | undefined) ?? {},
                      ).map(([name, field]) => (
                        <TableRow key={name}>
                          <TableCell>
                            <code>{name}</code>
                          </TableCell>
                          <TableCell className="min-w-64 max-w-xl whitespace-normal">
                            {formatScalar(field.description)}
                          </TableCell>
                          <TableCell>{formatScalar(field.type)}</TableCell>
                          <TableCell>
                            {formatScalar(field.default ?? factor.default_parameters[name])}
                          </TableCell>
                          <TableCell>
                            {[field.minimum, field.maximum]
                              .filter((item) => item !== undefined)
                              .join(' – ') || '—'}
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </div>
                <ParameterSchemaDetails schema={factor.parameter_schema} />
              </div>
            </Section>
          </>
        )
      )}
    </>
  )
}
