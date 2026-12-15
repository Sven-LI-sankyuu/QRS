/** 本机命名布局。保存、切换与覆盖冲突均由用户显式操作。 */
import { useState } from 'react'
import { Check, ChevronDown, LayoutDashboard, Save, Trash2 } from 'lucide-react'
import { msg } from '@/lib/i18n'
import { uid, type useLayouts } from '@/lib/watch-layouts'
import { ChartChoice } from '../chart-choice'
import { Popover, PopoverContent, PopoverTrigger } from '../ui/popover'
import { Input } from '../ui/input'

export function LayoutMenu({ desk }: { desk: ReturnType<typeof useLayouts> }) {
  const { layout, dirty, busy } = desk
  const [mode, setMode] = useState<'new' | 'copy' | 'edit' | null>(null)
  const [open, setOpen] = useState(false)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [id, setId] = useState('')
  function form(action: typeof mode) {
    setMode(action)
    setName(action === 'new' ? '' : layout.name)
    setDescription(action === 'new' ? '' : layout.description)
    setId(action === 'edit' ? layout.layout_id : '')
  }
  const save = () => (layout.layout_id ? desk.save(layout.layout_id, layout.name) : form('copy'))
  return (
    <Popover
      open={open}
      onOpenChange={(next) => {
        setOpen(next)
        setMode(null)
      }}
    >
      <PopoverTrigger
        render={
          <ChartChoice title={msg('terminal.layouts')} className={desk.error ? 'text-destructive' : ''} />
        }
      >
        <LayoutDashboard />
        <span className="hidden max-w-24 truncate xl:inline">{layout.name || msg('terminal.layouts')}</span>
        {dirty ? '•' : null}
        <ChevronDown />
      </PopoverTrigger>
      <PopoverContent align="end" className="grid w-[min(19rem,90vw)] gap-2 p-2 text-xs">
        {mode ? (
          <form
            className="grid gap-2"
            onSubmit={async (e) => {
              e.preventDefault()
              const key = id.trim() || (/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(name) ? name : uid())
              await desk.save(key, name.trim(), mode === 'new', description)
              setMode(null)
            }}
          >
            <Input
              required
              maxLength={80}
              placeholder={msg('terminal.layoutName')}
              value={name}
              onChange={(e) => setName(e.target.value)}
            />
            <Input
              disabled={mode === 'edit'}
              maxLength={64}
              placeholder={msg('terminal.layoutId')}
              value={id}
              onChange={(e) => setId(e.target.value)}
            />
            <Input
              maxLength={500}
              placeholder={msg('terminal.description')}
              value={description}
              onChange={(e) => setDescription(e.target.value)}
            />
            <div className="flex justify-end">
              <ChartChoice onClick={() => setMode(null)}>{msg('terminal.cancel')}</ChartChoice>
              <ChartChoice
                type="submit"
                disabled={
                  !name.trim() ||
                  busy ||
                  (!!id && !/^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$/.test(id)) ||
                  (mode !== 'edit' && !!layout.layout_id && layout.layout_id === (id || name))
                }
              >
                <Save />
                {msg('terminal.save')}
              </ChartChoice>
            </div>
          </form>
        ) : (
          <>
            <div className="max-h-56 overflow-y-auto">
              <ChartChoice
                className="w-full justify-start"
                disabled={busy}
                onClick={() => desk.switchTo(null)}
              >
                {desk.pinned ? msg('terminal.follow') : msg('terminal.defaultLayout')}
              </ChartChoice>
              {desk.list.map((item) => (
                <ChartChoice
                  className="w-full justify-start"
                  key={item.layout_id}
                  disabled={!item.version || busy}
                  selected={item.layout_id === layout.layout_id}
                  title={item.layout_id}
                  onClick={async () => {
                    await desk.switchTo(item.layout_id)
                    setOpen(false)
                  }}
                >
                  <span className="truncate">{item.name}</span>
                  {!item.version && msg('terminal.invalid')}
                  {item.layout_id === layout.layout_id && <Check className="ml-auto" />}
                </ChartChoice>
              ))}
            </div>
            <div className="flex flex-wrap gap-1 border-y py-1">
              <ChartChoice disabled={busy} onClick={save}>
                <Save />
                {msg('terminal.save')}
              </ChartChoice>
              <ChartChoice onClick={() => form('copy')}>{msg('terminal.copyLayout')}</ChartChoice>
              <ChartChoice
                onClick={() => {
                  if (!dirty || window.confirm(msg('terminal.discard'))) form('new')
                }}
              >
                {msg('terminal.newLayout')}
              </ChartChoice>
              {layout.layout_id && (
                <>
                  <ChartChoice onClick={() => form('edit')}>{msg('terminal.rename')}</ChartChoice>
                  <ChartChoice
                    disabled={busy || desk.activated}
                    title={desk.activated ? msg('terminal.deactivateFirst') : msg('terminal.delete')}
                    onClick={desk.remove}
                  >
                    <Trash2 />
                    {msg('terminal.delete')}
                  </ChartChoice>
                </>
              )}
            </div>
            {desk.canImport && (
              <ChartChoice disabled={busy || dirty} onClick={desk.importOld}>
                {msg('terminal.import')}
              </ChartChoice>
            )}
            <label className="flex items-center gap-2 px-2">
              <input
                type="checkbox"
                checked={layout.sync_crosshair}
                onChange={() => desk.edit({ sync_crosshair: !layout.sync_crosshair })}
              />
              {msg('terminal.crosshair')}
            </label>
            <label className="hidden items-center gap-2 px-2 lg:flex">
              <input
                type="checkbox"
                checked={layout.watchlist_open}
                onChange={() => desk.edit({ watchlist_open: !layout.watchlist_open })}
              />
              {msg('terminal.watchlist')}
            </label>
            {(dirty || desk.error) && (
              <ChartChoice disabled={busy} onClick={desk.reload}>
                {msg('terminal.reload')}
              </ChartChoice>
            )}
          </>
        )}
        {desk.error && <span className="p-1 text-destructive">{desk.error}</span>}
      </PopoverContent>
    </Popover>
  )
}
