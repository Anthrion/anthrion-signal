"""Validate every public manifest dependency, source passage and URL."""
import json
import re
from collections import defaultdict
from datetime import UTC, datetime
from html import unescape
from pathlib import Path
from urllib.parse import urlparse

from anthrion_signal.models import Dataset, Signal
from anthrion_signal.discovery import is_public_award
from anthrion_signal.markets import MARKETS
from anthrion_signal.public_context import PUBLIC_EXCLUDE, is_contact_website
from anthrion_signal.public_feed import current_summary, ranking_evidence, search_text
from anthrion_signal.public_compression import decode_public_bytes
from anthrion_signal.public_snapshot import PATHS, procedure_parts, procedure_records, read_public_shard
from anthrion_signal.record_reviews import GUIDANCE_COUNTRIES, validate_guidance
from anthrion_signal.utils import clean, digest, retained_path

SECRETS = re.compile(r"AIza[0-9A-Za-z_-]{30,}|gh[pousr]_[A-Za-z0-9_]{20,}|-----BEGIN .*PRIVATE KEY-----")


def public_links(value, key="", parent=""):
    if isinstance(value, dict):
        try:
            for field, item in value.items():
                public_links(item, field, key)
        except ValueError as exc:
            # Identify the offending notice without logging untrusted URLs or contact data.
            ident = value.get("id") or value.get("signal_id")
            if isinstance(ident, str) and re.fullmatch(r"sig_[0-9a-f]{20}(?:_renewal)?", ident):
                raise ValueError(f"{exc} on {ident}") from None
            raise
    elif isinstance(value, list):
        for item in value:
            public_links(item, key, parent)
    elif parent == "contacts" and key in {"url", "website"}:
        # A data shard reference is never a contact website.
        if not is_contact_website(value):
            raise ValueError(f"Unsafe link detected in public output at contacts.{key}")
    elif isinstance(value, str) and value and (key.endswith("url") or key in {"source_urls", "website"}):
        if key == "url" and PATHS.fullmatch(value):
            return
        try:
            parsed = urlparse(value)
            if parsed.scheme in {"https", "http"} and parsed.netloc and not parsed.username and not parsed.password:
                return
        except ValueError:
            pass
        field = key if key in {"url", "website", "source_url", "source_urls", "primary_source_url"} else "URL"
        if parent in {"contacts", "documents", "provenance", "changes", "lots", "deadlines", "winners"}:
            field = f"{parent}.{field}"
        raise ValueError(f"Unsafe link detected in public output at {field}")


def evidence_checked(item, translation):
    signal = Signal.model_validate(item)
    if PUBLIC_EXCLUDE.intersection(item):
        raise ValueError("Retired model analysis detected in public output")
    if signal.reviewed_guidance:
        validate_guidance(signal, signal.reviewed_guidance)
        if not GUIDANCE_COUNTRIES.intersection(signal.countries) or signal.signal_type in {"AWARD", "RENEWAL_SIGNAL"} or signal.exclusion_reasons:
            raise ValueError("Guidance is only published for reviewed opportunities in supported countries")
    evidenced = set()
    for evidence in signal.capability_evidence:
        field = evidence.get("field")
        if field not in {"title", "description"} or evidence.get("source_hash") != digest([signal.title, signal.description]):
            raise ValueError("Capability evidence has an invalid source field/hash")
        original = getattr(signal, field)
        reference = original
        if evidence.get("basis") == "english_translation":
            if not translation or translation.get("source_hash") != digest([signal.title, signal.description]):
                raise ValueError("Capability evidence relies on a missing/stale translation")
            reference = translation.get(field, "")
            if evidence.get("original_quote") != original:
                raise ValueError("Translated evidence lost its original field")
        quote = evidence.get("quote", "")
        if not quote or clean(unescape(quote), limit=None) not in clean(unescape(reference), limit=None):
            raise ValueError("Capability passage cannot be traced to its source")
        if evidence.get("source_url") not in signal.source_urls + [signal.primary_source_url]:
            raise ValueError("Capability evidence points outside its notice provenance")
        evidenced.add(evidence.get("capability"))
    if set(signal.matched_capabilities) - evidenced:
        raise ValueError("Displayed capability has no public source evidence")
    for requirement in signal.participation_requirements:
        if requirement.get("status") != "needs_checking" or requirement.get("company_evidence") is not None:
            raise ValueError("Public source facts cannot assert private company qualification")
        quote = requirement.get("source_quote", "")
        if not quote or clean(quote, limit=None) not in clean(signal.description + " " + (signal.eligibility_text or ""), limit=None):
            raise ValueError("Participation requirement cannot be traced to its source")
        if requirement.get("translated_quote") and (not translation or
                requirement.get("source_hash") != digest([signal.title, signal.description]) or
                requirement["translated_quote"] not in translation.get("description", "")):
            raise ValueError("Participation requirement relies on a missing/stale translation")
    for document in signal.documents:
        if document.content_hash and not re.fullmatch(r"[a-f0-9]{64}", document.content_hash):
            raise ValueError("Document hash is invalid")
        if document.pages and not (document.content_hash and document.retrieved_at and document.reuse_basis):
            raise ValueError("Document excerpts lack retrieval or reuse evidence")
    for deadline in signal.deadlines:
        if deadline.precision != "instant" and deadline.instant is not None:
            raise ValueError("Untimed deadline acquired an invented exact instant")
    return signal


