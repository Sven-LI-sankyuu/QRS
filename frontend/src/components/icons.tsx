/** 直接导出参考项目的统一图标映射。 */
export * from '../../vendor/next-shadcn-dashboard-starter/src/components/icons'

import qrsMark from './qrs-mark.svg?raw'

/** 逐字载入品牌规范的单色编织标志。 */
export function QrsMark({ className }: { className?: string }) {
  return <span className={`inline-block [&>svg]:size-full ${className ?? ''}`} dangerouslySetInnerHTML={{ __html: qrsMark }} />
}
