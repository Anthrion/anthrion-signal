import gzip
import json
import runpy
from pathlib import Path

import pytest

from anthrion_signal.cli import public_data
from anthrion_signal.discovery import prefilter
from anthrion_signal.models import Dataset, EnglishText
from anthrion_signal.public_context import attach_history
from anthrion_signal.public_compression import DETAIL_LIMIT
from anthrion_signal.public_feed import export_current, atomic_public_json, ranking_evidence
from anthrion_signal.public_snapshot import read_public_snapshot
from anthrion_signal.utils import atomic_json, digest, read_json


def make_feed(tmp_path, signal, config):
    signal.title, signal.description = "CRM source title", "Full original description with a rare final phrase."
    prefilter([signal], config["company_profile"], config["search_terms"], config["capabilities"])
    translation = EnglishText(source_hash=digest([signal.title, signal.description]), version="test", title="English CRM title",
                              description="Complete translated text with an English rare phrase.")
    data = Dataset(generated_at="2026-09-18T10:00:00Z", data_updated_at="2026-09-18T10:00:00Z", profile_version="1",
                   scoring_version="none", run={}, sources=[], capabilities=[], markets={}, evidence_catalog={},
                   signals=[signal], translations={signal.id: translation})
    attach_history([signal], [signal])
    data.current_feed = export_current(tmp_path, data)
    body = public_data(data)
    atomic_json(tmp_path / "app/public/data/current.json", body)
    atomic_json(tmp_path / "app/public/data/manifest.json", {**body, "signals": [], "translations": {}})
    return data


def test_indexes_keep_original_english_search_and_lazy_full_evidence(tmp_path, signal, config):
    data = make_feed(tmp_path, signal, config)
    root = tmp_path / "app/public/data"
    summary = read_json(root / data.current_feed["markets"]["GB"]["url"], {})["signals"][0]
    assert summary["description"] == "" and summary["is_summary"]
    assert "rare final phrase" in summary["search_text"] and "English rare phrase" in summary["search_text"]
    detail = read_json(root / data.current_feed["records"][signal.id]["url"], {})["records"][signal.id]
    assert summary["ranking_evidence"] == ranking_evidence(detail["signal"])
    assert summary["ranking_evidence"]
    assert "capability_evidence" not in summary and "lots" not in summary
    assert all(set(item) == {"capability", "strength", "field", "context"} for item in summary["ranking_evidence"])
    assert detail["signal"]["description"] == signal.description
    assert not detail["signal"]["buyer_history"]
    buyer = read_json(root / detail["signal"]["buyer_history_ref"]["url"], {})["buyers"][signal.buyer_id]
    assert buyer["records"][0]["signal_id"] == signal.id
    checker = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_public_output.py"))["check_public_output"]
    atomic_json(root / "obsolete.json", {"old": "unreferenced export"})
    inventory = tmp_path / "tmp/public-data-files.json"
    assert checker(root / "current.json", inventory)[0] == 1
    assert set(json.loads(inventory.read_text())) == {
        "current.json", "manifest.json", detail["signal"]["buyer_history_ref"]["url"],
        *[p["url"] for p in data.current_feed["markets"].values()],
        *[p["url"] for p in data.current_feed["records"].values()],
    }


def test_buyer_history_larger_than_a_detail_preserves_all_records(tmp_path, signal, config):
    data = make_feed(tmp_path, signal, config)
    title = "Été municipal " * 160_000
    signal.buyer_history = [{**signal.buyer_history[0], "signal_id": f"old-{i}", "title": title} for i in range(8)]
    assert len(title.encode()) * len(signal.buyer_history) > DETAIL_LIMIT
    data.current_feed = export_current(tmp_path, data)
    root = tmp_path / "app/public/data"
    manifest = {**public_data(data), "signals": [], "translations": {}}
    manifest["run"]["public_signals"] = 1
    (root / "current.json").unlink()
    atomic_public_json(root / "manifest.json", manifest)
    atomic_public_json(root / "manifest.json.gz", manifest)

    detail = read_json(root / data.current_feed["records"][signal.id]["url"], {})["records"][signal.id]
    ref = detail["signal"]["buyer_history_ref"]
    buyer = read_json(root / ref["url"], {})["buyers"][signal.buyer_id]
    actual = []
    for part in buyer["parts"]:
        decoded = gzip.decompress((root / part["url"]).read_bytes())
        assert len(decoded) <= DETAIL_LIMIT
        records = json.loads(decoded)["records"]
        assert len(records) == part["count"]
        actual.extend(records)
    assert actual == signal.buyer_history
    assert len(actual) == ref["count"]

    checker = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_public_output.py"))["check_public_output"]
    inventory = tmp_path / "tmp/public-data-files.json"
    assert checker(root / "manifest.json", inventory)[0] == 1
    assert {part["url"] for part in buyer["parts"]}.issubset(json.loads(inventory.read_text()))
    (root / buyer["parts"][-1]["url"]).unlink()
    with pytest.raises(FileNotFoundError):
        checker(root / "manifest.json")


