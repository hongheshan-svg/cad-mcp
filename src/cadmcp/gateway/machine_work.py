"""Offline, digest-bound machine worklists. Return small projections by default."""
import hashlib
import json
import tempfile
from operator import itemgetter
from pathlib import Path

from pydantic import Field

from ..changeset import _sha256
from ..drawing_delivery import Label
from ..errors import CadError, SPEC_INVALID
from ..ir.common import Strict
from ..machine_impact import impact
from ..machine_work import plan, review_queue
from ..ring_plate import RingFile
from .pitch_design import _encoded
from .station_input import _bytes, _check
from .thread_review import _source_path
from .trunnion import _unique


class StandardRegister(RingFile):
    book: Label
    sheet: Label
    header_row: int = Field(strict=True, ge=1)


class MachineWork(Strict):
    native_root: Label
    snapshot: RingFile
    catalog: RingFile
    flags: RingFile | None = None
    history: RingFile | None = None
    previous: RingFile | None = None
    standard_bom: StandardRegister | None = None


def _load(policy, ref, *, saved=False):
    p = _source_path(policy, ref.file, (".json",))
    if saved:
        _check(p.name == "work.json" and p.parent.name.startswith("machine-work-")
               and p.parent.parent == policy.workspace_root.resolve(), "expected a saved machine plan")
    return json.loads(_bytes(p, 128 << 20, ref.sha256), object_pairs_hook=_unique)


def _sources(policy, root, machine, catalog):
    _check(root.is_absolute() and root.is_dir(), "expected absolute native project directory")
    root = root.resolve()
    _check(machine["missing_active"] == machine["outside_copies"] == [], "unresolved machine references")
    hashes = {}
    stamps = {}

    def digest(file, suffix):
        p = Path(file)
        _check(not p.drive and not p.is_absolute() and p.as_posix() == file and ".." not in p.parts,
               "expected project-relative POSIX path")
        path = _source_path(policy, str(root / p), (suffix,))
        _check(path.relative_to(root).as_posix() == file and path not in stamps, "duplicate or escaped source")
        stat = path.stat()
        stamps[path] = (stat.st_size, stat.st_mtime_ns)
        return _sha256(path)

    files = {}
    for name, item in catalog.items():
        hashes[name] = digest(name, {"assembly": ".sldasm", "part": ".sldprt"}[item["kind"]])
        for d in item["drawings"]:
            f = d["file"]
            n = d["reported_dangling"]
            _check(n is None or type(n) is int and n >= 0, "invalid dangling count")
            if f not in files:
                files[f] = dict(sha256=digest(f, ".slddrw"), total=n)
            _check(files[f]["total"] == n, "conflicting drawing counts")
    for path, stamp in stamps.items():
        stat = path.stat()
        _check((stat.st_size, stat.st_mtime_ns) == stamp, "native source changed during scan")

    def row(path, native, config):
        p = Path(native)
        _check(p.is_absolute(), "expected absolute snapshot reference")
        name = p.resolve().relative_to(root).as_posix()
        item = catalog[name]
        return dict(path=path, model=name, configuration=config, kind=item["kind"], number=item["number"],
                    sha256=hashes[name], drawings=[dict(file=d["file"], sha256=files[d["file"]]["sha256"])
                                                   for d in item["drawings"]])

    rows = [row([], machine["model"], machine["configuration"])]
    _check(rows[0]["sha256"] == machine["source_sha256"], "machine root changed")
    excluded = []
    occurrences = machine["occurrences"]
    first = [r for r in occurrences if "/" not in r["instance"]]
    _check(sorted(first, key=itemgetter("instance")) == sorted(machine["top"], key=itemgetter("instance")), "top-level mismatch")
    seen = set()
    for r in occurrences:
        path = r["instance"].split("/")
        folded = tuple(s.casefold() for s in path)
        _check(all(path) and folded not in seen, "duplicate or empty occurrence")
        seen.add(folded)
        _check(type(r["suppression"]) is int, "invalid suppression state")
        if r["suppressed"] is True and r["suppression"] == 0:
            excluded.append(r)
            continue
        _check(r["suppressed"] is False and r["suppression"] == 2 and Path(r["loaded"]) == Path(r["saved_path"]),
               "expected resolved active occurrence")
        rows.append(row(path, r["loaded"], r["configuration"]))
    return rows, excluded, files


def _flags(report, files):
    result = {}
    for row in report["source_drawings"]:
        name = row["drawing"]
        anchors = sum(f["visible"] is True and f["anchor_on_page"] is True for f in row["flags"])
        _check(name not in result and row["sha256"] == files[name]["sha256"]
               and row["total"] == files[name]["total"] == len(row["flags"])
               and anchors == row["visible_anchors_on_page"], "drawing evidence mismatch")
        result[name] = row
    return result


