/** 在用户明确选择后，原子保存工作区、安装位置和可信回执摘要。 */
import { randomUUID } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { access, mkdir, realpath, rename, unlink, writeFile } from 'node:fs/promises'
import { isAbsolute, join } from 'node:path'
import { catalog, exists, home, identity, regular, selection, workspace } from './catalog.mjs'

const [install, directory, receipt] = process.argv.slice(2)
if (!directory || !isAbsolute(directory)) throw Error('需要工作区绝对路径')
const root = await realpath(directory)
const target = selection(root)
if (install === '--remove') {
  await unlink(target)
} else {
  if (!isAbsolute(install) || !receipt || await workspace({ cwd: root }) !== root) {
    throw Error('需指定已验安装、工作区根目录及可信回执摘要')
  }
  const source = await realpath(install)
  if (source === root || source.startsWith(root + '/') || root.startsWith(source + '/')) {
    throw Error('请将长期保留的安装与工作区分开')
  }
  const paths = JSON.parse(readFileSync(0, 'utf8'))
  if (paths.environment !== join(source, '.venv') ||
      paths.workspace !== root || !isAbsolute(paths.storage) || !isAbsolute(paths.runtime)) {
    throw Error('请使用本次工作区的 qrs workspace resolve 输出')
  }
  await access(join(source, '.venv/bin/python'), 1)
  await regular(join(source, 'frontend/dist/index.html'))
  const skills = await catalog(source, receipt)
  for (const dir of ['.agents', '.dsh']) {
    for (const name of skills.keys()) {
      const base = join(root, dir, 'skills', name)
      if (await exists(base + '.md') || await exists(join(base, 'SKILL.md'))) {
        throw Error('存在同名工作区指引，请核对实际生效来源 ' + name)
      }
    }
  }
  const binding = { root, source, receipt, identity: await identity(root), storage: paths.storage, runtime: paths.runtime }
  await mkdir(home(), { mode: 0o700, recursive: true })
  const pending = target + '.' + randomUUID()
  await writeFile(pending, JSON.stringify(binding), { flag: 'wx', mode: 0o600 })
  await rename(pending, target)
  console.log(JSON.stringify({ ...binding, skills: [...skills.keys()] }))
}