def test_oversized_procedure_history_is_shared_and_reassembled_in_order(tmp_path, signal, config):
    data = make_feed(tmp_path, signal, config)
    text = "Révision du marché 🙂 " * 125_000
    signal.procedure_history = [
        {**signal.procedure_history[0], "signal_id": f"event-{i}", "title": text} for i in range(7)
    ]
    assert len(text.encode()) * len(signal.procedure_history) > DETAIL_LIMIT
    other = signal.model_copy(update={"id": "same-procedure"})
    data.signals.append(other)
    data.translations[other.id] = data.translations[signal.id]
    data.current_feed = export_current(tmp_path, data)
    root = tmp_path / "app/public/data"
    (root / "current.json").unlink()
    manifest = {**public_data(data), "signals": [], "translations": {}}
    manifest["run"]["public_signals"] = 2
    atomic_public_json(root / "manifest.json", manifest)
    atomic_public_json(root / "manifest.json.gz", manifest)

    entries = [read_json(root / data.current_feed["records"][s.id]["url"], {})["records"][s.id]
               for s in data.signals]
    ref = entries[0]["procedure_history_ref"]
    assert entries[1]["procedure_history_ref"] == ref
    assert all(entry["signal"]["procedure_history"] == [] for entry in entries)
    assert ref["count"] == len(signal.procedure_history)
    for part in ref["parts"]:
        assert len(gzip.decompress((root / part["url"]).read_bytes())) <= DETAIL_LIMIT
    rebuilt = read_public_snapshot(root / "manifest.json")
    assert all(s["procedure_history"] == signal.procedure_history for s in rebuilt["signals"])

    checker = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_public_output.py"))["check_public_output"]
    inventory = tmp_path / "tmp/public-data-files.json"
    assert checker(root / "manifest.json", inventory)[0] == 2
    assert {part["url"] for part in ref["parts"]} == {
        name for name in json.loads(inventory.read_text()) if name.startswith("procedures/")
    }


def test_compact_evidence_deduplicates_translation_without_losing_scope():
    original = {"capability": "crm", "strength": "needs", "field": "title", "context": "uncertain",
                "basis": "original", "quote": "CRM"}
    translated = {**original, "basis": "english_translation", "quote": "Translated CRM"}
    delivery = {**original, "field": "description", "context": "delivery"}
    compact = ranking_evidence({"capability_evidence": [original, translated, delivery]})
    assert len(compact) == 2
    assert {item["context"] for item in compact} == {"uncertain", "delivery"}


def test_bootstrap_rejects_a_rehashed_market_that_drops_a_current_record(tmp_path, signal, config):
    make_feed(tmp_path, signal, config)
    root = tmp_path / "app/public/data"
    (root / "current.json").unlink()
    manifest = read_json(root / "manifest.json", {})
    manifest["run"]["public_signals"] = 1
    checker = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_public_output.py"))["check_public_output"]

    def write_manifest():
        atomic_public_json(root / "manifest.json", manifest)
        atomic_public_json(root / "manifest.json.gz", manifest)

    write_manifest()
    assert checker(root / "manifest.json")[0] == 1
    empty = {"schema_version": "1.0", "signals": [], "translations": {}}
    relative = f"current/GB-{digest(empty)[:16]}.json.gz"
    atomic_public_json(root / relative, empty)
    manifest["current_feed"]["markets"]["GB"] = {"url": relative, "count": 0}
    write_manifest()
    with pytest.raises(ValueError, match="Current index membership"):
        checker(root / "manifest.json")