def buyer_records(buyer, buyer_id, count, load):
    if buyer.get("schema_version") != "1.0" or buyer.get("buyer_id") != buyer_id:
        raise ValueError("Buyer history identity/count mismatch")
    if "parts" not in buyer:
        if not isinstance(buyer.get("records"), list) or len(buyer["records"]) != count:
            raise ValueError("Buyer history identity/count mismatch")
        yield from buyer["records"]
        return
    parts = buyer["parts"]
    if "records" in buyer or not isinstance(parts, list) or len(parts) < 2:
        raise ValueError("Invalid buyer history parts")
    paths = set()
    total = 0
    for part in parts:
        if not isinstance(part, dict):
            raise ValueError("Invalid buyer history part reference")
        relative = part.get("url")
        part_count = part.get("count")
        if (not isinstance(relative, str) or not relative.startswith(f"buyers/{buyer_id}-")
                or relative in paths or type(part_count) is not int or part_count < 1):
            raise ValueError("Invalid buyer history part reference")
        paths.add(relative)
        page = load(relative)
        if (page.get("buyer_id") != buyer_id or page.get("identity_basis") != buyer.get("identity_basis")
                or "parts" in page or "buyers" in page or not isinstance(page.get("records"), list)
                or len(page["records"]) != part_count):
            raise ValueError("Buyer history part identity/count mismatch")
        total += part_count
        yield from page["records"]
    if total != count:
        raise ValueError("Buyer history part counts do not match the reference")


