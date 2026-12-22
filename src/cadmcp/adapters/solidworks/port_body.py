"""Compile a checked port-body reconstruction to SolidWorks part features."""
from __future__ import annotations

import math

from ..native import NativeOp
from ...port_body import PortBody


def _revolve(ops, name, origin, direction, stations, *, cut):
    def point(depth, radius):
        x, y, z = (v+depth*n for v, n in zip(origin, direction, strict=True))
        return [x, y+radius, z] if direction[0] else [x+radius, y, z]

    points = []
    for depth, radius in [(stations[0][0], 0), *stations, (stations[-1][0], 0)]:
        vertex = point(depth, radius)
        if not points or vertex != points[-1]:
            points.append(vertex)
    if any(math.dist(a, b) < 1e-5 for a, b in zip(points, points[1:]+points[:1])):
        raise ValueError("port contour contains sub-resolution segments")
    axis = [point(stations[0][0]-1, 0), point(stations[-1][0]+1, 0)]
    sketch = "SK_"+name
    # A radial port at x != 0 lies on XZ, not on the origin YZ plane.
    plane = "Front Plane" if direction[0] else "Top Plane"
    ops.extend([NativeOp("sketch_on_plane", dict(sketch=sketch, plane=plane)),
                NativeOp("sketch_polyline_3d", dict(sketch=sketch, points=points, centerline=axis, exact=True)),
                NativeOp("revolve", dict(feature=name, sketch=sketch, angle=360, cut=cut))])


def compile_port_body(req: PortBody, source_sha256: str | None, volume_mm3: float, center_mm):
    digest = req.spec_digest()
    source = source_sha256[:12] if source_sha256 else "Spec"
    name = f"PortReview_{source}_{digest[:12]}"
    props = dict(Designer="AI", CADMCP_REVIEW="hold", CADMCP_SCOPE="nominal_cut_envelopes",
                 CADMCP_SPEC_SHA256=digest)
    if source_sha256:
        props["CADMCP_SOURCE_SHA256"] = source_sha256
    ops = [NativeOp("new_document", dict(kind="part", template="")),
           NativeOp("set_units", dict(system="MMGS")),
           NativeOp("set_custom_properties", dict(properties=props))]
    r, l, c = req.diameter_mm/2, req.length_mm/2, req.chamfer_mm
    _revolve(ops, "Blank", [0, 0, 0], [1, 0, 0],
             [(-l, r-c), (-l+c, r), (l-c, r), (l, r-c)], cut=False)
    for i, flat in enumerate(req.flats, 1):
        feature = f"Flat_{i}"
        sketch = "SK_"+feature
        sign = 1 if flat.side == "+Z" else -1
        a, b = flat.start_mm, flat.end_mm
        z, outer = sign*flat.radius_mm, sign*(r+1)
        points = [[a, 0, z], [b, 0, z], [b, 0, outer], [a, 0, outer]]
        ops.extend([NativeOp("sketch_on_plane", dict(sketch=sketch, plane="Top Plane")),
                    NativeOp("sketch_polyline_3d", dict(sketch=sketch, points=points, exact=True)),
                    NativeOp("extrude_cut", dict(feature=feature, sketch=sketch, end="mid_plane", depth=2*(r+1)))])
    for i, port in enumerate(req.ports, 1):
        origin, direction, stations, _ = req.port_profile(port)
        _revolve(ops, f"Port_{i}", origin, direction, stations, cut=True)
    ops.extend([NativeOp("rebuild", {"force": True}), NativeOp("collect_feature_errors"),
                NativeOp("verify_port_body", dict(volume_mm3=volume_mm3, center_mm=list(center_mm))),
                NativeOp("save_as", dict(name=name, ext=".SLDPRT"))])
    return ops



def _round_rim(body, point, size):
    from OCP.BRepAdaptor import BRepAdaptor_Curve
    from OCP.BRepFilletAPI import BRepFilletAPI_MakeFillet
    from OCP.GeomAbs import GeomAbs_Circle
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopoDS import TopoDS
    from ...learn.step_pair import _require_solid

    cast = getattr(TopoDS, "Edge_s", None) or TopoDS.Edge
    edges = TopExp_Explorer(body, TopAbs_EDGE)
    found = []
    while edges.More():
        edge = cast(edges.Current())
        edges.Next()
        curve = BRepAdaptor_Curve(edge)
        if curve.GetType() != GeomAbs_Circle:
            continue
        circle = curve.Circle()
        if (abs(curve.LastParameter()-curve.FirstParameter()-math.tau) < 1e-7
                and math.dist(circle.Location().Coord(), (point[0], 0., 0.)) < 1e-6
                and abs(abs(circle.Axis().Direction().X())-1) < 1e-9
                and abs(circle.Radius()-math.hypot(*point[1:])) < 1e-6
                and not any(edge.IsSame(old) for old in found)):
            found.append(edge)
    if len(found) != 1:
        raise ValueError("expected one full circular rim")
    op = BRepFilletAPI_MakeFillet(body)
    op.Add(size, found[0])
    op.Build()
    if not op.IsDone():
        raise ValueError("rim fillet failed")
    solids = TopExp_Explorer(op.Shape(), TopAbs_SOLID)
    if not solids.More():
        raise ValueError("fillet removed entire solid")
    result = solids.Current()
    solids.Next()
    if solids.More():
        raise ValueError("fillet split solid")
    return _require_solid(result)


