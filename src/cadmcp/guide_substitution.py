"""Screen alternate single-row rails and refit a carriage plate at a fixed rod datum."""
import math
from pathlib import Path

from pydantic import Field, model_validator

from .blind_screw import blind_screw
from .drawing_delivery import Label
from .guide_screw_check import RouteExport
from .ir import AssemblySpec, PartSpec
from .ir.assembly_resolve import euler_xyz, matmul, rotate_xyz, translate
from .ir.common import Strict
from .ir.resolve import resolve_part
from .learn.guide_travel import GuideReadback, check_guide_travel, match_guide_trial
from .learn.step_pair import _bounds, _common, _mounted
from .learn.tripod import Distance
from .rules import check_part
from .traverse_bridge import Thread, flat_drawing, verify_plate
from .traverse_options import Code
from .traverse_trial import EPS, _walls


class ReplacementGuide(Strict):
    basis: Label
    block: RouteExport
    rail: RouteExport
    installed_height_mm: Distance
    listed_length_mm: Distance | None = None
    listed_rail_height_mm: Distance | None = None
    listed_recess_depth_mm: Distance | None = None
    cut_end_web_mm: Distance | None = None


class PlateRefit(Strict):
    choice: Code
    basis: Label
    original: PartSpec
    prior: RouteExport
    part_no: Label
    assembly_no: Label
    thread: Thread
    modeled_bore_mm: Distance
    assumed_depth_mm: Distance
    counterbore_mm: tuple[Distance, Distance]
    screw_lengths_mm: list[Distance] = Field(min_length=1, max_length=32)
    projection_mm: Distance
    bottom_margin_mm: Distance
    edge_mm: Distance
    web_mm: Distance
    scale: Distance
    saved: RouteExport | None = None
    start: GuideReadback | None = None
    stop: GuideReadback | None = None


class GuideSubstitution(Strict):
    basis: Label
    choices: dict[Code, ReplacementGuide] = Field(min_length=1, max_length=8)
    max_length_mm: Distance
    max_width_mm: Distance
    refit: PlateRefit | None = None

    @model_validator(mode="after")
    def check_refit(self):
        q = self.refit
        if q:
            if q.choice not in self.choices:
                raise ValueError("unknown refit choice")
            if (q.start or q.stop) and not q.saved:
                raise ValueError("reopen the new plate before assembly review")
            if q.saved and (q.saved.native_sha256 == q.prior.native_sha256 or q.saved.sha256 == q.prior.sha256):
                raise ValueError("use an independent plate")
        return self


def _mid(shape, i):
    a, b = _bounds(shape)
    return (a[i]+b[i])/2


def _grid(block):
    lo, hi = _bounds(block)
    walls = [w for w in _walls(block, 1) if abs(w[4]-hi[1]) < EPS]
    xs, zs = (sorted({w[i] for w in walls}) for i in (0, 1))
    if (len(walls) != 4 or len(xs) != 2 or len(zs) != 2 or len({w[:2] for w in walls}) != 4
            or len({w[2:] for w in walls}) != 1 or abs(sum(xs)/2-_mid(block, 0)) > EPS
            or abs(sum(zs)/2-_mid(block, 2)) > EPS):
        raise ValueError("require four equal centred top holes on a symmetric carriage")
    return dict(width_mm=hi[0]-lo[0], length_mm=hi[2]-lo[2], transverse_mm=xs[1]-xs[0],
                axial_mm=zs[1]-zs[0], bore_mm=walls[0][2], wall_mm=walls[0][4]-walls[0][3])


def _row(rail):
    lo, hi = _bounds(rail)
    walls = _walls(rail, 1)
    seats = sorted((w for w in walls if abs(w[4]-hi[1]) < EPS), key=lambda w: w[1])
    if (not 2 <= len(seats) <= 128 or len({w[2:] for w in seats}) != 1
            or any(abs(w[0]-_mid(rail, 0)) > EPS for w in seats)):
        raise ValueError("require one uniform row of counterbores")
    pairs = [[p for p in walls if p[:2] == w[:2] and p[2] < w[2] and abs(p[4]-w[3]) < EPS] for w in seats]
    pilots = [p for pair in pairs for p in pair]
    bore = (pilots[0][2] if all(len(pair) == 1 for pair in pairs)
            and len({p[2] for p in pilots}) == 1 and len(walls) == 2*len(seats) else None)
    return dict(length_mm=hi[2]-lo[2], width_mm=hi[0]-lo[0], height_mm=hi[1]-lo[1],
                offsets_mm=[v[1]-lo[2] for v in seats], bore_mm=bore,
                recess_mm=seats[0][2], recess_depth_mm=hi[1]-seats[0][3])


