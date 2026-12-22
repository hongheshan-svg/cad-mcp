"""Compare a proposed part with independently replayed, named material edits."""
import base64
import hashlib
import math

from ..traverse_trial import _walls
from .channel_export import _solid
from .locator_walls import _items
from .step_pair import _bounds, _common, _read, _volume, _volume_center


def _tool(spec):
    if spec.shape == "box":
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
        from OCP.gp import gp_Pnt

        return BRepPrimAPI_MakeBox(gp_Pnt(*spec.lower_mm), gp_Pnt(*spec.upper_mm)).Shape()
    from .step_access import _cylinder

    axis = "XYZ".index(spec.axis)
    point = list(spec.center_mm)
    point.insert(axis, 0.)
    direction = tuple(float(i == axis) for i in range(3))
    return _cylinder(point, direction, spec.diameter_mm/2, *spec.span_mm)


def _describe(body):
    volume, center = _volume_center(body)
    return dict(volume_mm3=volume, centroid_mm=center, bounds_mm=_bounds(body))


def _cut_shape(a, b):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepCheck import BRepCheck_Analyzer

    op = BRepAlgoAPI_Cut(a, b)
    if not op.IsDone() or op.Shape().IsNull() or not BRepCheck_Analyzer(op.Shape()).IsValid():
        raise ValueError("invalid STEP difference")
    return op.Shape()


def _cut_solids(a, b):
    from OCP.TopAbs import TopAbs_SOLID

    return list(_items(_cut_shape(a, b), TopAbs_SOLID, "Solid"))


def _regions(solids, masses=None):
    pieces = [_describe(s) for s in solids]
    if masses is not None:
        for piece, volume in zip(pieces, masses, strict=True):
            piece["volume_mm3"] = volume
    pieces.sort(key=lambda r: (-r["volume_mm3"], r["centroid_mm"]))
    return dict(count=len(pieces), volume_mm3=math.fsum(r["volume_mm3"] for r in pieces),
                regions=pieces[:32], truncated=len(pieces) > 32)


def _cut(a, b):
    return _regions(_cut_solids(a, b))


def _projected_mass(shape, plane):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps

    props = GProp_GProps()
    error = BRepGProp.VolumePropertiesGK_s(shape, props, plane, 1e-10, True, True)
    volume = props.Mass()
    if not (0 <= error <= 1e-8 and math.isfinite(volume) and volume > 0):
        raise ValueError("uncertain projected material integral")
    return volume


def _removal_balance(before, after, expected, *, tool=None):
    """Cancel remote trimmed-face errors using the same datum for every flux integral."""
    from OCP.gp import gp_Dir, gp_Pln, gp_Pnt
    from .step_pair import _overlap

    if expected <= 1e-7 or _cut(after, before)["count"]:
        raise ValueError("not a pure material removal")
    removed = _cut_shape(before, after)
    shared, common = _overlap(before, after)
    if not shared or _cut(after, common)["count"] or _cut(common, after)["count"]:
        raise ValueError("unconfirmed surviving material")
    bodies = [before, after, common, removed]
    if tool is not None:
        actual, chip = _overlap(before, tool)
        if (not actual or _common(after, tool) or _cut(removed, chip)["count"]
                or _cut(chip, removed)["count"]):
            raise ValueError("removed material differs from tool intersection")
        bodies.append(chip)
    rows, values = [], [expected]
    center = gp_Pnt(*(sum(pair)/2 for pair in zip(*_bounds(before))))
    for i, axis in enumerate("XYZ"):
        plane = gp_Pln(center, gp_Dir(*(int(j == i) for j in range(3))))
        stock, result, kept, loss, *tool_mass = [_projected_mass(s, plane) for s in bodies]
        values.extend([stock-result, stock-kept, loss, *tool_mass])
        rows.append(dict(axis=axis, delta_mm3=stock-result, removed_mm3=loss,
                         common_delta_mm3=stock-kept, tool_mm3=tool_mass[0] if tool_mass else None))
    if min(values) <= 1e-7 or not math.isclose(min(values), max(values), rel_tol=1e-8, abs_tol=1e-5):
        raise ValueError("inconsistent projected material balance")
    return dict(method="common_datum_xyz", center_mm=center.Coord(), checks=rows,
                spread_mm3=max(values)-min(values), independent_totals_delta_mm3=_volume(after)-_volume(before))


def _replayed_difference(blank, revised, edits):
    projected_cut = any("balance" in row for row in edits) and all(row["operation"] == "remove" for row in edits)
    return _difference(blank, revised, replayed_cut=projected_cut)


def _difference(before, after, *, replayed_cut=False):
    from .step_pair import _overlap

    gains, losses = _cut_solids(after, before), _cut_solids(before, after)
    added, removed = _regions(gains), _regions(losses)
    shared, common = _overlap(before, after)
    report = dict(added=added, removed=removed, common_mm3=shared,
                  volume_delta_mm3=_volume(after)-_volume(before),
                  same_solid=not (added["count"] or removed["count"]))
    for body, remainder in ((before, removed), (after, added)):
        if not math.isclose(_volume(body), shared+remainder["volume_mm3"], rel_tol=1e-8, abs_tol=1e-5):
            if gains and losses and shared:
                # Independent surface trims can drift when intersecting two
                # revisions. Keep the exact same nonempty Boolean differences.
                from .step_edge_balance import mixed_balance

                kept, old, new, proof = mixed_balance(before, after, common, losses, gains, _projected_mass)
                return dict(added=_regions(gains, new), removed=_regions(losses, old), common_mm3=kept,
                            volume_delta_mm3=proof["after_mm3"]-proof["before_mm3"],
                            same_solid=False, balance=proof)
            if not replayed_cut or added["count"] or not removed["count"]:
                raise ValueError("inconsistent STEP intersection and differences")
            report["balance"] = _removal_balance(before, after, removed["volume_mm3"])
            report["volume_delta_mm3"] = -removed["volume_mm3"]
            break
    return report


