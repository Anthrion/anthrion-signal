import { createHash } from 'node:crypto'
import { lstat, mkdir, readdir, readFile, writeFile } from 'node:fs/promises'
import { dirname, isAbsolute, join, relative, resolve, sep } from 'node:path'
import { gunzipSync } from 'node:zlib'
export const SITE_LIMIT_BYTES = 950 * 1024 * 1024
const patterns = {
  current: /^current\/[A-Z]+-[a-f0-9]{16}\.json(?:\.gz)?$/,
  awards: /^awards\/[A-Z]+-[a-f0-9]{16}\.json(?:\.gz)?$/,
  records: /^records\/[A-Za-z0-9_-]{1,100}-[a-f0-9]{16}\.json(?:\.gz)?$/,
  buyers: /^buyers\/(?:buyer_[a-f0-9]{20}|bucket-[a-f0-9]{2}-\d+)-[a-f0-9]{16}\.json(?:\.gz)?$/,
  history: /^history\/[a-f0-9]{3,64}-[a-f0-9]{16}\.json\.gz$/,
  procedures: /^procedures\/[A-Za-z0-9_-]{1,100}-[a-f0-9]{16}\.json\.gz$/,
}
function decode(body, path) {
  if (!path.endsWith('.json.gz')) return body
  const index =
    ['current.json.gz', 'manifest.json.gz'].includes(path) || /^(current|awards)\//.test(path)
  const limit = (index ? 256 : 16) * 1024 * 1024
  if (body.length > limit) throw new Error('Public JSON exceeds its download size limit')
  return gunzipSync(body, { maxOutputLength: limit })
}
function object(value, context) {
  if (!value || typeof value !== 'object' || Array.isArray(value))
    throw new Error(`Invalid public data object: ${context}`)
  return value
}
function rows(value, context) {
  if (!Array.isArray(value)) throw new Error(`Invalid public data array: ${context}`)
  return value.map((entry) => object(entry, context))
}
function pointer(value, context) {
  const entry = object(value, context)
  if (
    typeof entry.url !== 'string' ||
    !Number.isSafeInteger(entry.count) ||
    Number(entry.count) < 0
  )
    throw new Error(`Invalid public data reference: ${context}`)
  return { url: entry.url, count: Number(entry.count) }
}
function ident(value) {
  if (typeof value !== 'string' || !/^[A-Za-z0-9_-]{1,100}$/.test(value))
    throw new Error('Invalid public record identity')
  return value
}
function sameIds(left, right) {
  return left.size === right.size && [...left].every((value) => right.has(value))
}
function structure(value) {
  if (Array.isArray(value)) return `[${value.map(structure).join(',')}]`
  if (value && typeof value === 'object')
    return `{${Object.keys(value)
      .sort()
      .map((key) => `${JSON.stringify(key)}:${structure(value[key])}`)
      .join(',')}}`
  return JSON.stringify(value)
}
/** Match Python json.dumps(sort_keys=True) without rounding its numeric tokens.
 * Exported JSON already has sorted keys. Only insignificant whitespace differs
 * between its indented bytes and the canonical content used in hashed filenames.
 */
