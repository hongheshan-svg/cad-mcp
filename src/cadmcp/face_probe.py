"""Check planar contact radii in the part frame, independently of assembly pose."""
import math
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .drawing_delivery import Digest, Label
from .ir.common import Strict
from .learn.tripod import Coordinate, _matrix

Point = tuple[Coordinate, Coordinate, Coordinate]
Radius = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False, le=1e6)]


class FaceSample(Strict):
    center_mm: Point
    expected_radius_mm: Radius


class FaceProbe(Strict):
    native_sha256: Digest
    configuration: Label
    step_sha256: Digest
    normal: Point
    samples: list[FaceSample] = Field(min_length=1, max_length=128)

    @model_validator(mode="after")
    def unique(self):
        if abs(math.hypot(*self.normal)-1.) > 1e-8:
            raise ValueError("unit face normal required")
        if len({s.center_mm for s in self.samples}) != len(self.samples):
            raise ValueError("deduplicate native probe points")
        return self


def plan_probe(variant, source, contacts):
    """Map registered points to the unrotated part once, including half-turn samples."""
    matrix = _matrix(variant.transform)
    normal = matrix[2][:3]
    samples = {}
    for c in contacts:
        xyz = c["registered_point_mm"]
        point = tuple(math.fsum(matrix[i][j]*(xyz[i]-matrix[i][3]) for i in range(3)) for j in range(3))
        if point in samples and abs(samples[point]-c["radius_mm"]) > 1e-7:
            raise ValueError("conflicting STEP radii at the same point")
        samples[point] = c["radius_mm"]
    if samples:
        return FaceProbe(native_sha256=source.native_sha256, configuration=source.configuration,
                         step_sha256=variant.sha256, normal=normal,
                         samples=[FaceSample(center_mm=k, expected_radius_mm=v) for k, v in samples.items()])


def compare(probe, hits, tolerance):
    rows = []
    for sample, hit in zip(probe.samples, hits, strict=True):
        row = sample.model_dump(mode="json")
        if hit is None:
            row.update(status="unresolved")
        else:
            if len(hit) != 3 or not all(map(math.isfinite, hit)):
                raise ValueError("invalid boundary point")
            diff = [x-y for x, y in zip(hit, sample.center_mm)]
            if abs(math.fsum(x*y for x, y in zip(diff, probe.normal))) > 1e-5:
                raise ValueError("boundary point outside probe plane")
            radius = math.hypot(*diff)
            delta = radius-sample.expected_radius_mm
            row.update(nearest_mm=hit, radius_mm=radius, difference_mm=delta,
                       status="matched" if abs(delta) <= tolerance else "mismatch")
        rows.append(row)
    return dict(samples=rows, native_sha256=probe.native_sha256, configuration=probe.configuration,
                step_sha256=probe.step_sha256, tolerance_mm=tolerance,
                matched=all(x["status"] == "matched" for x in rows), production_release=False,
                lifting_verified=False)


class ProbeReading(FaceSample):
    status: Literal["matched", "unresolved", "mismatch"]
    nearest_mm: Point | None = None
    radius_mm: Radius | None = None
    difference_mm: Coordinate | None = None


class ProbeReadback(Strict):
    ok: Literal[True]
    native_sha256: Digest
    step_sha256: Digest
    configuration: Label
    tolerance_mm: Radius
    matched: bool
    samples: list[ProbeReading] = Field(min_length=1, max_length=128)
    production_release: Literal[False]
    lifting_verified: Literal[False]


def probe_delta(probe: FaceProbe, prior: FaceProbe, readback: ProbeReadback, tolerance_mm: float):
    """Replay paired historical evidence. Only plan measurements, never certify a live file."""
    same = (probe.native_sha256, probe.step_sha256, probe.configuration, probe.normal) == (
        prior.native_sha256, prior.step_sha256, prior.configuration, prior.normal)
    verified = False
    if same:
        try:
            hits = [list(r.nearest_mm) if r.nearest_mm is not None else None for r in readback.samples]
            replay = compare(prior, hits, readback.tolerance_mm)
            verified = dict(ok=True, **replay) == readback.model_dump(mode="json", exclude_none=True)
        except ValueError:
            pass
    history = {r.center_mm: r for r in readback.samples} if verified else {}
    pending, reused = [], []
    for s in probe.samples:
        r = history.get(s.center_mm)
        if (r and r.status == "matched" and r.expected_radius_mm == s.expected_radius_mm
                and abs(r.difference_mm) <= tolerance_mm):
            reused.append(r.model_dump(mode="json"))
        else:
            pending.append(s)
    remaining = probe.model_copy(update={"samples": pending}) if pending else None
    return dict(reused=reused, measure=remaining.model_dump(mode="json") if remaining else None,
                history_verified=verified, tolerance_mm=tolerance_mm, live_file_checked=False,
                production_release=False, lifting_verified=False)