def check_public_output(path, inventory_path=None):
    path = retained_path(path)
    manifest_only = path.name == "manifest.json"
    raw = json.loads(decode_public_bytes(path.read_bytes(), path.name))
    data = Dataset.model_validate(raw)
    checked_files = set()
    if manifest_only and (data.signals or data.translations or not data.current_feed):
        raise ValueError("Expected a bootstrap manifest with separate current records")

    def check_page(page):
        if SECRETS.search(json.dumps(page, ensure_ascii=False)):
            raise ValueError("Credential-shaped material detected in public output")
        public_links(page)

    def load(relative):
        page = read_public_shard(path.parent, relative)
        check_page(page)
        checked_files.add(relative)
        return page

    check_page(raw)
    for signal in raw["signals"]:
        evidence_checked(signal, raw.get("translations", {}).get(signal["id"]))
    award_ids = set()
    award_summaries = {}
    for manifest in data.award_history.values():
        page = load(manifest["url"])
        if len(page["signals"]) != manifest["count"]:
            raise ValueError("Award history manifest count mismatch")
        for item in page["signals"]:
            translation = page.get("translations", {}).get(item["id"])
            if item.get("is_summary") is True:
                pointer = data.current_feed.get("records", {}).get(item["id"])
                if not pointer or pointer.get("view") != "awards":
                    raise ValueError("Award index has no complete record")
                signature = digest([item, translation])
                if award_summaries.setdefault(item["id"], signature) != signature:
                    raise ValueError("Award index differs from its full source/translation pair")
                award_ids.add(item["id"])
                continue
            signal = evidence_checked(item, translation)
            if not is_public_award(signal, datetime.now(UTC)):
                raise ValueError("Non-awarded record detected in award history")
            award_ids.add(signal.id)
        del page
    public_ids = {s.id for s in data.signals}
    if data.current_feed:
        if data.current_feed.get("version") != "1.0":
            raise ValueError("Unknown current-feed manifest version")
        root_manifest = raw if manifest_only else json.loads((path.parent / "manifest.json").read_text(encoding="utf-8"))
        if root_manifest.get("signals") or root_manifest.get("current_feed") != data.current_feed:
            raise ValueError("Initial manifest and legacy dataset disagree")
        if not manifest_only:
            check_page(root_manifest)
        compressed_manifest = path.parent / "manifest.json.gz"
        if manifest_only and not compressed_manifest.exists():
            raise ValueError("Compressed bootstrap manifest is missing")
        if compressed_manifest.exists() and json.loads(decode_public_bytes(
                compressed_manifest.read_bytes(), compressed_manifest.name)) != root_manifest:
            raise ValueError("Compressed and plain root manifests disagree")
        records = data.current_feed["records"]
        history_ids = set()
        if manifest_only:
            public_ids = {ident for ident, pointer in records.items()
                          if pointer.get("view") == "opportunities"}
            if type(data.run.get("public_signals")) is not int or len(public_ids) != data.run["public_signals"]:
                raise ValueError("Current record count does not match the public manifest")
        anchor_ids = public_ids | award_ids
        record_paths = defaultdict(dict)
        for ident, pointer in records.items():
            record_paths[pointer["url"]][ident] = pointer
        buyer_references = defaultdict(dict)
        anchored_buyers = set()
        procedure_references = {}
        anchored_procedures = set()
        current_summaries, current_translations, legacy_index_facts = {}, {}, {}
        expected_markets = {market: set() for market in MARKETS}
        for relative, pointers in record_paths.items():
            page = load(relative)
            if "records" in page and (not isinstance(page["records"], dict) or page["records"].keys() != pointers.keys()):
                raise ValueError("Historical bucket includes records outside its manifest")
            for ident, pointer in pointers.items():
                detail = page["records"][ident] if "records" in page else page
                item, translation = detail["signal"], detail.get("translation")
                if item["id"] != ident:
                    raise ValueError("Record detail identity mismatch")
                expected_view = "opportunities" if ident in public_ids else "awards" if ident in award_ids else "history"
                if pointer.get("view") not in ({expected_view} if manifest_only else {expected_view, None}):
                    raise ValueError("Record detail view does not match its published role")
                if (relative.startswith("history/") and pointer.get("view") != "history"
                        or manifest_only and ident in anchor_ids and not relative.startswith("records/")):
                    raise ValueError("Public detail path does not match its published role")
                if ident in award_summaries:
                    if digest([{**item, "procedure_history": [], "is_summary": True}, translation]) != award_summaries[ident]:
                        raise ValueError("Award index differs from its full source/translation pair")
                signal = evidence_checked(item, translation)
                if ident in award_summaries and not is_public_award(signal, datetime.now(UTC)):
                    raise ValueError("Non-awarded record detected in award history")
                if ident in anchor_ids:
                    history_ids.update(event["signal_id"] for event in signal.procedure_history + signal.buyer_history
                                       if event.get("signal_id"))
                for part, count in procedure_parts(detail):
                    reference = signal.procedure_id, count
                    if procedure_references.setdefault(part, reference) != reference:
                        raise ValueError("Conflicting procedure history references")
                    if ident in anchor_ids:
                        anchored_procedures.add(part)
                if signal.buyer_history_ref:
                    reference = signal.buyer_history_ref
                    buyer_url, count = reference["url"], reference["count"]
                    if (not signal.buyer_id or not isinstance(buyer_url, str) or not buyer_url.startswith("buyers/")
                            or type(count) is not int or count < 0
                            or buyer_references[buyer_url].setdefault(signal.buyer_id, count) != count):
                        raise ValueError("Conflicting or invalid buyer history references")
                    if ident in anchor_ids:
                        anchored_buyers.add((buyer_url, signal.buyer_id))
                if ident in public_ids:
                    if manifest_only:
                        memberships = {market for market, countries in MARKETS.items()
                                       if set(countries).intersection(signal.countries)}
                        if not memberships or set(pointer["markets"]) != memberships:
                            raise ValueError("Current detail market membership mismatch")
                        for market in memberships:
                            expected_markets[market].add(ident)
                        current_summaries[ident] = digest(current_summary(item, signal, translation))
                        if translation:
                            current_translations[ident] = {**translation, "description": ""}
                    else:
                        legacy_index_facts[ident] = (search_text(signal, translation), ranking_evidence(
                            {"capability_evidence": signal.capability_evidence}))
            del page
        for relative, references in buyer_references.items():
            page = load(relative)
            buyers = page["buyers"] if "buyers" in page else {page["buyer_id"]: page}
            if buyers.keys() != references.keys():
                raise ValueError("Buyer bucket includes identities outside its manifest")
            for buyer_id, count in references.items():
                if "buyers" not in page and not relative.startswith(f"buyers/{buyer_id}-"):
                    raise ValueError("Buyer history path does not match its identity")
                for event in buyer_records(buyers[buyer_id], buyer_id, count, load):
                    if (relative, buyer_id) in anchored_buyers:
                        history_ids.add(event["signal_id"])
        for relative, (procedure_id, count) in procedure_references.items():
            events = procedure_records(load(relative), procedure_id, count)
            if relative in anchored_procedures:
                history_ids.update(event["signal_id"] for event in events)
        context_ids = {ident for ident, pointer in records.items() if pointer.get("view") == "history"}
        if (set(records) != public_ids | award_ids | context_ids or context_ids - history_ids
                or context_ids & (public_ids | award_ids) or public_ids & award_ids):
            raise ValueError("Detail manifest is missing public records or includes unlinked history")
        current_markets = data.current_feed["markets"]
        if manifest_only and set(current_markets) != set(MARKETS):
            raise ValueError("Current indexes do not cover the configured markets")
        for market, pointer in current_markets.items():
            page = load(pointer["url"])
            if len(page["signals"]) != pointer["count"]:
                raise ValueError("Current index manifest count mismatch")
            index_ids = {s["id"] for s in page["signals"]}
            if len(index_ids) != len(page["signals"]):
                raise ValueError("Duplicate current index identity")
            if manifest_only and (not pointer["url"].startswith(f"current/{market}-")
                                  or index_ids != expected_markets[market]):
                raise ValueError("Current index membership does not match its record details")
            expected_translations = {}
            for item in page["signals"]:
                ident = item["id"]
                if ident not in public_ids:
                    raise ValueError("Current index contains an unavailable record")
                if market not in records[ident]["markets"]:
                    raise ValueError("Current index market membership mismatch")
                if manifest_only:
                    if digest(item) != current_summaries[ident]:
                        raise ValueError("Current index differs from its full record")
                    if ident in current_translations:
                        expected_translations[ident] = current_translations[ident]
                else:
                    text, evidence = legacy_index_facts[ident]
                    if item.get("search_text") != text:
                        raise ValueError("Current index lost complete source/English search text")
                    if "ranking_evidence" in item and item["ranking_evidence"] != evidence:
                        raise ValueError("Current index ranking evidence differs from its validated detail")
            if manifest_only and page.get("translations", {}) != expected_translations:
                raise ValueError("Current index translations differ from their full records")
    if inventory_path:
        # Export retains old content-addressed files for readers already in flight.
        # Cache only the validated graph, never unrelated or obsolete files.
        files = {path.name, *checked_files}
        if data.current_feed:
            files.add("manifest.json")
            if (path.parent / "manifest.json.gz").exists():
                files.add("manifest.json.gz")
        inventory_path.parent.mkdir(parents=True, exist_ok=True)
        inventory_path.write_text(json.dumps(sorted(files)) + "\n", encoding="utf-8")
    return len(public_ids), len(award_ids), len(checked_files)


if __name__ == "__main__":
    try:
        current, awards, pages = check_public_output(Path("app/public/data/manifest.json"), Path("tmp/public-data-files.json"))
    except (OSError, ValueError, KeyError) as exc:
        raise SystemExit(str(exc)) from None
    print(f"Public output checked: {current} current records, {awards} awards and {pages} hashed data files; evidence and links verified.")
