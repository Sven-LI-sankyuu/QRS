/** 从已选公开安装的回执核对研究资源。发现阶段只读普通文件。 */
import { createHash } from 'node:crypto'
import { lstat, readFile, realpath, stat } from 'node:fs/promises'
import { homedir } from 'node:os'
import { dirname, isAbsolute, join, relative, resolve } from 'node:path'

const research = /^\.agents\/skills\/(qrs-workflow|qrs-data|research-[a-z0-9]+(?:-[a-z0-9]+)*)\/(.+)$/
export const digest = bytes => createHash('sha256').update(bytes).digest('hex')
export const home = () => join(process.env.DSH_HOME || join(homedir(), '.dsh'), 'qrs')
export const selection = root => join(home(), digest(root) + '.json')

export async function regular(path) {
  if ((await realpath(path)) !== path || !(await lstat(path)).isFile()) {
    throw Error('拒绝链接或非普通文件 ' + path)
  }
  return readFile(path)
}

export async function catalog(root, receiptHash, selected) {
  const receipt = await regular(join(root, 'release/export-receipt.json'))
  if (digest(receipt) !== receiptHash) throw Error('公开回执变更，请核实来源后重新绑定')
  const { schema_version, files } = JSON.parse(receipt)
  if (schema_version !== '1.0' || !Array.isArray(files)) throw Error('发行回执格式不支持')
  const entries = new Map()
  const skills = new Map()
  for (const { path, sha256 } of files) {
    if (relative(root, resolve(root, path)) !== path || path.startsWith('..') || path.includes('\\') ||
        entries.has(path) || !/^[a-f0-9]{64}$/.test(sha256)) throw Error('非法或重复的发行记录 ' + path)
    entries.set(path, sha256)
    const match = research.exec(path)
    if (match?.[2] === 'SKILL.md') skills.set(match[1], { path: join(root, path), sha256 })
  }
  for (const name of ['qrs-workflow', 'qrs-data']) {
    if (!skills.has(name)) throw Error('缺少核心研究指引 ' + name)
  }
  const checked = new Set()
  async function verify(path) {
    if (checked.has(path)) return
    if (!entries.has(path)) throw Error('缺少已发布引用 ' + path)
    const data = await regular(join(root, path))
    if (digest(data) !== entries.get(path)) throw Error('发行摘要不匹配 ' + path)
    checked.add(path)
    if (!research.test(path) || !path.endsWith('.md')) return
    const body = data.toString()
    if (research.exec(path)[2] === 'SKILL.md' && !body.match(/^---\r?\n([\s\S]*?)\r?\n---/u)?.[1]
      .split(/\r?\n/).some(line => line.trim() === 'name: ' + research.exec(path)[1])) {
      throw Error('研究指引名称不一致 ' + path)
    }
    for (const [, link] of body.matchAll(/\]\(([^)#\s]+)(?:#[^)]*)?\)/g)) {
      if (!/^(?:https?:|mailto:)/i.test(link)) {
        await verify(relative(root, resolve(root, dirname(path), decodeURIComponent(link))))
      }
    }
  }
  for (const path of entries.keys()) {
    const item = research.exec(path)
    if (item && (!selected || item[1] === selected)) await verify(path)
  }
  return skills
}

/** 以实际目录为界，嵌套仓库、无效标记及远端执行主机均不得继承绑定。 */
export async function workspace({ cwd, host }) {
  if (host !== undefined || !cwd || !isAbsolute(cwd)) return
  let path = await realpath(cwd)
  while (dirname(path) !== path) {
    const marker = join(path, 'qrs-workspace.json')
    const git = join(path, '.git')
    if (await exists(marker)) {
      const data = JSON.parse(await regular(marker))
      if (data?.schema_version !== '1.0' || !(await exists(git))) throw Error('请核查 QRS 工作区与 Git 根')
      return path
    }
    if (await exists(git)) return
    path = dirname(path)
  }
}

export async function exists(path) {
  try {
    await lstat(path)
    return true
  } catch (error) {
    if (error.code !== 'ENOENT') throw error
    return false
  }
}

export async function identity(root) {
  const { dev, ino } = await stat(root, { bigint: true })
  const mapping = join(root, '.qrs/paths.json')
  return [dev, ino, await exists(mapping) ? digest(await regular(mapping)) : 'default'].join('/')
}

// 公开导出在暂存区检查实际资源，不需要安装 DSH。
if (import.meta.main) {
  const root = resolve(process.argv[2])
  const receipt = await regular(join(root, 'release/export-receipt.json'))
  const skills = await catalog(root, digest(receipt))
  console.log(JSON.stringify([...skills.keys()]))
}
