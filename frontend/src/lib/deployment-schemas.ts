import { msg } from '@/lib/i18n'
import { numberFormat, zonedTime } from '@/lib/format'
/** 部署身份、统一状态和目录摘要共用的读取合同。 */
import { z } from 'zod'
import type { components } from '@/lib/api-types.generated'

export type DeploymentStatus = components['schemas']['DeploymentStatus']
export type DeploymentSummary = components['schemas']['DeploymentDirectoryEntry']

/** 本机账户只读目录中的金额按原币十进制字符串传输。 */
const dollars = z.string().regex(/^-?\d+(\.\d+)?$/)
const count = z.int().nonnegative()
const instant = z.iso.datetime({ offset: true })
export const executionDirectory = z.object({
  unavailable: count,
  accounts: z.array(z.object({
    name: z.string().min(1),
    broker: z.enum(['alpaca', 'ibkr', 'paper_sim']),
    environment: z.enum(['paper', 'live']),
    release: z.string().regex(/^[a-f0-9]{64}$/),
    strategy: z.string().min(1),
    as_of: instant,
    snapshot_at: instant,
    revision: count,
    sequence: count,
    mode: z.enum(['ACTIVE', 'REDUCE_ONLY', 'HALTED']),
    paused: z.boolean(),
    all_stopped: z.boolean(),
    matched: z.boolean(),
    cash: dollars,
    equity: dollars,
    spent: dollars,
    reserved: dollars,
    remaining: dollars,
    fee_hold: dollars,
    pending: count,
    unknown: count,
    fills: count,
    unpriced_fees: count,
    unassigned_fees: count,
    holdings: z.array(z.object({
      owner: z.string(),
      symbol: z.string(),
      quantity: count,
      stop: dollars.nullable(),
      protected: count,
      revoked: z.boolean(),
      gap: count,
      since: instant.nullable(),
      deadline: instant.nullable(),
    })),
  })),
}) satisfies z.ZodType<components['schemas']['ExecutionDirectory']>

const readiness = z.object({
  phase: z.enum(['preparing', 'entry', 'outside', 'rest', 'closed', 'unscheduled', 'unknown']),
  checks: z.array(z.object({
    name: z.string(),
    state: z.enum(['missing', 'pending', 'failed', 'verified', 'unknown', 'mismatch', 'expired', 'blocked', 'stale']),
    at: z.string().nullish(),
    start: z.string().nullish(),
    advisory: z.boolean().optional(),
    first_at: z.string().nullish(),
    recovered_at: z.string().nullish(),
    valid_until: z.string().nullish(),
    deadline: z.string().nullish(),
    next_check: z.string().nullish(),
    evidence: z.string().nullish(),
    version: z.string().nullish(),
  })),
}).nullish()

/** 后端负责完整结构校验，浏览器只核验身份、版本和状态边界。 */
export const deploymentStatusSchema = z.custom<DeploymentStatus>(
  (value) =>
    !!value &&
    typeof value === 'object' &&
    'deployment_id' in value &&
    'revision' in value &&
    typeof value.revision === 'number' &&
    'data_revision' in value &&
    typeof value.data_revision === 'string' &&
    (!('readiness' in value) || readiness.safeParse(value.readiness).success) &&
    'health' in value &&
    !!value.health &&
    typeof value.health === 'object' &&
    'status' in value.health &&
    ['ok', 'degraded', 'stale', 'offline'].includes(String(value.health.status)),
  { error: () => msg('deployment.deploymentIdVersionOrHealthMissing') },
)

export const deploymentSummarySchema = z.custom<DeploymentSummary>(
  (value) =>
    !!value &&
    typeof value === 'object' &&
    'deployment_id' in value &&
    typeof value.deployment_id === 'string' &&
    'status' in value &&
    deploymentStatusSchema.safeParse(value.status).success,
  { error: () => msg('deployment.deploymentIdOrStatusMissing') },
)

/** 券商观察与共用报告的网络边界，缺失值保持明确。 */
import { benchmarkOverlaySchema, metricSummarySchema, riskDiagnosticsSchema } from '@/lib/schemas'

