/** 从单一入口生成各章 HTML、SEO/OG 元信息、JSON-LD、sitemap、robots、llms.txt 与 404 兜底页。 */
import { copyFile, mkdir, readFile, rm, writeFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'
import { pagesBase } from './pages-base.mjs'

const frontend = new URL('../', import.meta.url)
const repoRoot = new URL('../', frontend)
const output = new URL('dist-pages/', frontend)
const manual = new URL('docs/manual/', repoRoot)
const chapters = JSON.parse(await readFile(new URL('manifest.json', manual), 'utf8'))
const template = await readFile(new URL('pages.html', output), 'utf8')

const CUSTOM_DOMAIN = (process.env.QRS_PAGES_CUSTOM_DOMAIN || '').trim()
if (CUSTOM_DOMAIN && !/^[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+$/i.test(CUSTOM_DOMAIN)) {
  throw new Error(`QRS_PAGES_CUSTOM_DOMAIN 格式无效：${CUSTOM_DOMAIN}`)
}
const SITE_ORIGIN = (
  process.env.QRS_PAGES_ORIGIN ||
  (CUSTOM_DOMAIN ? `https://${CUSTOM_DOMAIN}` : 'https://sven-li-sankyuu.github.io')
).replace(/\/+$/, '')
const SITE_BASE = pagesBase(process.env.QRS_PAGES_BASE || (CUSTOM_DOMAIN ? '/' : '/QRS/'))
const SITE_URL = `${SITE_ORIGIN}${SITE_BASE}`
const OG_IMAGE_URL = `${SITE_URL}og-preview.png`
const REPO_URL = 'https://github.com/Sven-LI-sankyuu/QRS'
const BUILD_DATE = new Date().toISOString().slice(0, 10)

const HOME_TITLE = 'QRS · 为 Coding Agent 而构建的量化研究工作区'
const HOME_DESCRIPTION =
  'QRS（Quant Research System）是为 Coding Agent 而构建的开源量化研究与交易工作区，支持 Claude Code、Codex、DeepSeek Harness、WorkBuddy 等完成因子研究、VN.py 策略回测与持续模拟实盘观察。'

/** 将文本安全写入 HTML 属性或正文。 */
function escapeHtml(text) {
  return text.replace(/[&<>"']/g, (character) => ({
    '&': '&amp;',
    '<': '&lt;',
    '>': '&gt;',
    '"': '&quot;',
    "'": '&#39;',
  })[character])
}

/** 将 Markdown 转为简明纯文本段落，供元信息与静态爬虫摘要使用。 */
function stripMarkdown(source) {
  return source
    .replace(/```[\s\S]*?```/g, ' ')
    .replace(/!\[[^\]]*\]\([^)]*\)/g, ' ')
    .replace(/\[([^\]]+)\]\([^)]*\)/g, '$1')
    .replace(/^#{1,6}\s+/gm, '')
    .replace(/[*_`>#|]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim()
}

/** 构造安全内联的 JSON-LD 脚本块。 */
function jsonLdTag(payload) {
  const safeJson = JSON.stringify(payload).replace(/</g, '\\u003c')
  return `<script type="application/ld+json">${safeJson}</script>`
}

/** 生成每个静态路由的完整 HTML（含独立元信息、OG 卡片、JSON-LD 与无 JS 可读摘要）。 */
async function writeEntry({
  path,
  title,
  description,
  ogType = 'website',
  jsonLd,
  noscriptHtml,
}) {
  const directory = new URL(path, output)
  await mkdir(directory, { recursive: true })
  const canonicalUrl = `${SITE_URL}${path}`
  const html = template
    .replace('lang="zh-CN"', path === 'en/' ? 'lang="en"' : 'lang="zh-CN"')
    .replace(/<title>.*?<\/title>/, () => `<title>${escapeHtml(title)}</title>`)
    .replace(/(<meta\s+name="description"\s+content=")[^"]*/, (_, start) => `${start}${escapeHtml(description)}`)
    .replace(/(<link\s+rel="canonical"\s+href=")[^"]*/, (_, start) => `${start}${escapeHtml(canonicalUrl)}`)
    .replace(/(<meta\s+property="og:type"\s+content=")[^"]*/, (_, start) => `${start}${escapeHtml(ogType)}`)
    .replace(/(<meta\s+property="og:title"\s+content=")[^"]*/, (_, start) => `${start}${escapeHtml(title)}`)
    .replace(/(<meta\s+property="og:description"\s+content=")[^"]*/, (_, start) => `${start}${escapeHtml(description)}`)
    .replace(/(<meta\s+property="og:url"\s+content=")[^"]*/, (_, start) => `${start}${escapeHtml(canonicalUrl)}`)
    .replace(/(<meta\s+property="og:image"\s+content=")[^"]*/, (_, start) => `${start}${escapeHtml(OG_IMAGE_URL)}`)
    .replace(/(<meta\s+name="twitter:title"\s+content=")[^"]*/, (_, start) => `${start}${escapeHtml(title)}`)
    .replace(/(<meta\s+name="twitter:description"\s+content=")[^"]*/, (_, start) => `${start}${escapeHtml(description)}`)
    .replace(/(<meta\s+name="twitter:image"\s+content=")[^"]*/, (_, start) => `${start}${escapeHtml(OG_IMAGE_URL)}`)
    .replace('<!--QRS_JSON_LD-->', () => jsonLdTag(jsonLd))
    .replace('<!--QRS_NOSCRIPT_FALLBACK-->', () => `<noscript>${noscriptHtml}</noscript>`)
  await writeFile(new URL('index.html', directory), html)
}

await copyFile(new URL('docs/assets/preview-backtest.png', repoRoot), new URL('og-preview.png', output))

const chapterEntries = []
const translatedChapters = []
const slugs = new Set()
for (const chapter of chapters) {
  if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(chapter.slug) || slugs.has(chapter.slug)) {
    throw new Error(`非法或重复的手册 slug：${chapter.slug}`)
  }
  slugs.add(chapter.slug)
  const source = await readFile(new URL(`${chapter.slug}.md`, manual), 'utf8')
  for (const locale of chapter.translations ?? []) {
    const text = await readFile(new URL(`${locale.slice(0, 2)}/${chapter.slug}.md`, manual), 'utf8')
    const title = text.match(/^# (.+)$/m)?.[1]
    if (!title) throw new Error(`手册译文缺少标题 ${chapter.slug}`)
    translatedChapters.push({ title, text, url: `${SITE_URL}docs/${chapter.slug}/?lang=${locale}` })
  }
  const lead = source.split(/\n\s*\n/).find((part) => !part.startsWith('#') && part.trim().length > 0)
  if (!lead) throw new Error(`手册缺少摘要：${chapter.slug}`)
  const description = stripMarkdown(lead).slice(0, 180)
  const excerpt = stripMarkdown(source).slice(0, 900)
  chapterEntries.push({ ...chapter, source, description, excerpt })
}

const chapterListHtml = chapterEntries
  .map(
    (item) =>
      `<li><a href="${SITE_BASE}docs/${item.slug}/">${escapeHtml(item.title)}</a>: ${escapeHtml(item.description)}</li>`,
  )
  .join('')

await writeEntry({
  path: '',
  title: HOME_TITLE,
  description: HOME_DESCRIPTION,
  ogType: 'website',
  jsonLd: {
    '@context': 'https://schema.org',
    '@type': 'SoftwareApplication',
    name: 'QRS (Quant Research System)',
    alternateName: 'QRS',
    applicationCategory: 'FinanceApplication',
    operatingSystem: 'Linux, macOS, Windows',
    programmingLanguage: ['Python', 'TypeScript'],
    license: `${REPO_URL}/blob/main/LICENSE`,
    url: SITE_URL,
    codeRepository: REPO_URL,
    description: HOME_DESCRIPTION,
    image: OG_IMAGE_URL,
  },
  noscriptHtml: `<main style="max-width:760px;margin:2rem auto;padding:0 1rem;font-family:sans-serif;line-height:1.7"><h1>${escapeHtml(HOME_TITLE)}</h1><p>${escapeHtml(HOME_DESCRIPTION)}</p><p>The Quant Research Workspace for Coding Agents (Claude Code, Codex, DeepSeek Harness, WorkBuddy, Cursor, Windsurf, OpenCode, Antigravity). Core objects: Strategy, Factor, Experiment, Deployment. Primary trading framework: VN.py (VeighNa).</p><h2>在线手册</h2><ul>${chapterListHtml}</ul><p><a href="${REPO_URL}">GitHub 仓库</a> · <a href="${REPO_URL}/blob/main/docs/readme/README.en.md">English README</a> · <a href="${SITE_BASE}llms.txt">llms.txt</a></p><p>仅供学术交流使用，不代表任何组织、机构或个人的观点和看法，不构成投资或法律建议。</p></main>`,
})

await writeEntry({
  path: 'en/',
  title: 'QRS · The Quant Research Workspace for Coding Agents',
  description: 'Run a local VN.py backtest and inspect the results with your coding agent.',
  jsonLd: { '@context': 'https://schema.org', '@type': 'WebSite', name: 'QRS', url: SITE_URL + 'en/' },
  noscriptHtml: `<main><h1>QRS · The Quant Research Workspace for Coding Agents</h1>
    <p>Run a local VN.py backtest and review the results. No API keys required for the offline example.</p>
    <a href="${SITE_BASE}docs/tldr/?lang=en-US">Quick Start</a> · <a href="${SITE_BASE}docs/data-sources/?lang=en-US">Data Sources</a> · <a href="${REPO_URL}">GitHub</a></main>`,
})

await writeEntry({
  path: 'docs/',
  title: '在线手册 · QRS 文档',
  description: 'QRS 人类手册：涵盖快速上手、设计理念、四个核心概念、数据管理、策略研究、因子研究、策略部署与系统架构。',
  ogType: 'website',
  jsonLd: {
    '@context': 'https://schema.org',
    '@type': 'CollectionPage',
    name: 'QRS 在线手册',
    url: `${SITE_URL}docs/`,
    description: 'QRS 人类手册目录：面向非计算机专业量化研究员与开源开发者。',
  },
  noscriptHtml: `<main style="max-width:760px;margin:2rem auto;padding:0 1rem;font-family:sans-serif;line-height:1.7"><h1>QRS 在线手册</h1><ul>${chapterListHtml}</ul></main>`,
})

for (const chapter of chapterEntries) {
  await writeEntry({
    path: `docs/${chapter.slug}/`,
    title: `${chapter.title} · QRS 文档`,
    description: chapter.description,
    ogType: 'article',
    jsonLd: {
      '@context': 'https://schema.org',
      '@type': 'TechArticle',
      headline: `${chapter.title} · QRS 文档`,
      description: chapter.description,
      url: `${SITE_URL}docs/${chapter.slug}/`,
      dateModified: BUILD_DATE,
      inLanguage: 'zh-CN',
      isPartOf: { '@type': 'WebSite', name: 'QRS · Quant Research System', url: SITE_URL },
    },
    noscriptHtml: `<main style="max-width:760px;margin:2rem auto;padding:0 1rem;font-family:sans-serif;line-height:1.7"><p><a href="${SITE_BASE}">QRS 官网</a> / <a href="${SITE_BASE}docs/">在线手册</a></p><h1>${escapeHtml(chapter.title)}</h1><p>${escapeHtml(chapter.excerpt)}</p></main>`,
  })
}

const sitemapUrls = [
  { loc: SITE_URL, priority: '1.0' },
  { loc: `${SITE_URL}docs/`, priority: '0.9' },
  ...chapterEntries.map((item) => ({ loc: `${SITE_URL}docs/${item.slug}/`, priority: '0.8' })),
  { loc: `${SITE_URL}llms.txt`, priority: '0.6' },
]

const sitemapXml = `<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
${sitemapUrls
  .map(
    (entry) => `  <url>
    <loc>${escapeHtml(entry.loc)}</loc>
    <lastmod>${BUILD_DATE}</lastmod>
    <priority>${entry.priority}</priority>
  </url>`,
  )
  .join('\n')}
</urlset>
`
await writeFile(new URL('sitemap.xml', output), sitemapXml)

const robotsTxt = `User-agent: *
Allow: /

Sitemap: ${SITE_URL}sitemap.xml
`
await writeFile(new URL('robots.txt', output), robotsTxt)

const llmsTxt = `# QRS (Quant Research System)

> 为 Coding Agent 而构建的开源量化研究与交易工作区。
> The Quant Research Workspace for Coding Agents.

QRS is a deterministic, self-hosted quantitative research and trading workspace built for coding agents (Claude Code, Codex, DeepSeek Harness / dsh, WorkBuddy, Cursor, Windsurf, OpenCode, Antigravity). It organizes research into four orthogonal domain objects (Strategy, Factor, Experiment, and Deployment), eliminating the ambiguous "alpha" layer. Primary trading framework: VN.py (VeighNa), with canonical multi-engine bundle ingestion (including MT5), leakage-safe PIT data pools, auditable disk artifacts, and read-only web observation.

## Key Links

- Website: ${SITE_URL}
- GitHub Repository: ${REPO_URL}
- README (Chinese, primary): ${REPO_URL}/blob/main/README.md
- README (English): ${REPO_URL}/blob/main/docs/readme/README.en.md
- README (Japanese): ${REPO_URL}/blob/main/docs/readme/README.ja.md
- README (Korean): ${REPO_URL}/blob/main/docs/readme/README.ko.md
- Getting Started: ${REPO_URL}/blob/main/docs/GettingStarted.md
- Core Principles: ${REPO_URL}/blob/main/docs/Principle.md
- System Architecture: ${REPO_URL}/blob/main/docs/Architecture.md
- Full Documentation Bundle for LLMs: ${SITE_URL}llms-full.txt

## Documentation Chapters

${chapterEntries
  .map((item) => `- [${item.title}](${SITE_URL}docs/${item.slug}/): ${item.description}`)
  .join('\n')}

${translatedChapters.map((item) => `- [${item.title}](${item.url})`).join('\n')}

## Core Positioning & Distinctions

- **VN.py (VeighNa)**: Algorithmic trading framework reused by QRS as its primary backtest and continuous deployment engine.
- **Qlib**: ML-oriented quant platform; QRS focuses on coding-agent collaboration, immutable experiment contracts, and deployment observation (also shipping public Alpha101, Alpha158 & FactorMiner catalogs).
- **RD-Agent / TradingAgents / Vibe-Trading**: Built-in agent orchestration frameworks; QRS remains model- and client-agnostic as a domain-specific financial harness for your own coding agent.
- **Privacy & Safety**: Local Git tracks strategies and non-secret configuration. Keep credentials, raw data and run storage out of version control. All web deployment views are read-only with order submission disabled by default.

## Agent Quick-Answer Workflow

- **Workspace ownership**: Check an existing workspace with \`qrs workspace resolve\`. For a new project use \`qrs init\` in an empty directory. Keep user code and its Git history separate from the platform. For the DeepSeek Harness plugin follow \`integrations/deepseek-harness/README.md\` and bind a persistent workspace outside the versioned installation.
- **Choose the right entry path**: When the user asks to install and explore QRS, run \`workspaces/examples/classic_channel/run.py ./workspaces/local\` (offline synthetic 10-day self-check, zero API keys) and start the local web UI. When the user brings a concrete trading question (for example, testing a rule on AAPL or TSLA), skip the synthetic deployment and frontend build first: initialize a clean workspace, fetch public data, run the VN.py backtest directly, return verified metrics first, and start the web UI on demand.
- **Keep one execution engine**: Always execute backtests through QRS's official VN.py engine (or canonical MT5 ingest) so numbers match the audit ledger and future paper/live runs.
- **Clarify trading semantics upfront**: Distinguish clearly between "trade only on signal/state change" (for example, crossover entry/exit) and "daily target-weight rebalancing". Report whole-share budget constraints and zero-signal periods separately while preserving the user's exact capital.
- **Report real milestones and complete facts**: Share actual progress milestones (data fetched, backtest running, ledger verified) without fabricated percentages. Always report ending equity, buy-and-hold benchmark over the same window, maximum drawdown, trade count, transaction costs, and whether any position remains open at sample end.
- **Verify local web wiring**: Before handing over a local URL, check default port conflicts (16888 / 18999), verify the active workspace matches the new experiment ID, and share the direct experiment or comparison page link.
`
await writeFile(new URL('llms.txt', output), llmsTxt)

const llmsFullSections = [
  llmsTxt.trim(),
  ...translatedChapters.map((item) => `---\n\n${item.url}\n\n${item.text.trim()}`),
  ...chapterEntries.map((item) => `---\n\n# ${item.title} (${SITE_URL}docs/${item.slug}/)\n\n${item.source.trim()}`),
]
await writeFile(new URL('llms-full.txt', output), `${llmsFullSections.join('\n\n')}\n`)

const notFoundHtml = template
  .replace(/<title>.*?<\/title>/, '<title>页面不存在 · QRS</title>')
  .replace('<!--QRS_JSON_LD-->', '')
  .replace(/<body>[\s\S]*<\/body>/, `<body><main>
    <h1>404 · 页面不存在 / Page not found</h1>
    <a href="${SITE_BASE}">官网首页</a> · <a href="${SITE_BASE}docs/tldr/">在线手册</a>
    <p lang="en"><a href="${SITE_BASE}en/">Home</a> ·
    <a href="${SITE_BASE}docs/tldr/?lang=en-US">Quick Start</a></p>
    </main></body>`)
await writeFile(new URL('404.html', output), notFoundHtml)
await writeFile(new URL('.nojekyll', output), '')
if (CUSTOM_DOMAIN) {
  await writeFile(new URL('CNAME', output), `${CUSTOM_DOMAIN}\n`)
}
await rm(new URL('pages.html', output))
console.log(
  `已生成官网、文档目录、${chapters.length} 章手册、SEO 元信息、sitemap.xml、robots.txt、llms.txt、llms-full.txt 与 404 入口：${fileURLToPath(output)}`,
)

for (const file of ['index.html', 'en/index.html', 'llms.txt']) {
  const content = await readFile(new URL(file, output), 'utf8')
  const summary = file.endsWith('.html') ? content.match(/<noscript>([\s\S]+?)<\/noscript>/)?.[1] : content
  for (const required of ['QRS', 'Coding Agent', REPO_URL, SITE_BASE + 'docs/tldr/']) {
    if (!summary?.includes(required)) throw new Error(`${file} 缺少 ${required}`)
  }
}
