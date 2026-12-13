import { msg } from '@/lib/i18n'
/** 手册目录契约与逐章原文加载；只有检索时才加载其余章节的正文索引。 */
import manifest from '@manual/manifest.json'

export type ManualChapter = (typeof manifest)[number]
export const chapters: ManualChapter[] = manifest

const sources = import.meta.glob<string>('@manual/*.md', { query: '?raw', import: 'default' })

/** 以目录中的稳定 slug 精确匹配文件，未知章节与缺失文件直接报错。 */
export async function loadChapter(slug: string): Promise<string> {
  if (!chapters.some((chapter) => chapter.slug === slug))
    throw new Error(msg('manual.chapterNotFound2', { v0: slug }))
  const load = Object.entries(sources).find(([path]) => path.endsWith(`/${slug}.md`))?.[1]
  if (!load) throw new Error(msg('manual.missingManualFileMd', { v0: slug }))
  return load()
}

export const chapterQuery = (slug: string) => ({
  queryKey: ['manual', slug],
  queryFn: () => loadChapter(slug),
  staleTime: Infinity,
  retry: false,
})
