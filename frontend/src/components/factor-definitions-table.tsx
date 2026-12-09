/** 默认展开聚焦输出的冻结定义，以中文字段和原值精度展示参数、处理及标签。 */
import { CollapsibleSection } from '@/components/domain'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { formatNumber, humanLabel } from '@/lib/format'

const fieldLabels: Record<string, string> = {
  entry_lag: '入场延迟（期）',
  entry_price: '入场价',
  exit_price: '退出价',
  horizon: '持有窗口（期）',
  horizons: '持有窗口（期）',
  label_key: '标签',
  direction_multiplier: '方向乘数',
  max_age_seconds: '最长沿用时间（秒）',
  normalization: '标准化方法',
  winsorize_lower: '截尾下界',
  winsorize_upper: '截尾上界',
  maturity_rule: '标签成熟规则',
  price_adjustment: '复权方式',
  target: '预测目标',
  unit: '单位',
  schema_version: '定义版本',
  quantiles: '分组数',
  min_assets: '最少资产数',
  min_valid_periods: '最少有效期数',
  output_key: '组合输出',
  method: '组合方法',
  weights: '组件权重',
  require_all: '要求全部组件有效',
  ablation: '对照方式',
  lookback: '观察窗口（期）',
  window: '计算窗口（期）',
  skip_recent: '跳过最近期数',
}
const valueLabels: Record<string, string> = {
  next_open: '下一可交易期开盘价',
  next_close: '下一可交易期收盘价',
  open: '开盘价',
  close: '收盘价',
  rank: '横截面排名',
  raw: '原值',
  zscore: '标准分数',
  z_score: '标准分数',
  robust_zscore: '稳健标准分数',
  robust_z_score: '稳健标准分数',
  total_return: '总回报复权',
  latest_dependency_available_at: '依赖数据的最晚可用时刻',
  decimal_return: '小数收益率',
  forward_return: '未来收益',
  static_linear: '固定权重线性组合',
}

function FrozenValue({ value }: { value: unknown }) {
  if (value == null) return <>—</>
  if (typeof value === 'number')
    return (
      <span className="font-mono tabular-nums">
        {Number.isInteger(value) ? formatNumber(value, 0) : String(value)}
      </span>
    )
  if (typeof value === 'boolean') return <>{value ? '是' : '否'}</>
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
            ['公式', definition.formula],
            ['因子说明', definition.description],
            ['可用时间', definition.time_rule],
          ].map(([title, value]) => (
            <TableRow key={String(title)}>
              <TableCell className="w-32 align-top text-muted-foreground">
                {String(title)}
              </TableCell>
              <TableCell className="max-w-3xl whitespace-pre-wrap break-words">
                {value == null ? '未记录' : String(value)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {Object.keys(parameters).length > 0 && (
        <Table>
          <TableHeader>
            <TableRow>
              <TableHead>参数</TableHead>
              <TableHead>冻结值</TableHead>
              <TableHead>说明</TableHead>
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
                  {schema.properties?.[name]?.description ?? '未记录'}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
      {item.processing != null && (
        <div>
          <h4 className="mb-2 text-sm font-medium">预处理流水线</h4>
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
    <CollapsibleSection title={`冻结因子定义与参数（${outputCount} 项）`}>
      <div className="space-y-4">
        {Object.entries(definitions).map(([key, item]) => {
          const definition = (item.definition ?? {}) as Record<string, unknown>
          const title = `${String(definition.name ?? key)} · ${key}`
          return outputCount > 1 ? (
            <details
              key={key}
              open={key === focused}
              data-factor-definition={key}
              className="border-t pt-3"
            >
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
              组合定义 · {String(combination.output_key)}
            </summary>
            <div className="mt-3">
              <FrozenFields value={combination} />
            </div>
          </details>
        ))}
        <div>
          <h3 className="mb-2 text-sm font-medium">预测标签</h3>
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
