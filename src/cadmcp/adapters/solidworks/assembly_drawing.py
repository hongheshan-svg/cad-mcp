"""Select geometry in the context of a SolidWorks assembly drawing view."""
import logging
import math
import struct
import time
from collections import Counter
from dataclasses import replace
from itertools import product
from pathlib import Path
from tempfile import TemporaryDirectory

from ...errors import CadError
from .executor import MM, OpFailed, _assembly_transform_data


log = logging.getLogger("cadmcp.sw")


def _position_cell(data):
    return tuple(math.floor(x / (.02 * MM)) for x in data[9:12])


def _index_positions(candidates):
    # Keep numeric snapshots only for this inspection. Never reuse across a reopen.
    cells = {}
    for name, component in candidates.items():
        try:
            data = tuple(component.Transform2.ArrayData)
            cell = _position_cell(data)
            config = component.ReferencedConfiguration
        except Exception as exc:  # COM may return an unresolved lightweight component
            raise OpFailed(f"Cannot read assembly placement for {name}") from exc
        if len(data) < 13 or not config:
            raise OpFailed(f"Incomplete assembly placement for {name}")
        cells.setdefault(cell, []).append((name, config, data))
    return cells


def _verify_print_poses(ex, root, expected, components, capture, *, verified=None):
    # Match generated top-level placements only. A flexible subassembly's
    # internal occurrences are not constrained by its parent placement.
    from .adapter import _digest

    bindings = expected.get("bindings", {})
    indices = {}
    if verified is None:
        verified = {}
    for row in expected.get("poses", ()):
        instance = row["instance"]
        file = (root / row["file"]).resolve()
        candidates = components[file]
        trial = expected.get("trial_bindings", {}).get(instance)
        if trial or instance in bindings:
            name, configuration, *variant = (trial["name"], trial["configuration"]) if trial else bindings[instance]
            target = _assembly_transform_data(row[variant[0] if variant else "transform"])
            component = candidates.get(name)
            if (component is None or component.ReferencedConfiguration != configuration
                    or not ex._matches_assembly_transform(component, target)):
                raise OpFailed(f"Saved assembly occurrence {instance} changed placement or configuration")
            if trial:
                doc = ex._qi(component.GetModelDoc2(), "ModelDoc2")
                if (not component.IsFixed() or doc is None or Path(doc.GetPathName()).resolve() != file
                        or trial["file"] != row["file"] or configuration != row["configuration"]):
                    raise OpFailed(f"Saved socket trial {instance} lost its fixed reference")
                if capture is not None:
                    capture[instance] = (name, configuration)
        else:
            if file not in indices:
                indices[file] = _index_positions(candidates)
            # Cell size exceeds the positional tolerance. Always include neighbours
            # so a small signed shift across a cell boundary does not reject a part.
            names = []
            for field in ("transform", "mated_placeholder"):
                if field not in row:
                    continue
                target = _assembly_transform_data(row[field])
                x, y, z = _position_cell(target)
                names.extend((key, cfg, field) for i, j, k in product((-1, 0, 1), repeat=3)
                             for key, cfg, data in indices[file].get((x+i, y+j, z+k), ())
                             if key in candidates and (not row["configuration"] or cfg == row["configuration"])
                             and ex._matches_assembly_data(data, target))
            if len(names) != 1:
                raise OpFailed(f"Cannot identify the planned assembly placement for {instance}")
            (name, config, field), = names
            if capture is not None:
                capture[instance] = (name, config) if field == "transform" else (name, config, field)
        if digest := row.get("sha256"):
            occurrence = candidates[name]
            doc = ex._qi(occurrence.GetModelDoc2(), "ModelDoc2")
            if (doc is None or doc.GetSaveFlag() or Path(doc.GetPathName()).resolve() != file
                    or occurrence.ReferencedConfiguration != row["configuration"]
                    or row["expect_fixed"] and not occurrence.IsFixed()):
                raise OpFailed(f"Planned component {instance} lost its saved reference or placement")
            if file not in verified:
                try:
                    verified[file] = _digest(file).hex()
                except OSError as exc:
                    raise OpFailed(f"Cannot verify planned component {instance}") from exc
            if verified[file] != digest:
                raise OpFailed(f"Planned component {instance} changed during drawing export")
        del candidates[name]


def _verify_pinned_bom(ex, path, config, expected, bindings):
    """Bind the native row and the actual leader to the planned occurrences."""
    from .bom import read_drawing

    planned = expected["pinned_bom"]
    poses = {p["instance"]: p for p in expected["poses"]}
    owners = {}

    def check_target(item, owner):
        instance = planned.get(item, {}).get("balloon")
        if not instance or item in owners:
            raise OpFailed(f"Unexpected or duplicate saved BOM balloon owner for item {item}")
        name, cfg = bindings[instance]
        pose = poses[instance]
        if (owner.Name2 != name or owner.ReferencedConfiguration != cfg
                or Path(owner.GetPathName()).resolve() != (path.parent / pose["file"]).resolve()
                or not ex._matches_assembly_transform(owner, _assembly_transform_data(pose["transform"]))):
            raise OpFailed(f"Saved BOM balloon {item} does not reference planned occurrence {instance}")
        owners[item] = name

    try:
        rows = read_drawing(ex, path, config, check_target=check_target)
    except (CadError, ValueError, AttributeError, TypeError, OSError) as exc:
        raise OpFailed(f"Cannot verify pinned assembly BOM: {exc}") from exc
    if Counter(str(row.item) for row in rows) != Counter(planned.keys()):
        raise OpFailed("Saved BOM item numbers differ from the pinned assembly")
    checks = {}
    for row in rows:
        item = str(row.item)
        group = planned[item]
        instances = group["instances"]
        names = [bindings[i][0] for i in instances]
        if (Counter(row.occurrences) != Counter(names) or row.qty != len(names)
                or any(row.file != (path.parent / poses[i]["file"]).resolve()
                       or row.configuration != bindings[i][1] for i in instances)):
            raise OpFailed(f"Saved BOM item {item} does not contain the planned occurrences")
        if group["balloon"] and (group["balloon"] not in instances or item not in owners):
            raise OpFailed(f"Missing planned BOM balloon for item {item}")
        checks[item] = dict(instances=instances, occurrences=names, balloon_owner=owners.get(item))
    return checks


