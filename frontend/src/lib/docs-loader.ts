/** 公开文档逐文件加载；目录由发行白名单生成。 */
import manifest from '../../../release/docs-navigation.json'
export type ManualChapter = (typeof manifest)[number]
export const chapters: ManualChapter[] = manifest
const sources = import.meta.glob<string>(['../../../docs/**/*.md', '../../../README.md'], { query: '?raw', import: 'default' })
export async function loadChapter(slug: string): Promise<string> {
  const chapter = chapters.find((item) => item.slug === slug)
  if (!chapter) throw new Error('章节不存在：' + slug)
  const load = Object.entries(sources).find(([path]) => path.endsWith('/' + chapter.file))?.[1]
  if (!load) throw new Error('章节文件缺失：' + chapter.file)
  return load()
}
export const chapterQuery = (slug: string) => ({ queryKey: ['manual', slug], queryFn: () => loadChapter(slug), staleTime: Infinity, retry: false })