export const brokerPerformanceSchema = z
  .object({
    run_id: z.string(),
    view_id: z.string(),
    source_sequence: z.number(),
    as_of: z.string().nullable(),
    capital_basis: z.enum(['allocated', 'account_equity']).default('allocated'),
    performance_scope: z.string().optional(),
    positions_complete: z.boolean().optional(),
    deployment_id: z.string().nullish(),
    initial_equity: z.number().positive().nullish(),
    normalized_equity: z.number().nullish(),
    change_percent: z.number().optional(),
    return_verified: z.boolean().optional(),
    allocation_basis: z.enum(['cash_equity', 'notional_exposure']).optional(),
    initial_margin: z.number().nullish(),
    maintenance_margin: z.number().nullish(),
    available_funds: z.number().nullish(),
    currency: z.string(),
    allocated_capital: z.number().nullable(),
    equity: z.number().nullable(),
    cash: z.number().nullable(),
    position_count: z.number(),
    metrics: metricSummarySchema,
    source_count: z.number(),
    notes: z.array(z.string()),
    points: z.array(
      z.object({
        at: z.string(),
        equity: z.number().nullable(),
        return_percent: z.number().nullable(),
        drawdown_percent: z.number().nullable(),
      }),
    ),
    allocations: z.array(
      z.object({
        date: z.string(),
        at: z.string(),
        complete: z.boolean(),
        reason: z.string().nullable(),
        turnover_ratio_percent: z.number().nullable(),
        basis: z.enum(['cash_equity', 'notional_exposure']).optional(),
        weights: z.array(z.object({ symbol: z.string(), weight: z.number() })),
      }),
    ),
  })
  .refine(
    (result) =>
      result.capital_basis === 'account_equity'
        ? result.allocated_capital === null && result.return_verified !== undefined
        : result.allocated_capital !== null && result.allocated_capital > 0,
    {
      get message() {
        return msg('deployment.accountEquityOrStrategyCapitalBaseMissing')
      },
    },
  )

export const reportLineChartSchema = z.object({
  title: z.string(),
  unit: z.string(),
  baseline: z.number().nullable().optional(),
  decimals: z.number().optional(),
  description: z.string(),
  source_count: z.number(),
  points: z.array(z.object({ at: z.string(), value: z.number().nullable() })),
})

