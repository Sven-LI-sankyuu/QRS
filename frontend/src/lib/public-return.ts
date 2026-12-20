/** 公网登录返回本站页面，拒绝协议、其他站点和登录循环。 */
import { runtimeConfig } from './runtime-config'

export function publicReturnPath(value: string | null) {
  if (
    !value?.startsWith('/') ||
    value.startsWith('//') ||
    [...value].some((character) => character === '\\' || character.charCodeAt(0) <= 31)
  )
    return '/'
  const url = new URL(value, window.location.origin)
  if (url.pathname.startsWith('//') || url.pathname === '/login' || /^\/api(?:\/|$)/.test(url.pathname))
    return '/'
  return url.pathname + url.search + url.hash
}

export function goToPublicLogin() {
  const target = publicReturnPath(window.location.pathname + window.location.search + window.location.hash)
  window.location.replace(`/login?${new URLSearchParams({ return_to: target })}`)
}

/** 页面共享失效信号，导航完成前也不再发起业务请求。 */
const session = new AbortController()
export const sessionEnd = session.signal
let checking: Promise<void> | undefined

function expire() {
  if (sessionEnd.aborted) return
  session.abort()
  goToPublicLogin()
}

export async function businessFetch(path: string, init: RequestInit = {}) {
  sessionEnd.throwIfAborted()
  const signal = init.signal ? AbortSignal.any([sessionEnd, init.signal]) : sessionEnd
  const response = await fetch(path, { ...init, signal })
  if (response.status === 401 && runtimeConfig().access_mode === 'public_readonly') expire()
  signal.throwIfAborted()
  return response
}

/** 流断开不能证明登录失效。仅接受同站入口明确的未登录响应。 */
export function confirmSession() {
  if (sessionEnd.aborted || runtimeConfig().access_mode !== 'public_readonly') return
  checking ??= fetch('/api/auth/session', {
    cache: 'no-store',
    signal: AbortSignal.any([sessionEnd, AbortSignal.timeout(5000)]),
  }).then(async (response) => {
    if (response.ok && (await response.json())?.authenticated === false) expire()
  }).catch(() => {
    // 离线或响应异常时由订阅方继续按断线处理。
  }).finally(() => {
    checking = undefined
  })
  return checking
}
