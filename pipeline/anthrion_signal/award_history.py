"""Replayable, market-partitioned historical awards with cached relevance decisions.

The cache is derived and dispensable. Original notices stay in the canonical,
archive and rejection stores. No translation/model requests are made here.
"""
import gzip
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import batched
from tempfile import TemporaryFile

from .attachments import hydrate_cached_documents
from .discovery import is_public_award, lifecycle, prefilter, ranking_key
from .discovery_cache import discovery_cache_signatures
from .discovery_retention import iter_rejected
from .models import Signal
from .markets import MARKETS
from .public_context import attach_history, backfill_retained_facts, buyer_identity, enrich_signal, procedure_identity, public_signal
from .public_feed import atomic_public_json, buyer_files, history_files, record_files
from .record_reviews import apply_reviews, load_reviews
from .translation import available_translations
from .utils import atomic_bytes, digest, parse_date, read_json, retained_jsonl_lines

DECISION_FIELDS = ("prefilter_score", "prefilter_matches", "discovery_families", "delivery_priority",
                   "matched_capabilities", "discovery_version", "exclusion_reasons", "capability_evidence", "scope_evidence", "categories")


def translation_source(signal):
    # Translation lookup and its review ledger use these source fields. Dumping
    # the full model would also copy every lot, document and evidence passage.
    return {
        "id": signal.id, "title": signal.title, "description": signal.description, "buyer_name": signal.buyer_name,
    }


def history_translations(root, signals):
    return available_translations(root, (translation_source(signal) for signal in signals))


def retained_signals(root):
    yield from iter_rejected(root)
    for path in sorted((root / "data/archive").glob("*.jsonl.gz")):
        for line in retained_jsonl_lines(path):
            yield Signal.model_validate_json(line)


def retained_history(root, canonical, *, keep=None):
    # Pick the latest version even when it is outside the requested subset. A
    # later non-award or cancellation must still suppress an older award.
    earliest = datetime.min.replace(tzinfo=UTC)
    latest = {}
    for signal in retained_signals(root):
        stamp = parse_date(signal.updated_at or signal.last_seen_at) or earliest
        if signal.id not in latest or stamp >= latest[signal.id][0]:
            latest[signal.id] = stamp, signal if keep is None or keep(signal) else None
    # Canonical records are reconciled and take precedence over archive dates.
    for signal in canonical:
        latest[signal.id] = earliest, signal if keep is None or keep(signal) else None
    return [signal for _, signal in latest.values() if signal is not None]


def award_candidate(signal, now):
    return is_public_award(signal.model_copy(update={"exclusion_reasons": []}), now)


def prepare_history(root, history, reviews, state, now):
    backfill_retained_facts(history, state)
    # Use the same document facts as current-record decisions without hydrating
    # tens of thousands of unrelated history rows or changing canonical objects.
    history = [s.model_copy() if s.id in reviews else s for s in history]
    reviewed = [s for s in history if s.id in reviews]
    if reviewed:
        hydrate_cached_documents(root, reviewed)
    return apply_reviews(history, reviews, now=now, guidance=False)


def prepare_awards(root, canonical, config, now, *, previous_markets=None, include_context=True):
    """Select the same relevant, retained awards for publication and translation."""
    reviews = load_reviews(root)
    state = read_json(root / "data/source_state.json", {})

    def keep(signal):
        return signal.id in reviews or award_candidate(signal, now)

    history = prepare_history(root, retained_history(root, canonical, keep=None if include_context else keep),
                              reviews, state, now)
    candidates = [s for s in history if award_candidate(s, now)]
    if not include_context:
        history = []
    translations = history_translations(root, candidates)
    awards = classify_awards(root, candidates, translations, config, now, previous_markets)
    return awards, history, translations


