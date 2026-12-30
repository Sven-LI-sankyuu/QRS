import { msg } from '@/lib/i18n'
import type { components } from '@/lib/api-types.generated'
import { deploymentSummarySchema } from '@/lib/deployment-schemas'
import { z } from 'zod'

const scalarSchema = z.union([z.string(), z.number(), z.boolean()])
export const experimentSearchSchema = z.object({
  mode: z.enum(['research', 'backtest']).optional(),
  compare: z.unknown().optional(),
})

export const researchMetricSchema = z.object({
  output_key: z.string(),
  stage: z.enum(['raw', 'processed', 'combined']),
  label_key: z.string().nullable(),
  segment: z.enum(['all', 'training', 'validation', 'final_observation']),
  method: z.string(),
  metric: z.string(),
  value: z.number().nullable(),
  unit: z.string(),
  status: z.enum(['defined', 'undefined']),
  reason: z.string().nullable(),
  sample_count: z.number().int().nonnegative(),
  sample_total: z.number().int().nonnegative(),
  sample_unit: z.enum(['periods', 'asset_time_cells', 'events']),
  statistics_scope: z.string(),
})

export const metricSummarySchema = z.custom<components['schemas']['MetricSummary']>(
  (value) => !!value && typeof value === 'object' && !Array.isArray(value),
  msg('common.expectedPerformanceMetricsObject'),
)

export const executionSummarySchema = z.object({
  run_id: z.string(),
  status: z.string(),
  created_at: z.string(),
  finished_at: z.string().nullable(),
  retry_of: z.string().nullable(),
  error: z.string().nullable(),
  failure_stage: z.string().nullable(),
  artifact_state: z.string().nullable(),
  rehydrate_error: z.string().nullable(),
})

export const parameterVariantSchema = z.object({
  variant_key: z.string(),
  parameters: z.record(z.string(), z.unknown()),
  status: z.string(),
  result_run_id: z.string().nullable(),
  metrics: metricSummarySchema.nullable(),
  validation_sharpe_ratio: z.number().nullable(),
  research_metric: z.number().nullable(),
  research_sample_count: z.number().nullable(),
  selection_reason: z.string().nullable().default(null),
  research_output_keys: z.array(z.string()),
  is_representative: z.boolean(),
  executions: z.array(executionSummarySchema).default([]),
})

const experimentBase = {
  research_preview: z.array(z.record(z.string(), z.unknown())).default([]),
  research_preview_error: z.string().nullable().default(null),
  group: z.string().nullable().default(null),
  tags: z.array(z.string()).default([]),
  experiment_id: z.string(),
  name: z.string(),
  hypothesis: z.string(),
  strategy_id: z.string().nullable(),
  strategy_name: z.string(),
  strategy_functional_kind: z.string().nullable(),
  selected_engine: z.string().nullable().optional(),
  strategy_business_family: z.string().nullable(),
  mode: z.string(),
  status: z.string(),
  created_at: z.string(),
  source_id: z.string(),
  dataset_id: z.string(),
  dataset_revision: z.string().nullable(),
  universe_revision: z.string().nullable(),
  start: z.string(),
  end_exclusive: z.string(),
  symbol_count: z.number().nullable(),
  integrity_status: z.string().default('ok'),
  integrity_error: z.string().nullable().default(null),
  parameters_summary: z.record(z.string(), z.unknown()).default({}),
  symbols: z.array(z.string()).default([]),
  variant_count: z.number(),
  completed_variant_count: z.number().nullable(),
  failed_variant_count: z.number().nullable(),
  selection_status: z.enum([
    'single',
    'selection_pending',
    'automatic',
    'manual_required',
    'browser_default',
    'unavailable',
    'legacy_warning',
  ]),
  selection: z.record(z.string(), z.unknown()).nullable(),
  research_targets: z.array(z.string()),
  compatibility_warnings: z.array(z.string()),
  representative_variant: parameterVariantSchema.nullable(),
  browser_variant: parameterVariantSchema.nullable(),
}

export const experimentSummarySchema = z.object(experimentBase)
export const experimentPageSchema = z.object({
  items: z.array(experimentSummarySchema),
  total: z.number(),
  offset: z.number(),
  limit: z.number(),
  facets: z.object({
    strategies: z.array(z.tuple([z.string(), z.string()])),
    sources: z.array(z.string()),
    statuses: z.array(z.string()),
  }),
})

