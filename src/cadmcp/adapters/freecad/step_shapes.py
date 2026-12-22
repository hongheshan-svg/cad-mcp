"""Read STEP boundary geometry and compare it with fixture solids."""
from collections import deque
from itertools import permutations, product
from math import isfinite


BOUND_TOLERANCE_MM = .05
VOLUME_ABS_TOLERANCE_MM3 = .2
VOLUME_REL_TOLERANCE = 2e-5


def _bounds(shape):
    box = shape.BoundBox
    return (box.XMin, box.YMin, box.ZMin), (box.XMax, box.YMax, box.ZMax)


def _size(bounds):
    return [hi - lo for lo, hi in zip(*bounds, strict=True)]


def _reference_solid(app, part, spec, build_plan):
    if spec["type"] == "box":
        w, h, t = spec["size_mm"]
        x, y, z = spec["origin_mm"]
        shape = part.makeBox(w, h, t, app.Vector(x, y, z))
        for cx, cy, diameter in spec.get("holes_mm", ()):
            cutter = part.makeCylinder(diameter / 2, t + 2, app.Vector(cx, cy, z - 1))
            shape = shape.cut(cutter)
        return shape
    if spec["type"] == "shaft":
        z, sections = 0., []
        for length, diameter in spec["steps_mm"]:
            sections.append(part.makeCylinder(diameter / 2, length, app.Vector(0, 0, z)))
            z += length
        stock = sections[0].multiFuse(sections[1:]) if len(sections) > 1 else sections[0]
        if spec["bore_mm"]:
            return stock.cut(part.makeCylinder(spec["bore_mm"] / 2, z + 2, app.Vector(0, 0, -1)))
        return stock
    if spec["type"] == "part_plan":
        return build_plan(spec["plan"])
    raise ValueError(f"Unknown STEP reference solid type: {spec['type']!r}")


def _orientations(app, source_bounds, target_bounds):
    """Align millimetre extents through proper rotations of the CAD coordinate axes."""
    source_size, target_size = _size(source_bounds), _size(target_bounds)
    for axes in permutations(range(3)):
        if any(abs(source_size[axis] - target_size[i]) > BOUND_TOLERANCE_MM for i, axis in enumerate(axes)):
            continue
        inversions = sum(axis > other for i, axis in enumerate(axes) for other in axes[i + 1:])
        handedness = (-1) ** inversions
        for signs in product((1, -1), repeat=3):
            if signs[0] * signs[1] * signs[2] != handedness:
                continue
            matrix = app.Matrix()
            translation = []
            for row, (axis, sign) in enumerate(zip(axes, signs, strict=True)):
                for col in range(3):
                    setattr(matrix, f"A{row + 1}{col + 1}", sign if col == axis else 0.)
                min_rotated = sign * source_bounds[int(sign < 0)][axis]
                shift = target_bounds[0][row] - min_rotated
                setattr(matrix, f"A{row + 1}4", shift)
                translation.append(shift)
            yield matrix, {"axis_permutation": list(axes), "axis_signs": list(signs), "translation_mm": translation}


def _assign_occurrences(candidates):
    assigned, owners = {}, {}
    for start in range(len(candidates)):
        pending = deque([start])
        visited = {start}
        predecessor = {}
        free = None
        # Reassign an earlier match when another occurrence has no free candidate.
        while pending and free is None:
            expected = pending.popleft()
            for actual in candidates[expected]:
                if actual in predecessor:
                    continue
                predecessor[actual] = expected
                owner = owners.get(actual)
                if owner is None:
                    free = actual
                    break
                if owner not in visited:
                    visited.add(owner)
                    pending.append(owner)
        if free is None:
            return None
        while free is not None:
            expected = predecessor[free]
            previous = assigned.get(expected)
            assigned[expected] = free
            owners[free] = expected
            free = previous
    return [choices[assigned[index]] for index, choices in enumerate(candidates)]


def _match_solids(reference, imported, matrix):
    observed = [(solid, solid.Volume, _bounds(solid)) for solid in imported]
    candidates = []
    for label, shape in reference:
        expected = shape.copy()
        expected.transformShape(matrix)
        expected_bounds = _bounds(expected)
        volume = expected.Volume
        tolerance = max(VOLUME_ABS_TOLERANCE_MM3, volume * VOLUME_REL_TOLERANCE)
        matches = {}
        for index, (actual, actual_volume, actual_bounds) in enumerate(observed):
            if (abs(actual_volume - volume) > tolerance
                    or any(abs(a - b) > BOUND_TOLERANCE_MM for planned, measured in zip(expected_bounds, actual_bounds, strict=True)
                           for a, b in zip(planned, measured, strict=True))):
                continue
            overlap = expected.common(actual).Volume
            difference = abs(volume + actual_volume - 2 * overlap)
            if isfinite(difference) and difference <= tolerance:
                matches[index] = {"role": label, "volume_mm3": actual_volume, "bounds_mm": actual_bounds,
                                  "difference_mm3": difference, "tolerance_mm3": tolerance}
        if not matches:
            return None
        candidates.append(dict(sorted(matches.items(), key=lambda item: item[1]["difference_mm3"])))
    return _assign_occurrences(candidates)


def inspect_step(app, part, path, reference, build_plan=None):
    shape = part.read(path)
    solids = shape.Solids
    expected_count = len(reference["instances"]) if isinstance(reference, dict) else len(reference)
    if (shape.isNull() or not shape.isValid() or len(solids) != expected_count or not solids
            or any(not s.isClosed() or not s.isValid() or not isfinite(s.Volume) or s.Volume <= 0 for s in solids)):
        raise ValueError(f"STEP must contain {expected_count} valid closed solid(s), found {len(solids)}")
    pending = [shape]
    while pending:
        child = pending.pop()
        if child.ShapeType in {"Compound", "CompSolid"}:
            pending.extend(child.childShapes())
        elif child.ShapeType in {"Face", "Shell"}:
            raise ValueError("STEP contains a surface outside the expected solids")
    if isinstance(reference, dict):
        parts = {name: _reference_solid(app, part, spec, build_plan) for name, spec in reference["parts"].items()}
        expected = []
        for instance in reference["instances"]:
            solid = parts[instance["model"]].copy()
            solid.transformShape(app.Matrix(*(value for row in instance["matrix"] for value in row)))
            expected.append((instance["role"], solid))
    else:
        expected = [(spec["role"], _reference_solid(app, part, spec, build_plan)) for spec in reference]
    target = _bounds(part.makeCompound(solids))
    source = _bounds(part.makeCompound([solid for _, solid in expected]))
    for matrix, registration in _orientations(app, source, target):
        if matches := _match_solids(expected, solids, matrix):
            return {"solid_count": len(solids), "bbox_mm": _size(target), "registration": registration, "solids": matches}
    label = "registered design" if isinstance(reference, dict) else "work order"
    raise ValueError(f"STEP solid geometry or component placements differ from the {label}")