def test_rehashed_index_cannot_invent_stronger_ranking_evidence(tmp_path, signal, config):
    data = make_feed(tmp_path, signal, config)
    root = tmp_path / "app/public/data"
    pointer = data.current_feed["markets"]["GB"]
    page = read_json(root / pointer["url"], {})
    page["signals"][0]["ranking_evidence"][0]["strength"] = "invented"
    pointer["url"] = f"current/GB-{digest(page)[:16]}.json.gz"
    atomic_public_json(root / pointer["url"], page)
    body = public_data(data)
    atomic_json(root / "current.json", body)
    atomic_json(root / "manifest.json", {**body, "signals": [], "translations": {}})
    checker = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_public_output.py"))["check_public_output"]
    with pytest.raises(ValueError, match="ranking evidence differs"):
        checker(root / "current.json")


def test_award_summary_requires_the_exact_full_record_and_preserved_timeline(tmp_path, signal, config, now):
    from anthrion_signal.award_history import export_awards
    award = signal.model_copy(update={"signal_type": "AWARD", "status": "complete"})
    data = make_feed(tmp_path, signal, config)
    data.signals, data.translations = [], {}
    records = {}
    data.award_history = export_awards(tmp_path, [award], config, now, records)
    data.current_feed = export_current(tmp_path, data, records)
    root = tmp_path / "app/public/data"
    def write_root():
        body = public_data(data)
        atomic_json(root / "current.json", body)
        atomic_json(root / "manifest.json", {**body, "signals": [], "translations": {}})
    write_root()
    checker = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_public_output.py"))["check_public_output"]
    assert checker(root / "current.json")[1] == 1
    pointer = data.award_history["GB"]
    page = read_json(root / pointer["url"], {})
    page["signals"][0]["title"] = "Changed scope in the index"
    pointer["url"] = f"awards/GB-{digest(page)[:16]}.json.gz"
    atomic_public_json(root / pointer["url"], page)
    write_root()
    with pytest.raises(ValueError, match="Award index differs"):
        checker(root / "current.json")


def test_content_change_preserves_previous_manifest_dependencies(tmp_path, signal, config):
    data = make_feed(tmp_path, signal, config)
    old = data.current_feed["records"][signal.id]["url"]
    old_bytes = (tmp_path / "app/public/data" / old).read_bytes()
    signal.description += " Changed source requirement."
    data.translations = {}
    data.current_feed = export_current(tmp_path, data)
    assert old != data.current_feed["records"][signal.id]["url"]
    assert (tmp_path / "app/public/data" / old).read_bytes() == old_bytes


def test_linked_history_gets_full_details_without_becoming_a_live_lead(tmp_path, signal, config, now):
    from anthrion_signal.award_history import export_awards
    from anthrion_signal.public_feed import record_file
    signal.buyer_name = "Council history fixture"
    earlier = signal.model_copy(deep=True, update={"id": "history-old", "title": "Park grounds maintenance", "description": "Complete grounds maintenance specification.", "status": "complete"})
    # A new lead can make a years-old contact visible for the first time.
    contact = {"email": "office@example.org", "name": "Buyer", "source_url": earlier.primary_source_url}
    earlier.contacts = [{**contact, "url": "other@example.org"}]
    unrelated = earlier.model_copy(deep=True, update={"id": "unlinked-old", "buyer_name": "Separate authority", "buyer_id": None, "buyer_identifiers": [], "ocid": "separate", "procedure_id": None, "procedure_identifiers": []})
    data = make_feed(tmp_path, signal, config)
    records = {}
    data.award_history = export_awards(tmp_path, [signal, earlier, unrelated], config, now, records, [signal],
                                      current_translations=data.translations)
    assert records[earlier.id]["view"] == "history"
    assert unrelated.id not in records
    data.current_feed = export_current(tmp_path, data, records)
    root = tmp_path / "app/public/data"
    detail = json.loads(gzip.decompress((root / records[earlier.id]["url"]).read_bytes()))["records"][earlier.id]
    assert detail["signal"]["description"] == earlier.description
    assert detail["signal"]["contacts"] == [contact]
    assert earlier.contacts[0]["url"] == "other@example.org"
    current = read_json(root / data.current_feed["markets"]["GB"]["url"], {})
    assert [s["id"] for s in current["signals"]] == [signal.id]
    checker = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_public_output.py"))["check_public_output"]
    def roots():
        body = public_data(data)
        atomic_json(root / "current.json", body)
        atomic_json(root / "manifest.json", {**body, "signals": [], "translations": {}})
    roots()
    checker(root / "current.json")
    # A shared, correctly hashed bucket must not carry additional unpublished records.
    history_url = records[earlier.id]["url"]
    bucket = json.loads(gzip.decompress((root / history_url).read_bytes()))
    bucket["records"][unrelated.id] = {"signal": {**detail["signal"], "id": unrelated.id}}
    extra_url = f"history/abc-{digest(bucket)[:16]}.json.gz"
    (root / extra_url).write_bytes(gzip.compress(json.dumps(bucket).encode()))
    data.current_feed["records"][earlier.id]["url"] = extra_url
    roots()
    with pytest.raises(ValueError, match="outside its manifest"):
        checker(root / "current.json")
    data.current_feed["records"][earlier.id]["url"] = history_url
    # A retained record cannot publish itself by referring to its own buyer page.
    attach_history([unrelated], [unrelated])
    _, pointer = record_file(tmp_path, unrelated, view="history")
    data.current_feed["records"][unrelated.id] = pointer
    roots()
    with pytest.raises(ValueError, match="unlinked history"):
        checker(root / "current.json")