export const experimentDetailSchema = z.object({
  ...experimentBase,
  factors: z.array(z.object({ factor_id: z.string(), name: z.string() })).default([]),
  strategy_detail_available: z.boolean().default(true),
  description: z.string().nullable(),
  plugin_snapshot: z.string().nullable().optional(),
  code_revision: z.string(),
  data: z.record(z.string(), z.unknown()),
  strategy_parameters: z.record(z.string(), z.unknown()),
  parameter_space: z.record(z.string(), z.array(z.unknown())),
  portfolio: z.record(z.string(), z.unknown()).nullable(),
  cost: z.record(z.string(), z.unknown()).nullable(),
  execution: z.record(z.string(), z.unknown()).nullable(),
  evaluation: z.record(z.string(), z.unknown()).nullable(),
  performance: z.object({ annual_risk_free_rate: z.number(), periods_per_year: z.number() }).nullable(),
  engine: z.object({
    engine_id: z.string(),
    name: z.string(),
    capabilities: z.object({
      curve_basis: z.string(),
      rehydratable: z.boolean(),
      cost_attribution: z.string(),
      available_metrics_only: z.boolean(),
      has_daily_equity: z.boolean().optional(),
      has_daily_cost_breakdown: z.boolean().optional(),
      has_portfolio_weights: z.boolean().optional(),
      has_intraday_orders: z.boolean().optional(),
      has_intraday_equity: z.boolean().optional(),
      has_tick_drawdown: z.boolean().optional(),
    }),
    configuration: z.array(z.object({ label: z.string(), value: z.unknown() })),
    extra_metrics: z.array(z.object({ key: z.string(), label: z.string(), kind: z.string() })),
    notes: z.array(z.string()),
  }),
  selection: z.record(z.string(), z.unknown()).nullable(),
  variants: z.array(parameterVariantSchema),
})

const strategyBase = {
  strategy_id: z.string(),
  name: z.string(),
  description: z.string(),
  strategy_functional_kind: z.string(),
  strategy_business_family: z.string().nullable(),
  compatibility: z.object({
    markets: z.array(z.string()),
    asset_types: z.array(z.string()),
    frequencies: z.array(z.string()),
    modes: z.array(z.string()),
  }),
  data_requirements: z.array(z.string()),
  default_parameters: z.record(z.string(), z.unknown()),
  backtest_engines: z.array(z.string().min(1)),
  experiment_count: z.number(),
  completed_run_count: z.number(),
  failed_run_count: z.number(),
  last_experiment_at: z.string().nullable(),
}

export const strategySummarySchema = z.object(strategyBase)
export const strategyDetailSchema = z.object({
  definition_version: z.string().nullable().optional(),
  deployments: z.array(z.lazy(() => deploymentSummarySchema)),
  ...strategyBase,
  parameter_schema: z
    .object({ properties: z.record(z.string(), z.record(z.string(), z.unknown())).default({}) })
    .passthrough(),
  experiments: z.array(experimentSummarySchema),
})

const overviewExperimentSchema = z.object({
  experiment_id: z.string(),
  name: z.string(),
  hypothesis: z.string(),
  strategy_id: z.string().nullable(),
  strategy_name: z.string(),
  status: z.string(),
  created_at: z.string(),
  engine: z.string(),
  scope: z.string(),
  total_return: z.number().nullable(),
  max_ddpercent: z.number().nullable(),
  sharpe_ratio: z.number().nullable(),
  research_targets: z.array(z.string()),
  research_preview: z.array(researchMetricSchema),
  result_note: z.string().nullable(),
  trend: z.array(z.tuple([z.string(), z.number().nullable()])),
  trend_horizon: z.number().nullable(),
  guide_example: z.boolean(),
})

export const alertsSchema = z.array(
    z.object({
      severity: z.enum(['error', 'warning']),
      source: z.string(),
      title: z.string(),
      detail: z.string(),
      target_path: z.string(),
      code: z.string().nullish(),
      pending_count: z.number().int().nonnegative().nullish(),
      issue_id: z.string(),
      occurrence: z.string(),
      cause_id: z.string().nullish(),
      last_probe_at: z.string().nullish(),
      phase: z.enum(['current', 'review', 'history']),
      condition: z.string(),
      evidence: z.array(z.string()),
      members: z.array(z.string()),
      started_at: z.string().nullable(),
      checked_at: z.string().nullable(),
      ended_at: z.string().nullable(),
      action: z.string().nullable(),
      related_path: z.string().nullable(),
    }),
  )

