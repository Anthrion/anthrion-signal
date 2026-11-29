import { afterEach, describe, expect, test, vi } from 'vitest'
import {
  BoundedCache,
  currentMarketPaths,
  fetchJSON,
  isCurrentFeed,
  loadManifest,
  loadPages,
  loadProcedureHistory,
  mergeSignalPages,
  recordDetail,
  safeDataPath,
} from './dataClient'
import type { SignalPage } from './dataClient'

async function gzip(body: string) {
  return new Uint8Array(
    await new Response(
      new Blob([body]).stream().pipeThrough(new CompressionStream('gzip')),
    ).arrayBuffer(),
  )
}
import type { Dataset } from './types'
import { recordDataset } from '../tests/fixtures/record'
import { awardMarketPaths } from './useAwardHistory'
import { validBuyerPage } from './useBuyerHistory'

test('the compressed bootstrap loads directly and shared record bundles retain exact identities', async () => {
  const manifest = {
    ...dataset,
    signals: [],
    current_feed: { version: '1.0', markets: {}, records: {} },
  }
  const body = await gzip(JSON.stringify(manifest))
  const fetcher = vi.fn().mockResolvedValue(new Response(body))
  vi.stubGlobal('fetch', fetcher)
  expect(await loadManifest(new AbortController().signal, '/signal/')).toEqual(manifest)
  expect(fetcher).toHaveBeenCalledTimes(1)
  expect(fetcher.mock.calls[0][0]).toBe('/signal/data/manifest.json.gz')
  const url = 'records/bucket-ab-000-0123456789abcdef.json.gz'
  const first = { ...dataset.signals[0], id: 'first' }
  const second = { ...first, id: 'second', title: 'Original second record' }
  const bucket = {
    schema_version: '1.0',
    records: { first: { signal: first }, second: { signal: second } },
  }
  expect(
    isCurrentFeed({
      version: '1.0',
      markets: {},
      records: {
        first: { url, markets: ['GB'], view: 'opportunities' },
        second: { url, markets: ['GB'], view: 'awards' },
      },
    }),
  ).toBe(true)
  expect(recordDetail(bucket, 'second')?.signal).toEqual(second)
  expect(recordDetail(bucket, 'missing')).toBeNull()
})

const record = recordDataset({} as Dataset).signals[0]
const path = 'current/GB-0123456789abcdef.json'
const page: SignalPage = {
  schema_version: '1.0',
  signals: [{ ...record, search_text: record.description }],
}
const dataset: Dataset = {
  ...recordDataset({} as Dataset),
  schema_version: '1.0',
  sources: [],
  capabilities: [],
  evidence_catalog: {},
  markets: {},
  translations: {},
}

test('procedure history loads in order and rejects incomplete and misidentified parts', async () => {
  const procedureId = 'proc_fixture'
  const signal = { ...record, procedure_id: procedureId, procedure_history: [] }
  const versions = ['first', 'second'].map((id) => ({
    signal_id: id,
    title: 'Published notice',
    status: 'complete',
    source_url: 'https://example.org/notice',
    lot_ids: [],
  }))
  const parts = versions.map((_, index) => ({
    url: `procedures/${procedureId}-${String(index).repeat(16)}.json.gz`,
    count: 1,
  }))
  const entry = recordDetail(
    { schema_version: '1.0', signal, procedure_history_ref: { count: 2, parts } },
    signal.id,
  )!
  const files = new Map(
    parts.map((part, index) => [
      part.url,
      { schema_version: '1.0', procedure_id: procedureId, records: [versions[index]] },
    ]),
  )
  const read = vi.fn(async (path: string) => files.get(path))
  await expect(loadProcedureHistory(entry, read)).resolves.toEqual({
    ...signal,
    procedure_history: versions,
  })
  expect(read.mock.calls).toEqual(parts.map((part) => [part.url]))
  files.set(parts[1].url, { ...files.get(parts[1].url)!, procedure_id: 'different' })
  await expect(loadProcedureHistory(entry, read)).rejects.toThrow('Invalid procedure history part')
  files.delete(parts[1].url)
  await expect(loadProcedureHistory(entry, read)).rejects.toThrow('Invalid procedure history part')
})

