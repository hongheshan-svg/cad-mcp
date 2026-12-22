"""Read trimmed faces owned by a selected SolidWorks feature, in part coordinates."""
from __future__ import annotations

import math
import struct


def _mm(value):
    result = value * 1000.
    if not math.isfinite(result):
        raise ValueError("non-finite coordinate")
    return round(result, 7)


def _face(ex, face, *, edges=None):
    surface = ex._qi(face.GetSurface(), "Surface")
    area = face.GetArea() * 1e6
    if not math.isfinite(area) or area <= 0:
        raise ValueError("invalid face area")
    arcs, lines = [], []
    result = {"area_mm2": round(area, 7), "arcs": arcs, "lines": lines}
    if surface.IsCylinder():
        *_, r = surface.CylinderParams
        result.update(kind="cylinder", diameter_mm=_mm(2 * r), reversed=bool(face.FaceInSurfaceSense()))
    elif surface.IsPlane():
        result["kind"] = "plane"
    else:
        return {"kind": "other"}
    if edges is None:
        edges = face.GetEdges() or ()
    for raw in edges:
        edge = ex._qi(raw, "Edge")
        curve = ex._qi(edge.GetCurve(), "Curve")
        if curve.IsCircle():
            x, y, z, _, _, _, radius = curve.CircleParams
            arcs.append({"center_mm": [_mm(x), _mm(y), _mm(z)], "diameter_mm": _mm(2 * radius)})
        elif curve.IsLine():
            ends = edge.GetStartVertex(), edge.GetEndVertex()
            lines.append([[_mm(v) for v in ex._qi(vertex, "Vertex").GetPoint()] for vertex in ends])
        else:
            return {"kind": "other"}
    return result


def _disk(ex, face, edges):
    """Only a planar face bounded by one closed circle can represent a flat end."""
    if len(edges) != 1:
        return None
    edge = ex._qi(edges[0], "Edge")
    curve = ex._qi(edge.GetCurve(), "Curve") if edge is not None else None
    if (curve is None or not curve.IsCircle()
            or edge.GetStartVertex() is not None or edge.GetEndVertex() is not None):
        return None
    x, y, z, nx, ny, nz, radius = curve.CircleParams
    area = face.GetArea()
    if not (math.isfinite(area) and area > 0 and radius > 0
            and math.isclose(area, math.pi * radius**2, rel_tol=1e-6)):
        return None
    # The rim axis can point either way. Only the face supplies the outward normal.
    normal = list(face.Normal)
    if len(normal) != 3 or not math.isclose(math.hypot(*normal), 1., abs_tol=1e-8):
        raise ValueError("invalid planar face normal")
    if not (math.dist(normal, (nx, ny, nz)) <= 1e-7 or math.dist(normal, (-nx, -ny, -nz)) <= 1e-7):
        raise ValueError("disk normal differs from its circular boundary")
    return dict(center_mm=[_mm(v) for v in (x, y, z)], normal=normal, diameter_mm=_mm(2 * radius),
                area_mm2=area * 1e6)


def _annulus(ex, face, edges):
    """Two concentric closed edges on one planar face, independent of the entry wall."""
    if len(edges) != 2:
        return None
    normal = list(face.Normal or ())
    if len(normal) != 3 or not math.isclose(math.hypot(*normal), 1., abs_tol=1e-8):
        return None
    rims = []
    for raw in edges:
        edge = ex._qi(raw, "Edge")
        curve = ex._qi(edge.GetCurve(), "Curve") if edge is not None else None
        if (curve is None or not curve.IsCircle()
                or edge.GetStartVertex() is not None or edge.GetEndVertex() is not None):
            return None
        params = curve.CircleParams or ()
        if len(params) != 7 or not all(map(math.isfinite, params)) or params[6] <= 0:
            return None
        axis = params[3:6]
        if min(math.dist(normal, axis), math.dist(normal, [-x for x in axis])) > 1e-7:
            return None
        rims.append((params[6], params[:3]))
    (inner, center), (outer, other) = sorted(rims, key=lambda rim: rim[0])
    if inner >= outer or math.dist(center, other) > 1e-9:  # metres
        return None
    area = face.GetArea()
    if not (math.isfinite(area) and area > 0
            and math.isclose(area, math.pi * (outer - inner) * (outer + inner), rel_tol=1e-6)):
        return None
    return dict(center_mm=[_mm(v) for v in center], normal=normal, inner_diameter_mm=_mm(2 * inner),
                outer_diameter_mm=_mm(2 * outer), area_mm2=area * 1e6)


