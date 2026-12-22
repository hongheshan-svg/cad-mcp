"""Screen common travel settings against a measured rod, locknut and through insert."""
from pydantic import Field, model_validator

from .axis_setting import AxisSetting, plan_axis_setting
from .cylinder_tools import RetractedCylinder, _end
from .drawing_delivery import Digest, Label
from .guided_axis import _Input
from .ir.assembly_resolve import translate
from .learn.step_pair import _bounds, _mounted
from .rod_coupling import CouplingCase, Metric, coupling_geometry, interface_windows
from .slot_layout import Length
from .standards import ext_thread


class CoupledAxis(_Input):
    basis: Label
    cylinder: RetractedCylinder
    joint_step: Label = Field(description="单实体接头或浮动芯试件，锁母贴合面为 X=0，孔轴为 +X")
    joint_sha256: Digest
    rod_thread: Metric
    joint_thread: Metric
    nut_thread: Metric
    external_length_mm: Length
    tip_sample_mm: Length
    cases: dict[Label, CouplingCase] = Field(min_length=1, max_length=24)
    settings: AxisSetting

    @model_validator(mode="after")
    def shared_hardware(self):
        if self.external_length_mm > self.tip_sample_mm:
            raise ValueError("tip sample must cover the declared thread")
        size = ext_thread(self.rod_thread)[:2]
        if not 0 < size[1] < size[0]/2 or any(ext_thread(s)[:2] != size
                                             for s in (self.joint_thread, self.nut_thread)):
            raise ValueError("require matching rod, joint and nut diameters and pitches")
        error = max(c.projection_error_mm for c in self.cases.values())
        for row in self.settings.stations.values():
            if (row.drive.projection_mm != self.cylinder.projection_mm
                    or row.drive.stroke_mm != self.cylinder.stroke_mm):
                raise ValueError("all stations must share the retracted projection and stroke")
            if row.budget.drive_error_mm < error:
                raise ValueError("drive error budget must already include projection error")
        return self


def _lengths(cases, geometry):
    """Invert only the external-thread constraint, retaining other failures.

    For insertion p and usable external reach R behind the tip, the interval
    starts at p-R. To cover n mm before receiver end b, R >= p+n-b.
    The usable length after the tip loss must also be at least n.
    """
    rows, shared = interface_windows(cases, geometry)
    for name, row in rows.items():
        tip, actual = row["external_from_tip_mm"]
        deepest = row["projection_range_mm"][1]
        needs = {}
        for key, interface in row["interfaces"].items():
            end = interface["interval_mm"][1]
            needs[key] = interface["minimum_mm"] + max(tip, deepest - end)
        required = max(needs.values())
        row["external_requirement"] = dict(
            required_reach_mm=required, available_reach_mm=actual, reach_margin_mm=actual-required,
            nominal_length_lower_bound_mm=required+cases[name].root_loss_mm,
            governing=[key for key, need in needs.items() if need == required],
            sufficient_on_its_own=False)
    return rows, shared


def _screen(q, info, measure):
    """Measure once at the saved setting, then recheck only the ranked trial and its extremes."""
    current = q.cylinder.projection_mm
    geometry, rings = measure(current)
    cases, shared = _lengths(q.cases, geometry)
    result = dict(status="hold", production_release=False, motion_authorized=False, purchase_authorized=False,
                  thread_verified=False, basis=q.basis, cylinder=info, joint_sha256=q.joint_sha256,
                  request=q.model_dump(mode="json", exclude={"cylinder", "joint_step"}),
                  saved=dict(geometry=geometry, rings=rings, cases=cases), interface_window=shared,
                  axis=None, trial=None, issues=[], pending=["joint_source_and_pose", "effective_threads",
                  "locking_and_tools", "stop_contact_and_energy", "full_path_and_load", "cost"])

    def confined(check):
        return all(check[k]["confined_to_ring"] for k in ("joint", "internal_nut"))

    if not confined(rings):
        result["issues"].append("saved_overlap_outside_thread_envelope")
    if not shared:
        result["issues"].append("no_common_interface_window")
    if result["issues"]:
        return result

    settings = q.settings.model_copy(deep=True)
    low, high = shared["range_mm"]
    error = max(c.projection_error_mm for c in q.cases.values())
    # The seat checker requires the rod tip to stay within the straight bore.
    # Keep independent mount constraints, including any narrower site limits.
    high = min(high, geometry["joint_wall_mm"][1] - error)
    for name, row in settings.stations.items():
        a, b = row.projection_range_mm
        row.projection_range_mm = [max(a, low), min(b, high)]
        if row.projection_range_mm[0] > row.projection_range_mm[1]:
            result["issues"].append("station_outside_interface_window:" + name)
    if result["issues"]:
        return result

    axis = plan_axis_setting(settings)
    result["axis"] = axis
    candidate = axis["paired"]["trial"]
    if not candidate:
        result["issues"].append("no_listed_setting" if axis["continuous"]["feasible"]
                                else "no_continuous_setting")
        return result

    projection = candidate["projection_mm"]
    checks = []
    for value in sorted({projection-error, projection, projection+error}):
        g, contact = measure(value)
        checks.append(dict(projection_mm=value, geometry=g, rings=contact))
        if not confined(contact):
            result["issues"].append("trial_overlap_outside_thread_envelope")
        if value == projection:
            revised, _ = _lengths(q.cases, g)
            if not all(c["current_meets_case"] for c in revised.values()):
                result["issues"].append("remeasured_interface_conflict")
    result["seat_checks"] = checks
    result["trial_cases"] = revised
    if not result["issues"]:
        result["trial"] = dict(projection_mm=projection, setback_mm=candidate["setback_mm"],
                               rod_shift_mm=projection-current, nut_shift_from_seat_mm=0.,
                               worst_axis_margin_mm=candidate["worst_margin_mm"])
    return result


