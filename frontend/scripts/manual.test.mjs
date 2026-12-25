/** 用独立的小章节验证译本构建边界，不依赖用户工作区。 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { checkManual } from '../server/check-build-inputs.mjs'

test('未声明的语言不读取文件，已声明的语言必须有独立正文、对应小节和链接', (t) => {
  const folder = mkdtempSync(join(tmpdir(), 'manual-'))
  t.after(() => rmSync(folder, { recursive: true, force: true }))
  const manifest = join(folder, 'manifest.json')
  const chapter = { slug: 'intro', title: '入门' }
  const original = '# 入门\n\n## 研究\n\n[下一章](/docs/next)'
  writeFileSync(join(folder, 'intro.md'), original)
  writeFileSync(manifest, JSON.stringify([chapter]))
  checkManual(folder)
  mkdirSync(join(folder, 'en'))
  const path = join(folder, 'en/intro.md')
  writeFileSync(manifest, JSON.stringify([
    { ...chapter, translations: ['en-US'], titles: { 'en-US': 'Start' } },
  ]))
  assert.throws(() => checkManual(folder), { code: 'ENOENT' })
  const translated = '# Start\n\n## Research\n\n[Next](/docs/next)'
  for (const invalid of [' ', original, translated.replace('##', '###'), translated.replace('next', 'lost')]) {
    writeFileSync(path, invalid)
    assert.throws(() => checkManual(folder), /手册/)
  }
  writeFileSync(path, translated)
  checkManual(folder)
})
