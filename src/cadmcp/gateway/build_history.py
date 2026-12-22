"""Stream checked-build audit records and expose only bounded, batch-local fields."""
import json
import re
from collections import Counter
from contextlib import closing
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from ..drawing_delivery import Digest
from ..errors import CadError, CHECKS_NOT_PASSED, SPEC_INVALID
from .checked_build import BuildExpectation


_OPS = {"checked_build": ("executed",), "checked_rehearsal": ("restored",),
        "checked_build_failed": ("rolled_back", "restore_unconfirmed")}
_HEADER = re.compile(rb'^\{"t": "[0-9T:-]{19}", "op": "([a-zA-Z0-9_]+)", "args": ')
_BUILD_OPS = {op.encode("ascii") for op in _OPS}


def _next_candidate(source, number, after, record):
    """Skip unrequested JSONL rows without allocating a full CAD result."""
    while record is None or number < record:
        prefix = source.readline(256)
        if not prefix:
            break
        number += 1
        # Only fast-path the envelope emitted by ChangeSession.log. Older or
        # reordered envelopes still go through the normal JSON parser.
        if number > after:
            match = _HEADER.match(prefix)
            if match is None or match[1] in _BUILD_OPS:
                return number, prefix
        while prefix and not prefix.endswith(b"\n"):
            prefix = source.readline(64 << 10)
    return None


def iter_build_reports(session, after=0, record=None):
    """Keep physical JSONL numbers, including lines for unrelated operations."""
    path = session.root / "changeset.jsonl"
    if not path.exists():
        return
    if path.resolve() != session.root.resolve() / path.name:
        raise ValueError("invalid journal location")
    with path.open("rb") as source:
        start = after if record is None else record-1
        candidate = _next_candidate(source, 0, start, record)
        while candidate is not None:
            number, prefix = candidate
            event = json.loads(prefix if prefix.endswith(b"\n") else prefix + source.readline())
            # Look ahead only to the next candidate header. A malformed later
            # record must not invalidate a complete page or a direct lookup.
            candidate = _next_candidate(source, number, start, record)
            op = event["op"]
            if op not in _OPS:
                continue
            report = event.get("result", {}).get("report")
            if not report or report.get("change_id") != session.id:
                continue
            checkpoint = event["args"]["checkpoint"]
            if (type(checkpoint) is not int or checkpoint < 0 or type(report["checkpoint"]) is not int
                    or report["checkpoint"] != checkpoint or report["outcome"] not in _OPS[op]
                    or type(report["rehearse"]) is not bool
                    or (op != "checked_build_failed" and report["rehearse"] != (op == "checked_rehearsal"))):
                raise ValueError("inconsistent build record")
            yield number, report, candidate is not None


# Explicit projections keep arbitrary native diagnostics, local paths, references
# outside the batch and future log fields out of both output modes.
class _Projection(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False, extra="ignore")


class _Measurements(_Projection):
    volume_mm3: float | None = None
    mass_kg: float | None = None
    bbox_mm: list[float] | None = Field(default=None, min_length=3, max_length=3)
    pdf_pages: int | None = None


class _Native(_Measurements):
    bbox_bounds_mm: list[float] | None = Field(default=None, min_length=6, max_length=6)


class _Material(_Projection):
    status: Literal["pending_native_export", "matched", "mismatch"]
    added_mm3: float | None = None
    removed_mm3: float | None = None
    total_volume_delta_mm3: float | None = None


_Metric = Literal["volume_mm3", "mass_kg", "bbox_mm", "pdf_pages"]


class _Step(_Projection):
    step: int
    name: str = Field(min_length=1, max_length=255, pattern=r"^[^/\\:\x00-\x1f]+$")
    kind: Literal["part", "assembly", "drawing"]
    status: Literal["completed", "failed", "blocked", "not_run"]
    depends_on: list[str] = Field(exclude=True)
    affected_by: int | None = None
    sha256: Digest | None = None
    regen: str | None = Field(default=None, pattern=r"^[a-z_]{1,32}$")
    cad: _Native | None = None
    estimate: _Measurements | None = None
    build_snapshot: _Measurements | None = None
    expect: BuildExpectation | None = None
    delta_from_expected: _Measurements | None = None
    delta_from_estimate: _Measurements | None = None
    mismatch: list[_Metric] | None = Field(default=None, max_length=4)
    unverified: list[_Metric] | None = Field(default=None, max_length=4)
    expectation_pending: bool | None = None
    step_change: _Material | None = None


class _Batch(_Projection):
    checkpoint: int
    outcome: Literal["executed", "restored", "rolled_back", "restore_unconfirmed"]
    rehearse: bool
    failed_step: int | None
    steps: list[_Step] = Field(min_length=1, max_length=64, exclude=True)
    phase: Literal["execution", "rehearsal_restore"] | None = None
    error_code: str | None = Field(default=None, pattern=r"^[A-Z0-9_]{1,64}$")


def _project(number, report, expand):
    batch = _Batch.model_validate(report)
    rows = batch.steps
    names = {r.name: r.step for r in rows}
    if (len(names) != len(rows) or any(len(set(r.depends_on)) != len(r.depends_on) for r in rows)
            or [r.step for r in rows] != list(range(1, len(rows)+1))
            or [r.step for r in rows if r.status == "failed"] != (
                [] if batch.failed_step is None else [batch.failed_step])
            or any(r.affected_by is not None and r.affected_by != batch.failed_step for r in rows)
            or (batch.outcome in ("executed", "restored") and any(r.status != "completed" for r in rows))):
        raise ValueError("inconsistent build steps")
    item = batch.model_dump(exclude_unset=True)
    item.update(record=number, counts=dict(Counter(r.status for r in rows)),
                affected_steps=[r.step for r in rows if r.affected_by is not None])
    if batch.failed_step is not None:
        failed = rows[batch.failed_step-1]
        item["failure"] = failed.model_dump(exclude_unset=True, include={
            "name", "kind", "regen", "mismatch", "unverified", "delta_from_expected", "delta_from_estimate",
            "step_change"})
    if expand:
        item["steps"] = []
        for row in rows:
            deps = [names[name] for name in row.depends_on if name in names]
            item["steps"].append(dict(row.model_dump(mode="json", exclude_unset=True),
                                      depends_on_steps=deps, external_dependency_count=len(row.depends_on)-len(deps)))
    return item


def build_history(svc, change_id: str, after_record: int = 0, limit: int = 10, record: int | None = None):
    if (type(after_record) is not int or after_record < 0 or type(limit) is not int or not 1 <= limit <= 50
            or (record is not None and (type(record) is not int or record < 1 or after_record))):
        raise CadError(SPEC_INVALID, "expected limit 1..50 and either after_record >= 0 or record >= 1")
    session = svc._session()
    with svc._target(session.target_id).lock:
        if svc._session() is not session or session.id != change_id:
            raise CadError(SPEC_INVALID, "expected the current change ID")
        records, cursor = [], None
        try:
            with closing(iter_build_reports(session, after_record, record)) as reports:
                for number, report, more in reports:
                    records.append(_project(number, report, record is not None))
                    if record is not None:
                        break
                    if len(records) == limit:
                        cursor = number if more else None
                        break
        except (OSError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError) as exc:
            raise CadError(CHECKS_NOT_PASSED, "cannot verify checked-build log") from exc
        if record is not None and not records:
            raise CadError(SPEC_INVALID, "expected a checked-build record in this change")
        return dict(ok=True, change_id=session.id, records=records, next_after_record=cursor, production_release=False)
