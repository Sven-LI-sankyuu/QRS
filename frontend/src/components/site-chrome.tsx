/** 静态官网与手册的公共导航及许可归属；仅使用本地路由和主题。 */
import { Link } from '@tanstack/react-router'
import { ExternalLink } from 'lucide-react'
import { QrsMark } from '@/components/icons'
import { ThemeModeToggle } from '@/components/themes/theme-mode-toggle'

const repository = 'https://github.com/Sven-LI-sankyuu/QRS'

export function StaticSiteHeader() {
  return (
    <header className="sticky top-0 z-30 border-b bg-background/90 backdrop-blur-md">
      <div className="mx-auto flex h-14 max-w-7xl items-center justify-between px-4 md:px-6 lg:px-8">
        <Link to="/" aria-label="官网首页" className="inline-flex items-center gap-2 font-semibold tracking-tight">
          <QrsMark className="size-6" />
          QRS
        </Link>
        <nav aria-label="官网导航" className="flex items-center gap-4 text-sm">
          <Link to="/docs/$slug" params={{ slug: 'tldr' }}>文档</Link>
          <ThemeModeToggle />
          <a href={repository} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-xs">
            GitHub <ExternalLink className="size-3" />
          </a>
        </nav>
      </div>
    </header>
  )
}

export function SiteFooter() {
  return (
    <footer className="border-t">
      <div className="mx-auto max-w-6xl space-y-3 px-6 py-8 text-center text-xs leading-6 text-muted-foreground">
        <p>仅供学术交流使用，不代表任何组织、机构或个人的观点和看法，不构成投资或法律建议。</p>
        <p className="flex flex-wrap items-center justify-center gap-x-3 gap-y-1">
          <a href={`${repository}/blob/main/LICENSE`} target="_blank" rel="noreferrer">AGPL-3.0-only</a>
          <a href={`${repository}/blob/main/COMMERCIAL.md`} target="_blank" rel="noreferrer">商业授权</a>
          <a href={`${repository}/blob/main/THIRD_PARTY_NOTICES.md`} target="_blank" rel="noreferrer">第三方致谢</a>
          <a href="https://www.tradingview.com/" target="_blank" rel="noreferrer">TradingView Lightweight Charts</a>
          <span>中文可用 · English / 日本語 / 한국어 待支持</span>
        </p>
      </div>
    </footer>
  )
}
