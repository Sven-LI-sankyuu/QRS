import { checkMessages } from '../scripts/check-messages.mjs'
/** 核对网页打包实际读取的源码、静态资源、手册与许可目录。 */
import { existsSync, lstatSync, readdirSync, readFileSync, realpathSync } from 'node:fs'
import { dirname, join, relative, resolve, sep } from 'node:path'
import { fileURLToPath } from 'node:url'

export function checkBuildInputs() {
  checkMessages()
  const root = fileURLToPath(new URL('../../', import.meta.url))
  const configured = process.env.QRS_WORKSPACE && resolve(process.env.QRS_WORKSPACE)
  const manual = join(root, 'docs/manual')
  for (const chapter of JSON.parse(readFileSync(join(manual, 'manifest.json'), 'utf8'))) {
    for (const locale of chapter.translations ?? []) {
      const path = join(manual, locale.slice(0, 2), chapter.slug + '.md')
      if (!readFileSync(path, 'utf8').trim()) throw new Error('手册译文为空 ' + path)
    }
  }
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
