import { msg } from '@/lib/i18n'
/** 访问能力由后端按真实入口下发，同一构建服务本地和公网。 */
import type { components } from '@/lib/api-types.generated'
export type RuntimeConfig = components['schemas']['RuntimeConfig']

let current: RuntimeConfig | undefined

export async function loadRuntimeConfig(): Promise<void> {
  const response = await fetch('/api/runtime-config', { cache: 'no-store' })
  if (!response.ok) throw new Error(msg('common.runtimeConfigurationRequestFailed', { v0: response.status }))
  const value: unknown = await response.json()
  if (
    !value ||
    typeof value !== 'object' ||
    !('access_mode' in value) ||
    !['workspace', 'public_readonly'].includes(String(value.access_mode)) ||
    !('allow_review' in value) ||
    typeof value.allow_review !== 'boolean' ||
    !('allow_writes' in value) ||
    typeof value.allow_writes !== 'boolean' ||
    !('login_required' in value) ||
    typeof value.login_required !== 'boolean' ||
    !('market_color_convention' in value) ||
    !['green_up', 'red_up'].includes(String(value.market_color_convention)) ||
    !('login_path' in value) ||
    !(value.login_path === null || typeof value.login_path === 'string')
  ) {
    throw new Error(msg('common.invalidRuntimeConfiguration'))
  }
  current = value as RuntimeConfig
}

export function runtimeConfig(): RuntimeConfig {
  if (!current) throw new Error(msg('common.runtimeConfigurationNotLoaded'))
  return current
}
