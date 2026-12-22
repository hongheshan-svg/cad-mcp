"""Nominal axial escape and stop brackets for a preassembled hollow component."""
from ..ir.assembly_resolve import translate
from .hollow_sweep import EPS, sweep_solid
from .insertion_neighbor import _swept_od
from .step_pair import _bounds, _common, _mounted

RESOLUTION = .001  # mm, numerical search bracket only


def _travel(profile, bore, obstacles, sign):
    a, b = profile[0].start_mm, profile[-1].end_mm
    # Travel far enough for all of the moving part to pass every obstacle.
    limits = [_bounds(shape) for shape in obstacles.values()]
    distance = max(0., max(high[0]-a if sign > 0 else b-low[0] for low, high in limits))

    def collisions(travel):
        shift = travel*sign
        sweep = sweep_solid(_swept_od(profile, shift), bore, shift)
        return {name: volume for name, shape in obstacles.items() if (volume := _common(shape, sweep)) > EPS}

    upper = min(RESOLUTION, distance)
    hits = collisions(upper)
    lower = 0.
    if not hits:
        lower, upper = upper, distance
        hits = collisions(upper) if upper > lower else {}
        if not hits:
            return dict(status="exit_clear", exit_distance_mm=distance)
    # Volume of the intersection with the swept union is monotone, even when
    # a narrow obstruction clears again before the final pose.
    for _ in range(32):
        if upper-lower <= RESOLUTION:
            break
        trial = (lower+upper)/2
        blocked = collisions(trial)
        if blocked:
            upper, hits = trial, blocked
        else:
            lower = trial
    if upper-lower > RESOLUTION:
        raise ValueError("axial_stop_unresolved")
    return dict(status="stop_bracket", clear_to_mm=lower, overlap_by_mm=upper,
                swept_intersections_mm3=hits)


def _stage(profile, bore, insert, obstacles):
    initial = {key: volume for key, part in obstacles.items() if (volume := _common(insert, part)) > EPS}
    if initial:
        return dict(status="initial_interference", intersections_mm3=initial)
    paths = {side: _travel(profile, bore, obstacles, sign)
             for sign, side in ((-1, "minus_x"), (1, "plus_x"))}
    if any(p["status"] == "exit_clear" for p in paths.values()):
        return dict(status="open_exit", **paths)
    return dict(status="bounded", **paths,
                total_travel_bracket_mm=[sum(p[key] for p in paths.values())
                                         for key in ("clear_to_mm", "overlap_by_mm")])


def _end_faces(shape):
    from OCP.BRepAdaptor import BRepAdaptor_Surface
    from OCP.GeomAbs import GeomAbs_Plane
    from OCP.TopAbs import TopAbs_FACE, TopAbs_FORWARD, TopAbs_REVERSED
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS

    faces = TopExp_Explorer(shape, TopAbs_FACE)
    cast = getattr(TopoDS, "Face_s", None) or TopoDS.Face
    while faces.More():
        face = cast(faces.Current())
        faces.Next()
        surface = BRepAdaptor_Surface(face)
        if surface.GetType() != GeomAbs_Plane or face.Orientation() not in (TopAbs_FORWARD, TopAbs_REVERSED):
            continue
        plane = surface.Plane()
        # Imported planes may use an indirect coordinate frame.
        frame = plane.Position()
        normal = frame.XDirection().Crossed(frame.YDirection())
        if abs(normal.Y()) + abs(normal.Z()) > 1e-10:
            continue
        nx = normal.X() * (-1 if face.Orientation() == TopAbs_REVERSED else 1)
        yield plane.Location().X(), nx, face


def _opposed_projection(patches, regions):
    """Compare trimmed interfaces in the YZ plane without summing across axial steps."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from .pad_support import _area, _boolean

    pairs = []
    for i, left in enumerate(patches):
        if left["side"] != "minus_x":
            continue
        for j, right in enumerate(patches):
            span = right["x_mm"] - left["x_mm"]
            if right["side"] != "plus_x" or span <= 1e-7:
                continue
            projected = _mounted(regions[j], translate(-span, 0, 0)[:3])
            area = _area(_boolean(BRepAlgoAPI_Common(regions[i], projected)))
            a, b = left["area_mm2"], right["area_mm2"]
            if area > min(a, b) + max(1e-7, min(a, b)*1e-8):
                raise ValueError("invalid projected contact area")
            area = min(a, b, area)
            pairs.append(dict(minus_patch=i, plus_patch=j, face_spacing_mm=span,
                              common_mm2=area, minus_only_mm2=a-area, plus_only_mm2=b-area))
    return dict(pairs=pairs, has_common_projection=any(p["common_mm2"] > 1e-8 for p in pairs),
                compression_verified=False, scope="pairwise_nominal_projection_only")


def _contacts(insert, obstacles):
    """Coincident trimmed end faces only. Exclude cones, edges and small positive gaps."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from .pad_support import _area, _boolean

    ends = list(_end_faces(insert))
    patches, regions = [], []
    for name, part in obstacles.items():
        for x, nx, face in _end_faces(part):
            for ax, anx, end in ends:
                if nx * anx >= 0 or abs(x - ax) > 1e-7:
                    continue
                region = _boolean(BRepAlgoAPI_Common(end, face))
                area = _area(region)
                if area > 1e-8:
                    regions.append(region)
                    patches.append(dict(obstacle=name, x_mm=ax, side="plus_x" if anx > 0 else "minus_x",
                                        area_mm2=area))
    result = dict(patches=patches, plane_tolerance_mm=1e-7, load_capacity_verified=False,
                  opposed_faces={p["side"] for p in patches} == {"minus_x", "plus_x"})
    try:
        result["projection"] = _opposed_projection(patches, regions)
    except (RuntimeError, ValueError):
        result["projection_issue"] = "projection_unresolved"
    return result


def axial_retention(profile, bore, insert, host, neighbor, trial, path):
    # Keep the host frame fixed. Move the neighbor oppositely by the nominal
    # axial overlap so that the thread entrance and host face align.
    shift = path["axial_overlap_mm"] * (-1 if trial["approach_neighbor"] == "from_high_x" else 1)
    at_entry = _mounted(neighbor, translate(shift, 0, 0)[:3])
    seated = _stage(profile, bore, insert, {"host": host, "neighbor": neighbor})
    if seated["status"] != "initial_interference":
        try:
            seated["end_contact"] = _contacts(insert, {"host": host, "neighbor": neighbor})
        except (RuntimeError, ValueError):
            seated["end_contact_issue"] = "face_intersection_unresolved"
    return dict(before_approach=_stage(profile, bore, insert, {"host": host}),
                at_entry=_stage(profile, bore, insert, {"host": host, "neighbor": at_entry}),
                seated=seated,
                entry_neighbor_shift_x_mm=shift, search_resolution_mm=RESOLUTION,
                overlap_threshold_mm3=EPS, scope="fixed_roll_nominal_axial_escape_only",
                retention_verified=False, production_release=False)
