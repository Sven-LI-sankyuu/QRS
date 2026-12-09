/** 统一状态只做中文标签转换，状态判断由后端投影负责。 */
export const lifecycleLabels = { active: '持续交易', paused: '已暂停', ended: '已结束' }
export const gateLabels = { armed: '允许下单', disarmed: '下单关闭', blocked: '下单受限' }
export const healthLabels = { ok: '观察正常', degraded: '存在故障', stale: '观察过期', offline: '观察离线' }
