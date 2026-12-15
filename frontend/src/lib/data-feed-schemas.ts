/** 标准数据源目录只含摘要，主体检索和样本在打开抽屉后读取。 */
import { z } from 'zod'

export const dataFeedSchema = z.object({
  feed_id: z.string(),
  name: z.string(),
  provider: z.string(),
  data_kind: z.string(),
  frequency: z.string(),
  update_mode: z.enum(['scheduled', 'manual']),
  schedule: z.string(),
  schedule_label: z.string(),
  next_run_at: z.string().nullable(),
  reused_bytes: z.number().nullable(),
  last_summary: z.string().nullable(),
  state: z.enum(['idle', 'missing', 'fresh', 'lagging', 'failed', 'running', 'incomplete']),
  symbol_freshness_summary: z.object({
    current: z.number(),
    deferred: z.number(),
    max_lag_sessions: z.number().nullable(),
    providers: z.array(z.string()),
  }),
  revision: z.string().nullable(),
  start: z.string().nullable(),
  end_exclusive: z.string().nullable(),
  subject_count: z.number().nullable(),
  row_count: z.number().nullable(),
  audit_state: z.enum(['pending', 'passed', 'failed']),
  eligibility: z.enum(['none', 'exploration', 'research']),
  storage_kind: z.enum(['legacy_reference', 'partitioned']).nullable(),
  updated_at: z.string().nullable(),
  last_attempt_at: z.string().nullable(),
  last_error: z.string().nullable(),
  next_retry_at: z.string().nullable(),
  scheduler_status: z.enum(['running', 'stopped']).nullable(),
})
export const dataFeedDetailSchema = z.object({
  definition: z.object({
    feed_id: z.string(),
    name: z.string(),
    provider: z.string(),
    topic: z.string(),
    data_kind: z.string(),
    frequency: z.string(),
    price_adjustment: z.string(),
    time_basis: z.string(),
    update_mode: z.string(),
    partition_granularity: z.string(),
    currency: z.string(),
    calendar: z.string(),
    timezone: z.string(),
    key_columns: z.array(z.string()),
  }),
  current: dataFeedSchema,
  validation: z
    .object({
      contract: z.string(),
      overlap_rows: z.number(),
      changed_rows: z.number(),
      calendar_gap_count: z.number(),
      audit_state: z.string(),
      digest: z.string(),
    })
    .optional(),
  selected_revision: z.string().optional(),
  selected_storage_kind: z.enum(['legacy_reference', 'partitioned']).optional(),
  versions: z.array(
    z.object({
      revision: z.string(),
      parent_revision: z.string().nullable(),
      start: z.string().nullable(),
      end_exclusive: z.string().nullable(),
      subject_count: z.number(),
      row_count: z.number(),
      audit_state: z.string(),
      eligibility: z.string(),
      created_at: z.string(),
      storage_kind: z.string(),
      merge_summary: z.object({
        baseline: z.boolean().optional(),
        added_rows: z.number().optional(),
        added_subjects: z.number().optional(),
        changed_rows: z.number().optional(),
        overlap_rows: z.number().optional(),
        reused_partitions: z.number().optional(),
      }),
    }),
  ),
  runs: z.array(
    z.object({
      run_id: z.string(),
      state: z.string(),
      display_state: z.string(),
      error_code: z.string().nullable(),
      error_summary: z.string().nullable(),
      next_retry_at: z.string().nullable(),
      started_at: z.string(),
      finished_at: z.string().nullable(),
      published_revision: z.string().nullable(),
    }),
  ),
  subjects: z.object({
    items: z.array(z.string()),
    total: z.number(),
    offset: z.number(),
    limit: z.number(),
  }),
  sample: z.array(z.record(z.string(), z.unknown())),
  symbol_freshness: z
    .record(
      z.string(),
      z.object({
        target_date: z.string(),
        actual_date: z.string(),
        lag_sessions: z.number(),
        status: z.enum(['current', 'deferred']),
        provider_used: z.string(),
      }),
    )
    .optional(),
})
export type DataFeed = z.infer<typeof dataFeedSchema>
export type DataFeedDetail = z.infer<typeof dataFeedDetailSchema>
