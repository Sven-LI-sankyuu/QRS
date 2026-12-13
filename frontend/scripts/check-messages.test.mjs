/** 使用与构建相同的真实资源验证损坏样本与各语言独立回退。 */
import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createInstance } from 'i18next'
import { checkMessages, readMessages, validateMessages } from './check-messages.mjs'

test('消息与调用均可解析，中文、英文、复数及参数破坏均被拦截', () => {
  checkMessages()
  for (const mutate of [
    (d) => delete d.zh['terms.settings'],
    (d) => delete d.en['terms.settings'],
    (d) => delete d.en['common.errors_one'],
    (d) => delete d.en['common.errors_other'],
    (d) => {
      d.en['common.errors_one'] = '{{amount}} error'
    },
    (d) => {
      d.ja['terms.settings'] = ''
    },
    (d) => {
      d.ko['terms.settings'] = d.zh['terms.settings']
    },
  ]) {
    const messages = readMessages()
    mutate(messages)
    assert.throws(() => validateMessages(messages))
  }
})

test('日语和韩语独立缺译时按英文单复数整句回退', async () => {
  for (const missing of [['ja'], ['ko'], ['ja', 'ko']]) {
    const data = readMessages()
    for (const lang of missing) delete data[lang]['common.errors_other']
    const engine = createInstance()
    await engine.init({
      resources: Object.fromEntries(
        Object.entries(data).map(([lang, translation]) => [lang, { translation }]),
      ),
      fallbackLng: 'en',
      keySeparator: false,
    })
    for (const lng of ['ja', 'ko']) {
      for (const count of [1, 2]) {
        const text = engine.t('common.errors', { lng, count })
        assert.equal(
          text,
          missing.includes(lng)
            ? count === 1
              ? '1 error'
              : '2 errors'
            : lng === 'ja'
              ? '障害 ' + count + ' 件'
              : '오류 ' + count + '건',
        )
      }
    }
  }
})
