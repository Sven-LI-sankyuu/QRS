import { dataPipelineSchema } from '@/lib/data-operations-schemas'
/** 各市场收盘观察的接口边界，报价保留来源与单位。 */
import { z } from 'zod'

export const watchMarketSchema = z.enum(['cn', 'us', 'commodities'])
export type WatchMarket = z.infer<typeof watchMarketSchema>

export const marketWatchSchema = z.object({
  schema_version: z.literal('1.0'),
  market: z.enum(['cn_equity', 'us_equity', 'commodity_futures']),
  session_date: z.string(),
  previous_session: z.string(),
  generated_at: z.string(),
  source: z.record(z.string(), z.string()),
  summary: z.string(),
  coverage: z.array(z.string()),
  presentation: z.object({
    quote_label: z.string(),
    trend_label: z.string(),
    show_adjusted_return: z.boolean(),
  }),
  items: z.array(
    z.object({
      price_precision: z.number(),
      return_basis: z.string(),
      benchmark_id: z.string(),
      name: z.string(),
      code: z.string(),
      instrument_name: z.string(),
      relationship: z.enum(['index', 'investable_proxy', 'spot_reference', 'futures_series']),
      quote_unit: z.string().optional(),
      close: z.number(),
      previous_close: z.number(),
      change_percent: z.number(),
      price_change_percent: z.number(),
      high: z.number(),
      low: z.number(),
      volume: z.number().nullable(),
    }),
  ),
  history: z.array(
    z.object({ benchmark_id: z.string(), at: z.string(), value: z.number(), close: z.number() }),
  ),
})
const maintenancePhaseSchema = z.enum([
  'ready',
  'refreshing',
  'waiting_for_data',
  'retry_wait',
  'failed',
])
export type MaintenancePhase = z.infer<typeof maintenancePhaseSchema>
const maintenanceServiceSchema = z.object({
  phase: maintenancePhaseSchema,
  phase_raw: z.string(),
  freshness: z.enum(['fresh', 'stale']),
  updated_at: z.string(),
  heartbeat_at: z.string(),
  last_attempt_at: z.string().nullable(),
  next_retry_at: z.string().nullable(),
  last_failure: z
    .object({
      type: z.string(),
      reason_code: z
        .enum(['historical_revision_requires_rebuild', 'upstream_data_unavailable'])
        .nullish(),
      at: z.string().nullable(),
    })
    .nullable(),
})
export type MaintenanceService = z.infer<typeof maintenanceServiceSchema>

export const marketSessionsSchema = z.object({
  pipeline: dataPipelineSchema.nullable(),
  default_session: z.string().nullable(),
  target_session: z.string().nullable(),
  lagging: z.boolean(),
  last_published_session: z.string().nullable(),
  sessions: z.array(z.string()),
  service: maintenanceServiceSchema
    .extend({
      healthy: z.boolean(),
      target_session: z.string().nullable(),
      source_revision: z.string().nullable(),
    })
    .nullable(),
})
export const dataMaintenanceSchema = z.array(
  z.object({
    task_id: z.enum(['cn', 'us', 'commodities', 'benchmark']),
    dataset_id: z.string(),
    target_date: z.string(),
    maintained_target_date: z.string().nullable(),
    last_published_date: z.string().nullable(),
    target_published: z.boolean(),
    service: maintenanceServiceSchema.nullable(),
  }),
)
export type MaintenanceTask = z.infer<typeof dataMaintenanceSchema>[number]
export type MarketWatch = z.infer<typeof marketWatchSchema>
