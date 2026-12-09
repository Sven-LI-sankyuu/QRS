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
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { api } from '@/lib/api'
import { formatScalar, humanLabel } from '@/lib/format'
export function FactorDetailPage() {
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
        title={factor?.name ?? '因子详情'}
        breadcrumbs={[{ label: '因子库', href: '/factors' }, { label: factor?.name ?? '因子详情' }]}
        actions={
          factor && (
            <StatusBadge status={factor.completed_run_count > 0 ? 'completed' : 'registered'} />
          )
        }
      />
      <QueryError error={query.error} />
      {query.isPending ? (
        <LoadingState>正在读取因子定义…</LoadingState>
      ) : (
        factor && (
          <>
            <DescriptionTable
              columns={2}
              rows={[
                ...(factor.definition_version ? [['登记版本', <code>{factor.definition_version.slice(0, 12)}</code>]] as [string, React.ReactNode][] : []),
                ['稳定标识', <code>{factor.factor_id}</code>],
                ['唯一主类', <Badge variant="secondary">{humanLabel(factor.primary_kind)}</Badge>],
                ['经济主题', <TagList values={factor.tags.theme} />],
                [
                  '来源与方法',
                  <div className="flex flex-wrap gap-2">
                    <TagList values={factor.tags.source} />
                    <TagList values={factor.tags.method} />
                  </div>,
                ],
                ['输入 → 输出频率', `${factor.input_frequency} → ${factor.output_frequency}`],
                ['依赖范围', humanLabel(factor.dependency_scope)],
                [
                  '字段与单位',
                  Object.entries(factor.field_units)
                    .map(([key, value]) => `${key}: ${value}`)
                    .join('；'),
                ],
                ['输出单位', factor.output_unit],
                ['时间规则', factor.time_rule],
                ['当前定义版本', factor.schema_version],
                ['公式来源', factor.source_library ?? 'QRS'],
                ['语言方言', String(factor.source_metadata.language ?? factor.source_library ?? 'python')],
                ...(factor.source_library
                  ? [
                      ['来源版本', String(factor.source_metadata.version)],
                      ['来源语义', String(factor.source_metadata.semantics_version)],
                      ['数值后端', (factor.source_metadata.execution_backends as string[]).join(' / ')],
                    ] as [string, string][]
                  : []),
                ['代码位置', <code>{factor.module_path.replaceAll('.', '/')}.py</code>],
              ]}
            />
            <DescriptionTable
              rows={[
                ['因子说明', <DescriptionText key={factor.factor_id} text={factor.description} />],
                ['公式', <code>{factor.formula}</code>],
              ]}
            />
            {(['research', 'backtest'] as const).map((mode) => {
              const experiments = factor.experiments.filter((row) => row.mode === mode)
              if (mode === 'backtest' && !experiments.length) return null
              return (
                <Section
                  key={mode}
                  title={mode === 'research' ? '关联因子统计实验' : '关联策略回测实验'}
                >
                  {experiments.length ? (
                    <AssociatedExperiments mode={mode} experiments={experiments} />
                  ) : (
                    <EmptyState>暂无关联实验。</EmptyState>
                  )}
                </Section>
              )
            })}
            <Section title="参数定义">
              <div className="space-y-5">
                <div className="overflow-x-auto">
                  <Table className="min-w-[720px]">
                    <TableHeader>
                      <TableRow>
                        <TableHead>参数</TableHead>
                        <TableHead>说明</TableHead>
                        <TableHead>类型</TableHead>
                        <TableHead>默认值</TableHead>
                        <TableHead>约束</TableHead>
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
