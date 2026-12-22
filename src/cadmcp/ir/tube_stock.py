"""Open rectangular tube stock with constant wall thickness and near-wall bores."""
import math

from ..errors import CadError, SPEC_INVALID

_EPS = 1e-6


def tangent_gap(profile, face, u, radius):
    """Flat landing remaining between the hole rim and the start of the bend."""
    section = profile.data
    span = section["width" if face in ("front", "back") else "height"]
    return span/2-section["corner_radius"]-abs(u)-radius


def clearances(part):
    rows = []
    for h in part.holes:
        for i in h.instances:
            u, z = i.uv
            radius = h.drill/2
            others = [(math.dist(i.uv, j.uv)-radius-other.drill/2, other.name, j.index)
                      for other in part.holes if other.face == h.face for j in other.instances if i is not j]
            nearest = min(others, default=None)
            rows.append(dict(group=h.name, index=i.index, face=h.face, uv_mm=i.uv,
                             bend_mm=tangent_gap(part.profile, h.face, u, radius),
                             start_mm=z-radius, end_mm=part.thickness-z-radius,
                             web_mm=nearest[0] if nearest else None,
                             neighbor=dict(group=nearest[1], index=nearest[2]) if nearest else None))
    return rows


def tube_volume(spec, outer, length, pockets, holes):
    if (spec.base.type != "extrude" or spec.gear or spec.casting or len(pockets) != 1
            or not spec.features or spec.features[0].feature != "pocket"
            or spec.features[0].entry_flare is not None
            or any(f.feature != "hole" for f in spec.features[1:])):
        raise CadError(SPEC_INVALID, "tube stock requires one through pocket followed only by side holes")
    pocket = pockets[0]
    inner = pocket["profile"]
    if (not pocket["through"] or pocket["face"] != "top" or pocket["at"] is not None
            or any(p.shape != "rect" or p.data["center"] != (0., 0.) for p in (outer, inner))):
        raise CadError(SPEC_INVALID, "expected concentric rectangular sections centred at XY zero")
    a, b = outer.data, inner.data
    width, height, radius = a["width"], a["height"], a["corner_radius"]
    wall = (width-b["width"])/2
    if (not 0 < wall < radius < min(width, height)/2 or b["corner_radius"] <= 0
            or abs(height-b["height"]-2*wall) > _EPS or abs(radius-b["corner_radius"]-wall) > _EPS):
        raise CadError(SPEC_INVALID, "tube stock needs uniform walls and concentric inside and outside radii")
    volume = (outer.area-inner.area)*length
    previous = {}
    for h in holes:
        if (h.face not in ("front", "back", "left", "right") or h.type != "simple" or h.through
                or h.at is not None or h.csink or h.cbore or h.intermediate_recesses
                or h.drill_point_depth or h.pilot_depth_tolerance):
            raise CadError(SPEC_INVALID, f"{h.name}: expected a simple flat-ended side cut through one tube wall")
        across = height if h.face in ("front", "back") else width
        if not wall+_EPS < h.depth < across-wall-_EPS:
            raise CadError(SPEC_INVALID, f"{h.name}: cut must pass the near wall and stop before the far wall")
        r = h.drill/2
        for position in h.instances:
            u, z = position.uv
            if min(tangent_gap(outer, h.face, u, r), z-r, length-z-r) <= _EPS:
                raise CadError(SPEC_INVALID, f"{h.name}: bore reaches a tube bend or end")
            group = previous.setdefault(h.face, [])
            if any(math.dist(position.uv, xy) <= r+other+_EPS for xy, other in group):
                raise CadError(SPEC_INVALID, f"{h.name}: overlapping tube bores")
            group.append((position.uv, r))
            volume -= math.pi*r*r*wall
        # The cutter ends in air. Only the entry wall belongs on the drawing.
        h.callout = h.callout.split("↧", 1)[0].rstrip()+" 仅穿近壁"
    return volume