def _trim(rail, aligned, holes, length, reserve, travel, web):
    """Test a centred cut, including discarded counterbores near the cut planes."""
    from .traverse_guide import cut_solid

    allowance = (holes["length_mm"]-length)/2
    if allowance < EPS or holes["bore_mm"] is None:
        return dict(status="no_verified_stock")
    base = _bounds(rail)[0][2]
    planes = [allowance, allowance+length]
    remaining = [x-allowance for x in holes["offsets_mm"] if planes[0] < x < planes[1]]
    skin = min(abs(offset-end)-holes["recess_mm"]/2 for offset in holes["offsets_mm"] for end in planes)
    result = dict(trim_each_mm=allowance, keep_mm=[base+v for v in planes], end_web_mm=skin,
                  offsets_mm=remaining, manufacturing_authorized=False)
    if len(remaining) < 2 or skin < web-EPS:
        return dict(result, status="end_web")
    clipped = cut_solid(rail, result["keep_mm"])
    measured = _row(clipped)
    if (len(remaining) != len(measured["offsets_mm"]) or measured["bore_mm"] != holes["bore_mm"]
            or math.dist(remaining, measured["offsets_mm"]) > EPS):
        raise ValueError("cut does not preserve the proposed row")
    check = check_guide_travel(aligned, clipped, *travel, reserve)
    return dict(result, status=check["status"], travel=check, rail=measured)


def _compare(req, q, option, block, rail, original):
    if (option.block.native_sha256 == option.rail.native_sha256 or
            option.block.sha256 == option.rail.sha256):
        raise ValueError("require two different replacement components")
    grid, holes = _grid(block), _row(rail)
    low, _ = _bounds(rail)
    height = option.installed_height_mm
    dx = _mid(rail, 0)-_mid(block, 0)
    dy = low[1]+height-_bounds(block)[1][1]
    aligned = _mounted(block, translate(dx, dy, 0)[:3])
    travel = req.stop_mm-req.start_mm
    mid = _mid(rail, 2)-_mid(block, 2)
    result = check_guide_travel(aligned, rail, mid-travel/2, mid+travel/2, req.end_reserve_mm)
    issues = []
    if not result["continuous_nonpenetration"]:
        issues.append(result["status"])
    if holes["length_mm"] > q.max_length_mm+EPS:
        issues.append("rail_exceeds_support")
    if max(grid["width_mm"], holes["width_mm"]) > q.max_width_mm+EPS:
        issues.append("width")
    if holes["bore_mm"] is None:
        issues.append("unresolved_rail_bore")
    differences = {}
    for key, ref in (("length_mm", option.listed_length_mm), ("height_mm", option.listed_rail_height_mm),
                     ("recess_depth_mm", option.listed_recess_depth_mm)):
        if ref is not None and abs(holes[key]-ref) > EPS:
            differences[key] = holes[key]-ref
    delta = height-original["installed_height_mm"]
    prior = original["rail"]
    same_row = (prior["bore_mm"] is not None and holes["bore_mm"] is not None
                and len(prior["offsets_mm"]) == len(holes["offsets_mm"])
                and all(abs(prior[k]-holes[k]) <= EPS for k in ("length_mm", "bore_mm", "recess_mm", "recess_depth_mm"))
                and math.dist(prior["offsets_mm"], holes["offsets_mm"]) <= EPS)
    same_grid = all(abs(grid[k]-original["block"][k]) <= EPS
                    for k in ("transverse_mm", "axial_mm", "bore_mm", "wall_mm"))
    min_length = grid["length_mm"]+abs(travel)+2*req.end_reserve_mm
    trim = None
    if option.cut_end_web_mm:
        trim = _trim(rail, aligned, holes, min(prior["length_mm"], q.max_length_mm), req.end_reserve_mm,
                     result["relative_z_mm"], option.cut_end_web_mm)
    return dict(basis=option.basis, block=grid, rail=holes, height_change_mm=delta,
                minimum_rail_length_mm=min_length, installed_height_mm=height, block_shift_xy_mm=[dx, dy],
                rail_row_matches=same_row, grid_matches=same_grid, listed_differences_mm=differences,
                requires_support_review=not same_row, requires_plate_review=not same_grid or abs(delta) > EPS,
                travel=result, centered_cut=trim, issues=issues, drop_in_verified=False, production_release=False,
                sources={k: getattr(option, k).model_dump(exclude={"native", "step"}) for k in ("rail", "block")})