def read_occurrence_bores(ex, component):
    """Read internal cylinders only, without inspecting plane edges or outer walls."""
    return _read_occurrence(ex, component, inserts=False)


def read_occurrence_insert_faces(ex, component):
    """Include outer cylinders and full planar end disks in part coordinates."""
    return _read_occurrence(ex, component, inserts=True)


def read_occurrence_shoulder_faces(ex, component):
    """Read internal walls, complete shoulders and closed flat ends in part coordinates."""
    return _read_occurrence(ex, component, inserts=False, shoulders=True)


def read_occurrence_groove_faces(ex, component):
    """Include the actual trim edges of internal cylinders cut by other surfaces."""
    return _read_occurrence(ex, component, inserts=False, shoulders=True, boundaries=True)


def _neighbor(ex, raw):
    face = ex._qi(raw, "Face2")
    surface = ex._qi(face.GetSurface(), "Surface")
    if surface.IsCylinder():
        x, y, z, dx, dy, dz, r = surface.CylinderParams
        return dict(kind="cylinder", point_mm=[_mm(v) for v in (x, y, z)],
                    axis=[dx, dy, dz], radius_mm=_mm(r), internal=bool(face.FaceInSurfaceSense()))
    if surface.IsPlane():
        return dict(kind="plane", normal=list(face.Normal))
    return dict(kind="other")


def _trim(ex, edge):
    curve = ex._qi(edge.GetCurve(), "Curve")
    params = ex._qi(edge.GetCurveParams3(), "CurveParamData")
    start, end = params.UMinValue, params.UMaxValue
    points = []
    for i in range(33):
        u = start + (end - start) * i / 32 if i < 32 else end
        p = edge.Evaluate2(u, 0)
        if not p or len(p) != 4 or struct.unpack("<II", struct.pack("<d", p[3]))[0] != 1:
            raise ValueError("failed to evaluate trimmed edge")
        points.append([_mm(v) for v in p[:3]])
    return dict(kind="circle" if curve.IsCircle() else "line" if curve.IsLine() else "curve",
                length_mm=_mm(curve.GetLength3(start, end)), points_mm=points,
                closed=edge.GetStartVertex() is None and edge.GetEndVertex() is None,
                neighbors=[_neighbor(ex, raw) for raw in edge.GetTwoAdjacentFaces2() or ()])


def read_occurrence_port_faces(ex, component):
    """Full cylindrical and conical boundaries, plus annular seat faces."""
    return _read_occurrence(ex, component, inserts=True, shoulders=True, ports=True)


def _closed_cone(ex, face, *, internal=True):
    """Record a conical band with two complete circles, never a partial chamfer."""
    edges = face.GetEdges() or ()
    if len(edges) != 2 or bool(face.FaceInSurfaceSense()) != internal:
        return None
    rims = [_drill_rim(ex, raw) for raw in edges]
    if not all(rims):
        return None
    area = face.GetArea() * 1e6
    if not math.isfinite(area) or area <= 0:
        raise ValueError("invalid conical face area")
    return dict(area_mm2=area, circular_rims=rims)


