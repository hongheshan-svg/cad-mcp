"""Validate a locally resolved SolidWorks assembly receipt before archive ingestion."""
from hashlib import file_digest
from pathlib import Path


def recovered_assembly_record(evidence, *, scope):
    if (evidence.get("stage") != "complete" or not evidence.get("solidworks_exited") or evidence.get("error")
            or evidence.get("processed") != 1):
        raise ValueError("resolved assembly probe did not complete")
    record = evidence["record"]
    proof = record["readback_snapshot"]
    native = evidence["native"]
    source = evidence["source"]
    references = set(record["references"])
    if (record["source"] != "solidworks" or record["kind"] != "assembly" or record["status"] != "ok"
            or record["abs"] != source or proof["method"] != "resolved_local_archive_copy"
            or native["source"] != "cad" or native["kind"] != "assembly" or native["file"] != source
            or native["reference_scope"] != "active_occurrences" or native["unresolved_references"]
            or not references or references != set(native["references"]) or record.get("errors")
            or record.get("configuration") != evidence["configuration"]):
        raise ValueError("resolved assembly proof does not match the normalized record")

    snapshots = evidence["snapshots"]
    if (set(snapshots) != references | {source}
            or proof["source_sha256"] != snapshots[source]["sha256"]
            or proof["loaded_model_sha256"] != {path: snapshots[path]["sha256"] for path in references}
            or record["size"] != snapshots[source]["size"]
            or record["mtime"] != snapshots[source]["mtime_ns"] // 10**9):
        raise ValueError("saved checksums do not cover the assembly and its loaded paths")
    occurrences = evidence["occurrences"]
    if (any(row.get("suppressed") or row.get("archive_path") not in references for row in occurrences)
            or sorted((row["instance"], row["archive_path"], row.get("configuration") or "") for row in occurrences)
            != sorted((row["name"], row["file"], row.get("configuration") or "") for row in record["components"])):
        raise ValueError("loaded assembly occurrences do not match the normalized record")

    verified = {}
    for file, expected in snapshots.items():
        path = Path(file).resolve(strict=True)
        if not path.is_relative_to(scope):
            raise ValueError(f"resolved assembly receipt crosses the authorized archive: {path.name}")
        before = path.stat()
        version = before.st_size, before.st_mtime_ns
        if version != (expected["size"], expected["mtime_ns"]):
            raise ValueError(f"archive snapshot changed for {path.name}")
        with path.open("rb") as handle:
            digest = file_digest(handle, "sha256").hexdigest()
        after = path.stat()
        if digest != expected["sha256"] or version != (after.st_size, after.st_mtime_ns):
            raise ValueError(f"archive checksum changed for {path.name}")
        verified[path] = version
    for path, version in verified.items():
        after = path.stat()
        if (after.st_size, after.st_mtime_ns) != version:
            raise ValueError(f"archive snapshot changed during receipt validation for {path.name}")
    return record
