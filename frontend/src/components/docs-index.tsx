/** 全书索引按目录分卷；输入关键词后才加载全书小标题，结果共享逐章缓存。 */
import { useState } from 'react'
import { useQuery, useQueryClient } from '@tanstack/react-query'
import { Link } from '@tanstack/react-router'
import { Search } from 'lucide-react'
import { Input } from '@/components/ui/input'
import { chapters, chapterQuery } from '@/lib/docs-loader'
import { parseHeadings } from '@/lib/docs-headings'
import { cn } from '@/lib/utils'

const volumes = [...new Set(chapters.map((chapter) => chapter.volume))]

export function DocsIndex({ slug, onSelect }: { slug: string; onSelect?: () => void }) {
  const [search, setSearch] = useState('')
  const client = useQueryClient()
  const keyword = search.trim().toLocaleLowerCase()
  const index = useQuery({
    queryKey: ['manual-heading-index'],
    queryFn: () =>
      Promise.all(
        chapters.map(async (chapter) => ({
          ...chapter,
          headings: parseHeadings(await client.fetchQuery(chapterQuery(chapter.slug))),
        })),
      ),
    enabled: Boolean(keyword),
    staleTime: Infinity,
    retry: false,
  })
  const results = chapters.flatMap((chapter) => {
    const matchTitle = chapter.title.toLocaleLowerCase().includes(keyword)
    const headings =
      index.data
        ?.find((item) => item.slug === chapter.slug)
        ?.headings.filter(
          (heading) => heading.depth > 1 && heading.title.toLocaleLowerCase().includes(keyword),
        ) ?? []
    return matchTitle || headings.length ? [{ chapter, matchTitle, headings }] : []
  })
  return (
    <nav aria-label="全书索引" className="space-y-6 text-sm">
      <div className="relative">
        <Search className="pointer-events-none absolute left-2.5 top-2.5 size-4 text-muted-foreground" />
        <Input
          aria-label="搜索文档与小标题"
          placeholder="搜索文档与小标题"
          value={search}
          onChange={(event) => setSearch(event.target.value)}
          className="pl-9"
          type="search"
        />
      </div>
      {keyword ? (
        <div aria-live="polite" className="space-y-4">
          {index.isPending && <p role="status">正在检索小标题…</p>}
          {index.error && <p role="alert">检索失败：{index.error.message}</p>}
          {index.isSuccess && !results.length && (
            <p className="text-muted-foreground">没有匹配的章节或小标题</p>
          )}
          {results.map(({ chapter, matchTitle, headings }) => (
            <div key={chapter.slug} className="space-y-1">
              <Link
                to="/docs/$slug"
                params={{ slug: chapter.slug }}
                onClick={onSelect}
                className={cn(
                  'block rounded-md px-2 py-1.5 leading-6',
                  matchTitle ? 'font-medium' : 'text-muted-foreground',
                )}
              >
                {chapter.title}
              </Link>
              {headings.map((heading) => (
                <Link
                  key={heading.id}
                  to="/docs/$slug"
                  params={{ slug: chapter.slug }}
                  hash={heading.id}
                  hashScrollIntoView={false}
                  onClick={onSelect}
                  className="block rounded-md px-2 py-1.5 pl-4 leading-6 hover:bg-accent"
                >
                  {heading.title}
                </Link>
              ))}
            </div>
          ))}
        </div>
      ) : (
        volumes.map((volume) => (
          <section key={volume ?? 'prologue'} aria-label={volume ?? '序章'} className="space-y-3">
            {volume && (
              <h2 className="cursor-default select-none border-b pb-2 text-[11px] font-semibold tracking-wide text-muted-foreground">
                {volume}
              </h2>
            )}
            <div className={cn('space-y-1', volume && 'border-l pl-3')}>
              {chapters
                .filter((chapter) => chapter.volume === volume)
                .map((chapter) => (
                  <Link
                    key={chapter.slug}
                    to="/docs/$slug"
                    params={{ slug: chapter.slug }}
                    aria-current={slug === chapter.slug ? 'page' : undefined}
                    onClick={onSelect}
                    className={cn(
                      'relative block rounded-md px-3 py-2 leading-6 transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring',
                      slug === chapter.slug
                        ? 'bg-accent font-medium text-accent-foreground'
                        : 'text-foreground/75 hover:bg-accent hover:text-accent-foreground',
                      volume &&
                        slug === chapter.slug &&
                        'before:absolute before:-left-[13px] before:inset-y-2 before:w-0.5 before:bg-foreground',
                    )}
                  >
                    {chapter.title}
                  </Link>
                ))}
            </div>
          </section>
        ))
      )}
    </nav>
  )
}