def verify_pinned_balloon_print(checks, frame):
    """A circular mark alone does not establish the printed leader's destination."""
    from ...balloon_layout import _TIP_ERROR

    expected = {item for item, row in checks.items() if row["balloon_owner"]}
    if Counter(row["item"] for row in frame["balloons"]) != Counter(expected):
        raise OpFailed("Printed BOM balloons differ from the pinned assembly")
    for row in frame["balloons"]:
        item = row["item"]
        tip, stroke = row.get("native_tip_mm"), row.get("radial_stroke_mm")
        if (row.get("status") != "clear" or row.get("printed_item", {}).get("status") != "verified"
                or not tip or not stroke or not math.dist(stroke[1], tip) <= _TIP_ERROR):
            raise OpFailed(f"Unverified printed BOM balloon or leader for pinned item {item}")
        checks[item]["printed_tip_error_mm"] = round(math.dist(stroke[1], tip), 4)


def verify_print_source(ex, expected, *, capture=None, bom_checks=None):
    """Bind every saved view to one assembly and verify active top-level multiplicities."""
    from .adapter import _check_socket_files, _digest

    path = Path(expected["path"]).resolve()
    config = None
    resolved = capture if capture is not None else {}
    verified = {}
    for sheet in ex._qi(ex.model, "DrawingDoc").GetViews() or ():
        for view in sheet[1:]:
            base = view
            source = view.ReferencedDocument
            while source is None and (base := base.GetBaseView()) is not None:
                source = base.ReferencedDocument
            if source is None:
                raise OpFailed("Unresolved saved assembly drawing view")
            model = ex._qi(source, "ModelDoc2")
            file = Path(model.GetPathName())
            if not file.is_absolute() or file.resolve() != path:
                raise OpFailed("Saved drawing view references a different assembly")
            name = view.ReferencedConfiguration or base.ReferencedConfiguration
            if (not name or name != model.ConfigurationManager.ActiveConfiguration.Name
                    or config is not None and name != config):
                raise OpFailed("Saved assembly view references a different configuration")
            if config is not None and not expected.get("pinned_bom"):
                continue
            # Each pinned view must expose the same occurrence placements,
            # even if another loaded model reports the same path and config.
            if config is not None and resolved:
                expected = dict(expected, bindings=resolved)
            config = name
            files = Counter()
            components = {}
            instances = set()
            for raw in ex._qi(model, "AssemblyDoc").GetComponents(True) or ():
                component = ex._qi(raw, "Component2")
                if component.IsSuppressed():
                    continue
                identity = component.Name2
                if not identity or identity in instances:
                    raise OpFailed("Missing or duplicate assembly drawing occurrence name")
                instances.add(identity)
                filename = Path(component.GetPathName())
                if not filename.is_absolute():
                    raise OpFailed("Unresolved assembly drawing component")
                file = filename.resolve()
                files[file] += 1
                components.setdefault(file, {})[identity] = component
            planned = Counter((path.parent / ref).resolve() for ref in expected["files"])
            if files.total() != expected["count"] or planned - files:
                raise OpFailed("Saved assembly drawing component occurrences differ from the plan")
            _verify_print_poses(ex, path.parent, expected, components, resolved, verified=verified)
    if config is None:
        raise OpFailed("Missing saved assembly drawing views")
    if expected.get("pinned_bom"):
        checks = _verify_pinned_bom(ex, path, config, expected, {**resolved, **expected.get("bindings", {})})
        if bom_checks is not None:
            bom_checks.update(checks)
    if "trial_sha256" in expected:
        try:
            _check_socket_files(expected["trial_sha256"])
        except CadError as exc:
            raise OpFailed(str(exc)) from exc
    # COM can retain the old path, pose and configuration of an unloaded or
    # replaced component. Check the bytes once per file on each native read.
    for file, digest in expected.get("library_sha256", {}).items():
        try:
            if _digest(Path(file)).hex() != digest:
                raise OpFailed(f"Library component changed during drawing export: {Path(file).name}")
        except OSError as exc:
            raise OpFailed(f"Cannot verify library component during drawing export: {Path(file).name}") from exc
    return config


