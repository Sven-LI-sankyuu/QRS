/** 主应用与静态站共用的本地消息。偏好只影响读者的浏览器。 */
import { useCallback } from 'react'
import { createInstance } from 'i18next'
import { initReactI18next, useTranslation } from 'react-i18next'

export const languages = {
  'zh-CN': '简体中文',
  'zh-Hans': '简体中文（中文优先）',
  'en-US': 'English',
  'ja-JP': '日本語',
  'ko-KR': '한국어',
} as const

type Choice = keyof typeof languages
const preference = 'qrs.locale'
const files = import.meta.glob<Record<string, string>>('./messages/*/*.json', {
  eager: true,
  import: 'default',
})
function catalog(language: string) {
  const translation: Record<string, string> = {}
  for (const [path, messages] of Object.entries(files)) {
    if (path.startsWith('./messages/' + language + '/')) Object.assign(translation, messages)
  }
  return { translation }
}

function valid(choice: string | null): choice is Choice {
  return choice !== null && Object.hasOwn(languages, choice)
}

let storageUnavailable = false
function initialChoice(): Choice {
  try {
    const value = localStorage.getItem(preference)
    if (valid(value)) return value
  } catch {
    storageUnavailable = true
  }
  return 'zh-CN'
}

const engine = createInstance()
void engine.use(initReactI18next).init({
  resources: {
    'zh-CN': catalog('zh'),
    'zh-Hans': catalog('plain'),
    'en-US': catalog('en'),
    'ja-JP': catalog('ja'),
    'ko-KR': catalog('ko'),
  },
  lng: initialChoice(),
  load: 'currentOnly',
  fallbackLng: { 'zh-Hans': ['zh-CN'], 'ja-JP': ['en-US'], 'ko-KR': ['en-US'], default: [] },
  keySeparator: false,
  initAsync: false,
  interpolation: { escapeValue: false, skipOnVariables: true },
  react: { useSuspense: false },
})

export function localeTag() {
  return engine.language === 'zh-Hans' ? 'zh-CN' : engine.language
}

export function useLocale() {
  useTranslation()
  return engine.language as Choice
}

export function msg(
  key: string,
  values?: Record<string, string | number | boolean | null | undefined>,
): string {
  return engine.t(key, values ?? {})
}

/** 表头、图表与筛选项用当前语言的翻译函数作为缓存依赖。 */
export function useMessages(): typeof msg {
  const { t } = useTranslation()
  return useCallback((key, values) => t(key, values ?? {}), [t])
}

export function cannotSaveLanguage() {
  return storageUnavailable
}

export function selectLanguage(value: string | null) {
  if (!valid(value)) return
  try {
    localStorage.setItem(preference, value)
    storageUnavailable = false
  } catch {
    storageUnavailable = true
  }
  void engine.changeLanguage(value)
}

function updateLanguage() {
  document.documentElement.lang = localeTag()
}

if (typeof window !== 'undefined') {
  updateLanguage()
  engine.on('languageChanged', updateLanguage)
  window.addEventListener('storage', (event) => {
    if (event.key !== preference && event.key !== null) return
    if (event.storageArea !== localStorage) return
    void engine.changeLanguage(valid(event.newValue) ? event.newValue : 'zh-CN')
  })
}
