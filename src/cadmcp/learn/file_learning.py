"""Bind learning tasks to current CAD file content and caller-curated findings."""
import hashlib
import json
from typing import Literal

from pydantic import Field

from ..drawing_delivery import Digest, Label
from ..ir.common import Strict
from .delta import StudyItem, StudyUnit, plan_delta


class StudyFile(Strict):
    file: Label
    method: Label = Field(description="独立学习问题及方法版本，含影响结论的工况、单位和参数版本")
    configuration: Label = Field(description="实际构型。只读文件内嵌信息可填 saved-content-only")
    sha256: Digest | None = None
    depends_on: dict[Label, Label] = Field(default_factory=dict, max_length=256)


class FileUnit(Strict):
    source: Label
    items: dict[Label, StudyFile] = Field(min_length=1, max_length=256)


class ArchiveRef(Strict):
    file: Label
    sha256: Digest


class FileLearning(Strict):
    candidates: list[FileUnit] = Field(min_length=1, max_length=4096)
    completed: list[ArchiveRef] = Field(default_factory=list, max_length=64)


class Finding(Strict):
    source: Label
    item: Label
    fingerprint: Digest
    status: Literal["learned"]
    finding: Label


class Findings(Strict):
    format: Literal["cadmcp-file-learning-v1"]
    records: list[Finding] = Field(min_length=1, max_length=65536)


def plan_files(request, identify, load):
    archive, findings, disputed = {}, {}, set()
    for ref in request.completed:
        for index, row in enumerate(load(ref).records):
            key = row.fingerprint
            digest = hashlib.sha256(row.finding.encode()).digest()
            if findings.setdefault(key, digest) != digest:
                disputed.add(key)
            archive.setdefault(key, dict(source=row.source, item=row.item, archive=ref.file,
                                         archive_sha256=ref.sha256, record_index=index))
    for key in disputed:
        archive.pop(key)
    units, observed = [], {}
    for unit in request.candidates:
        items = {}
        for name, spec in unit.items.items():
            kind, digest, issue = identify(spec)
            # Use the format and document kind, never the basename or a directory.
            method = json.dumps(["file/v1", *kind, spec.method], separators=(",", ":"))
            items[name] = StudyItem(method=method, configuration=spec.configuration,
                                    sha256=digest, depends_on=spec.depends_on)
            observed[unit.source, name] = digest, issue
        units.append(StudyUnit(source=unit.source, items=items))
    result = plan_delta([], units, archive=archive)
    for row in result["items"]:
        row["file_sha256"], row["input_issue"] = observed[row["source"], row["item"]]
        row["conflicting_findings"] = row["fingerprint"] in disputed
    return dict(**result, scope="declared_file_inputs_only", geometry_verified=False,
                motion_authorized=False, purchase_authorized=False)