export const overviewSchema = z.object({
  strategy_count: z.number().nullable(),
  experiment_count: z.number().nullable(),
  dataset_count: z.number().nullable(),
  generated_at: z.string(),
  counts: z.object({
    strategies: z.number().nullable(),
    factors: z.number().nullable(),
    backtest_experiments: z.number().nullable(),
    factor_experiments: z.number().nullable(),
    paper_deployments: z.number().nullable(),
    live_deployments: z.number().nullable(),
    deployment_issues: z.number().nullable(),
    active_paper: z.number().nullable(),
    active_live: z.number().nullable(),
    completed_backtests: z.number().nullable(),
    research_feeds: z.number().nullable(),
    latest_feed_at: z.string().nullable(),
    datasets: z.number().nullable(),
    dataset_versions: z.number().nullable(),
    audited_datasets: z.number().nullable(),
  }),
  errors: z.record(z.string(), z.string()),
  alerts: alertsSchema,
  deployments: z.array(
    z.object({
      deployment_id: z.string(),
      name: z.string(),
      environment: z.enum(['paper', 'live']),
      strategy_id: z.string().nullable(),
      strategy_name: z.string(),
      lifecycle: z.enum(['active', 'paused', 'ended']),
      execution_gate: z.enum(['armed', 'disarmed', 'blocked']),
      health: z.enum(['ok', 'degraded', 'stale', 'offline']),
      latest_equity: z.number().nullable(),
      change_percent: z.number().nullable(),
      return_verified: z.boolean(),
      return_session_date: z.string().nullable(),
      currency: z.string(),
      latest_fact_at: z.string().nullable(),
      first_issue: z.string().nullable(),
    }),
  ),
  recent_strategies: z.array(
    z.object({
      strategy_id: z.string(),
      name: z.string(),
      description: z.string(),
      strategy_functional_kind: z.string(),
      backtest_engines: z.array(z.string()),
      experiment_count: z.number(),
      deployment_count: z.number().nullable(),
      last_experiment_at: z.string().nullable(),
    }),
  ),
  recent_factors: z.array(
    z.object({
      factor_id: z.string(),
      name: z.string(),
      description: z.string(),
      primary_kind: z.string(),
      themes: z.array(z.string()),
      research_count: z.number(),
      latest_research_at: z.string().nullable(),
    }),
  ),
  recent_experiments: z.array(
    overviewExperimentSchema.pick({ experiment_id: true, name: true, status: true }),
  ),
  recent_backtest_experiments: z.array(overviewExperimentSchema),
  recent_factor_experiments: z.array(overviewExperimentSchema),
  infrastructure: z.object({
    markets: z.array(
      z.object({
        market: z.enum(['cn', 'us', 'commodities']),
        last_published_session: z.string().nullable(),
        target_session: z.string().nullable(),
        lagging: z.boolean(),
      }),
    ),
    data_jobs: z.object({ total: z.number(), succeeded: z.number(), failed: z.number() }).nullable(),
  }),
})

export const comparisonSchema = z.object({
  overlap_start: z.string().nullable(),
  overlap_end: z.string().nullable(),
  comparable: z.boolean(),
  differences: z.array(z.string()),
  items: z.array(
    z.object({
      experiment_id: z.string(),
      experiment_name: z.string(),
      strategy_id: z.string().nullable(),
      strategy_name: z.string(),
      mode: z.string(),
      selection_status: z.string(),
      selection: z.record(z.string(), z.unknown()).nullable(),
      research_targets: z.array(z.string()),
      compatibility_warnings: z.array(z.string()),
      variant: parameterVariantSchema,
      curve: z.array(
        z.object({
          date: z.string(),
          equity: z.number(),
          cumulative_return_percent: z.number(),
          drawdown_percent: z.number(),
        }),
      ),
      curve_basis: z.enum(['daily_equity', 'realized_balance', 'mt5_daily_equity']).nullable().optional(),
      engine: z.record(z.string(), z.unknown()).default({}),
    }),
  ),
})

export const sourceSchema = z.object({
  source_id: z.string(),
  name: z.string(),
  description: z.string(),
  markets: z.array(z.string()),
  frequencies: z.array(z.string()),
  supports_incremental_update: z.boolean(),
  update_description: z.string().nullable().default(null),
  data_kinds: z.array(z.string()),
  supports_ingestion: z.boolean(),
  research_ready: z.boolean(),
})

export const auditStatusSchema = z.enum(['pending', 'passed', 'failed'])
export type AuditStatus = z.infer<typeof auditStatusSchema>
export const acquisitionStatusSchema = z.enum(['incomplete', 'published'])
export type AcquisitionStatus = z.infer<typeof acquisitionStatusSchema>

