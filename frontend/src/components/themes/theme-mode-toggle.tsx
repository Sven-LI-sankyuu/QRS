import { useCallback, useEffect, type MouseEvent } from 'react'
import { Icons } from '@/components/icons'
import { Button } from '@/components/ui/button'
import { Kbd } from '@/components/ui/kbd'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { startThemeTransition } from '@/lib/theme-transition'
import { useAppearance } from './theme-provider'

export function ThemeModeToggle() {
  const { setTheme, resolvedTheme } = useAppearance()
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
        <span className="sr-only">切换明暗模式</span>
      </TooltipTrigger>
      <TooltipContent>
        切换明暗模式 <Kbd>⌘⇧D</Kbd>
      </TooltipContent>
    </Tooltip>
  )
}