export function publicContentHash(source) {
  const hash = createHash('sha256')
  let quoted = false
  let escaped = false
  let start = 0
  let parts = []
  const append = (part) => {
    if (part) parts.push(part)
    if (parts.length >= 4096) {
      hash.update(parts.join(''))
      parts = []
    }
  }
  for (let index = 0; index < source.length; index += 1) {
    const character = source[index]
    if (quoted) {
      if (escaped) escaped = false
      else if (character === '\\') escaped = true
      else if (character === '"') quoted = false
    } else if (character === '"') quoted = true
    else if (' \n\r\t'.includes(character)) {
      append(source.slice(start, index))
      start = index + 1
    } else if (character === ',' || character === ':') {
      append(source.slice(start, index + 1))
      append(' ')
      start = index + 1
    }
  }
  append(source.slice(start))
  hash.update(parts.join(''))
  return hash.digest('hex')
}
function inside(parent, child) {
  const part = relative(parent, child)
  return part === '' || (!isAbsolute(part) && part !== '..' && !part.startsWith(`..${sep}`))
}
async function existingFiles(directory) {
  const info = await lstat(directory).catch((error) => {
    if (error.code === 'ENOENT') return null
    throw error
  })
  if (!info) return []
  if (info.isSymbolicLink() || !info.isDirectory())
    throw new Error(`Public build directories must not be links: ${directory}`)
  const result = []
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name)
    if (entry.isSymbolicLink()) throw new Error(`Public build assets must not be links: ${path}`)
    if (entry.isDirectory()) result.push(...(await existingFiles(path)))
    else if (entry.isFile()) result.push({ path, size: (await lstat(path)).size })
    else throw new Error(`Unsupported public build asset: ${path}`)
  }
  return result
}
async function boundedEach(values, action) {
  let next = 0
  let failure
  const workers = Array.from({ length: Math.min(8, values.length) }, async () => {
    while (next < values.length && !failure) {
      const value = values[next++]
      try {
        await action(value)
      } catch (error) {
        failure = error
      }
    }
  })
  await Promise.all(workers)
  if (failure) throw failure
}
/** Copy one coherent publication into a fresh production output directory.
 * Source files are never deleted or rewritten. Root manifests are copied last.
 */
