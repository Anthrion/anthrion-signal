import { useEffect, useRef, useState } from 'react'
import { BoundedCache, fetchJSON, safeDataPath } from './dataClient'
import type { HistoryRecord, Signal } from './types'

interface BuyerPage {
  schema_version: string
  buyer_id: string
  buyer_name: string
  identity_basis: string
  records: HistoryRecord[]
}
interface BuyerIndex extends Omit<BuyerPage, 'records'> {
  parts: { url: string; count: number }[]
  records?: never
}
export function validBuyerPage(value: unknown, buyerId: string): value is BuyerPage {
  const page = value as BuyerPage | null
  return (
    !!page &&
    page.schema_version === '1.0' &&
    page.buyer_id === buyerId &&
    !('parts' in page) &&
    Array.isArray(page.records) &&
    page.records.every(
      (record) =>
        !!record &&
        ['signal_id', 'title', 'status', 'source_url'].every(
          (key) => typeof record[key as keyof HistoryRecord] === 'string',
        ) &&
        Array.isArray(record.lot_ids),
    )
  )
}
function buyerEntry(value: unknown, buyerId: string) {
  const bucket = value as { schema_version?: string; buyers?: Record<string, unknown> } | null
  return bucket?.schema_version === '1.0' && bucket.buyers ? bucket.buyers[buyerId] : value
}
export function buyerPage(value: unknown, buyerId: string): BuyerPage | null {
  const page = buyerEntry(value, buyerId)
  return validBuyerPage(page, buyerId) ? page : null
}
export async function readBuyerHistory(
  path: string,
  buyerId: string,
  expectedCount: number | undefined,
  read: (path: string) => Promise<unknown>,
  cache?: BoundedCache<unknown>,
): Promise<HistoryRecord[]> {
  const load = (relative: string) => cache?.get(relative) ?? read(relative)
  const value = await load(safeDataPath(path, 'buyers'))
  const page = buyerPage(value, buyerId)
  if (page) {
    if (expectedCount !== undefined && page.records.length !== expectedCount)
      throw new Error('Incomplete buyer history')
    cache?.set(path, value)
    return page.records
  }
  const index = buyerEntry(value, buyerId) as BuyerIndex | null
  if (
    index?.schema_version !== '1.0' ||
    index.buyer_id !== buyerId ||
    'records' in index ||
    !Array.isArray(index.parts) ||
    index.parts.length < 2
  )
    throw new Error('Invalid buyer history')
  const paths = new Set([path])
  let count = 0
  for (const part of index.parts) {
    if (
      typeof part?.url !== 'string' ||
      !part.url.startsWith(`buyers/${buyerId}-`) ||
      paths.has(part.url) ||
      !Number.isSafeInteger(part.count) ||
      part.count < 1
    )
      throw new Error('Invalid buyer history part')
    safeDataPath(part.url, 'buyers')
    paths.add(part.url)
    count += part.count
  }
  if (!Number.isSafeInteger(count) || (expectedCount !== undefined && count !== expectedCount))
    throw new Error('Incomplete buyer history')
  const records: HistoryRecord[] = []
  for (const part of index.parts) {
    const page = await load(part.url)
    if (
      !validBuyerPage(page, buyerId) ||
      page.identity_basis !== index.identity_basis ||
      page.records.length !== part.count
    )
      throw new Error('Invalid buyer history part')
    for (const record of page.records) records.push(record)
    cache?.set(part.url, page)
  }
  cache?.set(path, value)
  return records
}
export function useBuyerHistory(signal: Signal | null | undefined, active = true) {
  const cache = useRef(new BoundedCache<unknown>(10, 16 * 1024 * 1024))
  const [attempt, setAttempt] = useState(0)
  const [result, setResult] = useState<{ key: string; records: HistoryRecord[]; error: string }>({
    key: '',
    records: [],
    error: '',
  })
  const path = active ? signal?.buyer_history_ref?.url || '' : ''
  const buyerId = signal?.buyer_id || ''
  const key = `${buyerId}|${path}`
  const expectedCount = signal?.buyer_history_ref?.count
  useEffect(() => {
    if (!active || !path || !buyerId) return
    const controller = new AbortController()
    const load = async () => {
      try {
        const records = await readBuyerHistory(
          path,
          buyerId,
          expectedCount,
          (relative) => fetchJSON(relative, controller.signal),
          cache.current,
        )
        if (!controller.signal.aborted) setResult({ key, records, error: '' })
      } catch {
        if (!controller.signal.aborted)
          setResult({
            key,
            records: [],
            error: 'The buyer history is temporarily unavailable. Refresh the feed and try again.',
          })
      }
    }
    void load()
    return () => controller.abort()
  }, [active, path, buyerId, key, expectedCount, attempt])
  const current = result.key === key
  return {
    records: !active ? [] : path ? (current ? result.records : []) : signal?.buyer_history || [],
    loading: active && !!path && !!buyerId && !current,
    error:
      path && !buyerId
        ? 'The buyer identity could not be verified.'
        : path && current
          ? result.error
          : '',
    count: signal?.buyer_history_ref?.count ?? signal?.buyer_history?.length ?? 0,
    identityBasis:
      signal?.buyer_history_ref?.identity_basis || signal?.buyer_identity_basis || 'unknown',
    retry: () => {
      setResult({ key: '', records: [], error: '' })
      setAttempt((v) => v + 1)
    },
  }
}
