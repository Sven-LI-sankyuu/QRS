/** 入口只负责并行获取访问配置与应用代码。两者齐备后才允许读取业务数据。 */
async function start() {
  const [response, { mount }] = await Promise.all([
    fetch('/api/runtime-config', { cache: 'no-store' }),
    import('./bootstrap'),
  ])
  await mount(response)
}

void start().catch(async (error: unknown) => {
  console.error(error)
  const { msg } = await import('@/lib/i18n')
  const root = document.getElementById('root')
  if (root) root.textContent = msg('common.failedToLoadRuntimeConfiguration')
})
