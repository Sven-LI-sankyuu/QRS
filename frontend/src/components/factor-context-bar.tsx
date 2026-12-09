/** 以一行选择器切换冻结切片，单选项使用静态标签。 */
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { stageLabels, segmentLabels, type FactorSelection } from '@/lib/factor-report'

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
  if (options.length < 2) {
    return (
      <div className="flex items-center gap-2 text-xs">
        <span className="text-muted-foreground">{title}</span>
        <span>{options[0]?.label ?? '未声明'}</span>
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
        <SelectTrigger className="h-7 w-auto min-w-28 max-w-64 text-xs" aria-label={title}>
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
  return (
    <div
      className="flex flex-wrap items-center gap-x-5 gap-y-2 border-y py-2"
      aria-label="分析切片"
    >
      {variants && variants.length > 1 && onVariantChange && (
        <FactorSelect
          title="方案"
          value={variant ?? ''}
          options={variants}
          onChange={onVariantChange}
        />
      )}
      <FactorSelect
        title="聚焦因子"
        value={selection.output_key}
        options={outputs}
        onChange={(output_key) => onChange({ output_key })}
      />
      <FactorSelect
        title="预测标签"
        value={selection.label_key ?? ''}
        options={labels.map((value) => ({ value, label: value }))}
        onChange={(label_key) => onChange({ label_key })}
      />
      <FactorSelect
        title="样本段"
        value={selection.segment}
        options={segments.map((value) => ({ value, label: segmentLabels[value] ?? value }))}
        onChange={(segment) => onChange({ segment })}
      />
      <FactorSelect
        title="处理阶段"
        value={selection.stage}
        options={stages.map((value) => ({ value, label: stageLabels[value] ?? value }))}
        onChange={(stage) => onChange({ stage })}
      />
    </div>
  )
}