def _iso_strokes(paths, bounds, position, scale):
    """Register native visible strokes without using any ink on the printed page."""
    # SW's hidden-lines-removed polylines are in unscaled view coordinates.
    # GetOutline includes template and assembly padding. Use it as a guard,
    # never infer scale or translation by fitting the PDF marks.
    if not 8 <= sum(map(len, paths)) <= 250000:
        return []
    x0, y0, x1, y1 = bounds
    factor = scale
    dx, dy = position
    if not (x0 < x1 and y0 < y1 and factor > 0) or not all(map(math.isfinite, (*bounds, dx, dy, factor))):
        return []
    if any(not (x0-.05 <= x*factor+dx <= x1+.05 and y0-.05 <= y*factor+dy <= y1+.05)
           for path in paths for x, y in path):
        return []
    lines = set()
    for path in paths:
        for a, b in zip(path, path[1:]):
            if math.dist(a, b)*factor >= 3.:
                lines.add(tuple(sorted((x*factor+dx, y*factor+dy) for x, y in (a, b))))
    if len(lines) < 4:
        return []
    # Include peripheral edges as well as the long spans. Do not accept a
    # single small component as the witness for the whole assembly.
    edges = sorted(lines, key=lambda line: (-math.dist(*line), line))
    chosen = []
    for axis in (0, 1):
        for sign in (1, -1):
            edge = max(edges, key=lambda e: sign*(e[0][axis]+e[1][axis]))
            if edge not in chosen:
                chosen.append(edge)
    chosen = list(dict.fromkeys([*chosen, *edges[:12]]))[:12]
    result = [[(a[0]+(b[0]-a[0])*t, a[1]+(b[1]-a[1])*t) for t in (.12, .5, .88)] for a, b in chosen]
    for values, extent in zip(zip(*(pt for line in result for pt in line)), (x1-x0, y1-y0)):
        if max(values)-min(values) < .35*extent:
            return []
    return result


def assembly_isometric_samples(ex, view):
    from .shaft_drawing import _native_polylines

    try:
        paths = _native_polylines(ex, view, 1, assembly_outline=True)
    except (OpFailed, AttributeError, TypeError, getattr(getattr(ex, "pythoncom", None), "com_error", OSError)):
        return []
    return _iso_strokes(paths, [v/MM for v in view.GetOutline()], [v/MM for v in view.Position[:2]],
                        float(view.ScaleDecimal))


def _position(ex, view, component, document, vertex):
    # A drawing vertex's GetPoint is in drawing-component space. Go back to
    # the part before applying the occurrence and model-to-sheet transforms.
    return _vertex_xy(ex, document.Extension, vertex, component.Transform2, view.ModelToViewTransform)


def _vertex_xy(ex, extension, vertex, occurrence, projection):
    local = ex._qi(extension.GetCorresponding2(vertex), "Vertex")
    if local is None:
        return None
    point = ex.math.CreatePoint(local.GetPoint())
    world = ex._qi(point.MultiplyTransform(occurrence), "MathPoint")
    return ex._qi(world.MultiplyTransform(projection), "MathPoint").ArrayData[:2]


def _measure_span(ex, view, display, value, owners=()):
    row = ex._native_view_dimension(display, view)
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    targets = ex._native_annotation_targets(annotation)
    if (row is None or row["kind"] != "linear" or not row["nominal"] or len(targets) != 2
            or not math.isclose(row["value_mm"], value, rel_tol=0, abs_tol=.02)):
        return False
    if not owners:
        return True
    actual = []
    com_error = getattr(ex.pythoncom, "com_error", OSError)
    for target, kind in zip(targets, annotation.GetAttachedEntityTypes() or ()):
        try:
            if kind == ex._k("swSelSILHOUETTES", 46):
                silhouette = ex._qi(target, "SilhouetteEdge")
                target = silhouette.GetFace() if silhouette is not None else None
            entity = ex._qi(target, "Entity")
            actual.append(_occurrence_key(ex._qi(entity.GetComponent(), "Component2")) if entity is not None else None)
        except (AttributeError, TypeError, com_error):
            return False
    return Counter(actual) == Counter(owners)


def discard_dimension(ex, display):
    """Re-select just the rejected dimension, checking identity before deletion."""
    model = ex.model
    model.ClearSelection2(True)
    name = display.GetNameForSelection()
    identity = display.GetDimension2(0).FullName
    manager = model.SelectionManager
    if (not name or not model.Extension.SelectByID2(name, "DIMENSION", 0., 0., 0., False, 0, None, 0)
            or manager.GetSelectedObjectCount2(-1) != 1
            or manager.GetSelectedObjectType3(1, -1) != ex._k("swSelDIMENSIONS", 14)):
        raise OpFailed(f"SolidWorks could not select rejected dimension {identity}")
    selected = ex._qi(manager.GetSelectedObject6(1, -1), "DisplayDimension")
    if (selected is None or selected.GetDimension2(0).FullName != identity
            or not model.Extension.DeleteSelection2(0)):
        raise OpFailed(f"SolidWorks could not remove rejected dimension {identity}")


def _occurrence_key(component):
    return (component.Name2, component.GetPathName(), component.ReferencedConfiguration) if component is not None else None


def _selected_occurrence(ex, index):
    selected = ex.model.SelectionManager.GetSelectedObjectsComponent4(index, -1)
    com_error = getattr(ex.pythoncom, "com_error", OSError)
    # A drawing selection can return an IDrawingComponent through IDispatch.
    # A cast alone can succeed while the first property call still fails.
    for interface in ("Component2", "DrawingComponent"):
        try:
            component = ex._qi(selected, interface)
            if component is not None and interface == "DrawingComponent":
                component = ex._qi(component.Component, "Component2")
            if key := _occurrence_key(component):
                return key
        except (AttributeError, TypeError, com_error):
            continue
    return None