export const deploymentReportSchema = z.object({
  deployment_id: z.string().nullable().optional(),
  schema_version: z.literal('1.0'),
  report_id: z.string(),
  kind: z.string(),
  session_date: z.string(),
  as_of: z.string(),
  run_id: z.string().nullable(),
  account_key: z.string().nullable(),
  title: z.string(),
  summary: z.string(),
  completeness: z.enum(['complete', 'incomplete']),
  metrics: z.array(
    z.object({
      key: z.string().optional(),
      raw_value: z.number().nullish(),
      raw_unit: z.string().nullish(),
      missing_reason: z.string().nullish(),
      label: z.string(),
      value: z.union([z.string(), z.number(), z.null()]),
      unit: z.string().nullable().optional(),
    }),
  ),
  tables: z.array(
    z.object({
      title: z.string(),
      column_keys: z.array(z.string()).optional(),
      raw_rows: z.array(z.array(z.union([z.number(), z.string(), z.null()]))).optional(),
      columns: z.array(z.string()),
      rows: z.array(z.array(z.string())),
    }),
  ),
  line_charts: z.array(reportLineChartSchema).default([]),
  source_refs: z.array(z.record(z.string(), z.unknown())).default([]),
  chart_measure: z.enum(['equity_percent', 'market_value']).nullish(),
  chart_unit: z.string().nullish(),
  chart_missing_reason: z.string().nullish(),
  chart_title: z.string().default(() => msg('deployment.marketValueInASingleCurrency')),
  chart: z.array(z.object({ label: z.string(), value: z.number() })),
  source_sequence: z.number(),
  source_digest: z.string().nullable(),
  details_url: z.string().nullable(),
})
export const brokerPositionSchema = z.object({
  con_id: z.number().nullish(),
  sec_type: z.string().optional(),
  contract_month: z.string().nullish(),
  notional_exposure: z.number().nullish(),
  notional_exposure_base: z.number().nullish(),
  notional_weight_percent: z.number().nullish(),
  strategy_notional_exposure: z.number().nullish(),
  multiplier: z.union([z.number(), z.string()]).nullish(),
  quantity_unit: z.string().optional(),
  valuation_basis: z.string().optional(),
  symbol: z.string(),
  currency: z.string(),
  quantity: z.number(),
  strategy_quantity: z.number().nullish(),
  strategy_market_value: z.number().nullable().optional(),
  strategy_price: z.number().nullable().optional(),
  strategy_price_at: z.string().nullable().optional(),
  strategy_weight_percent: z.number().nullable().optional(),
  ownership: z.string(),
  average_cost: z.number().nullable(),
  price: z.number().nullable(),
  price_at: z.string().nullable(),
  market_value: z.number().nullable(),
  weight_percent: z.number().nullable(),
  unrealized_pnl: z.number().nullable(),
  valuation_reason: z.string().nullish(),
})
export const brokerCandidateSchema = z.object({
  symbol: z.string(),
  instrument_id: z.string(),
  rank: z.number(),
  selection_date: z.string(),
  session_date: z.string(),
  risk_sector: z.string(),
  observed: z.boolean(),
  price: z.number().nullable(),
  price_at: z.string().nullable(),
  previous_close: z.number().nullable(),
  previous_close_date: z.string().nullable(),
  change_percent: z.number().nullable(),
  price_reason: z.string().nullable(),
})
export const brokerEventSchema = z
  .object({
    source_sequence: z.number(),
    source_digest: z.string().optional(),
    event_id: z.string().optional(),
    recorded_at: z.string().optional(),
    kind: z.string().optional(),
    decision_at: z.string().optional(),
    symbol: z.string().optional(),
    reason: z.string().optional(),
    setup_type: z.string().optional(),
    candidate_id: z.string().optional(),
    causation_id: z.string().optional(),
  })
  .passthrough()
const brokerOrderSchema = z
  .object({
    intent_id: z.string(),
    instrument_id: z.string(),
    purpose: z.string(),
    side: z.string(),
    quantity: z.number(),
    submitted: z.boolean(),
    reason: z.string(),
    status: z.string().optional(),
  })
  .passthrough()
export const deploymentLifecycleSchema = z.enum(['active', 'paused', 'ended'])
export const deploymentHealthSchema = z.enum([
  'healthy',
  'waiting',
  'starting',
  'calculating',
  'closing',
  'degraded',
  'stale',
  'unknown',
  'stopped',
  'outside_session',
  'historical',
  'paused',
  'ended',
  'not_started',
])
export const deploymentPhaseSchema = z.enum([
  'statement_only',
  'unknown',
  'outside_session',
  'starting',
  'running',
  'reconciling',
  'recovering_connection',
  'runner_stopped',
  'session_completed',
  'experiment_period_completed',
  'stopped_by_user',
  'waiting_market_data',
  'failed',
])
export const deploymentRuntimeSchema = z.enum([
  'DISARMED',
  'RECOVERING',
  'READY',
  'ARMED',
  'DEGRADED',
  'unknown',
  'not_started',
])
export const notificationHealthSchema = z.enum(['healthy', 'degraded', 'unknown', 'inactive'])
export const notificationGateSchema = z.enum(['open', 'recovering', 'closed'])
export const deliveryStateSchema = z.enum([
  'pending',
  'sending',
  'unknown',
  'sent',
  'failed',
  'expired',
  'superseded_unknown',
])

const currentIssueSchema = z.object({
  source: z.string(),
  code: z.string(),
  message: z.string(),
  observed_at: z.string().nullable(),
  run_id: z.string().nullable(),
  release_id: z.string().nullable(),
  cause_id: z.string(),
})
const entryInputSchema = z
  .object({
    state: z.enum(['blocked', 'ready']),
    reason: z.string().nullable(),
    target_session: z.string(),
    source_session: z.string(),
    source_revision: z.string().optional(),
    revision_sequence: z.number().optional(),
    published_at: z.string().optional(),
    consumed_at: z.string().optional(),
    failure: z.object({ error_type: z.string(), message: z.string(), observed_at: z.string() }).optional(),
  })
  .passthrough()

