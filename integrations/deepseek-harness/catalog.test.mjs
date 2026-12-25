/** 离线模拟两次公开导出，验证目录变化与不可信引用。不加载宿主或模型。 */
import assert from 'node:assert/strict'
import { mkdir, mkdtemp, rm, symlink, writeFile } from 'node:fs/promises'
import { dirname, join, resolve } from 'node:path'
import { test } from 'node:test'
import { catalog, digest, workspace } from './catalog.mjs'

async function fixture(t) {
  const temp = resolve(import.meta.dirname, '../../temp')
  await mkdir(temp, { recursive: true })
  const root = await mkdtemp(join(temp, 'qrs-skills-'))
  t.after(() => rm(root, { recursive: true }))
  const files = []
  async function write(path, text, listed = true) {
    const file = join(root, path)
    await mkdir(dirname(file), { recursive: true })
    await writeFile(file, text)
    if (listed) files.push({ path, sha256: digest(text) })
    return file
  }
  async function skill(name, body = '', listed = true) {
    return write('.agents/skills/' + name + '/SKILL.md',
      '---\nname: ' + name + '\ndescription: 示例\n---\n' + body, listed)
  }
  async function inspect() {
    const receipt = JSON.stringify({ schema_version: '1.0', files })
    await write('release/export-receipt.json', receipt, false)
    return [...(await catalog(root, digest(receipt))).keys()]
  }
  await skill('qrs-workflow')
  await skill('qrs-data')
  return { root, files, inspect, skill, write }
}

test('仅发现回执内的研究方法，按同一份发布记录处理新增、改名、引用更新和移除', async t => {
  const { files, inspect, skill, write } = await fixture(t)
  const core = ['qrs-workflow', 'qrs-data']
  await skill('qrs-new')
  await skill('research-unlisted', '', false)
  assert.deepEqual(await inspect(), core)
  await skill('research-old', '[资源](refs/info.md)')
  await assert.rejects(inspect, /缺少已发布引用/)
  const path = '.agents/skills/research-old/refs/info.md'
  await write(path, 'v1')
  assert.deepEqual(await inspect(), [...core, 'research-old'])
  await write(path, 'v2', false)
  await assert.rejects(inspect, /摘要/)
  files.pop()
  await write(path, 'v2')
  assert.deepEqual(await inspect(), [...core, 'research-old'])
  files.splice(3)
  await skill('research-new', 'v2')
  assert.deepEqual(await inspect(), [...core, 'research-new'])
  files.pop()
  assert.deepEqual(await inspect(), core)
})

test('重复、越界、替换为链接、指引缺失均中止', async t => {
  const { files, inspect, skill, write, root } = await fixture(t)
  files.push(files[0])
  await assert.rejects(inspect, /重复/)
  files.pop()
  files.push({ path: '../outside', sha256: digest('') })
  await assert.rejects(inspect, /非法/)
  files.pop()
  const path = await skill('research-sample')
  await rm(path)
  await symlink(join(root, files[0].path), path)
  await assert.rejects(inspect, /链接/)
  files.pop()
  await write('.agents/skills/research-sample-two/SKILL.md', '---\nname: qrs-data\n---')
  await assert.rejects(inspect, /名称/)
  files.splice(1)
  await assert.rejects(inspect, /核心/)
})

test('只允许本地最近的独立 Git 工作区和规范化的子目录', async t => {
  const { root, write } = await fixture(t)
  const cwd = join(root, '中文 策略')
  await mkdir(cwd)
  await mkdir(join(root, '.git'))
  assert.equal(await workspace({ cwd }), undefined)
  await write('qrs-workspace.json', '{"schema_version":"1.0"}')
  await symlink(cwd, join(root, 'alias'))
  assert.equal(await workspace({ cwd: join(root, 'alias') }), root)
  assert.equal(await workspace({ cwd, host: 'remote' }), undefined)
  await mkdir(join(cwd, '.git'))
  assert.equal(await workspace({ cwd }), undefined)
  await write('中文 策略/qrs-workspace.json', '{"schema_version":"old"}')
  await assert.rejects(() => workspace({ cwd }), /核查/)
})
