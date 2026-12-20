/** 数据时效、调度存活与单次尝试分别校验，界面只转换标签。 */
import { z } from 'zod'

const attemptSchema = z.object({
  run_id: z.string(),
  state: z.enum(['running', 'succeeded', 'failed', 'superseded']),
  source_id: z.string(),
  target_date: z.string().nullable(),
  error_code: z.string().nullable(),
  error_summary: z.string().nullable(),
  next_retry_at: z.string().nullable(),
  started_at: z.string(),
  finished_at: z.string().nullable(),
  published_revision: z.string().nullable(),
})
export const dataPipelineSchema = z.object({
  pipeline_id: z.string(),
  label: z.string(),
  dataset_key: z.string(),
  kind: z.string(),
  calendar: z.string(),
  source_id: z.string(),
  schedule_rule: z.string(),
  enabled: z.boolean(),
  data_end_date: z.string().nullable(),
  expected_session: z.string().nullable(),
  lag_sessions: z.number().nullable(),
  freshness: z.enum(['fresh', 'lagging', 'missing']),
  published_revision: z.string().nullable(),
  scheduler_status: z.enum(['running', 'stopped']),
  last_run: attemptSchema.nullable(),
  next_run_at: z.string().nullable(),
  unresolved: z.array(z.object({error_code: z.string().nullable(), target_date: z.string().nullable(), attempts: z.number(), error_summary: z.string().nullable()})),
})
export const dataPipelinesSchema = z.object({
  scheduler: z.object({
    status: z.enum(['running', 'stopped']),
    heartbeat_at: z.string().nullable(),
    pid: z.number().nullable(),
  }),
  pipelines: z.array(dataPipelineSchema),
})
export const dataRunSchema = attemptSchema.extend({
  pipeline_id: z.string().nullable(),
  members: z.array(z.object({run_id: z.string(), started_at: z.string(), evidence_path: z.string().nullable()})).optional(),
  dataset_key: z.string(),
  trigger: z.enum(['scheduled', 'manual']),
  evidence_path: z.string().nullable(),
  display_state: z.enum(['running', 'succeeded', 'failed', 'superseded', 'incomplete']),
})
export const dataRunsSchema = z.object({
  items: z.array(dataRunSchema),
  total: z.number(),
  offset: z.number(),
  limit: z.number(),
  facets: z.object({ states: z.array(z.string()) }),
})
export type DataPipeline = z.infer<typeof dataPipelineSchema>
export type DataRun = z.infer<typeof dataRunSchema>
