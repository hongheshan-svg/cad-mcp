"""Nominal Z translation of a block on a co-registered rail, in millimetres."""
import math

from pydantic import Field, model_validator

from ..drawing_delivery import Digest, Label
from ..guide_screw_check import RouteExport
from ..ir.common import Strict
from .guide_correction import GuideCorrection
from .tripod import Coordinate, Distance


class GuideReadback(Strict):
    structure: Label
    structure_sha256: Digest
    configuration: Label
    assembly_sha256: Digest
    interference: Label
    interference_sha256: Digest


class GuideTravel(Strict):
    basis: Label
    profile_check: bool = Field(False, strict=True, description="有正体积采样时，核对单排轨孔造成的名义重叠变化和峰值位置")
    correction: GuideCorrection | None = None
    trial_no: Label | None = None
    readback: GuideReadback | None = None
    block: RouteExport
    rail: RouteExport
    start_mm: Coordinate = Field(description="滑块相对导轨原始坐标的起点 Z 平移量，mm")
    stop_mm: Coordinate = Field(description="终点 Z 平移量，横向与旋转基准不变")
    end_reserve_mm: Distance = Field(description="两端各自要求的几何余量，含止挡与位置误差")

    @model_validator(mode="after")
    def distinct(self):
        if self.correction and self.correction.probe_xy_mm is not None and not self.trial_no:
            raise ValueError("a shifted guide probe requires a trial number")
        if self.readback and not self.trial_no:
            raise ValueError("readback requires a trial number")
        if (self.start_mm == self.stop_mm or self.block.sha256 == self.rail.sha256
                or self.block.native_sha256 == self.rail.native_sha256):
            raise ValueError("use distinct travel endpoints and two different guide components")
        return self


