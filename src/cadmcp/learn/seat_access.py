"""Coaxial tool paths from measured seats. All solids must share the same STEP frame."""
import hashlib
import math

from pydantic import Field, model_validator

from ..drawing_delivery import Label
from ..guided_axis import _Input
from ..ring_plate import RingFile
from ..slot_layout import Allowance, Length, Position


class SeatTarget(_Input):
    center_mm: list[Position] = Field(min_length=3, max_length=3)
    outward: list[Position] = Field(min_length=3, max_length=3)
    bore_mm: Length


class ToolBand(_Input):
    outer_mm: Length = Field(description="该段回转包络外径")
    inner_mm: Allowance = Field(description="整段保证空出的内径，实心包络填 0")
    length_mm: Length

    @model_validator(mode="after")
    def dimensions(self):
        if self.outer_mm-self.inner_mm < .001 or self.length_mm < .001:
            raise ValueError("need a positive tool wall and axial length")
        return self


class SeatTool(_Input):
    basis: Label
    start_mm: Allowance = Field(description="工具最前端距座面的轴向距离")
    radial_allowance_mm: Allowance = Field(description="径向包络增量，含工具误差、偏心及所需余隙")
    bands: list[ToolBand] = Field(min_length=1, max_length=8, description="从座面向外连续排列")


class SeatAccess(_Input):
    basis: Label = Field(description="安装状态、工具方向和同坐标系邻件范围")
    sites: dict[Label, SeatTarget] = Field(min_length=1, max_length=32)
    tools: dict[Label, SeatTool] = Field(min_length=1, max_length=16)
    neighbors: dict[Label, RingFile] = Field(default_factory=dict, max_length=64,
                                            description="同一坐标系下的单实体 STEP，不自动对齐")
    exit_margin_mm: float = Field(strict=True, ge=.001, le=1e4)

    @model_validator(mode="after")
    def limits(self):
        bands = sum(len(t.bands) for t in self.tools.values())
        if "host" in self.neighbors or bands*len(self.sites)*(1+len(self.neighbors)) > 4096:
            raise ValueError("host is reserved and at most 4096 section comparisons are allowed")
        return self


def _probe(origin, axis, start, end, band, extra):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from .channel_export import _solid
    from .step_access import _cylinder
    from .step_pair import _volume

    r = band.outer_mm/2+extra
    bore = max(0., band.inner_mm/2-extra)
    shell = _cylinder(origin, axis, r, start, end)
    if bore > 0:
        core = _cylinder(origin, axis, bore, start-1., end+1.)
        shell = _solid(BRepAlgoAPI_Cut(shell, core).Shape())
    if not math.isclose(_volume(shell), math.pi*(r-bore)*(r+bore)*(end-start), rel_tol=1e-6):
        raise ValueError("invalid swept tool volume")
    return shell


def _path(seat, tool, solids, boxes, margin):
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from .step_access import _check
    from .step_axial_stock import _local_frame
    from .step_scene import EPS, _enclosing_box, _near

    origin, axis = seat["center_mm"], seat["outward"]
    frame = _local_frame(gp_Ax2(gp_Pnt(*origin), gp_Dir(*axis)))
    # Project every enclosing box. At the final position even the nose is
    # beyond every included obstacle. The same union covers reverse insertion.
    last = max(sum((box[int(d > 0)][i]-origin[i])*d for i, d in enumerate(axis)) for box in boxes.values())
    stroke = max(margin, last+margin-tool.start_mm)
    start = tool.start_mm
    hits = []
    for number, band in enumerate(tool.bands, 1):
        end = start+band.length_mm+stroke
        for extra in dict.fromkeys((0., tool.radial_allowance_mm)):
            probe = _probe(origin, axis, start, end, band, extra)
            bounds = _enclosing_box(probe)
            for key, other in boxes.items():
                if not _near(bounds, other):
                    continue
                # Keep the full volume test. Exempt only the intended flat
                # end contact on the host from the separate distance check.
                contact = probe
                if start == 0 and key == "host":
                    contact = _probe(origin, axis, 4*EPS, end, band, extra)
                hit = _check(probe, solids[key], contact, frame, start, band.length_mm, stroke)
                if hit:
                    if "axial_bounds_mm" in hit:
                        high = hit["axial_bounds_mm"][1]
                        hit["withdrawal_first_contact_mm"] = hit.pop("first_contact_mm")
                        hit["insertion_first_contact_mm"] = min(stroke, max(0., start+stroke-high))
                    hits.append(dict(part=key, band=number, radial_allowance_mm=extra, **hit))
        start += band.length_mm
    blocked = any(not h["radial_allowance_mm"] and h["status"] == "blocked" for h in hits)
    return dict(status="blocked" if blocked else "review" if hits else "clear",
                stroke_mm=stroke, hits=hits)


def device_probe(solid):
    from .step_scene import _enclosing_box

    solids = {"host": solid}
    boxes = {"host": _enclosing_box(solid)}

    def probe(seat, radius, reserve, depth):
        tool = SeatTool(basis="device-side cylindrical envelope", start_mm=0., radial_allowance_mm=reserve,
                        bands=[ToolBand(outer_mm=2*radius, inner_mm=0., length_mm=depth)])
        return _path(seat, tool, solids, boxes, 1.)

    return probe


def check_access(solid, measured, access, load):
    from .step_pair import _read
    from .step_scene import EPS, _enclosing_box

    sites = {}
    for name, site in access.sites.items():
        matches = [e for b in measured["bores"] if abs(b["bore_mm"]-site.bore_mm) <= EPS
                   for e in b["ends"] if math.dist(e["center_mm"], site.center_mm) <= EPS
                   and math.dist(e["outward"], site.outward) <= 1e-7]
        if len(matches) != 1 or matches[0] in sites.values():
            raise ValueError("expected one distinct measured seat per target")
        sites[name] = matches[0]
    solids = {"host": solid}
    total = 0
    for key, ref in access.neighbors.items():
        if load is None or ref.sha256 == measured["sha256"]:
            raise ValueError("expected a neighbor loader and distinct host")
        data = load(ref)
        total += len(data)
        if total > 64*1024**2 or hashlib.sha256(data).hexdigest() != ref.sha256:
            raise ValueError("oversized neighbor set or changed STEP digest")
        solids[key] = _read(data)
    boxes = {k: _enclosing_box(s) for k, s in solids.items()}
    results = {name: {tool: _path(site, t, solids, boxes, access.exit_margin_mm)
                      for tool, t in access.tools.items()} for name, site in sites.items()}
    return dict(status="hold", basis=access.basis, exit_margin_mm=access.exit_margin_mm,
                tools={k: v.model_dump() for k, v in access.tools.items()},
                inventory={"host": measured["sha256"], **{k: v.sha256 for k, v in access.neighbors.items()}},
                sites=sites, paths=results, scope="straight_translation_only",
                clear_at_all_sites=[k for k in access.tools if all(r[k]["status"] == "clear" for r in results.values())],
                motion_authorized=False, production_release=False, purchase_authorized=False)
