import { msg } from '@/lib/i18n'
/** 手册目录契约与逐章原文加载；只有检索时才加载其余章节的正文索引。 */
import manifest from '@manual/manifest.json'

export type ManualChapter = {
  slug: string
  title: string
  volume: string | null
  translations?: string[]
  titles?: Record<string, string>
}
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

const volumes: Record<string, Record<string, string>> = {
  'en-US': { '卷一：核心概念': 'Core Concepts', '卷二：研究实践': 'Research Practice', '卷三：架构与开发': 'Architecture and Development' },
  'ja-JP': { '卷一：核心概念': '基本概念', '卷二：研究实践': '研究の実践', '卷三：架构与开发': '構成と開発' },
  'ko-KR': { '卷一：核心概念': '핵심 개념', '卷二：研究实践': '연구 실습', '卷三：架构与开发': '구조와 개발' },
}

/** 目录和相邻章链接与正文采用同一译本，卷名跟随界面。 */
export function chaptersFor(locale: string) {
  return chapters.map((chapter) => {
    const language = chapterLanguage(chapter.slug, locale)
    return {
      ...chapter,
      title: chapter.titles?.[language] ?? chapter.title,
      volume: chapter.volume && (volumes[locale]?.[chapter.volume] ?? chapter.volume),
    }
  })
}

/** 以目录中的稳定 slug 精确匹配文件，未知章节与缺失文件直接报错。 */
export async function loadChapter(slug: string, locale: string): Promise<string> {
  if (!chapters.some((chapter) => chapter.slug === slug))
    throw new Error(msg('manual.chapterNotFound2', { v0: slug }))
  const language = chapterLanguage(slug, locale)
  const folder = language === 'zh-CN' ? 'manual' : 'manual/' + language.slice(0, 2)
  const load = Object.entries(sources).find(([path]) => path.endsWith(`/${folder}/${slug}.md`))?.[1]
  if (!load) throw new Error(msg('manual.missingManualFileMd', { v0: slug }))
  const source = await load()
  if (!source.trim()) throw new Error(msg('manual.missingManualFileMd', { v0: slug }))
  return source
}

export const chapterQuery = (slug: string, locale: string) => ({
  queryKey: ['manual', slug, locale],
  queryFn: () => loadChapter(slug, locale),
  staleTime: Infinity,
  retry: false,
})
