import { msg, useLocale } from '@/lib/i18n'
/** 默认展开聚焦输出的冻结定义，以中文字段和原值精度展示参数、处理及标签。 */
import { CollapsibleSection } from '@/components/domain'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { formatNumber, humanLabel } from '@/lib/format'

const fieldLabels: Record<string, string> = {
  get entry_lag() {
    return msg('factor.entryDelayPeriods')
  },
  get entry_price() {
    return msg('factor.entryPrice')
  },
  get exit_price() {
    return msg('factor.exitPrice')
  },
  get horizon() {
    return msg('factor.holdingWindowPeriods')
  },
  get horizons() {
    return msg('factor.holdingWindowPeriods')
  },
  get label_key() {
    return msg('common.label')
  },
  get direction_multiplier() {
    return msg('factor.directionMultiplier')
  },
  get max_age_seconds() {
    return msg('factor.maximumCarryForwardSeconds')
  },
  get normalization() {
    return msg('factor.standardization')
  },
  get winsorize_lower() {
    return msg('factor.lowerClippingBound')
  },
  get winsorize_upper() {
    return msg('factor.upperClippingBound')
  },
  get maturity_rule() {
    return msg('factor.labelMaturityRule')
  },
  get price_adjustment() {
    return msg('factor.adjustment')
  },
  get target() {
    return msg('factor.predictionTarget')
  },
  get unit() {
    return msg('factor.unit')
  },
  get schema_version() {
    return msg('factor.definitionVersion')
  },
  get quantiles() {
    return msg('factor.groups')
  },
  get min_assets() {
    return msg('factor.minimumAssets')
  },
  get min_valid_periods() {
    return msg('factor.minimumValidPeriods')
  },
  get output_key() {
    return msg('factor.compositeOutput')
  },
  get method() {
    return msg('factor.combinationMethod')
  },
  get weights() {
    return msg('factor.componentWeights')
  },
  get require_all() {
    return msg('factor.requireAllComponentsValid')
  },
  get ablation() {
    return msg('factor.comparisonMethod')
  },
  get lookback() {
    return msg('factor.observationWindowPeriods')
  },
  get window() {
    return msg('factor.calculationWindowPeriods')
  },
  get skip_recent() {
    return msg('factor.recentPeriodsSkipped')
  },
}
const valueLabels: Record<string, string> = {
  get next_open() {
    return msg('factor.nextTradableOpen')
  },
  get next_close() {
    return msg('factor.nextTradableClose')
  },
  get open() {
    return msg('factor.openPrice')
  },
  get close() {
    return msg('factor.closePrice')
  },
  get rank() {
    return msg('factor.crossSectionalRank')
  },
  get raw() {
    return msg('common.rawValue')
  },
  get zscore() {
    return msg('factor.zScore')
  },
  get z_score() {
    return msg('factor.zScore')
  },
  get robust_zscore() {
    return msg('factor.robustZScore')
  },
  get robust_z_score() {
    return msg('factor.robustZScore')
  },
  get total_return() {
    return msg('common.totalReturnAdjusted')
  },
  get latest_dependency_available_at() {
    return msg('factor.latestAvailabilityOfRequiredData')
  },
  get decimal_return() {
    return msg('factor.decimalReturn')
  },
  get forward_return() {
    return msg('factor.forwardReturn')
  },
  get static_linear() {
    return msg('factor.fixedWeightLinearCombination')
  },
}

function FrozenValue({ value }: { value: unknown }) {
  useLocale()
  if (value == null) return <>—</>
  if (typeof value === 'number')
    return (
      <span className="font-mono tabular-nums">
        {Number.isInteger(value) ? formatNumber(value, 0) : String(value)}
      </span>
    )
  if (typeof value === 'boolean') return <>{value ? msg('common.yes') : msg('common.no')}</>
  if (Array.isArray(value))
    return (
      <div className="flex flex-wrap gap-2">
        {value.map((item, index) => (
          <FrozenValue key={index} value={item} />
        ))}
      </div>
    )
  if (typeof value === 'object') return <FrozenFields value={value as Record<string, unknown>} />
  return <>{valueLabels[String(value)] ?? humanLabel(String(value))}</>
}

