export function researchOutputKeys(
  parameters: Record<string, unknown> | undefined,
  fallback: string[],
): string[] {
  const keys = [...fallback]
  if (!parameters) return keys
  for (const collectionName of ['factors', 'combinations']) {
    const collection = parameters[collectionName]
    if (!Array.isArray(collection)) continue
    for (const raw of collection) {
      if (typeof raw !== 'object' || raw === null) continue
      const item = raw as Record<string, unknown>
      const key = typeof item.output_key === 'string' ? item.output_key : item.factor_key
      if (typeof key === 'string' && !keys.includes(key)) keys.push(key)
      if (collectionName !== 'combinations' || typeof item.output_key !== 'string') continue
      const ablation = item.ablation
      if ((ablation === 'equal_weight' || ablation === 'all') && !keys.includes(`${item.output_key}_equal`))
        keys.push(`${item.output_key}_equal`)
      if (ablation !== 'leave_one_out' && ablation !== 'all') continue
      const componentKeys =
        item.weights && typeof item.weights === 'object'
          ? Object.keys(item.weights)
          : Array.isArray(item.factor_keys)
            ? item.factor_keys.filter((component): component is string => typeof component === 'string')
            : []
      for (const componentKey of componentKeys) {
        const ablationKey = `${item.output_key}_without_${componentKey}`
        if (!keys.includes(ablationKey)) keys.push(ablationKey)
      }
    }
  }
  return keys
}
