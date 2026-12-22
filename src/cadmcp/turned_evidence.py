"""Bind selected callouts from a purchase sheet to a replayed turned part."""
from contextlib import closing
import hashlib
from pathlib import Path
import re

from pydantic import Field

from .axial_callouts import AxialCallout, locate_callouts
from .ir.common import Strict
from .learn.production_titles import title_block_hint
from .learn.purchase_plate import purchase_title
from .mating_land import MatingLand
from .spanner import SpannerCheck
from .pdf_delivery import _PDFIUM_LOCK
from .port_sheet import PortSheet, _fmt


class BoreTolerance(Strict):
    bore: str = Field(pattern=r"^B[1-9][0-9]{0,2}$")
    diameter_mm: float = Field(gt=0, le=99999)
    plus_minus_mm: float = Field(gt=0, le=99999)


class ExternalThread(Strict):
    diameter_mm: float = Field(gt=0, le=99999)
    pitch_mm: float = Field(gt=0, le=99999)


class ThreadCompanion(Strict):
    file: str = Field(min_length=1, max_length=1024)
    expected_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    step_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    page: int = Field(default=1, ge=1, le=999)
    revision: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,8}$")
    material: str = Field(pattern=r"^[\w .()/+-]{1,16}$")
    drawing: PortSheet


class TurnedEvidence(Strict):
    file: str = Field(min_length=1, max_length=1024)
    expected_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    step_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    page: int = Field(default=1, ge=1, le=999)
    revision: str = Field(pattern=r"^[A-Za-z0-9_.-]{1,8}$")
    material: str = Field(pattern=r"^[\w .()/+-]{1,16}$")
    basis: str = Field(min_length=1, max_length=240, pattern=r"\S")
    axial_callouts: list[AxialCallout] = Field(default_factory=list, max_length=6)
    bore_tolerances: list[BoreTolerance] = Field(default_factory=list, max_length=6)
    external_thread: ExternalThread | None = None
    mating_land: MatingLand | None = None
    spanner: SpannerCheck | None = None
    notes: list[str] = Field(default_factory=list, max_length=3)


_NUM = r"([0-9]{1,5}(?:\.[0-9]{1,6})?)"
_TOL = re.compile(rf"[ØΦ⌀]?\s*{_NUM}\s*±\s*{_NUM}")
_THREAD = re.compile(rf"M{_NUM}\s*[xX*×]\s*{_NUM}(\s*配作)?")


def _matches(pattern, lines, diameter):
    return [m for line in lines if (m := pattern.fullmatch(line)) and float(m[1]) == diameter]


def _labels(req, rows, lines):
    result = [f"采购图摘录　{req.revision}　{req.material}　PDF p.{req.page}　{req.expected_sha256[:12]}"]
    seen = set()
    for item in req.bore_tolerances:
        d, tol = item.diameter_mm, item.plus_minus_mm
        bands = [r for r in rows if r[0].startswith("B") and r[5] == r[6] == d]
        matches = _matches(_TOL, lines, d)
        if (len(bands) != 1 or bands[0][0] != item.bore or d in seen or tol >= d
                or len(matches) != 1 or float(matches[0][2]) != tol):
            raise ValueError("bore_tolerance_mismatch_or_ambiguous")
        seen.add(d)
        _, axis, _, a, b, *_ = bands[0]
        result.append(f"{item.bore}　{axis} {_fmt(a)} 至 {_fmt(b)}　Φ{matches[0][1]} ±{matches[0][2]}")
    if thread := req.external_thread:
        d = thread.diameter_mm
        matches = _matches(_THREAD, lines, d)
        if (sum(r[0] == "外圆" and r[5] == r[6] == d for r in rows) != 1
                or len(matches) != 1 or float(matches[0][2]) != thread.pitch_mm):
            raise ValueError("external_thread_mismatch_or_ambiguous")
        m = matches[0]
        result.append(f"外螺纹 M{m[1]}×{m[2]}{' 配作' if m[3] else ''}　牙型及有效牙长未验证")
    for note in req.notes:
        if not note.isprintable() or not 1 <= len(note.strip()) <= 35 or lines.count(note) != 1:
            raise ValueError("purchase_note_mismatch")
        result.append(note)
    result.append("标注对应关系按申报，箭头及作用面须对照原图复核。")
    return result


def _purchase_lines(req, data, info, source, records=None, rows=()):
    import pypdfium2 as pdf

    if req.step_sha256 != source.expected_sha256 or hashlib.sha256(data).hexdigest() != req.expected_sha256:
        raise ValueError("purchase_source_mismatch")
    try:
        with _PDFIUM_LOCK, closing(pdf.PdfDocument(data)) as doc:
            if req.page > len(doc):
                raise ValueError("purchase_page_missing")
            with closing(doc[req.page-1]) as page, closing(page.get_textpage()) as text:
                if not 0 < text.count_chars() <= 100_000:
                    raise ValueError("purchase_text_unavailable")
                title = purchase_title(page, text, Path(source.file).stem)
                if (not title or title["code"] != info.part_no or title["name"] != info.title
                        or title["revision"] != req.revision or title["material"] != req.material):
                    raise ValueError("purchase_title_mismatch" + title_block_hint())
                lines = [s.strip() for s in text.get_text_bounded().splitlines()]
                if records is not None and req.axial_callouts:
                    records.extend(locate_callouts(req.axial_callouts, page, text, lines, rows, req.external_thread))
    except pdf.PdfiumError as exc:
        raise ValueError("purchase_pdf_unreadable") from exc
    return lines


def checked_labels(req, data, info, source, rows, records=None):
    return _labels(req, rows, _purchase_lines(req, data, info, source, records, rows))


def companion_review(req, data, source, host, evidence):
    lines = _purchase_lines(req, data, req.drawing, source)
    thread = evidence.external_thread
    matches = _matches(_THREAD, lines, thread.diameter_mm)
    if len(matches) != 1 or float(matches[0][2]) != thread.pitch_mm:
        raise ValueError("companion_pitch_mismatch_or_ambiguous")
    # Only explicit quoted mating references. Absence is not confirmation.
    refs = sorted({m[1] for s in lines
                   if (m := re.fullmatch(r'与[“"]([A-Za-z0-9_.-]+)[”"]', s))})
    reverse = ("not_found" if not refs else
               "matched" if refs == [host.part_no] else "review_required")
    return dict(pdf_sha256=req.expected_sha256, page=req.page, revision=req.revision,
                part_no=req.drawing.part_no, thread_line=matches[0][0], referenced_parts=refs,
                reverse_reference=reverse, host_part_no=host.part_no,
                host_note_names_companion=any(re.search(
                    rf"(?<![A-Za-z0-9_.-]){re.escape(req.drawing.part_no)}(?![A-Za-z0-9_.-])", note)
                    for note in evidence.notes),
                diameter_mm=thread.diameter_mm, pitch_mm=thread.pitch_mm, production_release=False)
