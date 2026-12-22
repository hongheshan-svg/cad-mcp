"""Read active SW occurrences in the assembly frame, without editing configurations."""
from __future__ import annotations

import math
from pathlib import Path

from ...stepped_joint import _rigid_matrix


def read_saved_configuration(ex, path: Path, allowed: set[Path], configuration: str | None):
    """Inventory the opened configuration without traversing or resolving its children."""
    from .part_properties import _rigid_matrix as sw_matrix

    model = ex.model
    assembly = ex._qi(model, "AssemblyDoc")
    com_error = getattr(getattr(ex, "pythoncom", None), "com_error", OSError)

    def configuration_state():
        active = model.ConfigurationManager.ActiveConfiguration.Name
        names = list(model.GetConfigurationNames() or ())
        if (model.GetSaveFlag() or Path(model.GetPathName()).resolve() != path
                or not names or not all(isinstance(n, str) and n.strip() for n in names)
                or len({n.casefold() for n in names}) != len(names) or active not in names
                or configuration is not None and active != configuration):
            raise ValueError(f"unexpected or unsaved root configuration {active!r}")
        return active, names

    def inventory():
        rows = {}
        for raw in assembly.GetComponents(True) or ():
            comp = ex._qi(raw, "Component2")
            name = comp.Name2
            if (not isinstance(name, str) or not name.strip() or "/" in name
                    or name.casefold() in rows or len(rows) >= 99_999):
                raise ValueError("invalid or duplicate top-level instance")
            # IsSuppressed also returns true for lightweight occurrences.
            state = comp.GetSuppression2()
            if type(state) is not int or state not in (0, 1, 2, 3, 4):
                raise ValueError(f"{name}: ambiguous suppression state")
            suppressed, resolved = state == 0, state in (2, 3)

            def read(value):
                try:
                    return value()
                except (AttributeError, com_error):
                    if not suppressed:
                        raise
                    return None

            filename = read(lambda: comp.GetPathName())
            file = Path(filename) if filename else None
            if file not in allowed or not file.is_file() or file.resolve() != file:
                if not suppressed:
                    raise ValueError(f"{name}: unregistered or missing component file")
                file = None
            ref = read(lambda: comp.ReferencedConfiguration)
            if not isinstance(ref, str) or not ref.strip():
                if not suppressed:
                    raise ValueError(f"{name}: missing referenced configuration")
                ref = None
            if resolved:
                doc = ex._qi(comp.GetModelDoc2(), "ModelDoc2")
                if (doc is None or doc.GetSaveFlag() or Path(doc.GetPathName()).resolve() != file
                        or ref not in (doc.GetConfigurationNames() or ())):
                    raise ValueError(f"{name}: unresolved, dirty or mismatched loaded component")
            data = read(lambda: ex._qi(comp.Transform2, "MathTransform").ArrayData)
            matrix = sw_matrix(data) if data else None
            if matrix is None and not suppressed:
                raise ValueError(f"{name}: missing or invalid rigid placement")
            if comp.GetSuppression2() != state:
                raise ValueError(f"{name}: suppression changed while reading")
            rows[name.casefold()] = dict(instance=name, file=str(file) if file else None, configuration=ref,
                                         suppression=state, suppressed=suppressed, resolved=resolved, matrix_mm=matrix)
        if not rows:
            raise ValueError("no top-level assembly occurrences")
        return rows

    active, names = configuration_state()
    before = inventory()
    if before != inventory() or configuration_state() != (active, names):
        raise ValueError("assembly configuration or occurrences changed while reading")
    return dict(configuration=active, configurations=names, occurrences=[before[k] for k in sorted(before)])


def _placed_bounds(ex, component):
    from .interference_check import component_solids, placed_solid
    from .plate import _exact_box

    boxes = []
    for raw in component_solids(ex, component):
        # Transform only a temporary body. Release it before copying the next one.
        box = [1000 * x for x in _exact_box(ex, placed_solid(ex, component, raw))]
        if not all(map(math.isfinite, box)) or any(box[i] >= box[i+3] for i in range(3)):
            raise ValueError(f"invalid assembly bounds for {component.Name2}")
        boxes.append(box)
    return boxes


