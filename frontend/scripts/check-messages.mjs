/** 两个构建入口共同核对四语资源、调用参数、复数和允许的回退。 */
import { readFileSync, readdirSync } from 'node:fs'
import { join } from 'node:path'
import { fileURLToPath } from 'node:url'
import ts from 'typescript'

const source = fileURLToPath(new URL('../src/', import.meta.url))
const sharedJapanese = new Set([
  '当期 Rank IC',
  '当期 Pearson IC',
  'IC 方向一致率',
  'Rank IC 方向一致率',
  '{{count}} 期',
  '最新',
  '更新中',
  '成功',
  ' 秒',
  '当日',
  '数量',
  '正常',
  '方向一致率',
  '用途',
  '禁止',
  '免除',
  '研究',
  '序章',
  '重要',
  '警告',
  '操作者',
  '因子',
  '因子研究',
  '入金 / 出金',
  '入金',
  '出金',
])

export function readMessages() {
  const catalogs = {}
  for (const lang of ['zh', 'en', 'ja', 'ko', 'plain']) {
    const path = join(source, 'lib/i18n/messages', lang)
    const entries = {}
    for (const file of readdirSync(path)) {
      const group = JSON.parse(readFileSync(join(path, file), 'utf8'))
      for (const [key, text] of Object.entries(group)) {
        if (Object.hasOwn(entries, key)) throw Error('重复消息 ' + key)
        entries[key] = text
      }
    }
    catalogs[lang] = entries
  }
  return catalogs
}

function parameters(text) {
  return [...new Set([...text.matchAll(/{{(\w+)}}/g)].map((m) => m[1]))].sort().join(',')
}

export function validateMessages(catalogs) {
  const { zh, en } = catalogs
  for (const key of Object.keys(zh)) {
    if (!en[key]) throw Error('缺少英文 ' + key)
    if (key.endsWith('_other') && !en[key.replace(/_other$/, '_one')]) throw Error('缺少英文单数 ' + key)
  }
  for (const [lang, entries] of Object.entries(catalogs)) {
    for (const [key, text] of Object.entries(entries)) {
      const original = zh[lang === 'en' ? key.replace(/_one$/, '_other') : key]
      if (!original || typeof text !== 'string' || !text.trim()) throw Error('中文缺键或空消息 ' + lang + key)
      if (parameters(original) !== parameters(text)) throw Error('消息参数不一致 ' + lang + key)
      if (lang !== 'zh' && original === text && !(lang === 'ja' && sharedJapanese.has(text)))
        throw Error('重复中文 ' + lang + key)
    }
  }
}

export function checkMessages() {
  const catalogs = readMessages()
  validateMessages(catalogs)
  const used = new Set()
  for (const file of readdirSync(source, { recursive: true })) {
    if (!/\.tsx?$/.test(file) || file.endsWith('generated.ts')) continue
    const code = readFileSync(join(source, file), 'utf8')
    if (!code.includes('msg(')) continue
    if (file === 'lib/format.ts') {
      for (const [, key] of code.matchAll(/^ {2}[a-zA-Z_]+: '([a-zA-Z]+\.\w+)',/gm)) {
        if (!catalogs.zh[key]) throw Error('未知标签 ' + key)
        used.add(key)
      }
    }
    const ast = ts.createSourceFile(file, code, ts.ScriptTarget.Latest, true)
    function visit(node) {
      if (ts.isCallExpression(node) && node.expression.getText() === 'msg') {
        const [id, args] = node.arguments
        if (file === 'lib/format.ts' && id.getText() === 'labelKeys[value]') return
        if (!ts.isStringLiteral(id)) throw Error('需要静态消息键 ' + file)
        const key = id.text
        const plural = catalogs.zh[key + '_other']
        const original = plural || catalogs.zh[key]
        if (!original) throw Error('未知消息 ' + file + ' ' + key)
        const expected = new Set(parameters(original).split(',').filter(Boolean))
        if (plural) expected.add('count')
        const actual = args ? args.properties.map((p) => p.name.getText()).sort() : []
        if (actual.join(',') !== [...expected].sort().join(','))
          throw Error('调用参数不符 ' + file + ' ' + key)
        used.add(plural ? key + '_other' : key)
      }
      ts.forEachChild(node, visit)
    }
    visit(ast)
  }
  const report = {}
  for (const lang of ['en', 'ja', 'ko']) {
    const keys = Object.keys(catalogs.zh)
    report[lang] = {
      translated: keys.filter((key) => catalogs[lang][key]),
      fallback: keys.filter((key) => !catalogs[lang][key]),
    }
  }
  return { used: [...used], report }
}