def _history(audit, rows):
    result = {}
    lookup = {(r["model"], r["configuration"]): r for r in rows}
    for entry in audit["rows"]:
        key = entry["model"], entry["configuration"]
        model = lookup[key]
        _check(key not in result and model["number"] == entry["code"] and entry["kind"] == model["kind"]
               and model["sha256"] == entry["model_hash"]
               and dict(file=entry["original"]["file"], sha256=entry["drawing_hash"]) in model["drawings"],
               "historical source mismatch")
        issues = [name for name, field in (("mass_mismatch", "mass_mismatch"), ("mounting_hold", "mounting_holds"),
                                           ("volume_conflict", "volume_conflicts"), ("trial_evidence", "trials"))
                  if entry[field]]
        if any((version.get("design_signature") or {}).get("status") != "verified"
               for version in entry["replicas"]):
            issues.append("historical_designer_review")
        status = entry["volume_status"]
        if entry["volume_source_conflict"]:
            issues.append("volume_conflict")
        if status != "verified":
            issues.append("volume_" + {"partial": "partial", "not_provided": "unchecked",
                                       "conflicting": "conflict", "no_replica": "no_replica"}[status])
        result[key] = dict(issues=issues, volume_status=status, versions=entry["replicas"],
                           conflicts=entry["volume_conflicts"], trials=entry["trials"],
                           mounting_holds=entry["mounting_holds"])
    return result


def create(service, file, sha256):
    policy = service.policy
    try:
        req = MachineWork.model_validate(_load(policy, RingFile(file=file, sha256=sha256)))
        machine = _load(policy, req.snapshot)["machine"]
        raw = _load(policy, req.catalog)
        catalog = {r["model"]: r for r in raw["models"]}
        _check(len(catalog) == len(raw["models"]), "duplicate catalog model")
        rows, excluded, files = _sources(policy, Path(req.native_root), machine, catalog)
        meta = raw["summary"]
        _check(meta["configuration"] == machine["configuration"] and meta["active_occurrences"] == len(rows)-1
               and meta["suppressed_occurrences"] == len(excluded), "snapshot totals mismatch")
        flags = _flags(_load(policy, req.flags), files) if req.flags else {}
        history = _history(_load(policy, req.history), rows) if req.history else {}
        data = plan(rows, catalog, flags=flags, history=history)
        if source := req.standard_bom:
            from ..standard_register import reconcile

            reconcile(data, _load(policy, source), source.book, source.sheet, source.header_row)
        data.update(inputs=req.model_dump(), rows=rows, suppressed=excluded)
        summary = data["summary"]
        summary.update(suppressed=len(excluded), audited_jobs=len(history), inspected_drawings=len(flags),
                       pose_verified=False, production_release=False)
        previous = _load(policy, req.previous, saved=True) if req.previous else None
        if previous is not None:
            diff = impact(previous["rows"], rows)
            data["impact"] = diff
            summary.update(changed_items=len(diff["changes"]), replacements=len(diff["replacements"]),
                           affected_branches={k: len(v) for k, v in diff["affected_stations"].items()})
        queue = review_queue(data, previous)
        data.update(delta=queue["delta"], urgent=queue["urgent"])
        summary.update(queue["summary"])
        payload = _encoded(data)
        _check(len(payload) <= 128 << 20, "machine plan too large")
        root = policy.workspace_root.resolve()
        root.mkdir(parents=True, exist_ok=True)
        output = Path(tempfile.mkdtemp(prefix="machine-work-", dir=root)) / "work.json"
        with output.open("xb") as stream:
            stream.write(payload)
        return dict(**summary, file=str(output), sha256=hashlib.sha256(payload).hexdigest())
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, OSError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, "invalid machine inputs or inaccessible source") from exc


def detail(service, file, sha256, job=None, issue=None, offset=0, section="jobs"):
    try:
        data = _load(service.policy, RingFile(file=file, sha256=sha256), saved=True)
        _check(offset >= 0 and not (job and issue) and not (section == "jobs" and job and offset), "invalid work selection")
        if section in ("delta", "urgent", "standard_parts"):
            _check(not job and not issue and section in data, "expected a current review queue")
            rows = data[section]
        elif section == "changes":
            _check("impact" in data and not job and not issue, "expected a comparison")
            fields = ("model", "configuration", "kind", "reasons")
            rows = [{k: r[k] for k in fields} for r in data["impact"]["changes"]]
        elif section == "versions":
            _check(bool(job), "specify a job")
            rows = (data["jobs"][job]["history"] or {}).get("versions", [])
        elif section == "jobs" and job:
            item = data["jobs"][job]
            history = item["history"] or {}
            summary = dict(volume_status=history.get("volume_status"), versions=len(history.get("versions", [])))
            conflicts = history.get("conflicts", [])
            if conflicts:
                summary["conflicts"] = len(conflicts)
                summary["samples"] = []
                for conflict in conflicts[:3]:
                    sample = dict(model_hash=conflict["model_hash"], reason=conflict["reason"][:300])
                    if corner := conflict.get("corner_review"):
                        sample["corner_review"] = {k: corner[k] for k in (
                            "status", "matched", "expected", "loss_if_square_mm3", "residual_if_square_mm3",
                            "consistent_with_square_corners") if k in corner}
                    summary["samples"].append(sample)
            rows = [dict(item, history=summary)]
        elif section == "jobs":
            fields = ("id", "number", "model", "configuration", "instances", "priority", "wave", "issues")
            rows = [{k: data["jobs"][i][k] for k in fields} for wave in data["waves"] for i in wave
                    if not issue or issue in data["jobs"][i]["issues"]]
        else:
            raise ValueError("unknown section")
        end = min(len(rows), offset + 10)
        page = rows[offset:end]
        _check(len(_encoded(page)) <= 32768, "inspect oversized job in local work.json")
        return dict(total=len(rows), items=page, next_offset=end if end < len(rows) else None,
                    production_release=False)
    except (KeyError, IndexError, AttributeError, TypeError, ValueError, OSError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, "invalid saved machine plan or job") from exc
