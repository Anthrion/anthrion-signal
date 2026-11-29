"""Read the public snapshot from its bootstrap and immutable record files."""
import json
import re
from collections import defaultdict

from .public_compression import decode_public_bytes
from .utils import digest, retained_path

PROCEDURE_PATH = r"procedures/[A-Za-z0-9_-]{1,100}-[a-f0-9]{16}\.json\.gz"
PATHS = re.compile(
    r"(?:(?:awards|current)/[A-Z]+-[a-f0-9]{16}|records/[A-Za-z0-9_-]{1,100}-[a-f0-9]{16}|"
    r"buyers/(?:buyer_[a-f0-9]{20}|bucket-[a-f0-9]{2}-[0-9]+)-[a-f0-9]{16})\.json(?:\.gz)?|"
    r"history/[a-f0-9]{3,64}-[a-f0-9]{16}\.json\.gz|" + PROCEDURE_PATH
)


def read_public_shard(root, relative):
    if not PATHS.fullmatch(relative):
        raise ValueError("Unsafe public data path")
    page = json.loads(decode_public_bytes((root / relative).read_bytes(), relative))
    suffix = ".json.gz" if relative.endswith(".gz") else ".json"
    if page.get("schema_version") != "1.0" or not relative.endswith(digest(page)[:16] + suffix):
        raise ValueError("Public content hash/schema mismatch")
    return page


def procedure_parts(detail):
    if "procedure_history_ref" not in detail:
        return []
    reference = detail["procedure_history_ref"]
    signal = detail["signal"]
    if (not isinstance(reference, dict) or type(reference.get("count")) is not int
            or signal.get("procedure_history") != []):
        raise ValueError("Invalid procedure history reference")
    procedure_id = signal.get("procedure_id")
    parts = reference.get("parts")
    if not procedure_id or not isinstance(parts, list) or not parts:
        raise ValueError("Invalid procedure history parts")
    paths = {}
    for part in parts:
        relative = part.get("url") if isinstance(part, dict) else None
        count = part.get("count") if isinstance(part, dict) else None
        if (not isinstance(relative, str) or not re.fullmatch(PROCEDURE_PATH, relative)
                or not relative.startswith(f"procedures/{procedure_id}-")
                or relative in paths or type(count) is not int or count < 1):
            raise ValueError("Invalid procedure history part reference")
        paths[relative] = count
    if sum(paths.values()) != reference["count"]:
        raise ValueError("Procedure history count mismatch")
    return paths.items()


def procedure_records(page, procedure_id, count):
    records = page.get("records")
    if (page.get("procedure_id") != procedure_id or not isinstance(records, list) or len(records) != count
            or any(not isinstance(event, dict) or not isinstance(event.get("signal_id"), str) for event in records)):
        raise ValueError("Procedure history part identity/count mismatch")
    return records


def read_public_snapshot(path, *, include_procedure_history=True):
    """Reconstruct complete current notices for offline audits, never for deployment."""
    path = retained_path(path)
    data = json.loads(decode_public_bytes(path.read_bytes(), path.name))
    if path.name not in {"manifest.json", "manifest.json.gz"}:
        return data
    paths = defaultdict(list)
    for ident, pointer in data["current_feed"]["records"].items():
        if pointer.get("view") == "opportunities":
            if not pointer["url"].startswith("records/"):
                raise ValueError("Current record points outside its detail files")
            paths[pointer["url"]].append(ident)
    signals, translations, timelines = [], {}, {}
    for relative, identifiers in paths.items():
        page = read_public_shard(path.parent, relative)
        for ident in identifiers:
            detail = page["records"][ident] if "records" in page else page
            if detail["signal"]["id"] != ident:
                raise ValueError("Record detail identity mismatch")
            signal = detail["signal"]
            if include_procedure_history and "procedure_history_ref" in detail:
                history = []
                for part, count in procedure_parts(detail):
                    if part not in timelines:
                        timelines[part] = procedure_records(
                            read_public_shard(path.parent, part), signal["procedure_id"], count)
                    elif len(timelines[part]) != count:
                        raise ValueError("Conflicting procedure history references")
                    history.extend(timelines[part])
                signal = {**signal, "procedure_history": history}
            signals.append(signal)
            if "translation" in detail:
                translations[ident] = detail["translation"]
    if len(signals) != data["run"]["public_signals"]:
        raise ValueError("Current record count does not match the public manifest")
    return {**data, "signals": signals, "translations": translations}