export const datasetSchema = z.object({
  asset_layer: z.enum(['derived', 'legacy_slices']),
  source_id: z.string(),
  dataset_id: z.string(),
  revision: z.string(),
  created_at: z.string(),
  data_kind: z.string(),
  audit_state: auditStatusSchema,
  eligibility: z.enum(['none', 'exploration', 'research']),
  start: z.string().nullable(),
  end_exclusive: z.string().nullable(),
  frequency: z.string().nullable(),
  subject_count: z.number(),
  row_count: z.number(),
  completed_at: z.string(),
})
export const datasetDetailSchema = datasetSchema.extend({
  description: z.string(),
  status_raw: z.string().nullable(),
  quality_scope: z.string(),
  availability_policy: z.string(),
  availability_verified: z.boolean(),
  price_adjustment: z.string().nullable(),
  subjects: z.array(z.string()),
  parent_revision: z.string().nullable(),
  parent_dataset_id: z.string().nullable(),
  update_mode: z.string(),
  limitations: z.array(z.string()),
  errors: z.array(z.string()),
  time_precision: z.string().nullable().optional(),
  mapping_version: z.string().nullable().optional(),
  historical_vintages: z.boolean(),
  supports_incremental_update: z.boolean(),
  unmapped_symbols: z.record(z.string(), z.string()),
  financial_coverage: z.array(
    z.object({
      cik: z.string(),
      filings: z.number(),
      documents: z.number(),
      metrics: z.number(),
      core_facts_checked: z.number(),
      core_facts_matched: z.number(),
    }),
  ),
})
export const dataJobSchema = z.object({
  job_id: z.string(),
  kind: z.enum(['acquisition', 'maintenance']),
  label: z.string(),
  source_id: z.string(),
  dataset_id: z.string(),
  revision: z.string().nullable(),
  phase: z.enum(['idle', 'running', 'waiting', 'failed']),
  target_date: z.string().nullable(),
  last_published_date: z.string().nullable(),
  progress: z.object({ completed: z.number(), total: z.number(), rows: z.number() }).nullable(),
  last_error: z.object({ at: z.string().nullable(), message: z.string() }).nullable(),
  heartbeat_at: z.string().nullable(),
  updated_at: z.string().nullable(),
})
export type DataJob = z.infer<typeof dataJobSchema>
export type DatasetSummary = z.infer<typeof datasetSchema>
export type DatasetDetail = z.infer<typeof datasetDetailSchema>
export type DataSource = z.infer<typeof sourceSchema>
export const ingestionSchema = z.object({
  source_id: z.string(),
  dataset_id: z.string(),
  revision: z.string(),
  created_at: z.string(),
  status: acquisitionStatusSchema,
  completed_chunks: z.number(),
  total_chunks: z.number(),
  rows: z.number(),
  last_completed_at: z.string().nullable(),
  completed_at: z.string().nullable(),
  last_failure: z.object({ at: z.string(), error: z.string() }).nullable(),
  later_result: z.object({ revision: z.string(), completed_at: z.string() }).nullable(),
})
export const datasetSampleSchema = z.object({
  rows: z.array(z.record(z.string(), z.union([z.string(), z.number(), z.boolean(), z.null()]))),
  limit: z.number(),
  scope: z.literal('first_rows'),
})

export const universeSchema = z
  .object({
    universe_id: z.string(),
    revision: z.string(),
    symbol_count: z.number(),
    membership_mode: z.string(),
    created_at: z.string().optional(),
  })
  .passthrough()

const factorBase = {
  source_library: z.string().nullable().default(null),
  source_metadata: z.record(z.string(), z.unknown()).default({}),
  schema_version: z.string(),
  factor_id: z.string(),
  name: z.string(),
  description: z.string(),
  direction: z.string(),
  primary_kind: z.string(),
  tags: z.object({
    source: z.array(z.string()),
    theme: z.array(z.string()),
    method: z.array(z.string()),
  }),
  input_frequency: z.string(),
  output_frequency: z.string(),
  dependency_scope: z.string(),
  value_domain: z.string(),
  data_requirements: z.array(z.string()),
  output_unit: z.string(),
  default_parameters: z.record(z.string(), scalarSchema),
  research_count: z.number(),
  completed_run_count: z.number(),
  failed_run_count: z.number(),
  latest_research_at: z.string().nullable(),
}

export const factorSchema = z.object({
  ...factorBase,
  source_metadata: z
    .object({
      catalog: z.string().optional(),
      language: z.string().optional(),
      execution_backends: z.array(z.string()).optional(),
    })
    .default({}),
})
export const factorDetailSchema = z.object({
  definition_version: z.string().nullable().optional(),
  experiments: z.array(experimentSummarySchema),
  ...factorBase,
  formula: z.string(),
  update_rule: z.string(),
  field_units: z.record(z.string(), z.string()),
  time_rule: z.string(),
  module_path: z.string(),
  parameter_schema: z.record(z.string(), z.unknown()),
  research: z.array(
    z.object({
      experiment_id: z.string(),
      experiment_name: z.string(),
      hypothesis: z.string(),
      mode: z.string(),
      status: z.string(),
      created_at: z.string(),
      factor_keys: z.array(z.string()),
      parameters: z.array(z.record(z.string(), z.unknown())),
      completed_run_count: z.number(),
      failed_run_count: z.number(),
      latest_run_at: z.string().nullable(),
    }),
  ),
})

export const strategyBrokerTradingSchema = z.object({
  strategy_id: z.string(),
  paper_enabled: z.boolean(),
  live_enabled: z.boolean(),
  runs: z.array(
    z.object({
      run_id: z.string(),
      strategy_id: z.string(),
      environment: z.string(),
      account_digest: z.string(),
      created_at: z.string().nullable(),
      state: z.string(),
      status: z.string(),
      event_count: z.number(),
      submitted_order_count: z.number(),
      last_event_at: z.string().nullable(),
      last_reconciliation_status: z.string().nullable(),
      error_type: z.string().nullable(),
    }),
  ),
})