def _refit(q, original, candidate):
    """Preserve the working rod axis and the grid centre. Use a single flat bearing face."""
    old = resolve_part(q.original)
    d = q.original.parameters
    if (len(old.holes) != 2 or len(q.original.features) != 3
            or not {"Pitch", "Span", "Axis", "First", "Height", "Step", "Length", "Tap", "Pilot"} <= d.keys()):
        raise ValueError("require the previous stepped traverse plate")
    mount, pilot = old.holes
    g = original["block"]
    expected = [(d["First"]-d["Length"]/2+i*d["Pitch"], j*d["Span"]/2, d["Height"])
                for i in (0, 1) for j in (-1, 1)]
    if (q.part_no == q.original.part_no or mount.face != "top" or pilot.face != "left" or not mount.cbore
            or any(sum(math.dist(inst.xyz, pt) <= EPS for inst in mount.instances) != 1 for pt in expected)
            or len(pilot.instances) != 1 or len(mount.instances) != 4
            or math.dist([d["Pitch"], d["Span"], mount.nominal, pilot.instances[0].xyz[1], pilot.instances[0].xyz[2]],
                         [g["axial_mm"], g["transverse_mm"], g["bore_mm"], 0., d["Axis"]]) > EPS):
        raise ValueError("inconsistent rod datum, part number or original mounting grid")
    grid = candidate["block"]
    if (abs(grid["bore_mm"]-q.modeled_bore_mm) > EPS or q.assumed_depth_mm > grid["wall_mm"]+EPS
            or q.modeled_bore_mm > float(q.thread[1:])+EPS):
        raise ValueError("candidate bore or assumed depth differs from measured walls")
    pitch, span = grid["axial_mm"], grid["transverse_mm"]
    shift = d["Step"]+candidate["height_change_mm"]
    height, axis = round(d["Height"]-shift, 6), round(d["Axis"]-shift, 6)
    first = d["First"]+(d["Pitch"]-pitch)/2
    length, width = first+pitch+q.edge_mm, span+2*q.edge_mm
    head, recess = q.counterbore_mm
    grip = height-recess
    if (min(axis-pilot.nominal/2, height-axis-pilot.nominal/2, grip, q.edge_mm-head/2, width/2-pilot.nominal/2,
            min(span, pitch)-head, first-head/2-pilot.depth-pilot.drill_point_depth) < q.web_mm-EPS):
        raise ValueError("flat replacement lacks edge, grip or end-drill reserve")
    screws = [dict(length_mm=v, **blind_screw(dict(length_mm=v, grip_mm=grip,
                   thread_depth_mm=q.assumed_depth_mm, pilot_depth_mm=q.assumed_depth_mm,
                   min_projection_mm=q.projection_mm, min_thread_margin_mm=q.bottom_margin_mm)))
              for v in q.screw_lengths_mm]
    if all(row["failures"] for row in screws):
        raise ValueError("no screw satisfies the proposed shoulder stack")
    features = [dict(feature="hole", face="top", name="Mount", type="counterbore", size=q.thread,
                     depth="through", counterbore=dict(diameter="HeadD", depth="HeadT"),
                     pattern=dict(kind="grid", origin=["First-Length/2", "-Span/2"], nx=2, ny=2,
                                  dx="Pitch", dy="Span")),
                q.original.features[-1].model_dump(mode="json")]
    params = dict(Length=length, Width=width, Height=height, Axis=axis, First=first,
                  Pitch=pitch, Span=span, HeadD=head, HeadT=recess, Tap=d["Tap"], Pilot=d["Pilot"])
    part = PartSpec(name="FlatBridge", title="换轨推板试件", part_no=q.part_no, material=q.original.material,
                    material_density_kg_m3=q.original.material_density_kg_m3,
                    surface_treatment=q.original.surface_treatment, parameters=params,
                    base=dict(type="extrude", profile=dict(shape="rect", width="Length", height="Width"),
                              thickness="Height"), features=features)
    resolved = resolve_part(part)
    new, end = resolved.holes
    if (new.drill >= head or new.drill <= new.nominal or end.face != "left"
            or math.dist([end.nominal, end.depth, *end.instances[0].xyz],
                         [pilot.nominal, pilot.depth, -length/2, 0., axis]) > EPS):
        raise ValueError("invalid clearance bore or shifted end connection")
    findings = check_part(resolved)
    if any(row["severity"] == "error" for row in findings):
        raise ValueError("replacement fails drawing rules: "+str(findings))
    drawing = flat_drawing(part, q.scale)
    return dict(basis=q.basis, part=part.model_dump(mode="json"), drawing=drawing.model_dump(mode="json"),
                rod_height_mm=axis+candidate["installed_height_mm"], rod_to_grid_mm=first+pitch/2,
                plate_mass_kg=dict(prior=old.mass_kg, proposed=resolved.mass_kg,
                                   change=(resolved.mass_kg-old.mass_kg if old.mass_kg and resolved.mass_kg else None)),
                requires_drive_review=True,
                grip_mm=grip, screws=screws, rules=findings, thread_verified=False, load_verified=False,
                production_release=False, ends={})