const preopenSchema = z.object({
  phase: z.enum(['history', 'strategy', 'waiting', 'ready', 'stalled']),
  target_session: z.string(),
  regular_open: z.string(),
  history_covered_until: z.string().nullish(),
  history_completed_at: z.string().nullish(),
  strategy_prepared_at: z.string().nullish(),
})

export const brokerMarketSchema = z
  .object({
    session_date: z.string(),
    strong_breadth: z.number(),
    strong_count: z.number(),
    eligible_count: z.number(),
    allow_new_entries: z.boolean(),
    risk_multiplier: z.number(),
    definition: z.string(),
  })
  .passthrough()
const preparedInputSchema = z.object({
  market: brokerMarketSchema.nullable(),
  candidates: z.array(brokerCandidateSchema),
  input_revision_sequence: z.number().int().nonnegative(),
  input_digest: z.string().nullable(),
})

export const brokerViewSchema = z.object({
  observation_source: z.enum(['execution', 'statement', 'broker']).default('execution'),
  calendar: z.string().default('XNYS'),
  timezone: z.string().default('America/New_York'),
  session_date: z.string().nullish(),
  deployment_id: z.string().nullable().optional(),
  trading_name: z.string().nullable().optional(),
  lifecycle: deploymentLifecycleSchema.nullish(),
  instance: z
    .object({
      started_at: z.string(),
      end_exclusive: z.string().nullable(),
      baseline_at: z.string(),
      name: z.string(),
      timezone: z.string(),
      calendar: z.string().optional(),
    })
    .passthrough()
    .nullable()
    .optional(),
  source_watermarks: z
    .record(z.string(), z.object({ sequence: z.number(), digest: z.string().nullable() }))
    .optional(),
  schema_version: z.literal('1.0'),
  view_id: z.string(),
  run_id: z.string().nullable(),
  strategy_id: z.string().nullable(),
  environment: z.string(),
  account_key: z.string(),
  account_digest: z.string(),
  created_at: z.string(),
  generated_at: z.string(),
  as_of: z.string().nullable(),
  source_sequence: z.number(),
  source_digest: z.string().nullable(),
  health: z
    .object({
      status: deploymentHealthSchema,
      phase: deploymentPhaseSchema,
      runtime_state: deploymentRuntimeSchema,
      execute: z.boolean(),
      can_open: z.boolean(),
      blocked_reasons: z.array(z.string()).optional(),
      issues: z.array(currentIssueSchema).default([]),
      entry_input: entryInputSchema.nullish(),
      preopen: preopenSchema.nullish(),
      temporary_observation: z
        .object({
          symbol: z.string(),
          state: z.string(),
          fresh: z.boolean(),
          actual_data_type: z.number().optional(),
          price: z.number().nullable().optional(),
          market_as_of: z.string().nullable().optional(),
          account_as_of: z.string().nullable().optional(),
          message: z.string().optional(),
        })
        .optional(),
      services: z.record(
        z.string(),
        z.object({
          state: z.string(),
          healthy: z.boolean(),
          identity_matches: z.boolean(),
          age_seconds: z.number().nullable(),
          error_type: z.string().nullable(),
          message: z.string().nullable(),
        }),
      ),
      recorded_status: deploymentHealthSchema.optional(),
      handoff: z
        .object({
          state: z.enum(['waiting_for_run', 'starting_run', 'producer_failed']),
          active_run_id: z.string(),
          last_bound_run_id: z.string(),
        })
        .passthrough()
        .nullish(),
      observer: z
        .object({
          state: z.string(),
          age_seconds: z.number().nullable(),
          healthy: z.boolean(),
          service_healthy: z.boolean(),
          scope: z.enum(['current', 'historical', 'unassigned']),
          monitored_run_id: z.string().nullable(),
          fact_run_id: z.string().optional(),
          updated_at: z.string().nullable(),
          error_type: z.string().nullable(),
        })
        .optional(),
      runtime_updated_at: z.string().nullish(),
      last_market_minute: z.string().nullable(),
      last_strategy_minute: z.string().nullable(),
      incomplete_transactions: z.number().nullable(),
    })
    .passthrough(),
  account: z
    .object({
      equity: z.number().optional(),
      currency: z.string().optional(),
      available_funds: z.number().optional(),
      initial_margin: z.number().nullish(),
      maintenance_margin: z.number().nullish(),
      margin_source: z.string().nullish(),
      allocation_basis: z.enum(['cash_equity', 'notional_exposure']).optional(),
      as_of: z.string().nullable(),
      cash_by_currency: z.record(z.string(), z.number()),
      positions_complete: z.boolean(),
      cash_activity_estimates: z
        .array(
          z.object({
            digest: z.string(),
            amount: z.string(),
            currency: z.string(),
            classification: z.literal('dividend'),
            status: z.enum(['pending_broker_verification', 'verified_by_broker_statement']),
            authorization_sha256: z.string(),
            authorized_at: z.string(),
            stopped_run_id: z.string(),
            anchor_run_id: z.string(),
            settled_by_batch_digest: z.string().nullable(),
            verified_at: z.string().nullable(),
          }),
        )
        .default([]),
    })
    .passthrough(),
  strategy: z
    .object({
      equity: z.number().nullable(),
      cash: z.number().nullable(),
      allocated_capital: z.number().nullable(),
      currency: z.string(),
      position_count: z.number(),
      valuation_complete: z.boolean(),
      fee_pending_count: z.number(),
      market: brokerMarketSchema.nullable(),
      prepared: preparedInputSchema.nullish(),
    })
    .passthrough(),
  positions: z.array(brokerPositionSchema),
  candidates: z.array(brokerCandidateSchema),
  decisions: z.array(brokerEventSchema),
  orders: z.array(brokerOrderSchema),
  history_version: z.string().optional(),
  market_revision: z.number().int().positive().nullable().optional(),
  status_state: deploymentStatusSchema.optional(),
  extensions: z
    .array(
      z.object({
        key: z.string(),
        title: z.string(),
        fields: z.array(
          z.object({
            key: z.string().nullish(),
            status: z.string().nullish(),
            label: z.string(),
            value: z.unknown(),
          }),
        ),
      }),
    )
    .default([]),
  executions: z.array(z.record(z.string(), z.unknown())),
  report: deploymentReportSchema.nullable(),
})
export const brokerAccountsSchema = z.array(
  z.object({
    account_key: z.string(),
    environment: z.string(),
    account_digest: z.string(),
    run_id: z.string(),
    strategy_id: z.string().nullable(),
    status: z.string(),
    generated_at: z.string(),
    runs: z.array(z.object({ run_id: z.string(), created_at: z.string() })),
  }),
)
export const brokerHistorySchema = z.object({
  source_sequence: z.number(),
  total: z.number(),
  next_cursor: z.number().nullable(),
  rows: z.array(
    z
      .object({
        source_sequence: z.number(),
        at: z.string().optional(),
        account_equity: z.number().nullable().optional(),
        account_currency: z.string().optional(),
        strategy_equity: z.number().nullable().optional(),
        strategy_currency: z.string().optional(),
        price: z.number().optional(),
        instrument_id: z.string().optional(),
      })
      .passthrough(),
  ),
})
export const brokerDailySchema = z.object({
  source_sequence: z.number(),
  as_of: z.string(),
  baseline_day: z.string().nullable(),
  baseline_equity: z.number().nullable(),
  rows: z.array(
    z.object({
      day: z.string(),
      at: z.string(),
      source_kind: z.enum(['run_event', 'independent_snapshot']),
      source_run_id: z.string().nullable(),
      source_sequence: z.number(),
      account_equity: z.number().nullable(),
      account_currency: z.string().nullable(),
      account_change_percent: z.number().nullable(),
      positions_complete: z.boolean(),
      strategy_equity: z.number().nullable(),
      strategy_currency: z.string(),
      allocated_capital: z.number().nullable(),
      return_percent: z.number().nullable(),
      valuation_complete: z.boolean(),
      positions: z.array(brokerPositionSchema).optional(),
    }),
  ),
})
export const brokerEventsSchema = z.object({
  source_sequence: z.number(),
  as_of: z.string().optional(),
  total: z.number(),
  next_cursor: z.number().nullable(),
  rows: z.array(brokerEventSchema),
  execution: z
    .object({
      orders: z.array(brokerOrderSchema),
      executions: z.array(z.record(z.string(), z.unknown())),
      fee_pending_count: z.number(),
    })
    .optional(),
})
export const deliverySchema = z.object({
  delivery_id: z.string(),
  event_id: z.string(),
  report_id: z.string(),
  title: z.string(),
  summary: z.string(),
  category: z.enum(['health_alert', 'order', 'periodic_report', 'market_watch', 'custom']),
  severity: z.enum(['info', 'warning', 'error']),
  legacy: z.boolean(),
  outcome: z.string().optional(),
  state: deliveryStateSchema,
  attempt_count: z.number(),
  updated_at: z.string(),
  error_type: z.string().nullable(),
  last_error: z.record(z.string(), z.unknown()).nullable(),
  external_message_id: z.string().nullable(),
  ack_by: z.string().nullable(),
  ack_at: z.string().nullable(),
})
export type NotificationDelivery = z.infer<typeof deliverySchema>
export type BrokerView = z.infer<typeof brokerViewSchema>
export type BrokerPosition = z.infer<typeof brokerPositionSchema>
export type BrokerDailyPoint = z.infer<typeof brokerDailySchema>['rows'][number]
export type BrokerCandidate = z.infer<typeof brokerCandidateSchema>
export type BrokerEvent = z.infer<typeof brokerEventSchema>
export type DeploymentReport = z.infer<typeof deploymentReportSchema>

