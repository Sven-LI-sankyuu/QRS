/** 公网登录返回本站页面，拒绝协议、其他站点和登录循环。 */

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
