"""Independent STEP replay of an orthogonal screw group on flat perforated plates."""
import base64
import hashlib
import math
from itertools import combinations

from ..beam_hook import socket_catalog
from ..ir import AssemblySpec
from ..ir.assembly_resolve import SourceInfo, resolve_assembly
from ..ir.resolve import resolve_part
from .beam_hook import _pilot_volume, _plate
from .bench_export import _roundtrip
from .socket_head import socket_head
from .step_pair import _bounds, _mounted
from .translation import _distance


def export_group(req, result, library):
    spec = next(row["spec"] for row in result["trial_steps"] if row["spec"]["kind"] == "assembly")
    shapes, sources = {}, {}
    for raw in req.parts:
        part = resolve_part(raw)
        if (part.base_type != "extrude" or part.profile.shape not in ("rect", "polygon")
                or part.pockets or part.bosses or part.finishes or part.profile.data.get("corner_radius")):
            raise ValueError("socket STEP replay requires plain rectangular or polygonal plates")
        shapes["part:"+part.name] = _plate(part)
        key = "part:"+part.name
        sources[key] = SourceInfo(key, "part", part.part_no, part.title, part.material, part.mass_kg, part.bbox,
                                  part.references)
    item, socket = socket_catalog(library, req.trial_code)
    key = "lib:"+item.code
    sources[key] = SourceInfo(key, item.category, item.code, item.title, None, item.mass_kg, item.bbox,
                              item.references, model=item.model, standard=item.vendor, properties=item.properties)
    assembly = resolve_assembly(AssemblySpec.model_validate(spec), sources.__getitem__)
    if len(assembly.instances) > 64:
        raise ValueError("export a subassembly with at most 64 solids")
    _, height, head, _ = item.revolve[0]
    start, _, diameter = item.threads[0]
    shapes["lib:"+item.code] = socket_head(diameter, -start, head, height, **socket)
    placed = {i.id: _mounted(shapes[i.source.source], i.transform[:3]) for i in assembly.instances}
    reopened, data = _roundtrip(placed)
    checks, seats = {}, set()
    for site in result["sites"]:
        key, normal, seat = site["id"], site["inward"], site["seat_mm"]
        checks[frozenset((key, site["tap"]))] = _pilot_volume(
            diameter, site["drill_diameter_mm"], -start-site["web_mm"],
            site["drill_depth_mm"], socket["tip_chamfer"])
        seats.add(frozenset((key, site["plate"])))
        box = _bounds(reopened[key])
        for j, v in enumerate(normal):
            expected = sorted((seat[j]-height*v, seat[j]-start*v)) if abs(v)>.5 else (seat[j]-head/2, seat[j]+head/2)
            if math.dist(expected, (box[0][j], box[1][j])) > 1e-5:
                raise ValueError("screw axis, bearing face or tip off station")
    pending = []
    for a, b in combinations(reopened, 2):
        gap, volume = _distance(reopened[a], reopened[b], (0., 0., 0.))
        pair = frozenset((a, b))
        if pair in checks:
            expected = checks.pop(pair)
            if volume <= 0 or not math.isclose(volume, expected, abs_tol=1e-5):
                raise ValueError(f"incorrect pilot overlap at {a}, {b}")
            pending.append(dict(first=a, second=b, overlap_mm3=volume, expected_mm3=expected))
        elif volume:
            raise ValueError(f"unexpected material overlap at {a}, {b}")
        if pair in seats:
            if gap > 1e-5:
                raise ValueError("unseated trial head")
            seats.remove(pair)
    if checks or seats:
        raise ValueError("incomplete screw and plate checks")
    return dict(solid_count=len(reopened), pair_count=math.comb(len(reopened), 2), bom=assembly.bom(),
                unresolved_thread_overlaps=pending, thread_verified=False, production_release=False,
                step_base64=base64.b64encode(data).decode("ascii"), sha256=hashlib.sha256(data).hexdigest())
