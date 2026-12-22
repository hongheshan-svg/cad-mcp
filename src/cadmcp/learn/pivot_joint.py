"""Register a guide, size a candidate and return independently re-read nominal trial bodies."""
import math

from ..feed_index import _scene
from ..pivot_joint import size_pivot
from ..standards import tapped_size
from .arc_slot import _body
from .pivot_bore import inspect_pivot_bore
from .pivot_trial import make_trial, trial_pin
from .step_change import _difference
from .step_pair import _bounds, _mounted


def _changes(ref, load, d, pin):
    shape, extra = _body(load(ref.source), ref.axis)
    lo, hi = _bounds(shape)
    sign = 1 if ref.counterbore_at == "min" else -1
    center = [(a+b)/2 for a, b in zip(lo, hi)]
    pose = [[1, 0, 0, -center[0]], [0, sign, 0, -sign*center[1]], [0, 0, sign, -lo[2] if sign == 1 else hi[2]]]
    old = _mounted(shape, pose)

    def build(outer, depth):
        return trial_pin(outer, d["length"], d["bore"], d["counterbore"], depth, d["chamfer"])

    baseline = _difference(old, build(ref.diameter_mm, ref.head_depth_mm))
    if not baseline["same_solid"]:
        raise ValueError("reference pivot does not match the registered profile and direction")
    middle = build(d["diameter"], ref.head_depth_mm)
    net = _difference(old, pin)
    steps = []
    for feature, start, end, a, b in (
            ("diameter", ref.diameter_mm, d["diameter"], old, middle),
            ("head_depth", ref.head_depth_mm, d["depth"], middle, pin)):
        delta = _difference(a, b)
        steps.append(dict(feature=feature, before_mm=start, after_mm=end, difference=delta))
    for key in ("added", "removed"):
        volume = math.fsum(x["difference"][key]["volume_mm3"] for x in steps)
        if not math.isclose(volume, net[key]["volume_mm3"], abs_tol=1e-5, rel_tol=1e-8):
            raise ValueError("pivot change volume does not balance")
    return dict(source_sha256=ref.source.sha256, basis=ref.basis, axis=ref.axis, pose_after_axis=pose,
                ignored_shells=extra, baseline=baseline, steps=steps, net=net, rework_authorized=False)


def design_pivot_joint(q, load, *, _capture=None):
    body, extra = _body(load(q.source), "Z")
    if abs(_bounds(body)[1][2] - q.span_mm[1]) > 1e-5:
        raise ValueError("guide must open at the upper mounting plane")
    bore = inspect_pivot_bore(body, q.pivot_mm, q.span_mm)
    report = size_pivot(q, dict(bore, ignored_shells=extra))
    key = report["trial_key"]
    if not key:
        report["reason"] = "select_one_eligible_trial" if report["geometric_candidates"] else "none_feasible"
        return report, None
    opt, row = q.options[key], report["candidates"][key]
    s, b = q.socket, q.screw
    dimensions = dict(diameter=row["diameter_mm"], length=opt.length_mm, bore=b.bore_mm,
                      counterbore=b.counterbore_mm, depth=row["head_depth_mm"], chamfer=q.chamfer_mm,
                      socket_diameter=s.diameter_mm, socket_depth=s.depth_mm, socket_chamfer=s.chamfer_mm,
                      socket_outer=s.coupon_diameter_mm, socket_thickness=s.thickness_mm, pilot=s.pilot_mm,
                      head_diameter=b.head_diameter_mm[1], head_height=b.head_height_mm,
                      shank=tapped_size(b.thread)[0])
    pin, parts = make_trial(body, q.pivot_mm, q.span_mm[1], dimensions)
    installed = None
    if q.installation:
        from .pivot_installation import plan_installation

        report["installation"], installed = plan_installation(q, load, parts, opt, row, _capture=_capture)
        if not report["installation"]["geometric_routes"]:
            report["reason"] = "installation_withheld"
            return report, None
    report["trial"] = dict(pin=_scene({"Pivot": pin}), scene=_scene(parts), dimensions_mm=dimensions,
                           seat_is_coupon=True, screw_ends_at_thread_entry=True,
                           thread=b.thread, screw_length_mm=opt.screw_length_mm)
    if installed:
        report["trial"]["installed"] = installed
    if q.reference:
        report["changes"] = _changes(q.reference, load, dimensions, pin)
    return report, pin
