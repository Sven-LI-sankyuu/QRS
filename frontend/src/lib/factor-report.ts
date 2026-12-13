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
  quality_series: z.array(
    z
      .object({
        output_key: z.string(),
        stage: z.string(),
        segment: z.string(),
        date: z.string(),
      })
      .passthrough(),
  ),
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
    ? Object.values(report.definitions).filter((item) =>
        (item.definition as { factor_id?: string } | undefined)?.factor_id === definition.factor_id,
      ).length
    : 0
  return definition?.name
    ? `${definition.name}${duplicates > 1 ? ` · ${output}` : ''}`
    : output
}

export const segmentLabels: Record<string, string> = {
  training: '训练',
  validation: '验证',
  final_observation: '终审',
  all: '全部',
}

export const stageLabels: Record<string, string> = {
  raw: '原值',
  processed: '处理后',
  combined: '组合',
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
      const prefix = multiple ? (entry === 'next_open' ? '次开盘 · ' : '远期 · ') : ''
      return { value, label: prefix + horizon + '日' }
    })
}