export const runDetailSchema = z.object({
  failure_stage: z.string().nullable(),
  run_id: z.string(),
  experiment_id: z.string(),
  strategy_id: z.string().nullable(),
  status: z.string(),
  created_at: z.string(),
  started_at: z.string().nullable(),
  finished_at: z.string().nullable(),
  retry_of: z.string().nullable(),
  error: z.string().nullable(),
  resolved_config: z.object({ strategy_parameters: z.record(z.string(), z.unknown()) }).passthrough(),
  metrics: z.record(z.string(), z.unknown()).nullable(),
  manifest: z
    .object({
      schema_version: z.string(),
      run_id: z.string(),
      files: z.array(
        z.object({
          path: z.string(),
          rows: z.number().nullable(),
          bytes: z.number(),
          sha256: z.string(),
        }),
      ),
    })
    .nullable(),
  artifact_state: z
    .object({
      schema_version: z.string(),
      state: z.string(),
      cooled_at: z.string().optional(),
      retention_days: z.number().optional(),
      restore_command: z.string().optional(),
      rehydrate_error: z.string().optional(),
      rehydrate_requested_at: z.string().optional(),
      rehydrate_started_at: z.string().optional(),
    })
    .passthrough()
    .nullable(),
})

export const equityPointSchema = z
  .object({
    date: z.string(),
    balance: z.number(),
    ddpercent: z.number(),
    turnover_ratio_percent: z.number(),
    net_pnl: z.number().optional(),
    cash: z.number().optional(),
    market_value: z.number().optional(),
  })
  .passthrough()
export const benchmarkOverlaySchema = z.object({
  benchmark_id: z.string(),
  name: z.string(),
  upstream_symbol: z.string(),
  instrument_name: z.string(),
  relationship: z.string(),
  asset_class: z.string(),
  market: z.string(),
  calendar: z.string(),
  currency: z.string(),
  timezone: z.string(),
  freshness_lag_sessions: z.number(),
  known_market_closures: z.array(z.string()),
  source_id: z.string(),
  dataset_id: z.string(),
  revision: z.string().nullable(),
  available: z.boolean(),
  unavailable_reason: z.string().nullable(),
  points: z.array(
    z.object({
      date: z.string(),
      cumulative_return_percent: z.number(),
      drawdown_percent: z.number(),
    }),
  ),
})
export const weightSchema = z
  .object({
    datetime: z.string(),
    vt_symbol: z.string(),
    target_weight: z.number(),
    target_position: z.number().optional(),
    reference_price: z.number().nullable().optional(),
    sizing_basis: z.string().nullable().optional(),
  })
  .passthrough()