def replay_port_geometry(ops):
    """Interpret only compiled sketch geometry in OCP, without loading SW."""
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakePrism, BRepPrimAPI_MakeRevol
    from OCP.gp import gp_Ax1, gp_Dir, gp_Pnt, gp_Vec

    from ...learn.port_body import _cut

    body = None
    plane = contour = rim = None
    for op in ops:
        args = op.args
        if rim is not None and op.op != "fillet":
            raise ValueError("incomplete rim operation")
        if op.op == "select_edges_at":
            if (plane or body is None or not args.get("exact") or args.get("arc_count") != 1
                    or len(args["points"]) != 1 or not args.get("required")):
                raise ValueError("expected exact rim selection")
            rim = args["points"][0]
        elif op.op == "fillet":
            if rim is None or not args.get("required") or args["size"] <= 0:
                raise ValueError("invalid rim operation")
            body = _round_rim(body, rim, args["size"])
            rim = None
        elif op.op == "sketch_on_plane":
            if plane is not None:
                raise ValueError("unfinished port sketch")
            plane = args
        elif op.op == "sketch_polyline_3d":
            if plane is None or contour is not None or plane["sketch"] != args["sketch"]:
                raise ValueError("unexpected port contour")
            normal = {"Front Plane": 2, "Right Plane": 0, "Top Plane": 1}[plane["plane"]]
            if any(p[normal] != 0 for p in args["points"]+args.get("centerline", [])):
                raise ValueError("port contour outside sketch plane")
            contour = args
        elif op.op in ("revolve", "extrude_cut"):
            if not contour or args["sketch"] != contour["sketch"]:
                raise ValueError("missing port contour")
            polygon = BRepBuilderAPI_MakePolygon()
            shift = -args["depth"]/2 if op.op == "extrude_cut" else 0
            for x, y, z in contour["points"]:
                polygon.Add(gp_Pnt(x, y+shift, z))
            polygon.Close()
            face = BRepBuilderAPI_MakeFace(polygon.Wire()).Face()
            if op.op == "extrude_cut":
                if args["end"] != "mid_plane" or plane["plane"] != "Top Plane":
                    raise ValueError("expected centred Y cut")
                shape = BRepPrimAPI_MakePrism(face, gp_Vec(0, args["depth"], 0)).Shape()
                cut = True
            else:
                start, end = (gp_Pnt(*p) for p in contour["centerline"])
                axis = gp_Ax1(start, gp_Dir(gp_Vec(start, end)))
                shape = BRepPrimAPI_MakeRevol(face, axis, math.radians(args["angle"])).Shape()
                cut = args["cut"]
            if cut != (body is not None):
                raise ValueError("expected a blank followed by port cuts")
            body = _cut(body, shape) if cut else shape
            plane = contour = None
        elif op.op not in ("new_document", "set_units", "set_custom_properties", "rebuild",
                           "collect_feature_errors", "verify_port_body", "save_as"):
            raise ValueError("unknown port operation")
    if body is None or plane is not None or rim is not None:
        raise ValueError("incomplete port geometry")
    return body


def prepare_port_plan(request, source_sha256, data, report):
    """A geometric replay gate. It does not claim that COM ran successfully."""
    if report["issues"]:
        return dict(status="withheld", reasons=report["issues"], operations=[], executed=False)

    from ...learn.step_pair import _read

    return replay_candidate(request, _read(data), source_sha256)


def replay_candidate(request, reference, source_sha256=None):
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    from ...learn.port_body import _residual
    from ...learn.step_pair import _volume

    props = GProp_GProps()
    BRepGProp.VolumeProperties_s(reference, props, True)
    center = list(props.CentreOfMass().Coord())
    ops = compile_port_body(request, source_sha256, props.Mass(), center)
    trial = replay_port_geometry(ops)
    volume = _volume(trial)
    if (_residual(reference, trial) or _residual(trial, reference)
            or abs(volume-props.Mass()) > props.Mass()*1e-6):
        raise ValueError("compiled port geometry differs from target solid")
    return dict(status="offline_replayed", executed=False, volume_mm3=volume,
                compared_to="step" if source_sha256 else "specification",
                center_mm=center, operations=[op.to_dict() for op in ops],
                port_features={f"Port_{i}": p.name for i, p in enumerate(request.ports, 1)})
