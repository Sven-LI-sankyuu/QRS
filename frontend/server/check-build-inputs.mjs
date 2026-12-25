import { checkMessages } from '../scripts/check-messages.mjs'
/** 核对网页打包实际读取的源码、静态资源、手册与许可目录。 */
import { existsSync, lstatSync, readdirSync, readFileSync, realpathSync } from 'node:fs'
import { dirname, join, relative, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

/** 小节顺序用于切换时重定位，跨章目标、表格和图示应随正文一起交付。 */
function structure(source, folder) {
  return JSON.stringify({
    headings: [...source.matchAll(/^(#+) /gm)].map((m) => m[1]),
    tables: [...source.matchAll(/(?:^\|.*(?:\n|$))+/gm)].map((m) => m[0].trim().split('\n').length),
    diagrams: source.match(/^```mermaid/gm)?.length ?? 0,
    links: [...source.matchAll(/\]\(([^)]+)\)/g)].map((m) => new URL(m[1], folder).href).sort(),
  })
}

export function checkManual(manual) {
  const base = 'https://github.com/Sven-LI-sankyuu/QRS/blob/main/docs/manual/'
  for (const chapter of JSON.parse(readFileSync(join(manual, 'manifest.json'), 'utf8'))) {
    const file = chapter.slug + '.md'
    const source = readFileSync(join(manual, file), 'utf8')
    if (!/^# .+/.test(source)) throw new Error('手册原文缺少标题 ' + file)
    const expected = structure(source, base)
    for (const locale of chapter.translations ?? []) {
      const dir = locale.slice(0, 2)
      const path = join(manual, dir, file)
      const text = readFileSync(path, 'utf8')
      const title = text.match(/^# (.+)/)?.[1].trim()
      if (!title || title !== chapter.titles?.[locale] || text.trim() === source.trim()) {
        throw new Error('手册译文为空、与原文重复或标题不符 ' + path)
      }
      if (expected !== structure(text, base + dir + '/')) {
        throw new Error('手册小节、表格、图示或链接与原文不符 ' + path)
      }
    }
  }
}

export function checkBuildInputs() {
  checkMessages()
  const root = fileURLToPath(new URL('../../', import.meta.url))
  const configured = process.env.QRS_WORKSPACE && resolve(process.env.QRS_WORKSPACE)
  checkManual(join(root, 'docs/manual'))
  const inspected = new Set()
  function inspect(path) {
    const real = realpathSync(path)
    if (inspected.has(real)) return
    inspected.add(real)
    for (let dir = real; dir !== dirname(dir); dir = dirname(dir)) {
      if (dir === configured || existsSync(join(dir, 'qrs-workspace.json'))) {
        throw new Error(`网页构建输入位于用户工作区 ${path}`)
      }
    }
    if (relative(root, real).split(sep)[0] === '..') throw new Error(`网页输入越界 ${path}`)
    if (lstatSync(real).isDirectory()) {
      for (const child of readdirSync(real)) inspect(join(real, child))
    }
  }
  for (const name of ['frontend/src', 'frontend/server', 'frontend/scripts', 'frontend/public', 'frontend/vendor/next-shadcn-dashboard-starter/src', 'docs/manual', 'release/licenses']) {
    const path = resolve(root, name)
    if (existsSync(path)) inspect(path)
  }
}
