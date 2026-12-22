"""Short-lived receipts for verified part drawings in an interrupted project review."""
import hashlib
import json
import shutil
import tempfile
from pathlib import Path

from ..changeset import _sha256
from ..errors import CHECKS_NOT_PASSED, CadError
from ..site_evidence import site_mismatch
from .project_progress import _model_signature


def read_project_evidence(review, checkpoint):
    path = Path(review["evidence"])
    try:
        if path.resolve() == path:
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() == review.get("evidence_sha256"):
                return json.loads(data)
    except (OSError, ValueError):
        pass
    raise CadError(CHECKS_NOT_PASSED, "project has unverified drawings or changed review evidence",
                   details={"evidence": str(path), "checkpoint": checkpoint})


def verify_project_files(review, evidence, records, models, checkpoint):
    """Bind every queued drawing to its saved model, native readback and numbered PDF."""
    manifest = Path(review["evidence"])
    expected = {item["name"]: item for item in records if item["kind"] == "drawing"}
    saved = {item["file"]: item["sha256"] for item in records}
    seen = set()
    failed = set()
    for index, row in enumerate(evidence["drawings"], 1):
        name = row["name"]
        if name not in expected:
            continue
        path = expected[name]["file"]
        owner = str(models[models[name].spec.model].file)
        native, printing = row["native"], row["pdf"]
        hashes = native.get("native_sha256", {})
        pdf = manifest.parent / f"{index:03}.pdf"
        if (name in seen or row.get("file") != path or row.get("plan_errors")
                or native.get("status") != "verified" or native.get("dangling")
                or native.get("file") != path or native.get("name") != name
                or hashes.get(path) != saved[path] or owner not in hashes
                or any(saved[p] != digest for p, digest in hashes.items() if p in saved)
                or printing.get("status") != "verified" or printing.get("file") != pdf.name
                or printing.get("drawing_file") != path or printing.get("native_sha256") != hashes
                or printing.get("external_native_sha256") != native.get("external_native_sha256")
                or not _matches_digest(pdf, printing.get("sha256"))):
            failed.add(name)
        seen.add(name)
    failed.update(expected.keys() - seen)
    if failed or not _matches_digest(manifest, review.get("evidence_sha256")):
        raise CadError(CHECKS_NOT_PASSED, "project has unverified drawings or changed review evidence",
                       details={"drawings": sorted(failed), "evidence": str(manifest), "checkpoint": checkpoint})


def _matches_digest(path, digest):
    try:
        return (path.is_file() and path.resolve() == path and path.stat().st_size > 0
                and _sha256(path) == digest)
    except OSError:
        return False


def verify_assembly_check(model, result, *, review=False):
    """Require live interface measurements independently of the solid-interference count."""
    check = result.get("interference", {}) if review else result
    if (not check.get("ok") or check.get("method") != "exact" or check.get("count") != 0
            or check.get("interferences") or check.get("unconfirmed_interferences")
            or check.get("partial_occurrence_paths") or review and check.get("status") != "verified"):
        raise CadError(CHECKS_NOT_PASSED, "assembly needs interference review", details=check)
    verified = {}
    for kind, sites in (("mounting", model.spec.mounting_sites), ("insert", model.spec.insert_sites)):
        if not sites:
            continue
        proof = result.get(kind) or {}
        mismatch = site_mismatch(kind, sites, proof)
        hashes = proof.get("native_sha256") or {}
        if (proof.get("status") != "verified" or proof.get("matched") != len(sites)
                or proof.get("total") != len(sites) or mismatch
                or hashes.get(model.file.name) != _sha256(model.file)
                or review and any((check.get("native_sha256") or {}).get(str(model.file.parent / name)) != digest
                                  for name, digest in hashes.items())):
            raise CadError(CHECKS_NOT_PASSED, f"{model.name} needs fresh {kind} site verification",
                           details={"expected": len(sites), "mismatch": mismatch, kind: proof})
        verified[kind] = proof
    model.measured.update(verified)


class ProjectReview:
    """Only this running queue can vouch for cached evidence. Never trust a journal path."""

    def __init__(self, progress, pid, adapter):
        self.key = (progress.path, pid, adapter)
        self._folder = None
        self._receipts = {}
        self.reused = 0

    @staticmethod
    def _signature(model, models, inputs):
        part = models.get(model.spec.model)
        if (not part or part.kind != "part" or model.deps != {part.name} or part.deps
                or inputs.external.digests or inputs.external.references
                or inputs.references.get(model.file) != {part.file}
                or inputs.references.get(part.file) or len(inputs.native_sha256) != 2):
            return None
        for item in (model, part):
            if (item.needs_rebuild or item.edited_outside_spec or not item.spec_basis_sha256
                    or inputs.native_sha256.get(item.file.name) != item.spec_basis_sha256):
                return None
        return (_model_signature(model), _model_signature(part), model.file, part.file,
                hashlib.sha256(repr(model.resolved).encode()).digest())

    def remember(self, model, models, inputs, row, pdf):
        if (row["native"]["status"] != "verified" or row["pdf"]["status"] != "verified"
                or row["native"].get("dangling") or row.get("plan_errors")):
            return
        key = self._signature(model, models, inputs)
        if key is None:
            return
        if self._folder is None:
            self._folder = tempfile.TemporaryDirectory(dir=self.key[0].parent, prefix=".review-cache-")
        folder = Path(self._folder.name)
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
            path = Path(stream.name)
            with pdf.open("rb") as source:
                shutil.copyfileobj(source, stream)
        evidence = json.dumps([row["native"], row["pdf"]], ensure_ascii=False).encode()
        path.with_suffix(".json").write_bytes(evidence)
        self._receipts[model.name] = key, path, hashlib.sha256(evidence).digest()

    def has_receipt(self, name):
        return name in self._receipts

    def restore(self, model, models, inputs, row, pdf):
        receipt = self._receipts.get(model.name)
        if not receipt or row.get("plan_errors"):
            return False
        key, path, digest = receipt
        if self._signature(model, models, inputs) != key:
            return False
        try:
            record = path.with_suffix(".json")
            if path.resolve() != path or record.resolve() != record:
                return False
            evidence = record.read_bytes()
            if hashlib.sha256(evidence).digest() != digest:
                return False
            native, printing = json.loads(evidence)
            if printing["file"] != pdf.name:
                return False
            shutil.copyfile(path, pdf)
            if _sha256(pdf) != printing["sha256"]:
                pdf.unlink()
                return False
        except OSError:
            pdf.unlink(missing_ok=True)
            return False
        row.update(native=native, pdf=printing)
        self.reused += 1
        return True

    def close(self):
        if self._folder is not None:
            self._folder.cleanup()
            self._folder = None
        self._receipts.clear()
