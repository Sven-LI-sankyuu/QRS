import { msg, useLocale } from '@/lib/i18n'
import { useCallback, useEffect, type MouseEvent } from 'react'
import { Icons } from '@/components/icons'
import { Button } from '@/components/ui/button'
import { Kbd } from '@/components/ui/kbd'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { startThemeTransition } from '@/lib/theme-transition'
import { useTheme } from './appearance'

export function ThemeModeToggle() {
  useLocale()
  const { setTheme, resolvedTheme } = useTheme()
  const handleThemeToggle = useCallback(
    (event?: MouseEvent) => {
      const newMode = resolvedTheme === 'dark' ? 'light' : 'dark'
      startThemeTransition(() => setTheme(newMode), event)
    },
    [resolvedTheme, setTheme],
  )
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
      handleThemeToggle()
    }
    window.addEventListener('keydown', handleKeyDown)
    return () => window.removeEventListener('keydown', handleKeyDown)
  }, [handleThemeToggle])
  return (
    <Tooltip>
      <TooltipTrigger
        render={
          <Button
            variant="secondary"
            size="icon"
            className="group/toggle size-8"
            onClick={handleThemeToggle}
          />
        }
      >
        <Icons.brightness />
        <span className="sr-only">{msg('common.toggleLightDarkMode')}</span>
      </TooltipTrigger>
      <TooltipContent>
        {msg('common.toggleLightDarkMode')} <Kbd>⌘⇧D</Kbd>
      </TooltipContent>
    </Tooltip>
  )
}