def read_loaded_structure(ex, path: Path, allowed: set[Path], *, referenced=None, solid_bounds=False):
    model = ex.model if referenced is None else referenced
    assembly = ex._qi(model, "AssemblyDoc")
    if assembly.GetLightWeightComponentCount():
        if referenced is not None:
            raise ValueError("drawing loaded a lightweight assembly")
        assembly, _ = ex.resolve_lightweight_assembly()
    config = model.ConfigurationManager.ActiveConfiguration.Name
    if not config or Path(model.GetPathName()).resolve() != path or (referenced is None and model.GetSaveFlag()):
        raise ValueError("expected the saved root assembly and its active configuration")
    root = dict(path=[], name=path.stem, definition=f"{path}|{config}")
    rows, poses, suppressed = [root], [], []
    bounds = {}
    flagged = []
    seen = set()
    segments = 0
    for raw in assembly.GetComponents(False) or ():
        comp = ex._qi(raw, "Component2")
        parts = comp.Name2.split("/")
        segments += len(parts)
        if len(seen) >= 99_999 or segments > 1_000_000 or len(parts) > 128:
            raise ValueError("assembly occurrence limit exceeded")
        key = tuple(parts)
        if not all(parts) or key in seen:
            raise ValueError("missing or duplicate instance path")
        seen.add(key)
        state = comp.GetSuppression2()
        if type(state) is not int or bool(comp.IsSuppressed()) != (state == 0):
            raise ValueError("ambiguous occurrence state")
        if state == 0:
            suppressed.append(parts)
            continue
        if state not in (2, 3):
            raise ValueError(f"unresolved occurrence {key}")
        doc = ex._qi(comp.GetModelDoc2(), "ModelDoc2")
        file = comp.GetPathName()
        ref = comp.ReferencedConfiguration
        if (doc is None or not ref or not file or not Path(file).is_absolute()
                or (loaded := Path(file).resolve()) not in allowed or Path(doc.GetPathName()).resolve() != loaded):
            raise ValueError(f"unexpected component reference {key}: {file}")
        if doc.GetSaveFlag():
            # A cold drawing open can dirty an assembly in memory. Only the
            # drawing path compares this pose to a second, clean cold read.
            if referenced is None or loaded.suffix.lower() != ".sldasm":
                raise ValueError(f"unsaved reference {key}")
            flagged.append(parts)
        row = dict(path=parts, name=loaded.stem, definition=f"{loaded}|{ref}")
        t = ex._qi(comp.Transform2, "MathTransform").ArrayData
        if not math.isclose(t[12], 1., rel_tol=1e-9):
            raise ValueError("scaled occurrence")
        m = [[t[3*j+i] for j in range(3)] + [1000*t[9+i]] for i in range(3)]
        m.append([0., 0., 0., 1.])
        poses.append(dict(**row, matrix_mm=_rigid_matrix(m)))
        if solid_bounds:
            if loaded.suffix.lower() == ".sldprt":
                bounds[comp.Name2] = _placed_bounds(ex, comp)
            elif loaded.suffix.lower() != ".sldasm":
                bounds[comp.Name2] = []
        rows.append(row)
    active = {tuple(r["path"]) for r in rows}
    if not poses or any(key[:-1] not in active for key in active):
        raise ValueError("empty or incomplete active tree")
    report = dict(native=rows, locations=poses, suppressed=suppressed, configuration=config)
    if flagged:
        report["subassembly_save_flags"] = flagged
    if solid_bounds:
        report["part_bounds_mm"] = bounds
    return report


def _same_trial(before, after):
    # SW recomputes extrema when measuring interference. Compare coordinates
    # in mm, allowing only round-off. Keep occurrence matrices exact.
    a, b = before.get("part_bounds_mm", {}), after.get("part_bounds_mm", {})
    if (before.keys() != after.keys() or any(before[k] != after[k] for k in before if k != "part_bounds_mm")
            or a.keys() != b.keys()):
        return False
    return all(len(a[k]) == len(b[k]) and all(math.dist(x, y) <= 1e-9 for x, y in zip(a[k], b[k]))
               for k in a)


def capture_loaded_trial(ex, path, allowed, *, solid_bounds=False):
    """Observe a single saved assembly before and after running interference detection."""
    before = read_loaded_structure(ex, path, allowed, solid_bounds=solid_bounds)
    if before["suppressed"]:
        raise ValueError("combined capture requires all occurrences resolved and active")
    refs, unresolved = ex.native_references(active_only=True, top_level_only=False)
    if unresolved or set(refs) != allowed:
        raise ValueError("assembly trial did not load exactly the expected references")
    hits = ex.measure_interferences(locate=True)
    # GetInterferences can resolve or rebuild components. A second tree scan
    # on the same open document guards against silently mixing two poses.
    # The manager may flag its own read-only root after changing detection
    # options. Only the cold pre-scan is the saved structure. As for drawing
    # overlays, re-read the loaded model solely as a comparison, never as
    # the source of a saved state. Any dirty child also makes the trees differ.
    after = read_loaded_structure(ex, path, allowed, referenced=ex.model, solid_bounds=solid_bounds)
    if not _same_trial(before, after):
        raise ValueError("assembly structure or pose changed while measuring interference")
    return before, dict(**hits, file=str(path.resolve()), references=sorted(map(str, refs)),
                        root_flag_after_measurement=bool(ex.model.GetSaveFlag()))


def read_drawing_views(ex, expected: Path, components: set[Path]):
    """Read each saved view's own configuration, including derived views."""
    from .executor import drawing_sheets_in_order

    drawing = ex._qi(ex.model, "DrawingDoc")
    (sheet, group), = drawing_sheets_in_order(drawing)
    views = []
    structure = None
    for view in group[1:]:
        model = view.ReferencedDocument
        if model is None or not model.GetPathName() or Path(model.GetPathName()).resolve() != expected:
            raise ValueError(f"{view.Name}: wrong or missing referenced model")
        config = view.ReferencedConfiguration
        if not config or config not in (model.GetConfigurationNames() or ()):
            raise ValueError(f"{view.Name}: missing configuration {config!r}")
        if components and structure is None:
            structure = read_loaded_structure(ex, expected, components, referenced=model)
        views.append(dict(name=view.Name, configuration=config, model=str(expected),
                          model_save_flag=bool(model.GetSaveFlag())))
    return dict(sheet=sheet, views=views, structure=structure, drawing_save_flag=bool(ex.model.GetSaveFlag()))
