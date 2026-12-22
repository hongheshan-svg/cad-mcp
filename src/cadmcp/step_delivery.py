"""Independently reimport the commercial work order's STEP deliverables."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath

import yaml

from .acceptance_case import WORK_ORDER_PAD_COUNTS
from .adapters.creo.files import document_name
from .adapters.freecad.adapter import FreeCADAdapter
from .adapters.freecad.compile import compile_part
from .errors import CAPABILITY_UNSUPPORTED, CadError
from .ir.assembly_resolve import ResolvedAssembly, identity, matmul
from .ir.resolve import ResolvedPart


STEP_SUFFIXES = {".step", ".stp"}


def _part_reference(part: ResolvedPart) -> dict:
    if part.base_type == "extrude":
        return {"type": "part_plan", "plan": compile_part(part)}
    if (part.base_type == "shaft" and part.shaft_steps
            and not any((part.shaft_chamfer, part.shoulder_fillets, part.shaft_features, part.flange_holes, part.cross_holes,
                         part.end_holes, part.center_holes, part.holes, part.pockets, part.bosses, part.finishes, part.gear, part.casting))
            and len(part.shaft_bores) <= 1 and all(bore["through"] and not bore.get("kw") for bore in part.shaft_bores)):
        return {"type": "shaft", "steps_mm": part.shaft_steps, "bore_mm": part.shaft_bores[0]["d"] if part.shaft_bores else 0}
    raise CadError(CAPABILITY_UNSUPPORTED, f"cannot construct an independent STEP reference for {part.name}")


def spec_step_reference(name: str, models: dict[str, ResolvedPart | ResolvedAssembly]) -> tuple[dict, set[str]]:
    """Build an independent reference with one solid plan per part and a pose per occurrence."""
    parts, instances, used = {}, [], set()

    def visit(model_name, matrix, role, ancestors):
        model = models.get(model_name)
        if model is None or model_name in ancestors:
            raise CadError(CAPABILITY_UNSUPPORTED, f"missing or circular STEP reference for {role}")
        used.add(model_name)
        if isinstance(model, ResolvedPart):
            if model_name not in parts:
                parts[model_name] = _part_reference(model)
            instances.append({"role": role, "model": model_name, "matrix": matrix})
            return
        if not model.instances:
            raise CadError(CAPABILITY_UNSUPPORTED, f"cannot verify a STEP export of empty assembly {model_name}")
        for item in model.instances:
            kind, _, child = item.source.source.partition(":")
            if kind not in {"asm", "part"}:
                raise CadError(CAPABILITY_UNSUPPORTED, f"STEP verification needs a registered specification for {role}/{item.id}")
            visit(child, matmul(matrix, item.transform), f"{role}/{item.id}", ancestors | {model_name})

    visit(name, identity(), name, set())
    return {"parts": parts, "instances": instances}, used


def _digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _required_roles(cad, stage):
    return {"assembly", "shaft"} if stage == "release" or cad == "solidedge" else {"shaft"}


def _check_entries(cad, entries, *, reissued, include_reissued_shaft=False):
    required = {(stage, role) for stage in ("release", "native-edit") for role in _required_roles(cad, stage)}
    if reissued:
        required.add(("revision-b", "assembly"))
        if include_reissued_shaft:
            required.add(("revision-b", "shaft"))
    actual = {(entry["stage"], entry["role"]) for entry in entries}
    if actual != required or len(entries) != len(required) or len({entry["file"].casefold() for entry in entries}) != len(entries):
        raise ValueError(f"Wrong STEP deliverables for {cad}: missing {sorted(required - actual)}, extra or duplicate {sorted(actual - required)}")


def record_step_artifacts(report, sources, output):
    """Associate the STEP copies with their native file roles using actual release names."""
    by_model = {document_name(sources[role].name).casefold(): role for role in ("assembly", "shaft")}
    output = output.resolve()
    native_edit = report["native_edit"]
    stages = {"release": report["deliverables"],
              "native-edit": [*native_edit.get("deliverables", []), *native_edit.get("shaft_deliverables", [])]}
    reissue = report.get("reissue", {})
    if reissue.get("verified"):
        stages["revision-b"] = reissue["deliverables"]
    entries = []
    for stage, artifacts in stages.items():
        base_report = report if stage == "release" else reissue if stage == "revision-b" else {}
        verified = {Path(row["source_file"]).resolve(): (name, row) for name, row in base_report.get("published_step_exports", {}).items()}
        for artifact in artifacts:
            path = Path(artifact["file"]).resolve()
            if path.suffix.casefold() not in STEP_SUFFIXES:
                continue
            source = Path(artifact["source_file"])
            role = by_model.get(document_name(source.name).casefold())
            if (role is None or (stage == "release" and source.resolve() != sources[role])
                    or (stage == "revision-b" and source.resolve() != Path(reissue.get(f"{role}_source", "")).resolve())):
                raise ValueError(f"Unexpected native source for STEP: {source}")
            if not path.is_relative_to(output) or _digest(path) != artifact["sha256"]:
                raise ValueError(f"STEP output changed or is outside the evidence folder: {path}")
            entry = {"file": path.relative_to(output).as_posix(), "role": role, "stage": stage,
                     "sha256": artifact["sha256"], "source_sha256": artifact["source_sha256"]}
            if verified:
                name, proof = verified.get(source.resolve(), (None, {}))
                if (artifact.get("archive_file") != proof.get("file") or proof.get("sha256") != entry["sha256"]
                        or proof.get("source_sha256") != entry["source_sha256"]):
                    raise ValueError(f"STEP copy differs from the verified archive for {source}")
                entry["archive_model"] = name
            entries.append(entry)
    _check_entries(report["target"]["cad"], entries, reissued=bool(reissue.get("verified")),
                   include_reissued_shaft=bool(reissue.get("published_step_exports")))
    report["step_artifacts"] = entries
    report["step_inspection"] = {"status": "pending"}


def _reference(cad, stage, role):
    revised = stage == "native-edit"
    if role == "shaft":
        shoulder = 34 if revised and cad == "creo" else 36
        return [{"role": "shaft", "type": "shaft", "steps_mm": [[25 if revised else 22, 25], [38, shoulder], [24, 20]],
                 "bore_mm": 12 if revised else 10}]
    holes = [[-20, 0, 8], [25, 0, 8]] if revised else [[-25, 0, 7], [25, 5 if stage == "revision-b" else 0, 7]]
    return [{"role": "plate", "type": "box", "size_mm": [80, 50, 16 if revised else 12], "origin_mm": [-40, -25, 0],
             "holes_mm": holes},
            *({"role": f"pad#{index + 1}", "type": "box", "size_mm": [20, 18, 6], "origin_mm": [22 * index - 10, -9, -6]}
              for index in range(WORK_ORDER_PAD_COUNTS[cad]))]


def verify_step_deliverables(report, output, validator):
    cad = report["target"]["cad"]
    if cad not in WORK_ORDER_PAD_COUNTS:
        raise ValueError(f"Unknown commercial CAD in STEP evidence: {cad!r}")
    entries = report["step_artifacts"]
    reissue = report.get("reissue", {})
    archived = {"release": report.get("published_step_exports", {}), "revision-b": reissue.get("published_step_exports", {})}
    _check_entries(cad, entries, reissued=bool(reissue.get("verified")), include_reissued_shaft=bool(archived["revision-b"]))
    output = output.resolve()
    inspection = {"status": "verified", "engine": validator.info(), "artifacts": []}
    for entry in entries:
        relative = PurePosixPath(entry["file"])
        directory = "." if entry["stage"] == "release" else entry["stage"]
        if (relative.parent.as_posix() != directory or relative.suffix.casefold() not in STEP_SUFFIXES
                or "\\" in entry["file"] or ":" in entry["file"]):
            raise ValueError(f"Invalid evidence path for STEP: {relative}")
        path = (output / Path(*relative.parts)).resolve()
        if not path.is_relative_to(output) or _digest(path) != entry["sha256"]:
            raise ValueError(f"STEP evidence file changed or is outside the package: {relative}")
        if stage_archive := archived.get(entry["stage"]):
            proof = stage_archive.get(entry.get("archive_model"), {})
            if any(proof.get(field) != entry[field] for field in ("sha256", "source_sha256")):
                raise ValueError(f"STEP evidence differs from the verified archive: {relative}")
        try:
            geometry = validator.inspect_step(path, _reference(cad, entry["stage"], entry["role"]))
        except Exception as exc:
            raise ValueError(f"STEP geometry check failed for {relative}: {exc}") from exc
        if _digest(path) != entry["sha256"]:
            raise ValueError(f"STEP changed during reimport: {relative}")
        inspection["artifacts"].append({**entry, **geometry})
    return inspection


def load_step_validator(config):
    workers = yaml.safe_load(config.read_text(encoding="utf-8"))["workers"]
    freecad = [row for row in workers if row.get("adapter") == "freecad"]
    if len(freecad) != 1:
        raise ValueError("Select a node config with one FreeCAD worker for STEP reimport")
    worker = freecad[0]
    return FreeCADAdapter(str(worker["version"]), **{key: worker[key] for key in ("python", "module_path", "timeout") if key in worker})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", required=True, type=Path, help="commercial acceptance evidence directory")
    parser.add_argument("--config", required=True, type=Path, help="node config for a FreeCAD Python runtime")
    args = parser.parse_args()
    try:
        report = json.loads((args.evidence / "acceptance.json").read_text(encoding="utf-8"))
        result = verify_step_deliverables(report, args.evidence, load_step_validator(args.config))
    except Exception as exc:
        result = {"status": "failed", "error": str(exc)}
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return int(result["status"] == "failed")


if __name__ == "__main__":
    raise SystemExit(main())
