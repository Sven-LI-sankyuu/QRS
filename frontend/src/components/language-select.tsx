/** 登录、外观和官网复用相同的语言自称与键盘交互。 */
import { Languages } from 'lucide-react'
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select'
import { cannotSaveLanguage, languageLabel, languages, msg, selectLanguage, useLocale } from '@/lib/i18n'

export function LanguageSelect({ compact = false, brand = false }: { compact?: boolean; brand?: boolean }) {
  const selected = useLocale()
  const name = languageLabel()
  return (
    <div className="relative shrink-0">
      <Select items={languages} value={selected} onValueChange={selectLanguage}>
        <SelectTrigger
          data-testid="language-select"
          aria-label={name}
          title={name}
          className={
            compact
              ? 'h-8 gap-1 border-none bg-transparent px-2 shadow-none [&>svg:last-child]:hidden'
              : 'min-w-44'
          }
        >
          {compact ? (
            <>
              <Languages aria-hidden className="size-4" />
              {brand && <span className="text-xs">{selected === 'zh-Hans' ? '简体中文' : languages[selected]}</span>}
            </>
          ) : (
            <SelectValue />
          )}
        </SelectTrigger>
        <SelectContent align="end">
          {Object.entries(languages).map(([value, label]) => (
            <SelectItem key={value} value={value}>
              <span lang={value === 'zh-Hans' ? 'zh-CN' : value}>{label}</span>
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      {cannotSaveLanguage() && (
        <span role="status" className="block max-w-48 whitespace-normal text-xs text-destructive">
          {msg('terms.languageCannotBeSavedItAppliesTo')}
        </span>
      )}
    </div>
  )
}