def _read_occurrence(ex, component, *, inserts, shoulders=False, boundaries=False, ports=False):
    """Read one resolved top-level part in its active configuration, before assembly cuts."""
    doc = ex._qi(component.GetModelDoc2(), "ModelDoc2")
    if doc is None or component.IsSuppressed():
        raise ValueError("expected a resolved component")
    cfg = doc.ConfigurationManager.ActiveConfiguration
    if cfg.Name != component.ReferencedConfiguration:
        raise ValueError("loaded part configuration differs from the occurrence")
    values = ex._qi(component.Transform2, "MathTransform").ArrayData
    if not math.isclose(values[12], 1., rel_tol=1e-9):
        raise ValueError("scaled occurrence")
    matrix = [[values[3 * j + i] for j in range(3)] + [_mm(values[9 + i])] for i in range(3)]
    matrix.append([0., 0., 0., 1.])
    cylinders, outer, disks, annuli, cones = [], [], [], [], []
    outer_cones = []
    part = ex._qi(doc, "PartDoc")
    for raw_body in part.GetBodies2(ex._k("swSolidBody", 0), False) or ():
        body = ex._qi(raw_body, "Body2")
        for raw_face in body.GetFaces() or ():
            face = ex._qi(raw_face, "Face2")
            surface = ex._qi(face.GetSurface(), "Surface")
            if not surface.IsCylinder():
                if (inserts or shoulders) and surface.IsPlane():
                    edges = face.GetEdges() or ()
                    if (disk := _disk(ex, face, edges)) is not None:
                        disks.append(disk)
                    elif shoulders and (ring := _annulus(ex, face, edges)) is not None:
                        annuli.append(ring)
                elif shoulders and surface.IsCone() and (cone := _closed_cone(ex, face)) is not None:
                    cones.append(cone)
                elif ports and surface.IsCone() and (cone := _closed_cone(ex, face, internal=False)) is not None:
                    outer_cones.append(cone)
                continue
            internal = face.FaceInSurfaceSense()
            if not internal and not inserts:
                continue
            _, _, _, dx, dy, dz, radius = surface.CylinderParams
            rims = []
            edges = face.GetEdges() or ()
            for raw_edge in edges:
                curve = ex._qi(ex._qi(raw_edge, "Edge").GetCurve(), "Curve")
                if curve.IsCircle():
                    x, y, z, nx, ny, nz, r = curve.CircleParams
                    rims.append(dict(center_mm=[_mm(v) for v in (x, y, z)], axis=[nx, ny, nz], radius_mm=_mm(r)))
            walls = cylinders if internal else outer
            walls.append(dict(axis=[dx, dy, dz], radius_mm=_mm(radius), area_mm2=face.GetArea() * 1e6,
                              circular_rims=rims))
            if ports:
                walls[-1]["closed"] = (len(edges) == len(rims) == 2 and all(
                    edge.GetStartVertex() is None and edge.GetEndVertex() is None
                    for edge in (ex._qi(raw, "Edge") for raw in edges)))
            # Only this topology is supported. Never select a subset of
            # edges from a wall with another trim or opening.
            if boundaries and len(rims) == 2 and len(edges) == 3:
                walls[-1]["boundary"] = [_trim(ex, ex._qi(e, "Edge")) for e in edges]
    result = dict(instance=component.Name2, file=doc.GetPathName(), configuration=cfg.Name,
                  transform_mm=matrix, cylinders=cylinders)
    if inserts:
        result["outer_cylinders"] = outer
    if ports:
        result["outer_cones"] = outer_cones
    if inserts or shoulders:
        result["disks"] = disks
    if shoulders:
        result["annuli"] = annuli
        if cones:
            result["cones"] = cones
    return result


def _drill_rim(ex, raw):
    edge = ex._qi(raw, "Edge")
    curve = ex._qi(edge.GetCurve(), "Curve")
    if not curve.IsCircle() or edge.GetStartVertex() is not None or edge.GetEndVertex() is not None:
        return None
    x, y, z, nx, ny, nz, radius = curve.CircleParams
    return dict(center_mm=[_mm(v) for v in (x, y, z)], axis=[nx, ny, nz], radius_mm=_mm(radius))