def _housing_profile(housing, cylinder):
    """Report transverse internal cylindrical faces, including split STEP faces.

    A surface axis is only a comparison datum, not a verified pneumatic port.
    Keep opposite openings separate even if their infinite axes coincide.
    """
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Cylinder
    from OCP.TopAbs import TopAbs_FACE, TopAbs_REVERSED

    from .learn.locator_walls import _items

    axis, sign, tip = (cylinder[k] for k in ("axis", "sign", "tip_mm"))
    span = sorted(sign*(tip-pt[axis]) for pt in _bounds(housing))
    groups = {}
    for face in _items(housing, TopAbs_FACE, "Face"):
        if face.Orientation() != TopAbs_REVERSED:
            continue
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Cylinder:
            continue
        wall = surface.Cylinder()
        direction = wall.Axis().Direction().Coord()
        if abs(direction[axis]) > 1e-9:
            continue
        center = wall.Location().Coord()
        # Express the line by its closest point to the source origin and
        # a canonical normal. UV bounds are extents of the supporting patch.
        sense = 1 if max(direction, key=abs) > 0 else -1
        t = sum(x*y for x, y in zip(center, direction))
        foot = tuple(round(x-t*y, 6) for x, y in zip(center, direction))
        normal = tuple(round(sense*x, 8) for x in direction)
        extent = tuple(sorted(round(sense*(t+v), 6) for v in
                              (surface.FirstVParameter(), surface.LastVParameter())))
        key = (foot, normal, round(2*wall.Radius(), 6), extent)
        groups[key] = groups.get(key, 0)+1
        if len(groups) > 256:
            raise ValueError("too many transverse cylinder surfaces")
    rows = [dict(from_tip_mm=round(sign*(tip-foot[axis]), 6), line_point_mm=list(foot),
                 direction=list(normal), diameter_mm=d, patch_span_mm=list(extent), face_count=count)
            for (foot, normal, d, extent), count in groups.items()]
    return dict(housing_from_tip_mm=span, transverse_surfaces=sorted(rows, key=lambda r: r["from_tip_mm"]),
                frame="source_step", ports_verified=False)


def plan_coupled_axis(request, solids, joint):
    q = CoupledAxis.model_validate(request)
    info, _, nut, local = _end(q.cylinder, solids, q.tip_sample_mm)
    info["profile"] = _housing_profile(solids[info["cylinder"]["housing"]], info["cylinder"])
    if abs(ext_thread(q.rod_thread)[0]-info["diameter_mm"]) > 1e-5:
        raise ValueError("thread diameter differs from the measured rod")
    # _end puts the retracted tip at X=0. Bring the nut to the seat once.
    seated = _mounted(nut, translate(q.cylinder.projection_mm, 0., 0.)[:3])

    def measure(projection):
        rod = _mounted(local["Rod"], translate(projection, 0., 0.)[:3])
        return coupling_geometry(q, projection, info["diameter_mm"], rod, seated, joint)

    return _screen(q, info, measure)