export const factorRunSchema = z.object({
  metrics: z.record(z.string(), z.unknown()),
  values: z.array(z.record(z.string(), z.unknown())),
})
const factorValueRowSchema = z.object({
  schema_version: z.string(),
  date: z.string(),
  observed_at: z.string(),
  available_at: z.string(),
  decision_at: z.string(),
  instrument_id: z.string(),
  factor_id: z.string(),
  factor_key: z.string(),
  output_key: z.string(),
  stage: z.string(),
  value: z.number().nullable(),
  status: z.string(),
})
const factorPeriodRowSchema = z.object({
  stage: z.string().nullable(),
  label_key: z.string().nullable(),
  segment: z.string().nullable(),
  method: z.string().nullable(),
  quantile_status: z.string().nullable(),
  date: z.string(),
  output_key: z.string(),
  horizon: z.number(),
  expected_asset_count: z.number(),
  raw_valid_count: z.number(),
  label_valid_count: z.number(),
  evaluable_count: z.number(),
  raw_coverage: z.number(),
  label_coverage: z.number(),
  evaluable_coverage: z.number(),
  ic: z.number().nullable(),
  rank_ic: z.number().nullable(),
  correlation_status: z.string(),
  label_mature_at: z.string().nullable(),
})
const factorQuantileRowSchema = z.object({
  stage: z.string().nullable(),
  label_key: z.string().nullable(),
  segment: z.string().nullable(),
  method: z.string().nullable(),
  date: z.string(),
  output_key: z.string(),
  horizon: z.number(),
  quantile: z.number(),
  mean_return: z.number(),
  asset_count: z.number(),
})
const factorRelationRowSchema = z.object({
  decision_at: z.string(),
  stage: z.string(),
  left_output_key: z.string(),
  right_output_key: z.string(),
  overlap_count: z.number(),
  pearson: z.number().nullable(),
  spearman: z.number().nullable(),
  status: z.string(),
})
const factorCombinationRowSchema = z.object({
  date: z.string(),
  decision_at: z.string(),
  instrument_id: z.string(),
  output_key: z.string(),
  component_key: z.string(),
  component_value: z.number().nullable(),
  component_status: z.string().nullable().optional(),
  weight: z.number(),
  contribution: z.number(),
  fit_start: z.string().nullable().optional(),
  fit_end: z.string().nullable().optional(),
  fit_cutoff: z.string().nullable().optional(),
  fit_period_count: z.number().nullable().optional(),
  weight_method: z.string().nullable().optional(),
})
const factorEventRowSchema = z.object({
  output_key: z.string(),
  event_id: z.string(),
  event_revision: z.number(),
  instrument_id: z.string(),
  event_at: z.string(),
  relative_period: z.number(),
  path_return: z.number(),
  trigger_count: z.number(),
  observable_count: z.number(),
  overlap_policy: z.string(),
})
const factorEventSummarySchema = z.object({
  benchmark_path: z
    .array(z.object({ relative_period: z.number(), mean_path_return: z.number(), sample_count: z.number() }))
    .default([]),
  event_count: z.number(),
  mean_forward_return: z.number().nullable().optional(),
  median_forward_return: z.number().nullable().optional(),
  positive_return_fraction: z.number().nullable().optional(),
  trigger_grid_count: z.number(),
  observable_count: z.number(),
  overlap_policy: z.string(),
  statistics_scope: z.string(),
  timeline: z
    .array(z.object({ date: z.string(), event_count: z.number(), cumulative_event_count: z.number() }))
    .default([]),
  path: z.array(
    z.object({
      relative_period: z.number(),
      mean_path_return: z.number(),
      sample_count: z.number(),
    }),
  ),
})
export const factorRunViewSchema = z
  .object({
    schema_version: z.enum(['2.0', '3.0']),
    run_id: z.string(),
    view: z.enum([
      'summary',
      'values',
      'periods',
      'quantiles',
      'relations',
      'combination',
      'events',
      'plots',
    ]),
    total_rows: z.number(),
    returned_rows: z.number(),
    offset: z.number(),
    limit: z.number(),
    statistics_scope: z.string(),
    sampling_rule: z.string(),
    summary: z.record(z.string(), z.unknown()).nullable().optional(),
    default_selection: z
      .object({
        output_key: z.string(),
        stage: z.string(),
        label_key: z.string().nullable(),
        segment: z.string(),
        method: z.string(),
      })
      .nullable()
      .optional(),
    scoreboard: z
      .array(
        z.object({
          output_key: z.string(),
          stage: z.string(),
          label_key: z.string().nullable(),
          segment: z.string(),
          method: z.string(),
          mean_rank_ic: z.number().nullable(),
          rank_icir: z.number().nullable(),
          mean_ic: z.number().nullable(),
          icir: z.number().nullable(),
          rank_ic_win_rate: z.number().nullable(),
          ic_win_rate: z.number().nullable(),
          top_minus_bottom_return: z.number().nullable(),
          value_coverage: z.number().nullable(),
          period_count: z.number().nullable(),
          period_total: z.number().nullable(),
          event_count: z.number().nullable().optional(),
          trigger_count: z.number().nullable().optional(),
          mean_forward_return: z.number().nullable().optional(),
          median_forward_return: z.number().nullable().optional(),
          mean_excess_return: z.number().nullable().optional(),
          positive_return_fraction: z.number().nullable().optional(),
          baseline_mean_return: z.number().nullable().optional(),
          reasons: z.record(z.string(), z.string()),
        }),
      )
      .default([]),
    plots: z
      .object({
        kind: z.string(),
        context: z.object({
          output_key: z.string(),
          stage: z.string(),
          segment: z.string(),
          label_key: z.string().nullable(),
        }),
        dates: z.array(z.string()),
        assets: z.array(z.string()),
        series: z.array(
          z
            .object({
              date: z.string(),
              value: z.number().nullable().optional(),
              value_coverage: z.number().optional(),
              valid_count: z.number().optional(),
              sample_total: z.number().optional(),
              ic: z.number().nullable().optional(),
              rank_ic: z.number().nullable().optional(),
              cumulative_rank_ic: z.number().nullable().optional(),
              cumulative_ic: z.number().nullable().optional(),
              rolling_20_rank_ic: z.number().nullable().optional(),
              evaluable_count: z.number().optional(),
            })
            .passthrough(),
        ),
        groups: z.array(
          z.object({
            quantile: z.number(),
            mean_return: z.number(),
            sample_count: z.number(),
            period_count: z.number(),
          }),
        ),
        matrix: z.array(
          z.object({
            left: z.string(),
            right: z.string(),
            pearson: z.number().nullable(),
            spearman: z.number().nullable(),
            period_count: z.number(),
            period_total: z.number(),
            overlap_count: z.number(),
          }),
        ),
        histogram: z.array(z.object({ lower: z.number(), upper: z.number(), count: z.number() })),
        quality: z.array(z.record(z.string(), z.unknown())).optional(),
        distribution_count: z.number().optional(),
        distribution_total: z.number().optional(),
        persistence: z
          .array(
            z.object({
              lag: z.number(),
              mean: z.number().nullable(),
              overlap_count: z.number(),
              valid_periods: z.number(),
              period_total: z.number(),
            }),
          )
          .optional(),
        screening: z
          .object({
            tests: z.number(),
            candidates: z.number(),
            qvalue: z.number().nullable(),
            pvalue: z.number().nullable(),
            decay: z.array(
              z.object({
                horizon: z.number(),
                mean_ic: z.number().nullable(),
                mean_rank_ic: z.number().nullable(),
                ic_half_life_days: z.number().nullable(),
                ic_half_life_bars: z.number().nullable(),
              }),
            ),
            ablation: z.array(
              z.object({
                name: z.string(),
                common_period_count: z.number(),
                orthogonal_mean_ic: z.number().nullable(),
                exclusions: z.record(z.string(), z.number()).optional(),
                baseline_mean_ic: z.number().nullable(),
                augmented_mean_ic: z.number().nullable(),
                mean_ic_delta: z.number().nullable(),
                net_sharpe_delta: z.number().nullable(),
              }),
            ),
          })
          .optional(),
        direction: z.string().optional(),
        portfolio: z
          .object({
            stride: z.number(),
            mean_turnover: z.number().nullable(),
            commission_bps: z.number().nullable(),
            slippage_bps: z.number().nullable(),
            missing_dates: z.array(z.string()),
            paths: z.array(
              z.object({
                date: z.string(),
                group: z.string(),
                gross: z.number().nullable(),
                net: z.number().nullable(),
                turnover: z.number().nullable(),
                commission: z.number().nullable(),
                slippage: z.number().nullable(),
              }),
            ),
          })
          .optional(),
        calendar: z
          .array(
            z.object({
              period: z.string(),
              count: z.number(),
              total: z.number(),
              rank_ic: z.number().nullable(),
              ic: z.number().nullable(),
              win_rate: z.number().nullable(),
              spread: z.number().nullable(),
              partial: z.boolean(),
            }),
          )
          .optional(),
        monotonicity: z.number().nullable().optional(),
        long_group_mean: z.number().nullable().optional(),
        short_group_mean: z.number().nullable().optional(),
        reasons: z.record(z.string(), z.string()).optional(),
      })
      .nullable()
      .optional(),
    event_summary: factorEventSummarySchema.nullable().optional(),
    values: z.array(factorValueRowSchema).default([]),
    periods: z.array(factorPeriodRowSchema).default([]),
    quantiles: z.array(factorQuantileRowSchema).default([]),
    relations: z.array(factorRelationRowSchema).default([]),
    combination: z.array(factorCombinationRowSchema).default([]),
    events: z.array(factorEventRowSchema).default([]),
  })
  .refine(
    (view) => {
      if (view.view !== 'events' || view.schema_version !== '3.0') return true
      const summary = view.event_summary
      if (!summary) return false
      if (summary.event_count === 0)
        return view.total_rows === 0 && !summary.timeline.length && !summary.path.length
      return (
        summary.path.length > 0 && summary.timeline.at(-1)?.cumulative_event_count === summary.event_count
      )
    },
    {
      get message() {
        return msg('common.incompleteEventPathsDatesOrSamples')
      },
      path: ['event_summary'],
    },
  )