def _pick_outline(ex, view, ref, point, kinds, index):
    try:
        return ex._select_drawing_entity(view.Name, ref, point, kinds, index)
    except OpFailed:
        return False


def _zoom_for_outline(model, region):
    model.ViewZoomTo2(*region)
    model.GraphicsRedraw2()


def _outline_pick_candidates(segments, scale, axis, value, targets, *, near=None):
    """Locate candidate sheet points on the visible drawing outline."""
    other = 1 - axis
    points = [point for line in segments for point in line]
    if not points or not math.isfinite(scale) or scale <= 0:
        return (), ()
    low = min(point[axis] for point in points)
    high = max(point[axis] for point in points)
    if abs(high - low - value * scale) > .05:
        return (), ()
    picks = []
    for limit, target in zip((low, high), targets, strict=True):
        candidates = set()
        for first, second in segments:
            for point in (first, second, tuple((a+b)/2 for a, b in zip(first, second, strict=True))):
                if abs(point[axis] - limit) <= .05:
                    candidates.add(tuple(round(coordinate, 4) for coordinate in point))
        transverse = target[other] if near is None else near
        ordered = sorted(candidates, key=lambda p: (round(abs(p[axis]-limit), 3), abs(p[other]-transverse), p))
        unique = []
        for point in ordered:
            if all(math.dist(point, kept) >= .08 for kept in unique):
                unique.append(point)
                if len(unique) == 6:
                    break
        # A PDF's tessellation near a curved edge can be slightly inside the
        # measured plane. Try the planned plane at those same transverse points.
        if abs(target[axis] - limit) <= .05:
            unique = list(dict.fromkeys(candidate for point in unique for candidate in (
                tuple(target[axis] if i == axis else coordinate for i, coordinate in enumerate(point)), point)))
        picks.append(unique)
    return tuple(picks)


def _try_outline_arcs(ex, view, display, value, owners):
    if _measure_span(ex, view, display, value, owners):
        return True
    dimension = ex._qi(display.GetDimension2(0), "Dimension")
    original = [dimension.GetArcEndCondition(index) for index in (1, 2)]
    outer = ex._k("swArcEndConditionMax", 3)
    for index, condition in enumerate(original, 1):
        if condition not in (0, outer) and dimension.SetArcEndCondition(index, outer) != 0:
            return False
    return _measure_span(ex, view, display, value, owners)


def _accept_span(ex, view, display, value, owners=(), *, arcs=True):
    if display is None:
        return False
    accepted = False
    try:
        check = _try_outline_arcs if arcs else _measure_span
        accepted = check(ex, view, display, value, owners)
        return accepted
    finally:
        if not accepted:
            discard_dimension(ex, display)


def _printed_outline(ex, view):
    import pypdfium2 as pdfium

    from ...pdf_delivery import drawing_view_strokes

    drawing = ex._qi(ex.model, "DrawingDoc")
    sheets = list(drawing.GetSheetNames() or ())
    page = sheets.index(drawing.GetCurrentSheet().GetName())
    output = getattr(ex, "out_dir", None)
    if output is None and getattr(ex, "saved_path", None) is not None:
        output = ex.saved_path.parent
    with TemporaryDirectory(prefix=".assembly-outline-", dir=output) as directory:
        path = Path(directory) / "outline.pdf"
        ex.export_copy(path, "pdf")
        try:
            return drawing_view_strokes(path, page, [coordinate / MM for coordinate in view.GetOutline()])
        except pdfium.PdfiumError as exc:
            raise OpFailed("SolidWorks could not read printed outline strokes") from exc


def _outline_dimension(ex, view, ref, pts, pos, axis, value, add):

    model, manager = ex.model, ex.model.SelectionManager
    model.ViewZoomtofit2()
    try:
        segments = _printed_outline(ex, view)
    except (OpFailed, ValueError, IndexError):
        return None
    sides = _outline_pick_candidates(segments, view.ScaleDecimal, axis, value, pts, near=pos[1-axis])
    if not all(sides):
        return None
    options = []
    for points in sides:
        hits = []
        for kind in ("SILHOUETTE", "EDGE"):
            start = len(hits)
            for point in points:
                model.ClearSelection2(True)
                x, y = point
                region = ((x-5)*MM, (y-5)*MM, 0., (x+5)*MM, (y+5)*MM, 0.)
                _zoom_for_outline(model, region)
                if _pick_outline(ex, view, ref, point, (kind,), 1) and (owner := _selected_occurrence(ex, 1)):
                    hits.append((point, kind, region, owner))
                    if len(hits) - start == 3:
                        break
        options.append(hits)
    for one, two in product(*options):
        model.ClearSelection2(True)
        first_point, first_kind, first_region, first_owner = one
        second_point, second_kind, second_region, second_owner = two
        _zoom_for_outline(model, first_region)
        if (not _pick_outline(ex, view, ref, first_point, (first_kind,), 1)
                or _selected_occurrence(ex, 1) != first_owner):
            continue
        _zoom_for_outline(model, second_region)
        if manager.GetSelectedObjectCount2(-1) != 1 or _selected_occurrence(ex, 1) != first_owner:
            continue
        if (not _pick_outline(ex, view, ref, second_point, (second_kind,), 2)
                or _selected_occurrence(ex, 2) != second_owner):
            continue
        display = ex._qi(add(pos[0] * MM, pos[1] * MM, 0.), "DisplayDimension")
        if _accept_span(ex, view, display, value, (first_owner, second_owner)):
            return display
    return None