def classify_awards(root, candidates, translations, config, now, previous_markets, save_unpublished=None):
    path = root / "data/discovery/award_classification.json.gz"
    try:
        cache = json.loads(gzip.decompress(path.read_bytes()))
    except (OSError, ValueError, EOFError):
        cache = {}
    if not isinstance(cache, dict):
        cache = {}
    signatures = discovery_cache_signatures(root, config, previous_markets)
    compatible = signatures.accepts(cache.get("signature"), cache.get("markets"))
    if not compatible and previous_markets is None and cache.get("signature"):
        # Standalone callers can migrate legacy caches too. Export passes the
        # catalogue it already loaded, avoiding a second large dataset read.
        try:
            previous = read_json(root / "data/current.json", {})
        except (OSError, ValueError, EOFError):
            previous = {}
        compatible = signatures.accepts(cache["signature"], previous.get("markets") if isinstance(previous, dict) else None)
    signature = signatures.signature
    old = cache.get("records", {}) if compatible else {}
    if not isinstance(old, dict):
        old = {}
    threshold = config["capabilities"]["discovery"]["minimum_candidate_score"]
    decisions, awards = {}, []
    classified = 0
    for batch in batched(candidates, 1000):
        pending = []
        for signal in batch:
            key = digest([signal.title, signal.description, signal.buyer_name, signal.cpv_codes,
                          signal.source, signal.notice_type, signal.signal_type, translations.get(signal.id)])
            decision = old.get(signal.id, {})
            values = decision.get("values") if isinstance(decision, dict) else None
            valid = isinstance(values, dict) and set(values) == set(DECISION_FIELDS) and decision.get("key") == key
            if valid:
                try:
                    validated = Signal.model_validate({**signal.model_dump(), **values})
                    values = {field: getattr(validated, field) for field in DECISION_FIELDS}
                except ValueError:
                    valid = False
            if valid:
                for field, value in values.items():
                    setattr(signal, field, value)
            else:
                pending.append(signal)
            decisions[signal.id] = {"key": key}
        if pending:
            prefilter(pending, config["company_profile"], config["search_terms"], config["capabilities"], translations)
            classified += len(pending)
            print(f"Classified {classified} historical award notices", flush=True)
        for signal in batch:
            decisions[signal.id]["values"] = {field: getattr(signal, field) for field in DECISION_FIELDS}
            signal.lifecycle_state, signal.lifecycle_reason = lifecycle(signal, now)
            if is_public_award(signal, now) and signal.prefilter_score >= threshold:
                awards.append(signal)
            elif save_unpublished:
                save_unpublished(signal)
    new_cache = {"signature": signature, "markets": config["search_terms"]["markets"], "records": decisions}
    if cache != new_cache:
        atomic_bytes(path, gzip.compress(json.dumps(new_cache, ensure_ascii=False, sort_keys=True).encode(), mtime=0))
    return sorted(awards, key=lambda s: ranking_key(s, now))


@dataclass(frozen=True, slots=True)
class ArchivedNotice:
    timestamp: datetime
    record: Signal | tuple[int, int]
    buyer_id: str | None
    procedure_id: str
    candidate: bool


def write_notice(stream, signal):
    payload = signal.model_dump_json(exclude_defaults=True).encode("utf-8")
    return stream.tell(), stream.write(payload)


def read_notice(stream, record):
    if isinstance(record, Signal):
        return record
    offset, length = record
    stream.seek(offset)
    return Signal.model_validate_json(stream.read(length))


def index_history(root, canonical, stream, state, now, reviews):
    earliest = datetime.min.replace(tzinfo=UTC)
    canonical_ids = {signal.id for signal in canonical}
    latest = {}

    def entry(signal, timestamp, record):
        # Legacy grant backfills can change the organization used to link history.
        if signal.source == "grants":
            signal = signal.model_copy()
            backfill_retained_facts([signal], state)
        return ArchivedNotice(timestamp, record, buyer_identity(signal)[0], procedure_identity(signal),
                              signal.id in reviews or award_candidate(signal, now))

    for signal in retained_signals(root):
        if signal.id in canonical_ids:
            latest.setdefault(signal.id, None)
            continue
        stamp = parse_date(signal.updated_at or signal.last_seen_at) or earliest
        previous = latest.get(signal.id)
        if previous is None or stamp >= previous.timestamp:
            latest[signal.id] = entry(signal, stamp, write_notice(stream, signal))
    for signal in canonical:
        latest[signal.id] = entry(signal, earliest, signal)
    return latest, canonical_ids


