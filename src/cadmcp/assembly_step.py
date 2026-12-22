"""Independent placement schedule for a flattened STEP export of one assembly."""
from collections import Counter
from hashlib import sha256
import math
from typing import Annotated

from pydantic import Field, model_validator

from .carriage_space import CarriageSpace
from .drawing_delivery import Label
from .expr import evaluate, resolve_parameters
from .ir import AssemblySpec
from .ir.assembly_resolve import component_frames, identity
from .ir.common import Strict
from .linear_sweep import LinearSweep
from .ir.resolve import ResolvedRef
from .ring_plate import RingFile


Number = Annotated[float, Field(strict=True, allow_inf_nan=False, ge=-1e7, le=1e7)]
Vector = tuple[Number, Number, Number]
Row = tuple[Number, Number, Number, Number]
MAX_PARTS = 128


class LocalDatum(Strict):
    origin_mm: Vector
    rotate_deg: Vector = (0., 0., 0.)


class ExportSource(RingFile):
    datums: dict[str, LocalDatum] = Field(default_factory=dict, max_length=64)

    @model_validator(mode="after")
    def local_coordinates(self):
        if any(not name.startswith("CS_") or name == "CS_Origin" for name in self.datums):
            raise ValueError("use named CS_ datums without redefining CS_Origin")
        return self


class AssemblyStep(Strict):
    assembly: AssemblySpec
    sources: dict[str, ExportSource] = Field(min_length=1, max_length=MAX_PARTS,
        description="按装配规格 source 精确匹配的单实体局部 STEP 和定位基准")
    exported: RingFile
    basis: Label
    sweep: LinearSweep | None = None
    carriage: CarriageSpace | None = None
    export_to_assembly: tuple[Row, Row, Row] | None = Field(None,
        description="已知的导出坐标至装配坐标刚体变换，3×4，平移 mm，默认同坐标")

    @model_validator(mode="after")
    def coverage(self):
        if self.carriage:
            self.carriage.cover(self.sweep)
        if set(self.sources) != {c.source for c in self.assembly.components}:
            raise ValueError("STEP sources must cover precisely the assembly component definitions")
        if self.assembly.parameter_links:
            raise ValueError("resolve cross-model links before checking exported positions")
        if len(self.assembly.components) > MAX_PARTS:
            raise ValueError("too many components for one STEP comparison")
        if self.export_to_assembly:
            x, y, z = (v[:3] for v in self.export_to_assembly)
            cross = [x[i-2]*y[i-1]-x[i-1]*y[i-2] for i in range(3)]
            if (any(abs(math.hypot(*v)-1) > 1e-10 for v in (x, y, z))
                    or abs(sum(a*b for a, b in zip(x, y))) > 1e-10 or math.dist(cross, z) > 1e-10):
                raise ValueError("expected a right-handed rigid export transform")
        return self


def schedule(request):
    spec = request.assembly
    params = resolve_parameters(spec.parameters)
    total = 0
    references = {}
    for component in spec.components:
        n = evaluate(component.array.count, params) if component.array else 1
        if not math.isfinite(n) or not 1 <= n <= MAX_PARTS or int(n) != n or total+n > MAX_PARTS:
            raise ValueError("expected positive integer quantities within the STEP comparison limit")
        total += int(n)
        refs = {"CS_Origin": ResolvedRef("CS_Origin", "csys", (0., 0., 0.))}
        for name, d in request.sources[component.source].datums.items():
            refs[name] = ResolvedRef(name, "csys", d.origin_mm, d.rotate_deg)
        references[component.id] = refs
    rows = list(component_frames(spec, params, references))
    if len({name.casefold() for name, _, _ in rows}) != total:
        raise ValueError("ambiguous expanded occurrence IDs")
    return rows


def check_export(q, load, *, capture=None):
    from .learn.assembly_step import compare_occurrences

    rows = schedule(q)

    def verified(item):
        raw = load(item)
        if sha256(raw).hexdigest() != item.sha256:
            raise ValueError("STEP content changed")
        return raw

    transform = q.export_to_assembly or identity()[:3]
    if q.sweep:
        q.sweep.cover([key for key, _, _ in rows])
    installed = {} if q.carriage else capture
    report = compare_occurrences(rows, q.sources, verified, verified(q.exported), transform, q.sweep,
                                 capture=installed)
    if q.carriage:
        from .learn.carriage_space import check_space
        report["carriage"] = (check_space(q.carriage, q.sweep, installed, {n: m for n, _, m in rows})
                              if report["matched"] else dict(status="not_run", reason="unverified_geometry"))
        if capture is not None:
            capture.update(installed)
    return dict(report, basis=q.basis, assembly=q.assembly.name, exported_sha256=q.exported.sha256,
                export_to_assembly=transform, expected_quantities=dict(Counter(c.source for _, c, _ in rows)),
                source_sha256={k: s.sha256 for k, s in q.sources.items()},
                scope="installed_solid_geometry_only", bom_extras_excluded=len(q.assembly.bom_extras),
                identity_verified=False, motion_authorized=False, production_release=False)