def _nearest_vertices(ex, view, pts, pos, axis):
    # Do not retain a COM entity for every visible vertex in the entire array.
    # Use the original ranking and keep the first hit on an exact tie.
    best = [None] * len(pts)
    other = 1-axis
    projection = view.ModelToViewTransform
    for visible in view.GetVisibleComponents() or ():
        for vertex in view.GetVisibleEntities2(visible, ex.c.swViewEntityType_Vertex) or ():
            entity = ex._qi(vertex, "Entity")
            owner = ex._qi(entity.GetComponent(), "Component2")
            frame = owner.Transform2 if owner is not None else None
            if frame is None:
                continue
            document = ex._qi(owner.GetModelDoc2(), "ModelDoc2")
            if document is None:
                continue
            xy = _vertex_xy(ex, document.Extension, vertex, frame, projection)
            if xy is None:
                continue
            for i, target in enumerate(pts):
                rank = (round(abs(xy[axis]-target[axis]*MM), 8), abs(xy[other]-pos[other]*MM))
                if best[i] is None or rank < best[i][0]:
                    best[i] = rank, xy, entity
    return best


def _vertex_dimension(ex, view, pts, pos, axis, value, add):
    best = _nearest_vertices(ex, view, pts, pos, axis)
    if not all(best):
        return None
    data = ex.model.SelectionManager.CreateSelectData()
    data.View = view
    ex.model.ActivateView(view.Name)
    ex.model.ClearSelection2(True)
    try:
        for i, (target, (_, xy, entity)) in enumerate(zip(pts, best, strict=True)):
            if abs(xy[axis] - target[axis] * MM) > .02 * MM or not entity.Select4(bool(i), data):
                return None
        display = ex._qi(add(pos[0] * MM, pos[1] * MM, 0.), "DisplayDimension")
        if _accept_span(ex, view, display, value, arcs=False):
            return display
    finally:
        ex.model.ClearSelection2(True)
    return None


def _parallel_extremes(lines, axis, span):
    """Find straight projected boundaries even when the view origin is offset."""
    if not math.isfinite(span) or span <= 0:
        return (), ()
    other = 1 - axis
    # An interior edge cannot become an extreme as the scan continues.
    # Keep only the two live boundary bands, preserving input order on ties.
    bands = [{}, {}]
    limits = [math.inf, -math.inf]
    for order, (start, end, entity, owner) in enumerate(lines):
        length = abs(end[other] - start[other])
        if not (length > 1e-8 and abs(start[axis] - end[axis]) <= 1e-9):
            continue
        coordinate = (start[axis]+end[axis])/2
        for side, op in enumerate((min, max)):
            limit = op(coordinate, limits[side])
            if limit != limits[side]:
                limits[side] = limit
                bands[side] = {k: v for k, v in bands[side].items() if abs(k-limit) <= 1e-9}
            if abs(coordinate-limit) <= 1e-9:
                band = bands[side].setdefault(coordinate, [])
                band.append((length, order, entity, owner))
                band.sort(key=lambda item: -item[0])
                del band[3:]
    if not math.isclose(limits[1]-limits[0], span, abs_tol=1e-7, rel_tol=0):
        return (), ()
    return tuple([(entity, owner) for _, _, entity, owner in
                  sorted((v for group in band.values() for v in group), key=lambda r: (-r[0], r[1]))[:3]]
                 for band in bands)


def _projected_circle_line(points, axis):
    """Four quarter-turn samples of a full circle must project edge-on."""
    if len(points) != 4 or not all(math.isfinite(x) for p in points for x in p):
        return None
    lo, hi = min(p[axis] for p in points), max(p[axis] for p in points)
    if hi-lo > 1e-9:
        return None
    ordered = sorted(points, key=lambda p: p[1-axis])
    if ordered[-1][1-axis]-ordered[0][1-axis] <= 1e-8:
        return None
    return ordered[0], ordered[-1]


def _rim_projection(ex, view, owner, document, raw, axis):
    local = ex._qi(document.Extension.GetCorresponding2(raw), "Edge")
    params = ex._qi(local.GetCurveParams3(), "CurveParamData") if local is not None else None
    if params is None or abs(params.UMaxValue-params.UMinValue-math.tau) > 1e-7:
        return None
    points = []
    for i in range(4):
        point = local.Evaluate2(params.UMinValue+i*math.pi/2, 0)
        if not point or len(point) != 4 or struct.unpack("<II", struct.pack("<d", point[3]))[0] != 1:
            return None
        model_point = ex.math.CreatePoint(point[:3])
        world = ex._qi(model_point.MultiplyTransform(owner.Transform2), "MathPoint")
        paper = ex._qi(world.MultiplyTransform(view.ModelToViewTransform), "MathPoint").ArrayData
        points.append(tuple(paper[:2]))
    return _projected_circle_line(points, axis)


