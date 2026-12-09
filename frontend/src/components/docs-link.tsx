/** Markdown 链接沿用站内路由，文件名引用映射到手册 slug。 */
import type { AnchorHTMLAttributes } from 'react'
import { Link } from '@tanstack/react-router'
import { chapters } from '@/lib/docs-loader'

export function DocsLink({ href, children, onClick, ...props }: AnchorHTMLAttributes<HTMLAnchorElement>) {
  if (!href) return <a {...props}>{children}</a>
  const url = new URL(href, window.location.href)
  if (url.origin !== window.location.origin || !/^https?:$/.test(url.protocol)) {
    return (
      <a {...props} href={href}>
        {children}
      </a>
    )
  }
  const filename = decodeURIComponent(url.pathname.split('/').at(-1) ?? '')
  const chapter = filename.endsWith('.md') && chapters.find((item) => `${item.slug}.md` === filename)
  return (
    <Link
      {...props}
      to={chapter ? '/docs/$slug' : url.pathname}
      params={chapter ? { slug: chapter.slug } : undefined}
      search={Object.fromEntries(url.searchParams)}
      hash={decodeURIComponent(url.hash.slice(1))}
      hashScrollIntoView={url.pathname.startsWith('/docs') || chapter ? false : { behavior: 'smooth' }}
      onClick={(event) => {
        onClick?.(event)
        if (
          !event.defaultPrevented &&
          !event.metaKey &&
          !event.ctrlKey &&
          !event.shiftKey &&
          !event.altKey &&
          url.pathname === window.location.pathname &&
          url.hash
        ) {
          document
            .getElementById(decodeURIComponent(url.hash.slice(1)))
            ?.scrollIntoView({ behavior: 'smooth' })
        }
      }}
    >
      {children}
    </Link>
  )
}
