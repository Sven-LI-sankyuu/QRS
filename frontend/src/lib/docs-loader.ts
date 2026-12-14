import { msg } from '@/lib/i18n'
/** 手册目录契约与逐章原文加载；只有检索时才加载其余章节的正文索引。 */
import manifest from '@manual/manifest.json'

export type ManualChapter = (typeof manifest)[number]
export const chapters: ManualChapter[] = manifest

const sources = import.meta.glob<string>(['@manual/*.md', '@manual/*/*.md'], {
  query: '?raw',
  import: 'default',
})

/** 已声明的译文必须加载成功。未译章节才允许回到原文。 */
export function chapterLanguage(slug: string, locale: string) {
  const translations = chapters.find((chapter) => chapter.slug === slug)?.translations
  if (locale.startsWith('zh')) return 'zh-CN'
  if (translations?.includes(locale)) return locale
  return translations?.includes('en-US') ? 'en-US' : 'zh-CN'
}

/** 以目录中的稳定 slug 精确匹配文件，未知章节与缺失文件直接报错。 */
export async function loadChapter(slug: string, locale: string): Promise<string> {
  if (!chapters.some((chapter) => chapter.slug === slug))
    throw new Error(msg('manual.chapterNotFound2', { v0: slug }))
  const language = chapterLanguage(slug, locale)
  const folder = language === 'zh-CN' ? 'manual' : 'manual/' + language.slice(0, 2)
  const load = Object.entries(sources).find(([path]) => path.endsWith(`/${folder}/${slug}.md`))?.[1]
  if (!load) throw new Error(msg('manual.missingManualFileMd', { v0: slug }))
  return load()
}

export const chapterQuery = (slug: string, locale: string) => ({
  queryKey: ['manual', slug, locale],
  queryFn: () => loadChapter(slug, locale),
  staleTime: Infinity,
  retry: false,
})