def _projected_edges(ex, view, axis):
    projection = view.ModelToViewTransform
    for component in view.GetVisibleComponents() or ():
        for raw in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Edge) or ():
            edge = ex._qi(raw, "Edge")
            curve = ex._qi(edge.GetCurve(), "Curve")
            if curve is None or not (curve.IsLine() or curve.IsCircle()):
                continue
            entity = ex._qi(raw, "Entity")
            owner = ex._qi(entity.GetComponent(), "Component2")
            frame = owner.Transform2 if owner is not None else None
            if frame is None:
                continue
            document = ex._qi(owner.GetModelDoc2(), "ModelDoc2")
            if document is None:
                continue
            if curve.IsCircle():
                projected = _rim_projection(ex, view, owner, document, raw, axis)
                if projected:
                    yield (*projected, entity, _occurrence_key(owner))
                continue
            vertices = edge.GetStartVertex(), edge.GetEndVertex()
            if any(v is None for v in vertices):
                continue
            extension = document.Extension
            p, q = (_vertex_xy(ex, extension, v, frame, projection) for v in vertices)
            if p is not None and q is not None:
                yield p, q, entity, _occurrence_key(owner)


def _straight_edge_dimension(ex, view, pos, axis, value, add):
    sides = _parallel_extremes(_projected_edges(ex, view, axis), axis, value * MM * view.ScaleDecimal)
    if not all(sides):
        return None
    data = ex.model.SelectionManager.CreateSelectData()
    data.View = view
    ex.model.ActivateView(view.Name)
    for (first, a), (second, b) in product(*sides):
        ex.model.ClearSelection2(True)
        if not first.Select4(False, data) or not second.Select4(True, data):
            continue
        display = ex._qi(add(pos[0] * MM, pos[1] * MM, 0.), "DisplayDimension")
        if _accept_span(ex, view, display, value, (a, b), arcs=False):
            return display
    return None


def _rim_matches(ex, view, display, value, owner):
    """Check the two native silhouette attachments before retaining the dimension."""
    row = ex._native_view_dimension(display, view)
    if (not row or not row.get("projected_diameter") or row.get("prefix") != "<MOD-DIAM>"
            or row.get("suffix") != "" or not row["associative"] or not row["nominal"]
            or not math.isclose(row["value_mm"], value, rel_tol=0, abs_tol=.001)):
        return False
    annotation = ex._qi(display.GetAnnotation(), "Annotation")
    if tuple(annotation.GetAttachedEntityTypes() or ()) != (ex._k("swSelSILHOUETTES", 46),) * 2:
        return False
    targets = ex._native_annotation_targets(annotation)
    if len(targets) != 2:
        return False
    for target in targets:
        edge = ex._qi(target, "SilhouetteEdge")
        face = ex._qi(edge.GetFace(), "Entity") if edge is not None else None
        instance = ex._qi(face.GetComponent(), "Component2") if face is not None else None
        if _occurrence_key(instance) != owner:
            return False
        doc = ex._qi(instance.GetModelDoc2(), "ModelDoc2")
        local = ex._qi(doc.Extension.GetCorresponding2(face), "Face2") if doc is not None else None
        surface = ex._qi(local.GetSurface(), "Surface") if local is not None else None
        if (surface is None or not surface.IsCylinder()
                or not math.isclose(2 * surface.CylinderParams[-1] / MM, value, rel_tol=0, abs_tol=.001)):
            return False
    return True


def _projected_rim(ex, view, ref, points, pos, value, add, path):
    """Keep SW's native projected diameter. Removing its prefix does not survive reopen."""
    model = ex.model
    owner = None
    try:
        for index, (x, y) in enumerate(points, 1):
            _zoom_for_outline(model, ((x-4)*MM, (y-4)*MM, 0., (x+4)*MM, (y+4)*MM, 0.))
            if not _pick_outline(ex, view, ref, (x, y), ("SILHOUETTE",), index):
                raise OpFailed(f"{ref}: missing projected cylinder silhouette {index}")
            selected = _selected_occurrence(ex, index)
            if (not selected or not selected[1] or Path(selected[1]).resolve() != Path(path).resolve()
                    or index == 2 and selected != owner):
                raise OpFailed(f"{ref}: projected silhouettes must belong to the requested rim")
            owner = selected
        display = ex._qi(add(pos[0] * MM, pos[1] * MM, 0.), "DisplayDimension")
        if display is None:
            raise OpFailed(f"{ref}: SolidWorks did not create a projected diameter")
        accepted = False
        try:
            accepted = _rim_matches(ex, view, display, value, owner)
            if not accepted:
                raise OpFailed(f"{ref}: projected diameter does not match the specified cylinder")
        finally:
            if not accepted:
                discard_dimension(ex, display)
        ex.readback.setdefault("dim_refs", []).append(ref)
        ex.readback.setdefault("assembly_span_selection", {})[ref] = "cylinder_silhouettes"
        return display
    finally:
        model.ViewZoomtofit2()