export const diagnosticsSchema = z.array(z.record(z.string(), z.unknown()))

const diagnosticCapabilitySchema = z.object({
  status: z.enum(['generated', 'unavailable']),
  reason: z.string().nullable(),
})

const diagnosticBaseSchema = {
  schema_version: z.enum(['1.0', '1.1']),
  run_id: z.string().nullable(),
  capabilities: z.record(z.string(), diagnosticCapabilitySchema),
}

export const accountDiagnosticsSchema = z.object({
  ...diagnosticBaseSchema,
  view: z.literal('account'),
  cost_breakdown_unavailable_reason: z.string().nullable().optional(),
  canonical_capabilities: z.record(z.string(), z.boolean()).optional(),
  summary: z.record(z.string(), z.unknown()),
  realized_balance: z
    .array(z.object({ date: z.string(), return_pct: z.number(), drawdown_pct: z.number() }))
    .optional(),
  curve_basis: z.enum(['daily_equity', 'realized_balance', 'mt5_daily_equity']).optional(),
  observed_allocations: z
    .array(
      z.object({
        date: z.string(),
        at: z.string(),
        complete: z.boolean(),
        reason: z.string().nullable(),
        weights: z.array(z.object({ symbol: z.string(), weight: z.number() })),
        turnover_ratio_percent: z.number().nullable(),
      }),
    )
    .optional(),
  position_series: z
    .array(
      z.object({
        name: z.string(),
        points: z.array(z.object({ date: z.string(), value: z.number() })),
      }),
    )
    .default([]),
  positions: z
    .array(
      z.object({
        datetime: z.string(),
        vt_symbol: z.string(),
        actual_weight: z.number(),
        signed_lots: z.number(),
        observed_at: z.string(),
      }),
    )
    .optional(),
  points: z.array(
    z
      .object({
        date: z.string(),
        balance: z.number(),
        net_index: z.number(),
        gross_index: z.number().nullable(),
        net_drawdown_percent: z.number(),
        gross_drawdown_percent: z.number().nullable(),
        turnover_ratio_percent: z.number().nullable(),
      })
      .passthrough(),
  ),
  drawdown_events: z.array(
    z.object({
      start: z.string(),
      trough: z.string(),
      recovery_date: z.string().nullable(),
      depth_percent: z.number(),
      duration_days: z.number(),
    }),
  ),
  monthly_results: z.array(
    z.object({
      month: z.string(),
      gross_pnl: z.number().nullable(),
      transaction_cost: z.number().nullable(),
      net_pnl: z.number(),
      turnover: z.number().nullable(),
      trade_count: z.number().nullable(),
    }),
  ),
  evaluation_periods: z.record(z.string(), z.record(z.string(), z.unknown())),
})

