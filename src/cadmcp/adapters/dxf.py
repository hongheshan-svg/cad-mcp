"""Read model-space entities from the ASCII DXF written by native CAD exporters."""
from collections import Counter
import math
from pathlib import Path


def read_ascii_dxf(path: Path) -> tuple[int | None, list[tuple[str, dict[str, list[str]]]]]:
    if not path.is_file():
        raise ValueError("DXF file is missing")
    lines = path.read_text(encoding="ascii", errors="replace").splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if len(lines) % 2 or len(lines) < 4:
        raise ValueError("truncated or non-ASCII DXF")
    pairs = [(code.strip(), value.strip()) for code, value in zip(lines[::2], lines[1::2])]
    if pairs[-1] != ("0", "EOF"):
        raise ValueError("DXF has no EOF marker")
    units = None
    entities = None
    start = 0
    while start < len(pairs) - 1:
        if pairs[start][0] == "999":
            start += 1
            continue
        if pairs[start] != ("0", "SECTION") or pairs[start + 1][0] != "2":
            raise ValueError("invalid DXF section")
        end = pairs.index(("0", "ENDSEC"), start + 2)
        name = pairs[start + 1][1]
        section = pairs[start + 2:end]
        if name == "HEADER" and ("9", "$INSUNITS") in section:
            index = section.index(("9", "$INSUNITS")) + 1
            if index >= len(section) or section[index][0] != "70":
                raise ValueError("invalid DXF insertion units")
            units = int(section[index][1])
        elif name == "ENTITIES":
            if entities is not None:
                raise ValueError("duplicate DXF entities section")
            entities = []
            for code, value in section:
                if code == "0":
                    entities.append((value, {}))
                elif entities:
                    entities[-1][1].setdefault(code, []).append(value)
                elif code != "999":
                    raise ValueError("DXF entity data has no type")
        start = end + 1
    if entities is None:
        raise ValueError("DXF has no entities section")
    return units, [(kind, fields) for kind, fields in entities if fields.get("67", ["0"]) == ["0"]
                   and fields.get("410", ["Model"])[0].casefold() == "model"]


def inspect_flat_dxf(path: Path) -> dict:
    """Reject damaged or annotation-only flat patterns and summarize their model-space geometry."""
    units, entities = read_ascii_dxf(path)
    shapes = {"LINE", "CIRCLE", "ARC", "ELLIPSE", "SPLINE", "LWPOLYLINE", "VERTEX"}
    layers = Counter()
    points = []
    for kind, fields in entities:
        if kind not in shapes:
            continue
        coordinates = list(zip(map(float, fields["10"]), map(float, fields["20"]), strict=True))
        if kind == "LINE":
            coordinates.append((float(fields["11"][0]), float(fields["21"][0])))
        elif kind in {"CIRCLE", "ARC"}:
            (x, y), = coordinates
            (radius,) = map(float, fields["40"])
            if not math.isfinite(radius) or radius <= 0:
                raise ValueError("DXF contains a nonpositive or nonfinite radius")
            coordinates.extend(((x - radius, y - radius), (x + radius, y + radius)))
        elif kind == "ELLIPSE":
            (x, y), = coordinates
            major_x, major_y = float(fields["11"][0]), float(fields["21"][0])
            ratio = float(fields["40"][0])
            coordinates.extend(((x + major_x, y + major_y), (x - major_y * ratio, y + major_x * ratio)))
        if not all(math.isfinite(value) for point in coordinates for value in point):
            raise ValueError("DXF contains nonfinite coordinates")
        points.extend(coordinates)
        layers[fields.get("8", ["0"])[0]] += 1
    if len(set(points)) < 3 or any(max(axis) <= min(axis) for axis in zip(*points)):
        raise ValueError("DXF contains no usable planar geometry")
    return {"insertion_units": units, "geometry_entities": sum(layers.values()), "layer_entities": dict(sorted(layers.items()))}