def test_history_titles_only_reuse_translations_for_the_same_original_source(signal):
    translation = EnglishText(source_hash=digest([signal.title, signal.description]), version="test", title="English timeline title", description="English scope")
    attach_history([signal], [signal], {signal.id: translation})
    assert signal.buyer_history[0]["title_en"] == "English timeline title"
    signal.title += " Revised"
    attach_history([signal], [signal], {signal.id: translation})
    assert "title_en" not in signal.buyer_history[0]


def test_history_buckets_preserve_full_records_and_split_without_overwriting_old_versions(tmp_path, signal):
    from anthrion_signal.public_feed import history_files
    prefixes = {}
    for number in range(4097):
        ident = f"history-{number}"
        prefix = digest(ident)[:3]
        if prefix in prefixes:
            identifiers = [prefixes[prefix], ident]
            break
        prefixes[prefix] = ident
    signals = [signal.model_copy(deep=True, update={"id": ident, "description": "Portail français — complete source. " * 30}) for ident in identifiers]
    manifest = history_files(tmp_path, signals, {}, {})
    assert len({ref["url"] for ref in manifest.values()}) == 1
    path = tmp_path / "app/public/data" / manifest[identifiers[0]]["url"]
    original = path.read_bytes()
    decoded = gzip.decompress(original)
    payload = json.loads(decoded)
    assert set(payload["records"]) == set(identifiers)
    assert all(payload["records"][item.id]["signal"]["description"] == item.description for item in signals)
    assert history_files(tmp_path, list(reversed(signals)), {}, {}) == manifest
    assert path.read_bytes() == original
    split = history_files(tmp_path, signals, {}, {}, max_bytes=len(decoded) - 1)
    assert len({ref["url"] for ref in split.values()}) == 2
    assert path.read_bytes() == original
    signals[0].description += " Published amendment."
    assert history_files(tmp_path, signals, {}, {})[identifiers[0]]["url"] != manifest[identifiers[0]]["url"]
    assert path.read_bytes() == original


def test_corrupt_hashed_detail_fails_publication_validation(tmp_path, signal, config):
    data = make_feed(tmp_path, signal, config)
    root = tmp_path / "app/public/data"
    file = root / data.current_feed["records"][signal.id]["url"]
    page = read_json(file, {})
    page["records"][signal.id]["signal"]["description"] = "Tampered"
    atomic_public_json(file, page)
    checker = runpy.run_path(str(Path(__file__).resolve().parents[2] / "scripts/check_public_output.py"))["check_public_output"]
    with pytest.raises(ValueError, match="content hash"):
        checker(root / "current.json")


def test_every_expanded_market_has_consistent_official_ted_partition(config):
    from anthrion_signal.markets import MARKETS, TED_COUNTRIES
    source = next(s for s in config["sources"]["sources"] if s["id"] == "ted")
    assert {"BE", "NL", "FR", "CH", "AT", "IE", "PT", "PL", "EE", "LV", "LT", "CZ", "RO", "BG", "HR", "HU", "LU", "CY", "MT", "SI", "SK"} <= set(source["countries"])
    for market in source["countries"]:
        assert market in MARKETS and config["search_terms"]["markets"][market]["enabled"]
        assert config["search_terms"]["markets"][market]["ted_codes"][0] in TED_COUNTRIES
