/** 从单一入口生成各章 HTML、元信息和 GitHub Pages 兜底页。 */
import { mkdir, readFile, rm, writeFile } from 'node:fs/promises'
import { fileURLToPath } from 'node:url'

const frontend = new URL('../', import.meta.url)
const output = new URL('dist-pages/', frontend)
const manual = new URL('../docs/manual/', frontend)
const chapters = JSON.parse(await readFile(new URL('manifest.json', manual), 'utf8'))
const template = await readFile(new URL('pages.html', output), 'utf8')

/** 将文本安全写入 HTML 属性或正文。 */
function escapeHtml(text) {
  return text.replace(/[&<>"']/g, (character) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;',
  })[character])
}

/** 每个入口保留绝对资源地址，并提供独立标题、摘要及规范网址。 */
async function writeEntry(path, title, description) {
  const directory = new URL(path, output)
  await mkdir(directory, { recursive: true })
  const html = template
    .replace(/<title>.*?<\/title>/, () => `<title>${escapeHtml(title)}</title>`)
    .replace(/(<meta name="description" content=")[^"]*/, (_, start) => `${start}${escapeHtml(description)}`)
  await writeFile(new URL('index.html', directory), html)
}

await writeEntry('', 'QRS · Quant Research System', 'QRS · Quant Research System')
await writeEntry('docs/', '快速上手 · QRS 文档', 'QRS 人类手册：研究入门、策略与因子研究、部署观察和架构开发。')
const slugs = new Set()
for (const chapter of chapters) {
  if (!/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(chapter.slug) || slugs.has(chapter.slug)) {
    throw new Error(`非法或重复的手册 slug：${chapter.slug}`)
  }
  slugs.add(chapter.slug)
  const source = await readFile(new URL(`${chapter.slug}.md`, manual), 'utf8')
  const description = source.split(/\n\s*\n/).find((part) => !part.startsWith('#'))
  if (!description) throw new Error(`手册缺少摘要：${chapter.slug}`)
  await writeEntry(`docs/${chapter.slug}/`, `${chapter.title} · QRS 文档`, description.replace(/\s+/g, ' ').slice(0, 180))
}
await writeFile(new URL('404.html', output), template.replace(/<title>.*?<\/title>/, '<title>页面不存在 · QRS</title>'))
await writeFile(new URL('.nojekyll', output), '')
await rm(new URL('pages.html', output))
console.log(`已生成官网、文档目录、${chapters.length} 章手册与 404 入口：${fileURLToPath(output)}`)
