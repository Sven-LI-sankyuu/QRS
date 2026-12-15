import { api } from './api'
import { msg } from '@/lib/i18n'
/** 因子报告共用的冻结维度、只读解析与查询上下文。 */
import { z } from 'zod'
import { researchMetricSchema, type FactorRunView } from '@/lib/schemas'

export type FactorSelection = NonNullable<FactorRunView['default_selection']>
export type FactorScore = FactorRunView['scoreboard'][number]
export type FactorContext = {
  runId: string
  scope?: { experimentId: string; variant?: string }
  selection: FactorSelection
}

const declarationSchema = z
  .object({
    kind: z.string(),
    output_keys: z.array(z.string()),
    stages: z.array(z.string()).default([]),
    label_keys: z.array(z.string()).default([]),
    quantiles: z.number().nullable().optional(),
  })
  .passthrough()

export const declaredFactorReportSchema = z.object({
  schema_version: z.literal('3.0'),
  output_keys: z.array(z.string()),
  results: z.array(researchMetricSchema),
  data: z
    .object({
      symbols: z.array(z.string()),
      start: z.string(),
      end_exclusive: z.string(),
    })
    .passthrough(),
  date_index: z.array(
    z.object({ output_key: z.string(), stage: z.string(), segment: z.string(), dates: z.array(z.string()) }),
  ),
  diagnostics: z.object({
    persistence: z.array(z.object({ output_key: z.string(), stage: z.string(), segment: z.string() })),
    screening: z.array(z.string()),
    ablation: z.array(z.string()),
  }),
  definitions: z.record(z.string(), z.record(z.string(), z.unknown())),
  required_outputs: z.array(z.string()),
  evaluation: z.object({
    analyses: z.array(declarationSchema),
    labels: z.array(z.record(z.string(), z.unknown())),
  }),
  output_specification: z.record(z.string(), z.unknown()),
})

export type DeclaredFactorReport = z.infer<typeof declaredFactorReportSchema>

export function factorOptions(context: FactorContext) {
  return {
    outputKey: context.selection.output_key,
    stage: context.selection.stage,
    segment: context.selection.segment,
    label: context.selection.label_key ?? undefined,
    method: context.selection.method,
  }
}

export function factorName(report: DeclaredFactorReport, output: string): string {
  const definition = report.definitions[output]?.definition as
    | { name?: string; factor_id?: string }
    | undefined
  const duplicates = definition?.factor_id
    ? Object.values(report.definitions).filter(
        (item) => (item.definition as { factor_id?: string } | undefined)?.factor_id === definition.factor_id,
      ).length
    : 0
  return definition?.name ? `${definition.name}${duplicates > 1 ? ` · ${output}` : ''}` : output
}

export const segmentLabels: Record<string, string> = {
  get training() {
    return msg('factor.training2')
  },
  get validation() {
    return msg('factor.validation')
  },
  get final_observation() {
    return msg('factor.finalReview')
  },
  get all() {
    return msg('common.all')
  },
}

export const stageLabels: Record<string, string> = {
  get raw() {
    return msg('common.rawValue')
  },
  get processed() {
    return msg('factor.processed')
  },
  get combined() {
    return msg('common.portfolio')
  },
}

/** 将包含当天的日期范围转换为明细查询使用的右开边界。 */
export function nextFactorDate(date: string): string {
  return new Date(new Date(date).getTime() + 86400000).toISOString().slice(0, 10)
}

/** 只翻译标准预测标签。同一持有期有多种入场定义时保留差异，路由始终使用原键。 */
export function predictionOptions(keys: string[]) {
  const parsed = keys.map((value) => {
    const match = /^(forward|next_open)_(\d+)$/.exec(value)
    return { value, horizon: match ? Number(match[2]) : null, entry: match?.[1] }
  })
  return parsed
    .sort((a, b) => (a.horizon ?? Infinity) - (b.horizon ?? Infinity))
    .map(({ value, horizon, entry }) => {
      if (horizon == null) return { value, label: value }
      const multiple = parsed.filter((item) => item.horizon === horizon).length > 1
      const prefix = multiple ? (entry === 'next_open' ? msg('factor.nextOpen') : msg('factor.forward')) : ''
      return { value, label: prefix + horizon + msg('factor.d') }
    })
}

export function matchesSlice(
  row: { output_key: string; stage: string; segment: string },
  selection: FactorSelection,
) {
  return (
    row.output_key === selection.output_key &&
    row.stage === selection.stage &&
    row.segment === selection.segment
  )
}
export function factorDates(report: DeclaredFactorReport, selection: FactorSelection) {
  return report.date_index.find((row) => matchesSlice(row, selection))?.dates ?? []
}

export function predictionQuery(
  context: FactorContext,
  method: 'prediction_series' | 'prediction_groups',
  enabled: boolean,
  window?: { start?: string; end?: string },
) {
  const options = { ...factorOptions(context), ...window, method }
  return {
    queryKey: ['factor-plots', context.runId, context.scope, options],
    queryFn: ({ signal }: { signal: AbortSignal }) =>
      api.factorView(context.runId, 'plots', options, signal, context.scope),
    enabled,
    retry: false as const,
    staleTime: Infinity,
  }
}
