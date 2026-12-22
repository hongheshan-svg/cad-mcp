"""SolidWorks operations for offline-verified, nominal STEP reconstructions."""
import hashlib
import json

from ..native import NativeOp
from .port_body import _revolve, replay_port_geometry


def _operations(profiles, source):
    digest = hashlib.sha256(json.dumps(profiles, sort_keys=True).encode()).hexdigest()
    props = dict(Designer="AI", CADMCP_REVIEW="hold", CADMCP_SCOPE="step_nominal_geometry",
                 CADMCP_SOURCE_SHA256=source.expected_sha256, CADMCP_SPEC_SHA256=digest)
    ops = [NativeOp("new_document", dict(kind="part", template="")),
           NativeOp("set_units", dict(system="MMGS")),
           NativeOp("set_custom_properties", dict(properties=props))]
    _revolve(ops, "TurnedBlank", [0, 0, 0], [1, 0, 0], profiles["outer"], cut=False)
    limit = max(r for _, r in profiles["outer"])+1
    for i, (a, b, u, v) in enumerate(profiles["flats"], 1):
        sketch = f"SK_Mill_{i}"
        far = limit if u > 0 else -limit
        points = [[a, 0, u], [b, 0, v], [b, 0, far], [a, 0, far]]
        ops.extend([NativeOp("sketch_on_plane", dict(sketch=sketch, plane="Top Plane")),
                    NativeOp("sketch_polyline_3d", dict(sketch=sketch, points=points, exact=True)),
                    NativeOp("extrude_cut", dict(feature=f"Mill_{i}", sketch=sketch,
                                                end="mid_plane", depth=2*limit))])
    for i, (axis, offset, points) in enumerate(profiles["bores"], 1):
        direction = [1, 0, 0] if axis == 0 else [0, 0, 1]
        _revolve(ops, f"Bore_{i}", [offset, 0, 0], direction, points, cut=True)
    for i, (x, radius, size, _, _) in enumerate(profiles["rims"], 1):
        # A point inside the circular edge, away from the profile seam.
        ops.extend([NativeOp("select_edges_at", dict(points=[[x, 0., radius]], exact=True,
                                                       arc_count=1, required=True)),
                    NativeOp("fillet", dict(feature=f"Rim_{i}", size=size, required=True))])
    return ops, f"TurnedReview_{source.expected_sha256[:12]}_{digest[:12]}"


def replay_turned_step(shaft, source, data):
    first = _attempt(shaft, source, data, 0)
    if not shaft or first["status"] == "offline_replayed":
        return first
    # A quarter turn maps Y-normal flats and Y-directed bores to the
    # supported XZ sketch plane. Keep the inverse placement in the report.
    other = _attempt(shaft, source, data, 90)
    return other if other["status"] == "offline_replayed" else first


def _attempt(shaft, source, data, roll_deg):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from ...learn.port_body import _residual, axial_section
    from ...port_sheet import turned_preview
    from ...learn.step_pair import _mounted, _volume
    from ...learn.turned_step import machining_profiles

    result = dict(status="withheld", operations=[], executed=False, production_release=False)
    if not shaft:
        return dict(**result, reasons=["missing_outer_profile"])
    try:
        reference, mounted, profiles = machining_profiles(shaft, source, data, roll_deg)
        ops, name = _operations(profiles, source)
        trial = replay_port_geometry(ops)
        props = GProp_GProps()
        BRepGProp.VolumeProperties_s(reference, props, True)
        volume = _volume(trial)
        placed = _mounted(trial, profiles["local_to_zero"][:3])
        extra, missing = _residual(placed, mounted), _residual(mounted, placed)
        result.update(profiles=profiles, reference_mm3=props.Mass(), replay_mm3=volume,
                      extra_solid=extra, missing_solid=missing)
        if extra or missing or abs(volume-props.Mass()) > props.Mass()*1e-6:
            return dict(**result, reasons=["step_geometry_mismatch"])
    except (RuntimeError, ValueError, OverflowError) as exc:
        return dict(**result, reasons=["profile_replay_failed"], detail=str(exc))
    ops.extend([NativeOp("rebuild", {"force": True}), NativeOp("collect_feature_errors"),
                NativeOp("verify_port_body", dict(volume_mm3=props.Mass(),
                                                  center_mm=list(props.CentreOfMass().Coord()))),
                NativeOp("save_as", dict(name=name, ext=".SLDPRT"))])
    result.update(status="offline_replayed", operations=[op.to_dict() for op in ops])
    try:
        result["preview_svg"] = turned_preview(axial_section(trial), profiles, source.expected_sha256, source.origin)
    except (ValueError, RuntimeError) as exc:
        result["preview_issue"] = str(exc)
    return result
