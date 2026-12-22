"""Check an axis-aligned, one-bend rectangular angle and its through slots against a SW DXF."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
from pathlib import Path

from cadmcp.adapters.dxf import read_ascii_dxf
from cadmcp.adapters.solidworks.sheet_metal_dxf import _geometry
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.ir.sheet_metal_mass import slotted_angle


def check(spec: PartSpec, path: Path, *, projection: str) -> dict:
    """Use a declared export orientation. Never fit a reflection to the measured slots."""
    if projection not in ("xy", "-xy", "x-y", "-x-y"):
        raise ValueError("declare the DXF axes relative to the flat stock")
    sx = -1 if projection.startswith("-") else 1
    sy = -1 if projection.endswith("-y") else 1
    part = resolve_part(spec)
    if not slotted_angle(part):
        raise ValueError("requires a rectangular 90-degree angle with through slots clear of the bend")
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    units, entities = read_ascii_dxf(path)
    if units != 4 or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
        raise ValueError("require an unchanged millimetre DXF")
    remaining = []
    for kind, fields in entities:
        layer, = fields.get("8", ["0"])
        if kind not in ("LINE", "ARC"):
            raise ValueError(f"unexpected {kind} in flat pattern")
        remaining.append((layer, _geometry(kind, fields)))

    # Resolved bend positions and developments are stored to 0.001 mm.
    def near(a, b):
        return math.dist(a, b) <= .0011

    def consume(label, layer, matches):
        hits = [i for i, (name, shape) in enumerate(remaining) if name == layer and matches(shape)]
        if len(hits) != 1:
            raise ValueError(f"{label} expected one matching entity on {layer}, found {len(hits)}")
        remaining.pop(hits[0])

    def line(label, p, q, layer="0"):
        def match(shape):
            if shape[0] != "LINE":
                return False
            a, b = shape[1]
            return (near(p, a) and near(q, b)) or (near(p, b) and near(q, a))
        consume(label, layer, match)

    def arc(label, center, radius, start, sweep=180):
        def match(shape):
            if shape[0] != "ARC" or not near(center, shape[1]) or abs(radius - shape[2]) > .0001:
                return False
            a, b = shape[3]
            return abs(math.remainder(a - start, 360)) < .0001 and abs(math.remainder(b - start - sweep, 360)) < .0001
        consume(label, "0", match)

    x0, x1, y0, y1 = part.flat_box
    left, right = sorted((sx*x0, sx*x1))
    bottom, top = sorted((sy*y0, sy*y1))
    c = part.finishes[0]["size"] if part.finishes else 0.
    corners = [(left+c, bottom), (right-c, bottom), (right, bottom+c), (right, top-c),
               (right-c, top), (left+c, top), (left, top-c), (left, bottom+c)]
    fillet = part.finishes and part.finishes[0]["type"] == "fillet"
    for j, (p, q) in enumerate(zip(corners, corners[1:] + corners[:1])):
        if fillet and j % 2:
            center = (right-c if j in (1, 3) else left+c, bottom+c if j in (1, 7) else top-c)
            arc("free corner", center, c, (j//2-1)*90, 90)
        elif p != q:
            line("stock", p, q)
    bend, = part.bends
    up = (bend["direction"] == "up") == (sx * sy > 0)
    layer = "BEND_UP" if up else "BEND_DOWN"
    pos = bend["flat_pos"]
    if bend["flat_axis"] == "v":
        line("bend", (left, sy*pos), (right, sy*pos), layer)
    else:
        line("bend", (sx*pos, bottom), (sx*pos, top), layer)

    slots = []
    for hole in part.holes:
        theta = math.radians(hole.slot["angle"])
        u, v = math.cos(theta), math.sin(theta)
        if hole.face not in ("top", "bottom"):
            if hole.face != bend["edge"]:
                raise ValueError("slot is not on the declared flange")
            v *= (1 if bend["direction"] == "up" else -1) * (-1 if hole.face in ("front", "left") else 1)
            if hole.face in ("left", "right"):
                u, v = v, u
        u, v = sx*u, sy*v
        angle = math.degrees(math.atan2(v, u))
        r, half = hole.slot["width"] / 2, hole.slot["length"] / 2
        for instance, (x, y) in zip(hole.instances, hole.flat_uv, strict=True):
            label = f"{hole.name}[{instance.index}]"
            x, y = sx*x, sy*y
            start, end = (x-half*u, y-half*v), (x+half*u, y+half*v)
            arc(label, start, r, angle+90)
            arc(label, end, r, angle-90)
            for t in (-r, r):
                line(label, (start[0]-v*t, start[1]+u*t), (end[0]-v*t, end[1]+u*t))
            slots.append(dict(name=label, center_mm=[x, y], width_mm=2*r, center_distance_mm=2*half))
    if remaining:
        raise ValueError(f"{len(remaining)} unmatched entities in flat pattern")
    return dict(geometry_only=True, projection=projection, bend_layer=layer, matched_entities=len(entities),
                dxf_sha256=digest, slots=slots)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("part", type=Path)
    parser.add_argument("dxf", type=Path)
    parser.add_argument("--projection", required=True, choices=("xy", "-xy", "x-y", "-x-y"))
    args = parser.parse_args()
    print(json.dumps(check(PartSpec.model_validate_json(args.part.read_bytes()), args.dxf,
                           projection=args.projection), ensure_ascii=False, indent=2))