export const tradePerformanceDiagnosticsSchema = z.object({
  ...diagnosticBaseSchema,
  view: z.literal('trade-performance'),
  summary: z.record(z.string(), z.unknown()).nullable(),
  distribution_status: diagnosticCapabilitySchema,
  net_r_distribution: z.array(z.object({ lower: z.number(), upper: z.number(), count: z.number().int() })),
  rolling_status: diagnosticCapabilitySchema,
  rolling_edge: z.array(
    z.object({
      exit_at: z.string(),
      outcome_id: z.string(),
      net_pnl: z.number(),
      net_r: z.number().nullable(),
      rolling_trade_count: z.number(),
      rolling_win_rate: z.number(),
      rolling_mean_net_r: z.number().nullable(),
      rolling_net_pnl: z.number(),
    }),
  ),
  exit_reasons: z.array(
    z.object({
      exit_reason: z.string(),
      trade_count: z.number().int(),
      net_pnl: z.number(),
      mean_net_r: z.number().nullable(),
      win_rate: z.number(),
    }),
  ),
  symbol_contributions: z.array(
    z.object({
      vt_symbol: z.string(),
      trade_count: z.number().int(),
      gross_pnl: z.number(),
      transaction_cost: z.number(),
      net_pnl: z.number(),
      mean_net_r: z.number().nullable(),
      win_rate: z.number(),
    }),
  ),
})

export const riskDiagnosticsSchema = z.object({
  ...diagnosticBaseSchema,
  view: z.literal('risk'),
  summary: z.record(z.string(), z.unknown()).nullable(),
  highest_risk_days: z.array(
    z
      .object({
        date: z.string(),
        gross_exposure_percent: z.number(),
        net_exposure_percent: z.number(),
        active_positions: z.number(),
        largest_position_percent: z.number(),
        turnover_ratio_percent: z.number(),
      })
      .passthrough(),
  ),
  sector_status: diagnosticCapabilitySchema,
  sector_risk: z.array(
    z
      .object({
        date: z.string().optional(),
        risk_sector: z.string().optional(),
        sector: z.string().optional(),
        industry: z.string().optional(),
        position_count: z.number().optional(),
        market_value_fraction: z.number().optional(),
        open_risk_fraction: z.number().optional(),
      })
      .passthrough(),
  ),
  execution_quality: diagnosticCapabilitySchema,
  liquidity_capacity: diagnosticCapabilitySchema,
})

export const tradeReviewDiagnosticsSchema = z.object({
  ...diagnosticBaseSchema,
  view: z.literal('trades'),
  summary: z.record(z.string(), z.unknown()).nullable(),
  items: z.array(
    z
      .object({
        side: z.enum(['long', 'short']).optional(),
        volume: z.number().optional(),
        initial_stop: z.number().optional(),
        outcome_id: z.string(),
        candidate_id: z.string().nullable(),
        vt_symbol: z.string(),
        entry_at: z.string(),
        exit_at: z.string(),
        exit_reason: z.string(),
        gross_pnl: z.number(),
        transaction_cost: z.number(),
        net_pnl: z.number(),
        gross_r: z.number().nullable(),
        net_r: z.number().nullable(),
        holding_hours: z.number(),
        entry_price: z.number().nullable(),
        exit_price: z.number().nullable(),
      })
      .passthrough(),
  ),
  total: z.number().int().nonnegative(),
  price_context: diagnosticCapabilitySchema,
})

export type ExecutionSummary = z.infer<typeof executionSummarySchema>
export type MetricSummary = z.infer<typeof metricSummarySchema>
export type ParameterVariant = z.infer<typeof parameterVariantSchema>
export type ExperimentSummary = z.infer<typeof experimentSummarySchema>
export type ExperimentDetail = z.infer<typeof experimentDetailSchema>
export type StrategySummary = z.infer<typeof strategySummarySchema>
export type StrategyDetail = z.infer<typeof strategyDetailSchema>
export type Overview = z.infer<typeof overviewSchema>
export type ResultComparison = z.infer<typeof comparisonSchema>
export type RunDetail = z.infer<typeof runDetailSchema>
export type BenchmarkOverlay = z.infer<typeof benchmarkOverlaySchema>
export type FactorSummary = z.infer<typeof factorSchema>
export type FactorDetail = z.infer<typeof factorDetailSchema>
export type FactorRunView = z.infer<typeof factorRunViewSchema>
export type AccountDiagnostics = z.infer<typeof accountDiagnosticsSchema>
export type TradePerformanceDiagnostics = z.infer<typeof tradePerformanceDiagnosticsSchema>
export type RiskDiagnostics = z.infer<typeof riskDiagnosticsSchema>
export type TradeReviewDiagnostics = z.infer<typeof tradeReviewDiagnosticsSchema>
