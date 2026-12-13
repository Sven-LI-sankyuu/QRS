import { msg, useLocale } from '@/lib/i18n'
import { useEffect } from 'react'
import { Icons } from '@/components/icons'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { startThemeTransition } from '@/lib/theme-transition'
import { useTheme } from './appearance'

export function ThemeModeToggle({ compact = false }: { compact?: boolean }) {
  useLocale()
  const { mode, setTheme, resolvedTheme } = useTheme()
  const items = {
    system: msg('common.followSystem'),
    light: msg('common.light'),
    dark: msg('common.dark'),
  }
  useEffect(() => {
    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() !== 'd' || !event.shiftKey || !(event.metaKey || event.ctrlKey)) return
      const target = event.target as HTMLElement | null
      if (
        target instanceof HTMLInputElement ||
        target instanceof HTMLTextAreaElement ||
        target instanceof HTMLSelectElement ||
        target?.isContentEditable
      )
        return
      event.preventDefault()
      startThemeTransition(() => setTheme(resolvedTheme === 'dark' ? 'light' : 'dark'))
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [resolvedTheme, setTheme])
  return (
    <Select
      items={items}
      value={mode}
      onValueChange={(next) => {
        if (next === 'system' || next === 'light' || next === 'dark') {
          startThemeTransition(() => setTheme(next))
        }
      }}
    >
      <SelectTrigger
        data-testid="theme-mode"
        aria-label={msg('common.colorMode')}
        title={msg('common.toggleLightDarkMode') + ' (Ctrl/⌘⇧D)'}
        className={
          compact ? 'size-8 justify-center border-none p-0 shadow-none [&>svg:last-child]:hidden' : 'min-w-44'
        }
      >
        {compact ? <Icons.brightness aria-hidden /> : <SelectValue />}
      </SelectTrigger>
      <SelectContent align="end" className="min-w-44">
        {Object.entries(items).map(([value, label]) => (
          <SelectItem key={value} value={value}>
            {label}
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