export async function copyPublicAssets(options) {
  const publicDir = resolve(options.publicDir)
  const outDir = resolve(options.outDir)
  const limit = options.limitBytes ?? SITE_LIMIT_BYTES
  if (!Number.isSafeInteger(limit) || limit <= 0) throw new Error('Invalid site size limit')
  if (inside(publicDir, outDir) || inside(outDir, publicDir))
    throw new Error('Production output must be separate from public source files')
  const output = await existingFiles(outDir)
  const occupied = new Set(output.map((file) => relative(outDir, file.path)))
  let bytes = output.reduce((sum, file) => sum + file.size, 0)
  let files = output.length
  let dataFiles = 0
  const reserve = (size) => {
    if (bytes + size > limit)
      throw new Error(
        `Published site exceeds the ${Math.floor(limit / 1024 / 1024)} MiB build limit ` +
          `(${bytes + size} bytes required). Preserve history by reducing duplication or changing storage before publishing.`,
      )
    bytes += size
  }
  reserve(0)
  const checkedDirectories = new Set()
  const safeRead = async (path) => {
    const part = relative(publicDir, path)
    if (!inside(publicDir, path)) throw new Error('Public asset escaped its source directory')
    let directory = publicDir
    for (const component of ['', ...part.split(sep).slice(0, -1)]) {
      if (component) directory = join(directory, component)
      if (checkedDirectories.has(directory)) continue
      const info = await lstat(directory)
      if (info.isSymbolicLink() || !info.isDirectory())
        throw new Error(`Public source directories must not be links: ${directory}`)
      checkedDirectories.add(directory)
    }
    const info = await lstat(path)
    if (info.isSymbolicLink() || !info.isFile())
      throw new Error(`Public source assets must be regular files: ${path}`)
    if (info.size > limit) throw new Error(`Public asset exceeds the site size limit: ${path}`)
    return readFile(path)
  }
  const write = async (name, body, reserved = false) => {
    const destination = join(outDir, name)
    if (!inside(outDir, destination) || occupied.has(name))
      throw new Error(`Public asset would overwrite another build file: ${name}`)
    occupied.add(name)
    if (!reserved) reserve(body.length)
    await mkdir(dirname(destination), { recursive: true })
    await writeFile(destination, body, { flag: 'wx' })
    files += 1
    if (name.startsWith(`data${sep}`)) dataFiles += 1
  }
  const parse = (body, context) => object(JSON.parse(body.toString('utf8')), context)
  const readRoot = async (name) => {
    const body = await safeRead(join(publicDir, 'data', name)).catch((error) => {
      if (error.code !== 'ENOENT') throw error
      return undefined
    })
    if (body) reserve(body.length)
    return body
  }
  let currentName = 'current.json.gz'
  let currentBytes = await readRoot(currentName)
  if (!currentBytes) {
    currentName = 'current.json'
    currentBytes = await readRoot(currentName)
  }
  const manifestBytes = await readRoot('manifest.json')
  const manifest = manifestBytes && parse(manifestBytes, 'manifest.json')
  const compressedManifest = await readRoot('manifest.json.gz')
  const manifestOnly = !currentBytes
  const current = currentBytes ? parse(decode(currentBytes, currentName), currentName) : manifest
  if (!current) throw new Error('Public data is missing its root manifest or legacy dataset')
  const hasFeed =
    current.current_feed && Object.keys(object(current.current_feed, 'current feed')).length > 0
  if (hasFeed && !manifest) throw new Error('Current feed is missing its completed root manifest')
  if (manifest && structure(manifest) !== structure({ ...current, signals: [], translations: {} }))
    throw new Error(
      'Public manifest and current.json are from different publications; finish export before building',
    )
  if (manifestOnly && (!hasFeed || !compressedManifest))
    throw new Error('Current feed is missing its plain or compressed bootstrap manifest')
  if (
    compressedManifest &&
    structure(parse(decode(compressedManifest, 'manifest.json.gz'), 'manifest.json.gz')) !==
      structure(manifest)
  )
    throw new Error('Compressed and plain root manifests disagree')
  const buyerReferences = new Map()
  const procedureReferences = new Map()
  const historyIds = new Set()
  const anchoredBuyers = new Set()
  const buyersOf = (signal, anchor = false) => {
    if (anchor) {
      for (const event of [...(signal.procedure_history || []), ...(signal.buyer_history || [])])
        if (event.signal_id) historyIds.add(ident(event.signal_id))
    }
    if (!signal.buyer_history_ref) return
    const reference = pointer(signal.buyer_history_ref, 'buyer history')
    if (!patterns.buyers.test(reference.url)) throw new Error('Unsafe buyer history path')
    if (!buyerReferences.has(reference.url)) buyerReferences.set(reference.url, new Map())
    const references = buyerReferences.get(reference.url)
    const previous = references.get(signal.buyer_id)
    if (previous && previous.count !== reference.count)
      throw new Error('Conflicting buyer history references')
    references.set(signal.buyer_id, { count: reference.count })
    if (anchor) anchoredBuyers.add(`${reference.url}|${signal.buyer_id}`)
  }
  const currentRows = rows(current.signals, 'current signals')
  const currentIds = new Set(
    manifestOnly
      ? Object.entries(object(current.current_feed.records, 'record details'))
          .filter(([, ref]) => object(ref, 'record details').view === 'opportunities')
          .map(([id]) => ident(id))
      : currentRows.map((signal) => ident(signal.id)),
  )
  if (manifestOnly && currentIds.size !== current.run?.public_signals)
    throw new Error('Current record count does not match the public manifest')
  if (!manifestOnly && currentIds.size !== currentRows.length)
    throw new Error('Duplicate current record identity')
  currentRows.forEach((signal) => buyersOf(signal, true))
  const copiedPages = new Set()
  const loadPage = async (path, kind) => {
    if (!patterns[kind].test(path)) throw new Error(`Unsafe ${kind} data path: ${path}`)
    const body = await safeRead(join(publicDir, 'data', path))
    const compressed = path.endsWith('.json.gz')
    const decoded = decode(body, path)
    const page = parse(decoded, path)
    if (
      page.schema_version !== '1.0' ||
      !path.endsWith(
        `${publicContentHash(decoded.toString('utf8')).slice(0, 16)}.json${compressed ? '.gz' : ''}`,
      )
    )
      throw new Error(`Public content hash or schema mismatch: ${path}`)
    if (!copiedPages.has(path)) {
      copiedPages.add(path)
      await write(join('data', path), body)
    }
    return page
  }
  const awardIds = new Set()
  for (const value of Object.values(object(current.award_history ?? {}, 'award history'))) {
    const reference = pointer(value, 'award market')
    const page = await loadPage(reference.url, 'awards')
    const signals = rows(page.signals, reference.url)
    if (signals.length !== reference.count) throw new Error('Award market count mismatch')
    for (const signal of signals) {
      awardIds.add(ident(signal.id))
      buyersOf(signal, true)
    }
  }
  if (hasFeed) {
    const feed = object(current.current_feed, 'current feed')
    if (feed.version !== '1.0') throw new Error('Unsupported current feed version')
    const indexedIds = new Set()
    for (const value of Object.values(object(feed.markets, 'current markets'))) {
      const reference = pointer(value, 'current market')
      const page = await loadPage(reference.url, 'current')
      const signals = rows(page.signals, reference.url)
      if (signals.length !== reference.count) throw new Error('Current market count mismatch')
      for (const signal of signals) {
        indexedIds.add(ident(signal.id))
        buyersOf(signal, true)
      }
    }
    if (!sameIds(indexedIds, currentIds)) throw new Error('Current indexes omit or add records')
    const records = object(feed.records, 'record details')
    const baseIds = new Set([...currentIds, ...awardIds])
    const contextIds = new Set(Object.keys(records).filter((id) => records[id].view === 'history'))
    if (
      !sameIds(new Set(Object.keys(records)), new Set([...baseIds, ...contextIds])) ||
      [...contextIds].some((id) => baseIds.has(id))
    )
      throw new Error('Record manifest does not cover exactly the published records')
    const checkDetail = (id, reference, page, bundled = false) => {
      const signal = object(page.signal, reference.url)
      if (ident(signal.id) !== id) throw new Error('Record detail identity mismatch')
      if (
        ((manifestOnly || reference.view !== undefined) &&
          reference.view !==
            (currentIds.has(id) ? 'opportunities' : awardIds.has(id) ? 'awards' : 'history')) ||
        (reference.url.startsWith('history/') && reference.view !== 'history') ||
        (!bundled && !reference.url.startsWith(`records/${id}-`))
      )
        throw new Error('Record detail reference does not match its identity or view')
      const anchored = baseIds.has(id)
      buyersOf(signal, anchored)
      if (page.procedure_history_ref === undefined) return
      if (!Array.isArray(signal.procedure_history) || signal.procedure_history.length !== 0)
        throw new Error('Invalid procedure history reference')
      const procedureId = ident(signal.procedure_id)
      const history = object(page.procedure_history_ref, 'procedure history')
      const parts = rows(history.parts, 'procedure history parts').map((part) =>
        pointer(part, 'procedure history part'),
      )
      if (!parts.length || parts.reduce((count, part) => count + part.count, 0) !== history.count)
        throw new Error('Procedure history count mismatch')
      const seen = new Set()
      for (const { url, count } of parts) {
        if (!url.startsWith(`procedures/${procedureId}-`) || count < 1 || seen.has(url))
          throw new Error('Invalid procedure history part reference')
        seen.add(url)
        const previous = procedureReferences.get(url)
        if (previous && (previous.procedureId !== procedureId || previous.count !== count))
          throw new Error('Conflicting procedure history references')
        procedureReferences.set(url, { procedureId, count, anchored: anchored || previous?.anchored })
      }
    }
    const individual = []
    const buckets = new Map()
    for (const [id, value] of Object.entries(records)) {
      const reference = object(value, id)
      if (typeof reference.url !== 'string') throw new Error('Invalid record detail reference')
      if (
        reference.url.startsWith('history/') ||
        /^records\/bucket-[a-f0-9]{2}-\d+-[a-f0-9]{16}\.json\.gz$/.test(reference.url)
      ) {
        if (reference.url.startsWith('history/') && reference.view !== 'history')
          throw new Error('Historical bucket has an incorrect view')
        if (!buckets.has(reference.url)) buckets.set(reference.url, new Map())
        buckets.get(reference.url).set(id, reference)
      } else individual.push([id, reference])
    }
    await boundedEach(individual, async ([id, reference]) => {
      checkDetail(id, reference, await loadPage(reference.url, 'records'))
    })
    await boundedEach([...buckets], async ([path, references]) => {
      const page = await loadPage(path, path.startsWith('history/') ? 'history' : 'records')
      const details = object(page.records, path)
      if (!sameIds(new Set(Object.keys(details)), new Set(references.keys())))
        throw new Error('Historical bucket includes records outside its manifest')
      for (const [id, reference] of references)
        checkDetail(id, reference, object(details[id], id), true)
    })
  }
  await boundedEach([...buyerReferences], async ([path, references]) => {
    const page = await loadPage(path, 'buyers')
    const buyers = page.buyers ? object(page.buyers, path) : { [page.buyer_id]: page }
    if (!sameIds(new Set(Object.keys(buyers)), new Set(references.keys())))
      throw new Error('Buyer bucket includes identities outside its manifest')
    for (const [buyerId, reference] of references) {
      const buyer = object(buyers[buyerId], buyerId)
      if (
        buyer.buyer_id !== buyerId ||
        (!page.buyers && !path.startsWith(`buyers/${buyerId}-`))
      )
        throw new Error('Buyer history identity or count mismatch')
      const anchored = anchoredBuyers.has(`${path}|${buyerId}`)
      const checkBuyerRecords = (value, count) => {
        const records = rows(value, path)
        if (records.length !== count) throw new Error('Buyer history identity or count mismatch')
        if (anchored)
          for (const record of records) historyIds.add(ident(record.signal_id))
      }
      if (!Object.hasOwn(buyer, 'parts')) {
        checkBuyerRecords(buyer.records, reference.count)
        continue
      }
      const parts = rows(buyer.parts, path).map((part) => pointer(part, 'buyer history part'))
      if (
        buyer.schema_version !== '1.0' ||
        Object.hasOwn(buyer, 'records') ||
        parts.length < 2 ||
        parts.reduce((count, part) => count + part.count, 0) !== reference.count
      )
        throw new Error('Invalid buyer history parts')
      const paths = new Set([path])
      for (const part of parts) {
        if (!part.url.startsWith(`buyers/${buyerId}-`) || paths.has(part.url) || part.count < 1)
          throw new Error('Invalid buyer history part reference')
        paths.add(part.url)
        const detail = await loadPage(part.url, 'buyers')
        if (
          detail.buyer_id !== buyerId ||
          detail.identity_basis !== buyer.identity_basis ||
          Object.hasOwn(detail, 'parts') ||
          Object.hasOwn(detail, 'buyers')
        )
          throw new Error('Buyer history part identity mismatch')
        checkBuyerRecords(detail.records, part.count)
      }
    }
  })
  await boundedEach([...procedureReferences], async ([path, { procedureId, count, anchored }]) => {
    const page = await loadPage(path, 'procedures')
    const records = rows(page.records, path)
    if (page.procedure_id !== procedureId || records.length !== count)
      throw new Error('Procedure history part identity or count mismatch')
    if (anchored)
      for (const record of records) historyIds.add(ident(record.signal_id))
  })
  if (
    hasFeed &&
    Object.entries(current.current_feed.records).some(
      ([id, ref]) => ref.view === 'history' && !historyIds.has(id),
    )
  )
    throw new Error('Record manifest includes history unlinked to a published record')
  for (const entry of await readdir(publicDir, { withFileTypes: true })) {
    if (entry.name === 'data') continue
    const path = join(publicDir, entry.name)
    const assets = entry.isDirectory() ? await existingFiles(path) : [{ path }]
    for (const asset of assets) {
      await write(relative(publicDir, asset.path), await safeRead(asset.path))
    }
  }
  if (currentBytes) await write(join('data', currentName), currentBytes, true)
  if (manifestBytes) await write(join('data', 'manifest.json'), manifestBytes, true)
  if (compressedManifest) await write(join('data', 'manifest.json.gz'), compressedManifest, true)
  return { files, dataFiles, bytes }
}