def _trials(q, candidate, option, plan, block, rail, local, records):
    from .jaw_contact import _patch
    from .jaw_pickup import _planes
    from .learn.translation import check_translation

    plan["saved"] = verify_plate(plan, local)
    dx, dy = candidate["block_shift_xy_mm"]
    a, b = candidate["travel"]["relative_z_mm"]
    level = _bounds(rail)[0][1]+option.installed_height_mm
    rotate = [[0., -1., 0., 0.], [0., 0., 1., 0.], [-1., 0., 0., 0.], [0., 0., 0., 1.]]
    angles = euler_xyz(rotate)
    length = plan["part"]["parameters"]["Length"]
    refs = dict(Block=option.block, Rail=option.rail, Plate=q.saved)
    names = {k: Path(v.native).name for k, v in refs.items()}
    if len({v.casefold() for v in names.values()}) != 3 or len({r.native_sha256 for r in refs.values()}) != 3:
        raise ValueError("require three separate components")
    for key, z in (("start", a), ("stop", b)):
        origin = [_mid(rail, 0), level, _mid(block, 2)+z+plan["rod_to_grid_mm"]-length/2]
        plate = _mounted(local, matmul(translate(*origin), rotate_xyz(*angles))[:3])
        runner = _mounted(block, translate(dx, dy, z)[:3])
        patch = _patch(list(_planes(runner, 1, level)), list(_planes(plate, -1, level)))
        if patch["area_mm2"] <= EPS or _common(plate, runner) > 1e-6:
            raise ValueError("replacement plate cannot seat on block")
        if key == "start":
            plan["plate_vs_stock"] = check_translation({"Plate": plate}, {"Rail": rail},
                                                       [(0., 0., 0.), (0., 0., b-a)], EPS, 256)
        places = dict(Block=dict(offset=[dx, dy, z]), Rail=dict(offset=[0, 0, 0]),
                      Plate=dict(offset=origin, rotate=angles))
        assembly = AssemblySpec(name="Refit"+key.title(), title="换轨推板端位试装",
                                part_no=q.assembly_no+"-"+key.upper(),
                                components=[dict(id=k, source="file:"+names[k], place=dict(mode="fixed", **v))
                                            for k, v in places.items()])
        row = dict(assembly=assembly.model_dump(mode="json"), contact_mm2=patch["area_mm2"],
                   files={names[k]: dict(sha256=r.native_sha256, configuration=r.configuration)
                          for k, r in refs.items()}, readback=None)
        capture = getattr(q, key)
        if capture:
            raw = records[key]
            check = raw["interference"]
            instances, digest = match_guide_trial(row, capture, raw["structure"], check)
            row["readback"] = dict(instances=instances, assembly_sha256=digest, count=check["count"],
                                   interferences=check["interferences"])
        plan["ends"][key] = row


def substitute(req, q, baseline, pairs, prior, local, records):
    block, rail = baseline["block"], baseline["rail"]
    if abs(_mid(block, 0)-_mid(rail, 0)) > EPS:
        raise ValueError("baseline must share a transverse centre")
    original = dict(installed_height_mm=_bounds(block)[1][1]-_bounds(rail)[0][1],
                    block=_grid(block), rail=_row(rail))
    candidates = {name: _compare(req, q, choice, *pairs[name], original) for name, choice in q.choices.items()}
    result = dict(basis=q.basis, original=original, candidates=candidates, status="hold",
                  uncut_stock_only=True, purchase_authorized=False, production_release=False, motion_authorized=False)
    if q.refit:
        refit = q.refit
        result["prior"] = verify_plate({"part": refit.original.model_dump(mode="json")}, prior)
        candidate = candidates[refit.choice]
        if not candidate["travel"]["continuous_nonpenetration"] or "width" in candidate["issues"]:
            raise ValueError("refit requires nominally nonpenetrating guide travel and width")
        plan = result["refit"] = _refit(refit, original, candidate)
        if plan["part"]["parameters"]["Width"] > q.max_width_mm+EPS:
            raise ValueError("new plate exceeds the width budget")
        if refit.saved:
            _trials(refit, candidate, q.choices[refit.choice], plan, *pairs[refit.choice], local, records)
    return result
