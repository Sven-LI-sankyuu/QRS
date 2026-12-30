import { msg, useLocale } from '@/lib/i18n'
/** 以一行选择器切换冻结切片，单选项使用静态标签。 */
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { ChartChoice } from '@/components/chart-choice'
import { predictionOptions, stageLabels, segmentLabels, type FactorSelection } from '@/lib/factor-report'

type Option = { value: string; label: string }

export function FactorSelect({
  title,
  value,
  options,
  onChange,
}: {
  title: string
  value: string
  options: Option[]
  onChange: (value: string) => void
}) {
  useLocale()
  if (options.length < 2) {
    return (
      <div className="flex items-center gap-2 text-xs">
        <span className="text-muted-foreground">{title}</span>
        <span>{options[0]?.label ?? msg('factor.undeclared')}</span>
      </div>
    )
  }
  return (
    <label className="flex items-center gap-2 text-xs">
      <span className="shrink-0 text-muted-foreground">{title}</span>
      <Select
        value={value}
        onValueChange={(next) => {
          if (next != null) onChange(String(next))
        }}
      >
        <SelectTrigger className="h-7 w-auto min-w-28 max-w-56 text-xs" aria-label={title}>
          <SelectValue>{options.find((item) => item.value === value)?.label}</SelectValue>
        </SelectTrigger>
        <SelectContent>
          {options.map((item) => (
            <SelectItem key={item.value} value={item.value}>
              {item.label}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
    </label>
  )
}

function orderedOptions(values: string[], names: Record<string, string>) {
  const known = Object.keys(names).filter((key) => values.includes(key))
  return [...known, ...values.filter((key) => !(key in names))].map((value) => ({
    value,
    label: names[value] ?? value,
  }))
}

function SliceChoices({
  title,
  value,
  options,
  onChange,
}: {
  title: string
  value: string
  options: Option[]
  onChange: (value: string) => void
}) {
  if (options.length < 2 || options.length > 5)
    return <FactorSelect {...{ title, value, options, onChange }} />
  return (
    <div role="group" aria-label={title} className="flex flex-wrap items-center gap-0.5 text-xs">
      <span className="mr-1 text-muted-foreground">{title}</span>
      {options.map((item) => (
        <ChartChoice key={item.value} selected={item.value === value} onClick={() => onChange(item.value)}>
          {item.label}
        </ChartChoice>
      ))}
    </div>
  )
}

export function FactorContextBar({
  selection,
  outputs,
  stages,
  labels,
  segments,
  variants,
  variant,
  onVariantChange,
  onChange,
}: {
  selection: FactorSelection
  outputs: Option[]
  stages: string[]
  labels: string[]
  segments: string[]
  variants?: Option[]
  variant?: string
  onVariantChange?: (value: string) => void
  onChange: (patch: Partial<FactorSelection>) => void
}) {
  useLocale()
  return (
    <div
      className="flex flex-wrap items-center gap-x-4 gap-y-1.5 border-y py-1.5"
      aria-label={msg('factor.analysisPeriod')}
    >
      {variants && variants.length > 1 && onVariantChange && (
        <FactorSelect
          title={msg('factor.configuration')}
          value={variant ?? ''}
          options={variants}
          onChange={onVariantChange}
        />
      )}
      <FactorSelect
        title={msg('factor.focusFactor')}
        value={selection.output_key}
        options={outputs}
        onChange={(output_key) => onChange({ output_key })}
      />
      {labels.length > 0 && (
        <SliceChoices
          title={msg('factor.forecastHorizon')}
          value={selection.label_key ?? ''}
          options={predictionOptions(labels)}
          onChange={(label_key) => onChange({ label_key })}
        />
      )}
      <SliceChoices
        title={msg('factor.sampleSegment')}
        value={selection.segment}
        options={orderedOptions(segments, segmentLabels)}
        onChange={(segment) => onChange({ segment })}
      />
      <SliceChoices
        title={msg('factor.stage')}
        value={selection.stage}
        options={orderedOptions(stages, stageLabels)}
        onChange={(stage) => onChange({ stage })}
      />
    </div>
  )
}