def stage_history(root, canonical, config, now, current, previous_markets):
    """Keep only indexed metadata, a scoring batch and linked full records in memory."""
    reviews = load_reviews(root)
    state = read_json(root / "data/source_state.json", {})
    scratch = root / "tmp"
    scratch.mkdir(parents=True, exist_ok=True)
    with TemporaryFile(dir=scratch) as archive, TemporaryFile(dir=scratch) as candidates:
        latest, canonical_ids = index_history(root, canonical, archive, state, now, reviews)
        print(f"Indexed {len(latest):,} retained notices for public export", flush=True)
        prepared, sources, reviewed_context = [], [], {}
        records = (read_notice(archive, entry.record) for entry in latest.values() if entry.candidate)
        for batch in batched(records, 1000):
            # Keep the review outcome so linked notices do not hydrate reviewed documents twice.
            reviewed_context.update(dict.fromkeys(s.id for s in batch if s.id in reviews))
            for signal in prepare_history(root, batch, reviews, state, now):
                if award_candidate(signal, now):
                    prepared.append(signal if signal.id in canonical_ids else write_notice(candidates, signal))
                    sources.append(translation_source(signal))
                else:
                    reviewed_context[signal.id] = signal
        translations = available_translations(root, sources)
        del sources
        archive.seek(0, 2)
        unpublished = {}

        def save_unpublished(signal):
            unpublished[signal.id] = signal if signal.id in canonical_ids else write_notice(archive, signal)

        awards = classify_awards(root, (read_notice(candidates, record) for record in prepared), translations,
                                 config, now, previous_markets, save_unpublished)
        public = awards + current
        for signal in public:
            enrich_signal(signal)
        buyer_ids = {s.buyer_id for s in public if s.buyer_id}
        procedure_ids = {s.procedure_id for s in public}
        related = {ident: entry for ident, entry in latest.items()
                   if entry.buyer_id in buyer_ids or entry.procedure_id in procedure_ids}
        by_id = {signal.id: signal for signal in awards}
        unclassified = []
        for ident, entry in related.items():
            if ident in by_id:
                continue
            if ident in unpublished:
                by_id[ident] = read_notice(archive, unpublished[ident])
            elif ident in reviewed_context:
                if reviewed_context[ident] is not None:
                    by_id[ident] = reviewed_context[ident]
            else:
                unclassified.append(read_notice(archive, entry.record))
        by_id.update((s.id, s) for s in prepare_history(root, unclassified, reviews, state, now))
        history = [by_id[ident] for ident in related if ident in by_id]
        print(f"Loaded {len(history):,} retained notices linked to public records", flush=True)
        return awards, history, translations


def export_awards(root, canonical, config, now, record_manifest=None, context_signals=None, *, previous_markets=None,
                  current_translations=None):
    current = context_signals or []
    awards, history, translations = stage_history(root, canonical, config, now, current, previous_markets)
    public_records = awards + current
    context_translations = history_translations(root, history)
    context_translations.update(translations)
    context_translations.update(current_translations or {})
    attach_history(awards, history, context_translations)
    history_ids = {s.id for s in history}
    attach_history([s for s in canonical if s.id in history_ids] + current, history, context_translations)
    if record_manifest is not None:
        buyer_refs = buyer_files(root, public_records)
        award_ids = {s.id for s in awards}
        record_manifest.update(record_files(root, public_records, context_translations, buyer_refs, award_ids))
        # Linked history retains complete text without thousands of additional
        # uncompressed files or recursively repeated buyer/procedure histories.
        record_manifest.update(history_files(root, [s for s in history if s.id not in record_manifest],
            context_translations, buyer_refs))
    manifest = {}
    indexed = {}
    for signal in awards:
        item = public_signal(signal, translations.get(signal.id), include_procedure_history=record_manifest is None)
        if record_manifest is not None:
            # Timelines are already preserved in the immutable full record. Avoid
            # repeating megabytes of the same procedure inside every market index.
            item["is_summary"] = True
        indexed[signal.id] = item
    for market, countries in MARKETS.items():
        records = [s for s in awards if set(countries).intersection(s.countries)]
        ids = {s.id for s in records}
        payload = {"schema_version": "1.0", "signals": [indexed[s.id] for s in records],
                   "translations": {sid: value for sid, value in translations.items() if sid in ids}}
        relative = f"awards/{market}-{digest(payload)[:16]}.json.gz"
        atomic_public_json(root / "app/public/data" / relative, payload)
        manifest[market] = {"url": relative, "count": len(records)}
    # Old manifests must remain readable until the new root manifest is published.
    return manifest