function FrozenFields({ value }: { value: Record<string, unknown> }) {
  return (
    <Table>
      <TableBody>
        {Object.entries(value).map(([key, item]) => (
          <TableRow key={key}>
            <TableCell className="w-44 align-top whitespace-normal text-muted-foreground">
              {fieldLabels[key] ?? humanLabel(key)}
            </TableCell>
            <TableCell className="max-w-2xl whitespace-normal">
              <FrozenValue value={item} />
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

function FactorDefinition({ item }: { item: Record<string, unknown> }) {
  useLocale()
  const definition = (item.definition ?? {}) as Record<string, unknown>
  const parameters = (item.parameters ?? {}) as Record<string, unknown>
  const schema = (item.parameter_schema ?? {}) as {
    properties?: Record<string, { description?: string }>
  }
  return (
    <div className="min-w-0 space-y-3">
      <Table>
        <TableBody>
          {[
            [msg('factor.formula'), definition.formula],
            [msg('factor.factorDescription'), definition.description],
            [msg('common.availability'), definition.time_rule],
          ].map(([title, value]) => (
            <TableRow key={String(title)}>
              <TableCell className="w-32 align-top text-muted-foreground">{String(title)}</TableCell>
              <TableCell className="max-w-3xl whitespace-pre-wrap break-words">
                {value == null ? msg('common.notRecorded') : String(value)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {Object.keys(parameters).length > 0 && (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>{msg('common.parameter')}</TableHead>
              <TableHead>{msg('factor.frozenValue')}</TableHead>
              <TableHead>{msg('common.description')}</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {Object.entries(parameters).map(([name, value]) => (
              <TableRow key={name}>
                <TableCell>{fieldLabels[name] ?? humanLabel(name)}</TableCell>
                <TableCell>
                  <FrozenValue value={value} />
                </TableCell>
                <TableCell className="max-w-xl whitespace-normal">
                  {schema.properties?.[name]?.description ?? msg('common.notRecorded')}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {item.processing != null && (
        <div>
          <h4 className="mb-2 text-sm font-medium">{msg('factor.preprocessingPipeline')}</h4>
          <FrozenFields value={item.processing as Record<string, unknown>} />
        </div>
      )}
    </div>
  )
}

export function FactorDefinitionsTable({
  summary,
  activeOutput,
}: {
  summary: Record<string, unknown>
  activeOutput?: string
}) {
  useLocale()
  const definitions = (summary.definitions ?? {}) as Record<string, Record<string, unknown>>
  const evaluation = (summary.evaluation ?? {}) as Record<string, unknown>
  const labels = (evaluation.labels ?? []) as Array<Record<string, unknown>>
  const specification = (summary.output_specification ?? {}) as Record<string, unknown>
  const combinations = (specification.combinations ?? []) as Array<Record<string, unknown>>
  const outputCount = Array.isArray(summary.output_keys)
    ? summary.output_keys.length
    : Object.keys(definitions).length + combinations.length
  const focused = activeOutput ?? Object.keys(definitions)[0]
  return (
    <CollapsibleSection title={msg('factor.frozenFactorDefinitionsAndParameters', { v0: outputCount })}>
      <div className="space-y-4">
        {Object.entries(definitions).map(([key, item]) => {
          if (combinations.some((node) => node.output_key === key)) return null
          const definition = (item.definition ?? {}) as Record<string, unknown>
          const title = `${String(definition.name ?? key)} · ${key}`
          return outputCount > 1 ? (
            <details key={key} open={key === focused} data-factor-definition={key} className="border-t pt-3">
              <summary className="cursor-pointer text-sm font-medium">{title}</summary>
              <div className="mt-3">
                <FactorDefinition item={item} />
              </div>
            </details>
          ) : (
            <div key={key} className="space-y-3" data-factor-definition={key}>
              <h3 className="text-sm font-medium">{title}</h3>
              <FactorDefinition item={item} />
            </div>
          )
        })}
        {combinations.map((combination, index) => (
          <details
            key={index}
            open={combination.output_key === focused}
            data-factor-definition={String(combination.output_key)}
            className="border-t pt-3"
          >
            <summary className="cursor-pointer text-sm font-medium">
              {msg('factor.compositeDefinition', { v0: String(combination.output_key) })}
            </summary>
            <div className="mt-3">
              <FrozenFields value={combination} />
            </div>
          </details>
        ))}
        <div>
          <h3 className="mb-2 text-sm font-medium">{msg('factor.predictionLabel')}</h3>
          {labels.length ? (
            labels.map((label, index) => <FrozenFields key={index} value={label} />)
          ) : (
            <FrozenFields value={evaluation} />
          )}
        </div>
      </div>
    </CollapsibleSection>
  )
}