afterEach(() => vi.unstubAllGlobals())
describe('versioned static data', () => {
  test('bounded cache evicts least recently used values and never retains an oversized page', () => {
    const cache = new BoundedCache<number>(2, 10)
    cache.set('a', 1, 3)
    cache.set('b', 2, 3)
    cache.get('a')
    cache.set('c', 3, 3)
    expect(cache.get('b')).toBeUndefined()
    expect(cache.get('a')).toBe(1)
    cache.set('huge', 99, 11)
    expect(cache.size).toBe(2)
    expect(cache.get('huge')).toBeUndefined()
  })
  test('downloaded pages use their decoded size without serializing a second copy for cache admission', async () => {
    const body = JSON.stringify({ title: 'Bürgerportal — Québec', padding: 'x'.repeat(256) })
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(body)))
    const parsed = await fetchJSON(
      'awards/GB-0123456789abcdef.json.gz',
      new AbortController().signal,
      '/',
    )
    const stringify = vi.spyOn(JSON, 'stringify')
    try {
      const cache = new BoundedCache(2, body.length * 2)
      cache.set('fits', parsed)
      expect(cache.get('fits')).toBe(parsed)
      const small = new BoundedCache(2, body.length * 2 - 1)
      small.set('too-large', parsed)
      expect(small.size).toBe(0)
      expect(stringify).not.toHaveBeenCalled()
    } finally {
      stringify.mockRestore()
    }
  })
  test('All markets loads all required search shards and deduplicates overlapping Nordic records', () => {
    const current_feed = {
      version: '1.0',
      markets: {
        GB: { url: path, count: 1 },
        FI: { url: 'current/FI-1123456789abcdef.json', count: 1 },
        NORDICS: { url: 'current/NORDICS-2123456789abcdef.json', count: 1 },
      },
      records: {},
    }
    expect(currentMarketPaths({ ...dataset, current_feed }, '')).toHaveLength(2)
    expect(currentMarketPaths({ ...dataset, current_feed }, 'FI')).toEqual([
      current_feed.markets.FI.url,
    ])
    expect(mergeSignalPages([page, page]).signals).toEqual(page.signals)
    expect(
      awardMarketPaths(
        {
          ...dataset,
          award_history: { NORDICS: { url: 'awards/NORDICS-0123456789abcdef.json', count: 1 } },
        },
        'FI',
      ),
    ).toHaveLength(1)
  })
  test('UK&I loads the existing UK and Irish shards once, while each country stays independent', () => {
    const current_feed = {
      version: '1.0',
      markets: {
        GB: { url: path, count: 1 },
        IE: { url: 'current/IE-1123456789abcdef.json', count: 1 },
      },
      records: {},
    }
    const data = { ...dataset, current_feed }
    expect(currentMarketPaths(data, 'UKI')).toEqual([path, current_feed.markets.IE.url])
    expect(currentMarketPaths(data, 'GB')).toEqual([path])
    expect(currentMarketPaths(data, 'IE')).toEqual([current_feed.markets.IE.url])
    expect(currentMarketPaths(data, '')).toHaveLength(2)
    expect(
      awardMarketPaths(
        {
          ...dataset,
          award_history: {
            GB: { url: 'awards/GB-0123456789abcdef.json', count: 1 },
            IE: { url: 'awards/IE-1123456789abcdef.json', count: 1 },
          },
        },
        'UKI',
      ),
    ).toHaveLength(2)
  })
  test('hashed paths cannot escape the published data directory or switch origin', () => {
    for (const candidate of [
      '../secret.json',
      'https://elsewhere.test/a',
      '/current/GB-0123456789abcdef.json',
      'current/GB-0123456789abcdef.json?x=1',
      'current/%2e%2e/GB-0123456789abcdef.json',
    ])
      expect(() => safeDataPath(candidate, 'current')).toThrow()
    expect(safeDataPath(path, 'current')).toBe(path)
  })
  test('an older deployment without a manifest remains usable', async () => {
    const fetcher = vi
      .fn()
      .mockResolvedValueOnce({ ok: false, status: 404 })
      .mockResolvedValueOnce({ ok: false, status: 404 })
      .mockResolvedValueOnce({ ok: true, json: async () => dataset })
    vi.stubGlobal('fetch', fetcher)
    expect(await loadManifest(new AbortController().signal, '/signal/')).toEqual(dataset)
    expect(fetcher.mock.calls.map((call) => call[0])).toEqual([
      '/signal/data/manifest.json.gz',
      '/signal/data/manifest.json',
      '/signal/data/current.json',
    ])
  })
  test('compressed history selects the requested record, preserves Unicode and accepts HTTP-decoded content', async () => {
    const url = 'history/abc-0123456789abcdef.json.gz'
    const payload = {
      schema_version: '1.0',
      records: {
        first: { signal: { ...record, id: 'first', title: 'Other notice' } },
        second: { signal: { ...record, id: 'second', title: 'Portail français' } },
      },
    }
    const body = JSON.stringify(payload)
    for (const bytes of [await gzip(body), new TextEncoder().encode(body)]) {
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(bytes)))
      const result = await fetchJSON(url, new AbortController().signal, '/')
      expect(recordDetail(result, 'second')?.signal.title).toBe('Portail français')
      expect(recordDetail(result, 'missing')).toBeNull()
      expect(recordDetail({ schema_version: '1.0', signal: record }, record.id)?.signal).toEqual(
        record,
      )
    }
    expect(
      isCurrentFeed({
        version: '1.0',
        markets: {},
        records: {
          second: { url, markets: ['FR'], view: 'history' },
        },
      }),
    ).toBe(true)
    expect(
      isCurrentFeed({
        version: '1.0',
        markets: {},
        records: {
          second: { url, markets: ['FR'], view: 'opportunities' },
        },
      }),
    ).toBe(false)
  })
  test('corrupt and oversized compressed history cannot be decoded into an unbounded page', async () => {
    const url = 'history/abc-0123456789abcdef.json.gz'
    for (const bytes of [
      new Uint8Array([0x1f, 0x8b, 0]),
      await gzip('x'.repeat(16 * 1024 * 1024 + 1)),
    ]) {
      vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(bytes)))
      await expect(fetchJSON(url, new AbortController().signal, '/')).rejects.toThrow()
    }
  })
  test('all compressed public families preserve source, translation and search text', async () => {
    const signal = { ...record, title: 'Bürgerportal — Québec', search_text: 'unabridged search' }
    const payload = { ...page, signals: [signal], translations: { retained: { title: 'English' } } }
    const body = JSON.stringify(payload)
    for (const url of [
      'current/GB-0123456789abcdef.json.gz',
      'awards/DACH-0123456789abcdef.json.gz',
      'records/sig_example-0123456789abcdef.json.gz',
      'buyers/buyer_example-0123456789abcdef.json.gz',
      'current.json.gz',
    ]) {
      for (const bytes of [await gzip(body), new TextEncoder().encode(body)]) {
        vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response(bytes)))
        expect(await fetchJSON(url, new AbortController().signal, '/')).toEqual(payload)
      }
    }
    vi.stubGlobal('fetch', vi.fn())
    await expect(
      fetchJSON('../outside.json.gz', new AbortController().signal, '/'),
    ).rejects.toThrow()
    expect(fetch).not.toHaveBeenCalled()
  })
  test('missing plain complete feed loads its compressed replacement', async () => {
    vi.stubGlobal(
      'fetch',
      vi
        .fn()
        .mockResolvedValueOnce(new Response('', { status: 404 }))
        .mockResolvedValueOnce(new Response(await gzip(JSON.stringify(dataset)))),
    )
    expect(await fetchJSON('current.json', new AbortController().signal, '/')).toEqual(dataset)
  })
  test('cancelled market requests cannot populate caches after their response arrives', async () => {
    let deliver: (value: unknown) => void = () => {}
    vi.stubGlobal(
      'fetch',
      vi.fn(
        () =>
          new Promise((resolve) => {
            deliver = resolve
          }),
      ),
    )
    const controller = new AbortController()
    const cache = new BoundedCache<SignalPage>()
    const loading = loadPages([path], 'current', controller.signal, cache, '/')
    controller.abort()
    deliver({ ok: true, json: async () => page })
    await expect(loading).rejects.toMatchObject({ name: 'AbortError' })
    expect(cache.size).toBe(0)
  })
  test('a failed search shard rejects the complete result instead of returning misleading partial counts', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue({ ok: false, status: 503 }))
    await expect(
      loadPages([path], 'current', new AbortController().signal, new BoundedCache(), '/'),
    ).rejects.toThrow('503')
  })
  test('buyer pages must match the requested identity and preserve histories beyond fifty entries', () => {
    const records = Array.from({ length: 75 }, (_, i) => ({
      signal_id: `s-${i}`,
      title: 'Procurement',
      status: 'awarded',
      source_url: 'https://example.gov/notice',
      lot_ids: [],
    }))
    const buyerPage = { schema_version: '1.0', buyer_id: 'buyer-one', records }
    expect(validBuyerPage(buyerPage, 'buyer-one')).toBe(true)
    expect(validBuyerPage(buyerPage, 'buyer-two')).toBe(false)
    expect(records).toHaveLength(75)
  })
})