def _adjacent_tip(ex, edge):
    neighbors = edge.GetTwoAdjacentFaces2() or ()
    if len(neighbors) != 2:
        return None
    for raw in neighbors:
        face = ex._qi(raw, "Face2")
        if ex._qi(face.GetSurface(), "Surface").IsCone() and face.FaceInSurfaceSense():
            rims = [_drill_rim(ex, e) for e in face.GetEdges() or ()]
            if len(rims) in (1, 2) and all(rims):
                return dict(area_mm2=face.GetArea()*1e6, circular_rims=rims)
    return None


def read_drill_walls(ex, plan):
    """Read complete internal cylinders and the cone sharing each bottom edge."""
    return _drill_walls(ex, ex.model, plan)


def _drill_walls(ex, model, plan):
    bodies = ex._qi(model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise ValueError("expected one solid for drill verification")
    walls = []
    diameters = {r["diameter_mm"] for r in plan}
    for raw in ex._qi(bodies[0], "Body2").GetFaces() or ():
        face = ex._qi(raw, "Face2")
        surface = ex._qi(face.GetSurface(), "Surface")
        if not surface.IsCylinder() or not face.FaceInSurfaceSense():
            continue
        radius = _mm(surface.CylinderParams[-1])
        if not any(abs(2*radius-d) <= 1e-5 for d in diameters):
            continue
        edges = face.GetEdges() or ()
        if len(edges) != 2:
            continue
        rims = [_drill_rim(ex, e) for e in edges]
        if not all(rims):
            continue
        for rim, edge in zip(rims, edges, strict=True):
            rim["cone"] = _adjacent_tip(ex, ex._qi(edge, "Edge"))
        walls.append(dict(radius_mm=radius, area_mm2=face.GetArea()*1e6, circular_rims=rims))
    return walls


def read_slot_faces(ex):
    """Collect only possible straight slot walls, semicylinders and shoulders."""
    bodies = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise ValueError("expected a single solid for slot verification")
    faces = []
    for raw in ex._qi(bodies[0], "Body2").GetFaces() or ():
        face = ex._qi(raw, "Face2")
        edges = face.GetEdges() or ()
        if len(edges) not in (4, 8):
            continue
        data = _face(ex, face, edges=edges)
        if data["kind"] == "plane":
            data["normal"] = list(face.Normal or ())
        if data["kind"] in ("plane", "cylinder"):
            faces.append(data)
    return faces


def read_seat_walls(ex):
    """Read the internal cylindrical faces of one saved solid, including trimmed edges."""
    bodies = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
    if len(bodies) != 1:
        raise ValueError("expected a single solid cylinder seat")
    walls = []
    for raw in ex._qi(bodies[0], "Body2").GetFaces() or ():
        face = ex._qi(raw, "Face2")
        if not ex._qi(face.GetSurface(), "Surface").IsCylinder() or not face.FaceInSurfaceSense():
            continue
        data = _face(ex, face)
        if data["kind"] == "cylinder":
            edges = [ex._qi(e, "Edge") for e in face.GetEdges() or ()]
            data["closed"] = len(edges) == 2 and all(
                e.GetStartVertex() is None and e.GetEndVertex() is None for e in edges)
            walls.append(data)
    return walls


def read_faces(ex, feature, *, counterbore=False):
    """Do not attribute later cuts, patterns or other features' faces to this group."""
    try:
        name = feature.Name
        faces = []
        if counterbore:
            bodies = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
            if len(bodies) != 1:
                return {"status": "ambiguous_body"}
        for raw in feature.GetFaces() or ():
            face = ex._qi(raw, "Face2")
            if ex._qi(face.GetFeature(), "Feature").Name == name:
                data = _face(ex, face)
                if counterbore:
                    edges = list(face.GetEdges() or ())
                    if data["kind"] == "plane":
                        data["ring"] = _annulus(ex, face, edges)
                    elif data["kind"] == "cylinder":
                        data["rims"] = [_drill_rim(ex, edge) for edge in edges]
                faces.append(data)
            elif counterbore:
                return {"status": "mixed_ownership"}
        return {"status": "read" if faces else "no_faces", "faces": faces}
    except Exception as exc:  # noqa: BLE001 — discard any partial geometry on a COM failure
        return {"status": "unreadable", "error_type": type(exc).__name__}


def _register_properties(model):
    from ...register_review import PREFIX

    manager = model.Extension.CustomPropertyManager("")
    names = manager.GetNames() or ()
    if not any(k.upper().startswith(PREFIX) for k in names):
        return {}
    result = {}
    for name in names:
        if name.upper().startswith((PREFIX, "CADMCP_ALT_PDF_")) or name in {
                "CADMCP_REVIEW", "CADMCP_STEP_SHA256", "CADMCP_PDF_SHA256", "CADMCP_OTHER_PDF", "CADMCP_NOTE_1"}:
            saved = manager.Get6(name, False)
            if not isinstance(saved, tuple) or len(saved) < 3 or saved[1] != saved[2]:
                raise ValueError("missing or evaluated register review property")
            result[name] = saved[1]
    return result


def read_plate(adapter, path):
    """Reopen an unambiguous, closed part and collect all solid faces in part coordinates."""
    from ...changeset import _sha256
    from ...errors import CHECKS_NOT_PASSED, CadError

    if path.suffix.lower() != ".sldprt" or adapter.sw.GetOpenDocumentByName(str(path)) is not None:
        raise CadError(CHECKS_NOT_PASSED, "expected a closed SolidWorks part")
    digest = _sha256(path)
    with adapter._close_opened_documents(), adapter._native_document(
            path, readonly=True, close_after=True) as ex:
        active = ex.model.ConfigurationManager.ActiveConfiguration.Name
        register_properties = _register_properties(ex.model)
        if not active or list(ex.model.GetConfigurationNames() or ()) != [active]:
            raise CadError(CHECKS_NOT_PASSED, "expected a single active plate configuration")
        solids = ex._qi(ex.model, "PartDoc").GetBodies2(ex._k("swSolidBody", 0), False) or ()
        if len(solids) != 1:
            raise CadError(CHECKS_NOT_PASSED, "expected one solid plate")
        body = ex._qi(solids[0], "Body2")
        volume = float(body.GetMassProperties(1.)[3])*1e9
        walls, rings, planes, cones = [], [], [], []
        perforated, inner_cones = [], []
        other = 0
        for raw in body.GetFaces() or ():
            face = ex._qi(raw, "Face2")
            data = _face(ex, face)
            if data["kind"] == "cylinder":
                edges = [ex._qi(e, "Edge") for e in face.GetEdges() or ()]
                data["closed"] = len(edges) == 2 and all(
                    e.GetStartVertex() is None and e.GetEndVertex() is None for e in edges)
                walls.append(data)
            elif data["kind"] == "plane":
                ring = _annulus(ex, face, face.GetEdges() or ())
                if ring is not None:
                    rings.append(ring)
                elif not data["lines"] and len(data["arcs"]) > 2:
                    edges = [ex._qi(e, "Edge") for e in face.GetEdges() or ()]
                    if all(e.GetStartVertex() is None and e.GetEndVertex() is None for e in edges):
                        perforated.append(dict(data, normal=list(face.Normal or ())))
                    else:
                        other += 1
                else:
                    planes.append(data["lines"])
            elif (ex._qi(face.GetSurface(), "Surface").IsCone()
                  and (cone := _closed_cone(ex, face, internal=False)) is not None):
                cones.append(cone)
            elif (ex._qi(face.GetSurface(), "Surface").IsCone()
                  and (cone := _closed_cone(ex, face)) is not None):
                inner_cones.append(cone)
            else:
                other += 1
    return dict(configuration=active, sha256=digest, volume_mm3=volume, planes=planes, annuli=rings,
                register_properties=register_properties,
                walls=walls, outer_cones=cones, inner_cones=inner_cones, perforated=perforated, other_faces=other)