def overall_dimension(ex, view_role, ref, pts, pos, orient, value, *, rim_path=None):
    axis = 0 if orient == "h" else 1
    model = ex.model
    view = ex.views[view_role]
    add = model.AddHorizontalDimension2 if axis == 0 else model.AddVerticalDimension2
    if not model.ActivateView(view.Name):
        raise OpFailed(f"{ref}: could not activate the assembly drawing view")
    targets = sorted(pts, key=lambda point: point[axis])
    model.ClearSelection2(True)
    began = time.perf_counter()

    def timed(method):
        nonlocal began
        now = time.perf_counter()
        log.debug("%s 总体尺寸选边 %s 用时 %.1f 秒", ref, method, now - began)
        began = now

    try:
        if rim_path:
            return _projected_rim(ex, view, ref, targets, pos, value, add, rim_path)
        # The plan's normal edge picks avoid outline enumeration on simple assemblies.
        if all(_pick_outline(ex, view, ref, point, ("EDGE", "SILHOUETTE"), index)
               for index, point in enumerate(targets, 1)):
            display = ex._qi(add(pos[0] * MM, pos[1] * MM, 0.), "DisplayDimension")
            if _accept_span(ex, view, display, value):
                ex.readback.setdefault("dim_refs", []).append(ref)
                ex.readback.setdefault("assembly_span_selection", {})[ref] = "planned_edges"
                return display
        timed("planned_edges")
        try:
            display = _outline_dimension(ex, view, ref, targets, pos, axis, value, add)
        finally:
            model.ViewZoomtofit2()
        timed("visible_outline")
        selection = "visible_outline"
        if display is None:
            display = _vertex_dimension(ex, view, targets, pos, axis, value, add)
            timed("visible_vertices")
            selection = "visible_vertices"
        if display is None:
            display = _straight_edge_dimension(ex, view, pos, axis, value, add)
            timed("visible_parallel_edges")
            selection = "visible_parallel_edges"
        if display is None:
            raise OpFailed(f"{ref}: no associative visible assembly dimension measures {value:g} mm")
        ex.readback.setdefault("dim_refs", []).append(ref)
        ex.readback.setdefault("assembly_span_selection", {})[ref] = selection
        return display
    finally:
        model.ClearSelection2(True)


def select_balloon_edge(ex, view, component, anchor):
    """Pick a visible edge of this exact occurrence near the planned leader tip."""
    document = ex._qi(component.GetModelDoc2(), "ModelDoc2")
    edges = []
    for item in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Edge) or ():
        edge = ex._qi(item, "Edge")
        ends = (edge.GetStartVertex(), edge.GetEndVertex())
        distance = math.inf
        if document is not None and all(v is not None for v in ends):
            p, q = (_position(ex, view, component, document, v) for v in ends)
            if p is not None and q is not None:
                dx, dy = q[0] - p[0], q[1] - p[1]
                length2 = dx * dx + dy * dy
                t = 0.
                if length2:
                    projection = ((anchor[0] - p[0]) * dx + (anchor[1] - p[1]) * dy) / length2
                    t = min(1., max(0., projection))
                distance = math.hypot(p[0] + t * dx - anchor[0], p[1] + t * dy - anchor[1])
        edges.append((distance, item))
    if not edges:
        return False
    data = ex.model.SelectionManager.CreateSelectData()
    data.View = view
    for _, item in sorted(edges, key=lambda pair: pair[0]):
        if ex._qi(item, "Entity").Select4(False, data):
            return True
    return False


def _belongs_to(name, occurrence):
    return name == occurrence or name.startswith(occurrence + "/")


def visible_balloon_components(ex, view, occurrence):
    for raw in view.GetVisibleComponents() or ():
        component = ex._qi(raw, "Component2")
        # The drawing context can prepend the root assembly name.
        name = str(component.Name2)
        if _belongs_to(name, occurrence) or _belongs_to(name.partition("/")[2], occurrence):
            yield component


def _edge_points(ex, view, occurrence):
    for component in visible_balloon_components(ex, view, occurrence):
        for raw in view.GetVisibleEntities2(component, ex.c.swViewEntityType_Edge) or ():
            entity = ex._qi(raw, "Entity")
            owner = ex._qi(entity.GetComponent(), "Component2")
            if owner is None or not _belongs_to(str(owner.Name2), occurrence):
                continue
            document = ex._qi(owner.GetModelDoc2(), "ModelDoc2")
            if document is None or owner.Transform2 is None:
                continue
            local = ex._qi(document.Extension.GetCorresponding2(raw), "Edge")
            params = ex._qi(local.GetCurveParams3(), "CurveParamData") if local is not None else None
            if params is None:
                continue
            start, end = params.UMinValue, params.UMaxValue
            for fraction in (.5, .25, .75):
                point = local.Evaluate2(start + (end - start) * fraction, 0)
                # Evaluate2 packs its success flag into the low word of the final double.
                if not point or len(point) != 4 or struct.unpack("<II", struct.pack("<d", point[3]))[0] != 1:
                    continue
                model_point = ex.math.CreatePoint(point[:3])
                world = ex._qi(model_point.MultiplyTransform(owner.Transform2), "MathPoint")
                paper = ex._qi(world.MultiplyTransform(view.ModelToViewTransform), "MathPoint").ArrayData
                if all(math.isfinite(value) for value in paper[:2]):
                    yield entity, owner, tuple(paper[:2])


def verify_child_identity(ex, owner, identity):
    import hashlib

    model = ex._qi(owner.GetModelDoc2(), "ModelDoc2")
    path = Path(owner.GetPathName())
    if (model is None or not path.is_absolute() or Path(model.GetPathName()) != path or model.GetSaveFlag()
            or owner.ReferencedConfiguration != identity[1]):
        raise OpFailed("Balloon child configuration or loaded model changed")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != identity[0]:
            raise OpFailed("Balloon child file changed")


def verify_child_balloons(ex, children, placed, identities=None):
    """Recheck the exact selected owner after a save and reopen."""
    from .plate_drawing import visible_bom_balloons

    drawing = ex._qi(ex.model, "DrawingDoc")
    def check(item, owner):
        if identities and item in identities:
            verify_child_identity(ex, owner, identities[item])

    rows = [row for sheet in drawing.GetViews() or () for row in visible_bom_balloons(ex, sheet, check)]
    for item, child in children.items():
        expected = placed.get(item)
        targets = [row["occurrences"] for row in rows if row["item"] == item]
        if not expected or not expected.endswith("/" + child) or targets != [[expected]]:
            raise OpFailed(f"Saved BOM balloon {item} did not retain child {child}")


