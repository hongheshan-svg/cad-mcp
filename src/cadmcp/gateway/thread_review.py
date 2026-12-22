"""Read-only drawing group review using hash-bound source files."""
import hashlib
from pathlib import Path
from typing import Literal

from pydantic import Field

from ..drawing_delivery import Digest, Label
from ..ir.common import Strict
from ..errors import CAPABILITY_UNSUPPORTED, CHECKS_NOT_PASSED, DOC_NOT_FOUND, SPEC_INVALID, CadError
from ..learn.step_shoulders import _LIMIT, measure_step_shoulders
from ..learn.step_taps import TapLocations, review_sites


class MemberThreadRequest(Strict):
    step_sha256: Digest
    pdf_sha256: Digest
    definition: str = Field(pattern=r"^#[0-9]{1,12}$")
    part_no: Label
    side: Literal["+x", "-x", "+y", "-y", "+z", "-z"]
    scale: float = Field(strict=True, gt=0, allow_inf_nan=False)
    landmark_mm: float = Field(strict=True, gt=0, allow_inf_nan=False)
    pilot_mm: float = Field(strict=True, gt=0, allow_inf_nan=False)
    depth_tail_mm: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False)


def _source_path(policy, file, suffixes):
    path = Path(file)
    if not path.is_absolute() or path.suffix.lower() not in suffixes:
        raise CadError(SPEC_INVALID, f"expected absolute path ending in {suffixes}")
    path = path.resolve()
    policy.check_read(path)
    if not path.is_file() or path.suffix.lower() not in suffixes:
        raise CadError(DOC_NOT_FOUND, "source file not found")
    return path


def review_member_sources(policy, file, pdf, request: MemberThreadRequest):
    from ..learn.member_threads import review_member_threads
    from ..learn.step_leaf import SourceMismatch

    try:
        step = _source_path(policy, file, (".step", ".stp"))
        drawing = _source_path(policy, pdf, (".pdf",))
        # The STEP reader streams the file, so a large assembly need not fit in RAM.
        result = review_member_threads(step, drawing, request.step_sha256, request.definition,
                                       request.part_no, request.side, request.scale, request.landmark_mm,
                                       request.pilot_mm, depth_tail=request.depth_tail_mm,
                                       expected_pdf_sha256=request.pdf_sha256)
    except SourceMismatch as exc:
        raise CadError(CHECKS_NOT_PASSED, str(exc)) from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read member review source") from exc
    except (ValueError, RuntimeError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, "member review requires OCP and PDFium") from exc

    sites = result.get("landmark_depth", {}).get("sites", [])
    empty = [dict(member_body=s["member_body"], entry_body=s["entry_body"], origin_mm=s["origin_mm"])
             for s in sites if s["status"] == "empty_tail"]
    if request.depth_tail_mm is not None and not sites:
        raise CadError(CHECKS_NOT_PASSED, "requested depth evidence is missing")
    status = "empty_tail" if empty else "review_required" if sites else "not_requested"
    return dict(ok=True, native_executed=False, hash_verified=True, drawing_verified=False, depth_status=status,
                requires_review=True, depth_checked=len(sites), empty_tail_sites=empty, **result)


def _source(policy, name, suffixes, digest):
    path = _source_path(policy, name, suffixes)
    with path.open("rb") as stream:
        data = stream.read(_LIMIT+1)
    if len(data) > _LIMIT:
        raise CadError(SPEC_INVALID, "source exceeds review size limit")
    if hashlib.sha256(data).hexdigest() != digest:
        raise CadError(CHECKS_NOT_PASSED, f"{path.suffix} digest mismatch")
    return data


def review_seat_faces(policy, file, pdf, step_sha256, pdf_sha256):
    from ..learn.seat_faces import review_seat_faces as compare

    try:
        if Path(file).stem != Path(pdf).stem:
            raise ValueError("expected same-stem STEP and PDF")
        data = _source(policy, file, (".step", ".stp"), step_sha256)
        sheet = _source(policy, pdf, (".pdf",), pdf_sha256)
        result = compare(data, sheet, Path(file).stem)
    except ImportError as exc:
        raise CadError(CAPABILITY_UNSUPPORTED, f"missing offline review dependency: {exc}") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read counterbore evidence") from exc
    except (ValueError, RuntimeError, OverflowError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    return dict(ok=True, step_sha256=step_sha256, pdf_sha256=pdf_sha256, **result)


def review_threads(policy, file: str, pdf: str, request: TapLocations):
    digests = {group.drawing_sha256 for group in request.drawing_groups}
    if len(digests) != 1:
        raise CadError(SPEC_INVALID, "provide groups from one drawing PDF")
    digest, = digests
    try:
        if not _source(policy, pdf, (".pdf",), digest).startswith(b"%PDF-"):
            raise CadError(SPEC_INVALID, "missing PDF header")
        data = _source(policy, file, (".step", ".stp"), request.sha256)
        report = measure_step_shoulders(data, solid_id=request.solid)
        result = review_sites(report, request)
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read thread review source") from exc
    except ValueError as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    return dict(ok=True, native_executed=False, step_sha256=request.sha256, solid=request.solid,
                pdf_sha256=digest, hash_verified=True, drawing_verified=False, **result)


def review_blind(policy, file, pdf, snapshot, step_sha256, pdf_sha256, snapshot_sha256, spec):
    return review_plate_sources(policy, file, pdf, snapshot, step_sha256, pdf_sha256, snapshot_sha256, spec)


def review_plate_sources(policy, file, pdf, snapshot, step_sha256, pdf_sha256, snapshot_sha256, spec, *,
                         mass_only=False):
    import json

    from ..ir.resolve import resolve_part
    from ..learn.blind_evidence import compare_blind, read_sheet

    try:
        data = _source(policy, file, (".step", ".stp"), step_sha256)
        sheet = _source(policy, pdf, (".pdf",), pdf_sha256)
        saved = _source(policy, snapshot, (".json",), snapshot_sha256)
        if len(saved) > 1_000_000 or Path(file).stem != Path(pdf).stem:
            raise ValueError("expected same-stem STEP and PDF and a small JSON snapshot")
        title, notes = read_sheet(sheet, Path(file).stem)
        part = resolve_part(spec)
        record = json.loads(saved.decode("utf-8-sig"))
        if mass_only:
            from ..learn.mass_evidence import measured_volume, review_mass

            report = review_mass(part, measured_volume(data), title, record)
        else:
            report = compare_blind(part, measure_step_shoulders(data), title, notes, record)
    except ImportError as exc:
        from ..errors import CAPABILITY_UNSUPPORTED

        raise CadError(CAPABILITY_UNSUPPORTED, f"missing offline review dependency: {exc}") from exc
    except OSError as exc:
        raise CadError(DOC_NOT_FOUND, "cannot read plate evidence") from exc
    except (ValueError, OverflowError, RecursionError) as exc:
        raise CadError(SPEC_INVALID, str(exc)) from exc
    return dict(ok=True, step_sha256=step_sha256, pdf_sha256=pdf_sha256,
                snapshot_sha256=snapshot_sha256, **report)