export const deploymentInstancesSchema = z.array(
  z.object({
    deployment_id: z.string(),
    name: z.string(),
    strategy_id: z.string().nullable(),
    environment: z.string(),
    account_digest: z.string(),
    started_at: z.string(),
    end_exclusive: z.string().nullable(),
    lifecycle: deploymentLifecycleSchema,
    published: z.boolean(),
  }),
)
export const deploymentPerformanceSchema = z.object({
  data_revision: z.string(),
  selected_basis: z.literal('actual'),
  chart: z.object({
    account: z.array(z.object({ date: z.string(), value: z.number().nullable() })),
    account_drawdowns: z.array(z.object({ date: z.string(), value: z.number().nullable() })),
    benchmarks: z.array(benchmarkOverlaySchema),
    aligned: z.boolean(),
    start: z.string().nullable(),
    end: z.string().nullable(),
    return_percentage: z.boolean(),
    return_label: z.string(),
    drawdown_label: z.string(),
  }),
  display_basis: z.literal('actual'),
  calendar: z.string().optional(),
  timezone: z.string().optional(),
  session_date: z.string().optional(),
  period_start_session: z.string().optional(),
  allocation_basis: z.enum(['cash_equity', 'notional_exposure']).optional(),
  initial_margin: z.number().nullish(),
  maintenance_margin: z.number().nullish(),
  available_funds: z.number().nullish(),
  margin_source: z.string().nullish(),
  deployment_id: z.string(),
  revision: z.number(),
  as_of: z.string(),
  period_start: z.string(),
  currency: z.string(),
  initial_equity: z.number(),
  baseline_at: z.string(),
  equity: z.number(),
  cash_by_currency: z.record(z.string(), z.number()),
  position_count: z.number(),
  change_percent: z.number().nullable(),
  pnl: z.number().nullable(),
  return_verified: z.boolean(),
  return_status: z.enum(['verified', 'partial', 'unavailable']),
  return_as_of: z.string().nullable(),
  pnl_as_of: z.string().nullable().optional(),
  return_session_date: z.string().nullable(),
  return_reason: z.string(),
  net_external_flow: z.number().nullable(),
  metric_basis: z.literal('time_weighted_return'),
  statistics_as_of: z.string().nullable().optional(),
  statistics_count: z.number().optional(),
  statistics_reason: z.string().nullable().optional(),
  benchmark_as_of: z.string().nullable().optional(),
  cash_flow_verification: z
    .object({
      verified: z.boolean(),
      source: z.string(),
      reason: z.string(),
      official_through: z.string().nullable().optional(),
      verified_through: z.string().nullable().optional(),
    })
    .optional(),
  execution_evidence: z
    .object({
      basis: z.string(),
      observed_execution_count: z.number(),
      official_execution_count: z.number(),
      fee_confirmed_count: z.number(),
      boundary_excluded_count: z.number(),
      cost_basis: z.string(),
    })
    .optional(),
  source_count: z.number(),
  missing_sessions: z.array(z.string()),
  observed_execution_count: z.number(),
  metrics: metricSummarySchema,
  notes: z.array(z.string()),
  normalized_equity: z.number().nullable(),
  current_drawdown_percent: z.number().nullable(),
  observed_max_drawdown_percent: z.number().nullable(),
  daily_points: z.array(
    brokerPerformanceSchema.shape.points.element.extend({
      date: z.string(),
      pnl: z.number().nullable(),
    }),
  ),
  estimated: z.null().optional(),
})