def place_balloon_in_visible_view(ex, views, occurrence, item, preferred, frame_left_mm, *,
                                  exact=False, identity=None, dimension_zones=()):
    """Find a visible edge and sheet space for a planned occurrence."""
    from ...detailing import _leader_enters_box
    from . import table_layout

    radius = (3.5 + max(0, len(str(item)) - 2) * .9) * MM
    for view in views:
        edges = [row for row in _edge_points(ex, view, occurrence)
                 if not exact or str(row[1].Name2) == occurrence]
        if not edges:
            continue
        drawing = ex._qi(ex.model, "DrawingDoc")
        sheet = drawing.GetViews()[list(drawing.GetSheetNames()).index(drawing.GetCurrentSheet().GetName())]
        obstacles = table_layout.read(ex, sheet, frame_left=frame_left_mm * MM,
                                      include_frame=True, exclude_view_outline=view.Name)
        if dimension_zones:
            obstacles = replace(obstacles, obstacles=(*obstacles.obstacles, *dimension_zones))
        x0, y0, x1, y1 = view.GetOutline()
        clearance = table_layout.CLEARANCE
        page = replace(obstacles, obstacles=(*obstacles.obstacles,
                       (x0 - clearance, y0 - clearance, x1 + clearance, y1 + clearance)))
        xm, ym = (x0 + x1) / 2, (y0 + y1) / 2
        left, right = x0 - 2 * radius, x1 + 2 * radius
        below, above = y0 - 2 * radius, y1 + 2 * radius
        spare_positions = set()
        for x, y in ((left, ym), (right, ym), (xm, below), (xm, above)):
            try:
                box_x, box_y, _, _ = page.place((x - radius, y - radius), 2 * radius, 2 * radius,
                                                label=f"BOM item {item}")
            except OpFailed:
                continue
            spare_positions.add((box_x + radius, box_y + radius))
        candidates = []
        for edge, owner, tip in edges:
            x, y = tip
            positions = spare_positions | {(left, y), (right, y), (x, below), (x, above)}
            if dimension_zones:
                positions.update(product((left, right), (below, above)))
            for px, py in sorted(positions):
                if (page.contains((px - radius, py - radius, px + radius, py + radius))
                        and not any(_leader_enters_box(tip, (px, py), box) for box in obstacles.obstacles)):
                    score = math.dist(tip, (px, py)) + .25 * math.dist(preferred, (px, py))
                    candidates.append((score, edge, owner, tip, (px, py)))
        if candidates:
            _, edge, owner, tip, position = min(candidates, key=lambda candidate: candidate[0])
            if identity:
                verify_child_identity(ex, owner, identity)
            return insert_occurrence_balloon(ex, view, owner, edge, (*tip, 0.), (*position, 0.), item,
                                            style=ex._k("swBS_Circular", 1))
    return None


def insert_occurrence_balloon(ex, view, component, edge, point, position, item, *, style=None, size=None):
    """Create a BOM balloon and verify its actual occurrence and item number."""
    model = ex.model
    model.ClearSelection2(True)
    annotation = None
    try:
        if not model.ActivateView(view.Name):
            raise OpFailed(f"Cannot activate balloon view {view.Name}")
        data = model.SelectionManager.CreateSelectData()
        data.View = view
        if not ex._qi(edge, "Entity").Select4(False, data):
            raise OpFailed(f"Cannot select an edge for BOM item {item}")
        if not model.SelectionManager.SetSelectionPoint2(1, -1, *point):
            raise OpFailed(f"Cannot locate the leader tip for BOM item {item}")
        options = model.Extension.CreateBalloonOptions()
        options.Style = ex._k("swBS_Underline", 10) if style is None else style
        options.Size = ex._k("swBF_Tightest", 0) if size is None else size
        options.UpperTextContent = ex._k("swBalloonTextItemNumber", 1)
        note = ex._qi(model.Extension.InsertBOMBalloon2(options), "Note")
        if note is None:
            raise OpFailed(f"Cannot insert the balloon for BOM item {item}")
        annotation = ex._qi(note.GetAnnotation(), "Annotation")
        if not annotation.SetPosition2(*position):
            raise OpFailed(f"Cannot position BOM item {item}")
        owners = []
        for raw in ex._native_annotation_targets(annotation):
            entity = ex._qi(raw, "Entity")
            owner = ex._qi(entity.GetComponent(), "Component2")
            if owner is not None:
                owners.append((owner.Name2, owner.GetPathName(), owner.ReferencedConfiguration))
        expected = (component.Name2, component.GetPathName(), component.ReferencedConfiguration)
        if (annotation.IsDangling() or not note.IsBomBalloon()
                or str(note.GetText()).strip() != str(item) or owners != [expected]):
            raise OpFailed(f"BOM balloon {item} does not resolve to {component.Name2}")
        return {"item": item, "instance": component.Name2, "view": view.Name,
                "position": list(annotation.GetPosition()), "leader": list(annotation.GetLeaderPointsAtIndex(0))}
    except Exception:
        if annotation is not None:
            model.ClearSelection2(True)
            if not annotation.Select3(False, None) or not model.Extension.DeleteSelection2(0):
                raise OpFailed(f"Cannot remove an unverified balloon for BOM item {item}")
        raise
    finally:
        model.ClearSelection2(True)
