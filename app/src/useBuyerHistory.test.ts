import { expect, test, vi } from 'vitest'
import { buyerPage, readBuyerHistory } from './useBuyerHistory'

const history = (buyer_id: string) => ({
  schema_version: '1.0',
  buyer_id,
  buyer_name: buyer_id,
  identity_basis: 'source',
  records: [
    {
      signal_id: buyer_id,
      title: 'Original title',
      status: 'active',
      source_url: 'https://example.org',
      lot_ids: [],
    },
  ],
})

test('a shared buyer bundle selects each exact identity and retains legacy pages', () => {
  const first = history('buyer_first')
  const second = history('buyer_second')
  const bucket = { schema_version: '1.0', buyers: { buyer_first: first, buyer_second: second } }
  expect(buyerPage(bucket, 'buyer_first')).toEqual(first)
  expect(buyerPage(bucket, 'buyer_second')).toEqual(second)
  expect(buyerPage(bucket, 'absent')).toBeNull()
  expect(buyerPage(first, 'buyer_first')).toEqual(first)
  expect(buyerPage(first, 'buyer_second')).toBeNull()
  expect(buyerPage({ ...bucket, schema_version: 'unknown' }, 'buyer_first')).toBeNull()
})

test('a multipart buyer timeline stays in order and rejects an invalid or incomplete part', async () => {
  const id = `buyer_${'1'.repeat(20)}`
  const url = `buyers/bucket-aa-000-${'0'.repeat(16)}.json.gz`
  const firstUrl = `buyers/${id}-${'1'.repeat(16)}.json.gz`
  const secondUrl = `buyers/${id}-${'2'.repeat(16)}.json.gz`
  const first = history(id)
  const second = { ...first, records: [{ ...first.records[0], signal_id: 'older' }] }
  const { records, ...identity } = first
  const index = {
    ...identity,
    parts: [
      { url: firstUrl, count: 1 },
      { url: secondUrl, count: 1 },
    ],
  }
  const pages = new Map<string, unknown>([
    [url, { schema_version: '1.0', buyers: { [id]: index } }],
    [firstUrl, first],
    [secondUrl, second],
  ])
  const read = vi.fn(async (path: string) => pages.get(path))
  await expect(readBuyerHistory(url, id, 2, read)).resolves.toEqual([...records, ...second.records])
  expect(read.mock.calls).toEqual([[url], [firstUrl], [secondUrl]])
  pages.set(secondUrl, { ...second, buyer_id: 'wrong' })
  await expect(readBuyerHistory(url, id, 2, read)).rejects.toThrow('Invalid buyer history part')
  pages.set(secondUrl, { ...second, records: [] })
  await expect(readBuyerHistory(url, id, 2, read)).rejects.toThrow('Invalid buyer history part')
})