export const deploymentSnapshotSchema = z.object({
  positions_complete: z.boolean().nullable(),
  revision: z.number(),
  at: z.string(),
  positions: z.array(brokerPositionSchema),
})

export const deploymentAllocationsSchema = z.object({
  deployment_id: z.string(),
  revision: z.number(),
  rows: brokerPerformanceSchema.shape.allocations,
})
export const deploymentRiskDiagnosticsSchema = riskDiagnosticsSchema.extend({
  highest_risk_days: z.array(
    riskDiagnosticsSchema.shape.highest_risk_days.element.extend({
      turnover_ratio_percent: z.number().nullable(),
    }),
  ),
})

export const strategyColor = '#2563eb'
export const benchmarkColors: Record<string, string> = {
  sp500: '#64748b',
  nasdaq100: '#8b5cf6',
  bitcoin: '#f59e0b',
  csi300: '#0f9f75',
  hang_seng_tech: '#ec4899',
}

/** 服务端交易日包含跨夜归属；旧股票投影按其冻结时区读取。 */
export function viewSessionDay(view: BrokerView): string {
  if (view.session_date) return view.session_date
  if (view.calendar !== 'XNYS') throw new Error(msg('deployment.serverTradingDayMissingForThisMarket'))
  return zonedTime(
    view.account.as_of ?? view.as_of ?? view.created_at,
    view.instance?.timezone ?? view.timezone,
  ).slice(0, 10)
}

