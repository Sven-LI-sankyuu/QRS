/** 构建与逐页入口共用路径校验，拒绝外部 URL、查询参数和路径穿越。 */
export function pagesBase(value = '/QRS/') {
  if (!/^\/(?:[A-Za-z0-9_-]+\/)*$/.test(value)) {
    throw new Error('QRS_PAGES_BASE 必须是 / 或 /QRS/ 形式的绝对目录路径')
  }
  return value
}