def _bores(before, after):
    def inventory(body):
        return {(axis, *wall) for i, axis in enumerate("XYZ") for wall in _walls(body, i)}

    a, b = inventory(before), inventory(after)
    rows = {}
    for key, group in (("unchanged", a & b), ("before_only", a-b), ("after_only", b-a)):
        rows[key] = dict(count=len(group), truncated=len(group) > 64, walls=[
            dict(axis=axis, center_mm=(x, y), diameter_mm=d, span_mm=(low, high))
            for axis, x, y, d, low, high in sorted(group)[:64]])
    return rows


def _replay(body, edits, resizes=()):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from .span_resize import resize

    history = []
    for spec in resizes:
        try:
            body, record = resize(body, spec)
        except (ValueError, RuntimeError, ArithmeticError) as exc:
            raise ValueError(f"resize {spec.name}: {exc}") from exc
        history.append(record)
    for edit in edits:
        tool = _tool(edit.tool)
        add = edit.operation == "add"
        shared = _common(body, tool)
        expected = _volume(tool)-shared if add else -shared
        op = (BRepAlgoAPI_Fuse if add else BRepAlgoAPI_Cut)(body, tool)
        if not op.IsDone():
            raise ValueError(f"failed material operation: {edit.name}")
        raw = op.Shape()
        op.SimplifyResult(True, True)
        changed = _solid(op.Shape())
        delta = _volume(changed)-_volume(body)
        proof = {}
        if (delta if add else -delta) <= 1e-7 or not math.isclose(delta, expected, rel_tol=1e-8, abs_tol=1e-5):
            if add or shared <= 1e-7 or delta >= -1e-7:
                raise ValueError(f"empty or inconsistent material operation: {edit.name}")
            # Preserve untouched trims. Recheck both set differences and all three
            # directional integrals at the original tolerances before using the chip.
            changed = _solid(raw)
            proof["balance"] = _removal_balance(body, changed, shared, tool=tool)
            delta = -shared
        history.append(dict(name=edit.name, operation=edit.operation, volume_delta_mm3=delta, **proof))
        body = changed
    return body, history


def compare_change(request, original, revised, *, export_expected=False):
    if hashlib.sha256(original).hexdigest() != request.original.sha256:
        raise ValueError("original STEP digest changed")
    before = _read(original)
    # An end translation moves existing holes and returns. Compare material
    # edits to the resized blank, not to the old locations of those features.
    blank, history = _replay(before, [], request.resizes)
    expected, material = _replay(blank, request.edits)
    history.extend(material)
    stages = {}
    if request.resizes:
        stages = dict(resized_blank=_describe(blank), change_reference="resized_blank",
                      requires_new_part_review=True,
                      resize_delta_mm3=math.fsum(op["volume_delta_mm3"] for op in history
                                                 if op["operation"] == "resize"))
    trial = None
    if export_expected:
        from .bench_export import _roundtrip

        solids, raw = _roundtrip({"Expected": expected})
        if not _difference(expected, solids["Expected"])["same_solid"]:
            raise ValueError("expected trial changed on STEP roundtrip")
        trial = dict(sha256=hashlib.sha256(raw).hexdigest(),
                     step_base64=base64.b64encode(raw).decode("ascii"), production_release=False)
    if revised is None:
        if trial is None or not history:
            raise ValueError("require changed trial export")
        return dict(basis=request.basis, original_sha256=request.original.sha256, before=_describe(before),
                    expected=_describe(expected), replay=history, bore_walls=_bores(before, expected),
                    **stages, scope="trial_only", trial=trial, matched=False, issues=["missing_independent_revision"],
                    thread_verified=False, assembly_verified=False, production_release=False)
    after = _read(revised)
    change = _replayed_difference(blank, after, material)
    residual = _difference(expected, after) if material else change
    if request.resizes:
        measured = _volume(after)-_volume(before)
        if not math.isclose(_volume(after), _volume(before)+stages["resize_delta_mm3"]+change["volume_delta_mm3"],
                            rel_tol=1e-8, abs_tol=1e-5):
            raise ValueError("inconsistent STEP resize and material balance")
        stages["total_volume_delta_mm3"] = measured
    issues = []
    if residual["added"]["count"]:
        issues.append("unexpected_material")
    if residual["removed"]["count"]:
        issues.append("missing_material")
    report = dict(**stages, basis=request.basis, original_sha256=request.original.sha256,
                  revised_sha256=hashlib.sha256(revised).hexdigest(), before=_describe(before),
                  after=_describe(after), expected=_describe(expected), replay=history, change=change,
                  residual=residual, bore_walls=_bores(before, after), matched=not issues, issues=issues,
                  added_stock_required=bool(change["added"]["count"]) or any(
                      s.high_shift_mm > s.low_shift_mm for s in request.resizes),
                  scope="common_frame_single_solid",
                  thread_verified=False, assembly_verified=False, production_release=False)
    if trial is not None:
        report["trial"] = trial
    return report
