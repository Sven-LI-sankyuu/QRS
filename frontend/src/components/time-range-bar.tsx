import { msg, useLocale } from '@/lib/i18n'
/** 共享时间窗口控制条；预设和自定义只提交纯窗口状态，缩放不改动统计期间。 */
import { useState } from 'react'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import {
  customChartWindow,
  rangePresets,
  type ChartWindow,
  type RangeContext,
  type RangeMode,
  type TimeResolution,
} from '@/lib/chart-window'

export type ChartScaleMode = 'linear' | 'logarithmic'

/** 统一坐标切换，仅改变价格轴；原始数据及统计结果保持同一份。 */
export function ScaleModeControl({
  value,
  onChange,
}: {
  value: ChartScaleMode
  onChange: (value: ChartScaleMode) => void
}) {
  useLocale()
  return (
    <div className="flex shrink-0 items-center gap-0.5" role="group" aria-label={msg('common.priceScale')}>
      {(['linear', 'logarithmic'] as const).map((mode) => (
        <Button
          key={mode}
          size="sm"
          variant="ghost"
          className={`h-7 px-2 text-xs ${value === mode ? 'bg-accent' : 'text-muted-foreground'}`}
          aria-pressed={value === mode}
          onClick={() => onChange(mode)}
        >
          {mode === 'linear' ? msg('common.linear') : msg('common.logarithmic')}
        </Button>
      ))}
    </div>
  )
}

export function TimeRangeBar({
  bounds,
  window,
  context,
  mode,
  resolution,
  onChange,
  scaleMode,
  onScaleModeChange,
  zoomed = false,
  onResetView,
}: {
  bounds: { startSec: number; endSec: number } | null
  window: ChartWindow | null
  context: RangeContext
  mode: RangeMode
  resolution: TimeResolution
  onChange: (value: ChartWindow) => void
  scaleMode?: ChartScaleMode
  onScaleModeChange?: (value: ChartScaleMode) => void
  zoomed?: boolean
  onResetView?: () => void
}) {
  useLocale()
  const [open, setOpen] = useState(false)
  const [start, setStart] = useState('')
  const [end, setEnd] = useState('')
  const [error, setError] = useState<string | null>(null)
  const daily = resolution === 'day'
  const format = (value: number) => new Date(value * 1000).toISOString().slice(0, daily ? 10 : 19)
  const options = bounds ? rangePresets(bounds, context, mode, resolution) : []
  return (
    <div className="flex min-h-9 min-w-0 flex-wrap items-center gap-2" data-testid="time-range-bar">
      <div className="flex min-w-0 flex-1 flex-wrap items-center gap-0.5">
        {options.map((item) => (
          <Button
            key={item.id}
            size="sm"
            variant="ghost"
            className={`h-7 shrink-0 px-2 text-xs ${window?.preset === item.id ? 'bg-accent' : 'text-muted-foreground'}`}
            disabled={item.disabled}
            aria-pressed={window?.preset === item.id}
            onClick={() =>
              onChange({
                preset: item.id,
                startSec: item.startSec,
                endSec: item.endSec,
                resolution,
              })
            }
          >
            {item.label}
          </Button>
        ))}
        <Popover
          open={open}
          onOpenChange={(value) => {
            if (value && bounds) {
              setStart(format(Math.max(window?.startSec ?? bounds.startSec, bounds.startSec)))
              setEnd(format(Math.min(window?.endSec ?? bounds.endSec, bounds.endSec)))
              setError(null)
            }
            setOpen(value)
          }}
        >
          <PopoverTrigger
            render={
              <Button
                size="sm"
                variant="ghost"
                disabled={!bounds}
                className={`h-7 shrink-0 px-2 text-xs ${window?.preset === 'custom' ? 'bg-accent' : 'text-muted-foreground'}`}
                aria-pressed={window?.preset === 'custom'}
              />
            }
          >
            {msg('common.custom')}
          </PopoverTrigger>
          <PopoverContent align="start" className="w-80">
            <form
              className="space-y-3"
              onSubmit={(event) => {
                event.preventDefault()
                if (!bounds) return
                try {
                  onChange(customChartWindow(start, end, resolution, bounds))
                  setOpen(false)
                } catch (failure) {
                  setError(failure instanceof Error ? failure.message : String(failure))
                }
              }}
            >
              <div className="space-y-1.5">
                <Label htmlFor="chart-window-start">
                  {daily ? msg('common.startDate') : msg('common.startTimeUtc')}
                </Label>
                <Input
                  id="chart-window-start"
                  type={daily ? 'date' : 'datetime-local'}
                  step={daily ? undefined : 1}
                  required
                  value={start}
                  min={bounds ? format(bounds.startSec) : undefined}
                  max={bounds ? format(bounds.endSec) : undefined}
                  onChange={(event) => setStart(event.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="chart-window-end">
                  {daily ? msg('common.endDate') : msg('common.endTimeUtc')}
                </Label>
                <Input
                  id="chart-window-end"
                  type={daily ? 'date' : 'datetime-local'}
                  step={daily ? undefined : 1}
                  required
                  value={end}
                  min={bounds ? format(bounds.startSec) : undefined}
                  max={bounds ? format(bounds.endSec) : undefined}
                  onChange={(event) => setEnd(event.target.value)}
                />
              </div>
              {error && (
                <p role="alert" className="text-sm text-destructive">
                  {error}
                </p>
              )}
              <div className="flex justify-end">
                <Button size="sm" type="submit">
                  {msg('common.applyRange')}
                </Button>
              </div>
            </form>
          </PopoverContent>
        </Popover>
      </div>
      {zoomed && onResetView && (
        <Button className="h-7 shrink-0 px-2 text-xs" size="sm" variant="ghost" onClick={onResetView}>
          {msg('common.resetZoom')}
        </Button>
      )}
      {scaleMode && onScaleModeChange && <ScaleModeControl value={scaleMode} onChange={onScaleModeChange} />}
    </div>
  )
}