def _cover(rail, lo, hi):
    """Find a straight prism that contains the entire rail, including any local bosses."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace
    from OCP.BRepCheck import BRepCheck_Analyzer
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism
    from OCP.TopAbs import TopAbs_FACE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.gp import gp_Dir, gp_Pln, gp_Pnt, gp_Vec

    from .step_pair import _mounted

    def checked(op):
        if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
            raise ValueError("invalid guide envelope operation")
        return op.Shape()

    height = hi[2]-lo[2]
    # A section through a mounting hole may miss the web. Never infer
    # containment from these sections: subtract each candidate from the rail.
    for ratio in (.5, .25, .75, 1/3, 2/3):
        z = lo[2]+ratio*height
        plane = gp_Pln(gp_Pnt(0, 0, z), gp_Dir(0, 0, 1))
        face = BRepBuilderAPI_MakeFace(plane, lo[0]-1, hi[0]+1, lo[1]-1, hi[1]+1).Face()
        faces = TopExp_Explorer(checked(BRepAlgoAPI_Common(rail, face)), TopAbs_FACE)
        if not faces.More():
            continue
        profile = faces.Current()
        faces.Next()
        if faces.More():
            continue
        prism = checked(BRepPrimAPI_MakePrism(profile, gp_Vec(0, 0, height+2)))
        prism = _mounted(prism, [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, lo[2]-1-z]])
        outside = checked(BRepAlgoAPI_Cut(rail, prism))
        if not TopExp_Explorer(outside, TopAbs_SOLID).More():
            return prism, z
    return None, None


def interior_track(block, rail, start, stop):
    """Look for one point of the block whose entire trace stays inside rail material.

    A positive result proves nominal penetration at every offset. A failed
    search is inconclusive. Check all shells so internal voids are respected.
    """
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeEdge, BRepBuilderAPI_MakeVertex
    from OCP.BRepClass3d import BRepClass3d_SolidClassifier
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape
    from OCP.TopAbs import TopAbs_IN, TopAbs_SHELL
    from OCP.gp import gp_Pnt

    from ..jaw_fit import _each
    from .step_pair import _bounds

    def depth(obj, shape):
        distances = []
        for shell in _each(shape, TopAbs_SHELL):
            query = BRepExtrema_DistShapeShape(obj, shell)
            if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
                return 0.
            distances.append(query.Value())
        return min(distances, default=0.)

    low, high = _bounds(block)
    lo, hi = _bounds(rail)
    x0, x1 = max(low[0], lo[0]), min(high[0], hi[0])
    y0, y1 = max(low[1], lo[1]), min(high[1], hi[1])
    if x1 <= x0 or y1 <= y0 or abs(stop-start) < 1e-5:
        return None
    cb, cr = BRepClass3d_SolidClassifier(block), BRepClass3d_SolidClassifier(rail)
    for f in (.5, .25, .75):
        z = low[2]+f*(high[2]-low[2])
        for g in (.5, .995, .005, .25, .75, .95, .05):
            y = y0+g*(y1-y0)
            for h in (.25, .75, .125, .875, .5):
                x = x0+h*(x1-x0)
                point = gp_Pnt(x, y, z)
                a, b = gp_Pnt(x, y, z+start), gp_Pnt(x, y, z+stop)
                cb.Perform(point, 1e-7)
                cr.Perform(a, 1e-7)
                if cb.State() != TopAbs_IN or cr.State() != TopAbs_IN:
                    continue
                db = depth(BRepBuilderAPI_MakeVertex(point).Vertex(), block)
                dr = depth(BRepBuilderAPI_MakeEdge(a, b).Edge(), rail)
                if min(db, dr) > 1e-5:
                    return dict(block_point_mm=list(point.Coord()), rail_segment_mm=[list(a.Coord()), list(b.Coord())],
                                block_shell_distance_mm=db, rail_shell_distance_mm=dr)
    return None


def check_guide_travel(block, rail, start, stop, reserve):
    """Bound interference only. Tangency, running fit and load capacity are distinct."""
    from OCP.BRepExtrema import BRepExtrema_DistShapeShape

    from .step_pair import _bounds, _common, _mounted

    low, high = _bounds(block)
    lo, hi = _bounds(rail)
    offsets = [lo[2]-low[2]+reserve, hi[2]-high[2]-reserve]
    gaps = [low[2]+min(start, stop)-lo[2], hi[2]-high[2]-max(start, stop)]
    result = dict(relative_z_mm=[start, stop], end_gaps_mm=gaps, end_reserve_mm=reserve,
                  allowed_by_ends_mm=offsets, samples=[], continuous_nonpenetration=False,
                  contact_verified=False, motion_authorized=False, production_release=False)
    if min(gaps) < reserve:
        return dict(result, status="end_reserve")
    middle = None
    for i in range(5):
        dz = start+(stop-start)*i/4
        moved = _mounted(block, [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, dz]])
        if i == 2:
            middle = moved
        overlap = _common(moved, rail)
        query = BRepExtrema_DistShapeShape(moved, rail)
        if not query.IsDone() or not query.NbSolution() or not math.isfinite(query.Value()):
            raise ValueError("indeterminate slide contact")
        result["samples"].append(dict(relative_z_mm=dz, overlap_mm3=overlap, gap_mm=query.Value(),
                                      interior=bool(query.InnerSolution())))
    witness = interior_track(block, rail, start, stop)
    if witness:
        result.update(interior_track=witness, continuous_penetration=True,
                      zero_volume_disagreements_mm=[s["relative_z_mm"] for s in result["samples"]
                                                    if s["overlap_mm3"] == 0])
    if witness or any(s["overlap_mm3"] > 0 or s["interior"] for s in result["samples"]):
        return dict(result, status="sample_overlap")
    if any(s["gap_mm"] > 1e-6 for s in result["samples"]):
        return dict(result, status="sample_gap")
    prism, section = _cover(rail, lo, hi)
    if prism is None:
        return dict(result, status="unbounded_profile")
    # The entire translated block stays between the prism caps. Its
    # intersection with a constant XY profile is invariant under Z motion.
    volume = max(_common(middle, prism), _common(prism, middle))
    result.update(section_z_mm=section, envelope_overlap_mm3=volume)
    if volume > 0:
        return dict(result, status="envelope_inconclusive")
    return dict(result, status="nominal_nonpenetration", continuous_nonpenetration=True)


def match_guide_trial(trial, readback, structure, check):
    from pathlib import Path

    from ..ir.assembly_resolve import matmul, rotate_xyz, same_frame, translate
    from .screw_routes import flat_parts

    root, parts = flat_parts(structure, readback.configuration, readback.assembly_sha256)
    digests = structure["native_sha256"]
    if (check.get("ok") is not True or check.get("method") != "exact"
            or check.get("file") != root or check.get("native_sha256") != digests
            or check.get("references") is None or sorted(check["references"]) != sorted(set(digests)-{root})
            or type(check.get("count")) is not int or check["count"] < 0
            or not isinstance(check.get("interferences"), list) or len(check["interferences"]) != check["count"]
            or check.get("unconfirmed_interferences") != []):
        raise ValueError("require an exact interference check of this same assembly and its references")
    if len(digests) != len(trial["files"])+1:
        raise ValueError("duplicate or missing guide trial references")
    matches = {}
    for item in trial["assembly"]["components"]:
        file = item["source"].removeprefix("file:")
        source = trial["files"][file]
        place = item["place"]
        expected = matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))
        found = [k for k, (f, cfg, frame) in parts.items()
                 if Path(f).name == file and digests[f] == source["sha256"] and cfg == source["configuration"]
                 and same_frame(expected, frame)]
        if len(found) != 1:
            raise ValueError("guide instance, configuration or placement differs: "+item["id"])
        matches[item["id"]] = found[0]
        del parts[found[0]]
    if parts:
        raise ValueError("unexpected guide assembly components")
    return matches, digests[root]


def evaluate_correction(request, result, block, rail):
    from ..ir.assembly_resolve import translate
    from ..product_closure import regions
    from .guide_correction import correction_window
    from .step_pair import _mounted, _overlap

    if not result["samples"]:
        raise ValueError("correction requires a guide within the end reserves")
    q = request.correction
    report = result["correction"] = correction_window(block, rail, request.start_mm, request.stop_mm, q)
    if report["witnesses"]:
        # Each half-window includes the nominal offset.
        result.update(status="sample_overlap", continuous_penetration=True, continuous_nonpenetration=False,
                      zero_volume_disagreements_mm=[s["relative_z_mm"] for s in result["samples"]
                                                    if s["overlap_mm3"] == 0])
    if q.probe_xy_mm is not None:
        x, y = q.probe_xy_mm
        offset = [x, y, request.start_mm]
        moved = _mounted(block, translate(*offset)[:3])
        witness = any(p["dx_mm"][0] <= x <= p["dx_mm"][1] for p in report["witnesses"].values())
        volume, overlap = _overlap(moved, rail)
        report["probe"] = dict(offset_mm=offset, relative_z_mm=request.start_mm, overlap_mm3=volume,
                               regions=regions(overlap),
                               covered_by_witness=witness, volume_disagreement=witness and volume == 0)


def evaluate_profile(request, result, block, rail):
    """Use a measured overlap as origin, including on reversed or offset paths."""
    from ..ir.assembly_resolve import translate
    from .rail_overlap import overlap_profile
    from .step_pair import _mounted

    anchor = next((s for s in result["samples"] if s["overlap_mm3"] > 0), None)
    if not anchor:
        result["profile"] = dict(status="no_positive_sample", motion_authorized=False, production_release=False)
        return
    z = anchor["relative_z_mm"]
    moved = _mounted(block, translate(0., 0., z)[:3])
    travel = sorted([request.start_mm-z, request.stop_mm-z])
    result["profile"] = dict(overlap_profile(moved, rail, travel, anchor["overlap_mm3"]), origin_z_mm=z)


def diagnostic_trial(request, result, records):
    """Use the shifted start if requested, otherwise reproduce a nominal sample."""
    from pathlib import Path

    from ..ir import AssemblySpec

    if not result["samples"]:
        raise ValueError("cannot create a guide trial outside the end reserve")
    probe = result.get("correction", {}).get("probe")
    sample = probe or next((s for s in result["samples"] if s["overlap_mm3"] > 0), result["samples"][0])
    items, files = [], {}
    for role, ref, z in (("Block", request.block, sample["relative_z_mm"]), ("Rail", request.rail, 0)):
        name = Path(ref.native).name
        files[name] = dict(sha256=ref.native_sha256, configuration=ref.configuration)
        offset = probe["offset_mm"] if probe and role == "Block" else [0, 0, z]
        items.append(dict(id=role, source="file:"+name, place=dict(mode="fixed", offset=offset)))
    if len(set(n.casefold() for n in files)) != 2:
        raise ValueError("distinct guide file names required")
    spec = AssemblySpec(name="GuideProbe", part_no=request.trial_no, title="导轨干涉复核试装", components=items)
    trial = result["trial"] = dict(assembly=spec.model_dump(mode="json"), files=files,
                                   relative_z_mm=sample["relative_z_mm"], diagnostic_only=True)
    if probe:
        trial["offset_mm"] = probe["offset_mm"]
    if request.readback is None:
        return
    check = records["interference"]
    names, digest = match_guide_trial(trial, request.readback, records["structure"], check)
    volumes = []
    for pair in check["interferences"]:
        value = pair.get("volume_mm3")
        if (sorted(pair["components"]) != sorted(names.values()) or type(value) not in (int, float)
                or not math.isfinite(value) or value <= 0):
            raise ValueError("expected measured interference of these two guide components")
        volumes.append(value)
    native, step = math.fsum(volumes), sample["overlap_mm3"]
    witness = probe["covered_by_witness"] if probe else result.get("continuous_penetration", False)
    agrees = ((native > 0) == (step > 0) and (not witness or step > 0)
              and math.isclose(native, step, abs_tol=1e-6, rel_tol=1e-5))
    if probe:
        from .guide_correction import match_regions

        trial["regions"] = match_regions(probe["regions"], check["interferences"])
        agrees = agrees and trial["regions"]["consistent"]
    trial["comparison"] = dict(assembly_sha256=digest, occurrences=names, native_mm3=native,
                               step_mm3=step, difference_mm3=abs(native-step), consistent=agrees,
                               interference_detected=witness or max(native, step) > 0)
    if not agrees:
        result.update(status="native_disagreement", continuous_nonpenetration=False)