/** 期货以名义敞口展示，股票保留券商市值。 */
export function positionAmount(row: BrokerPosition, own = false): number | null | undefined {
  return row.sec_type === 'FUT'
    ? own
      ? row.strategy_notional_exposure
      : row.notional_exposure
    : own
      ? row.strategy_market_value
      : row.market_value
}

/** 数量单位与具体品种绑定，股票旧投影继续使用股。 */
export function positionQuantity(row: BrokerPosition, own = false): string {
  const value = own ? row.strategy_quantity : row.quantity
  return value == null
    ? msg('deployment.unconfirmed')
    : `${numberFormat({ maximumFractionDigits: row.sec_type === 'FUT' ? 0 : 6 }).format(value)} ${row.sec_type === 'FUT' ? msg('deployment.lots') : msg('deployment.shares')}`
}
/** 发布权限与后端 ExecutionPolicy 保持同一字段和时间类型。 */
export const deploymentReleaseSchema = z.object({
  release_id: z.string(),
  workspace_commit: z.string().nullable().optional(),
  plugin_snapshot: z.string().nullable().optional(),
  source_experiment_id: z.string().nullable(),
  execution_policy: z.object({
    allow_order_submission: z.boolean(),
    require_human_arm: z.boolean(),
    authorization_expires_at: z.iso.datetime({ offset: true }).nullable().optional(),
  }),
  deployment_hook: z.string().nullable(),
  created_at: z.string(),
  sha256: z.string(),
})
