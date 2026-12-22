"""Register a through-thread callout against member bores using independent landmarks."""
import hashlib
import itertools
import math
import re

from .purchase_leaders import anchor, trace
from .step_leaf import SourceMismatch, review_leaf_solids
from .thread_symbols import _center, _paths

# Sheet-space screening of quantized polylines, never model tolerances.
_POS = .035
_DIAM = .025
_NOTE = re.compile(r"(?<![\d.])(?P<top>(\d+) *[x×] *M(\d+(?:\.\d+)?) *- *(\dH) *贯穿)"
                   r"\s*[Ø⌀]?\s*(\d+(?:\.\d+)?) *贯穿")


def _rings(paths):
    rings, arcs = [], []
    for pts in paths:
        if not 12 <= len(pts) <= 1024:
            continue
        center = _center(pts)
        if center is None:
            continue
        radii = [math.dist(p, center) for p in pts]
        if max(radii)-min(radii) > .045 or min(radii) < .045:
            continue
        angles = [math.atan2(y-center[1], x-center[0]) for x, y in pts]
        steps = [math.degrees(math.remainder(b-a, math.tau)) for a, b in zip(angles, angles[1:])]
        if not (0 < min(steps) <= max(steps) < 45 or -45 < min(steps) <= max(steps) < 0):
            continue
        sweep = abs(sum(steps))
        row = (center, 2*sum(radii)/len(radii))
        if math.dist(pts[0], pts[-1]) < .02 and abs(sweep-360) < 1:
            rings.append(row)
        elif 245 <= sweep <= 320:
            arcs.append(row)
        if len(rings)+len(arcs) > 2048:
            raise ValueError("too many sheet symbols")
    return rings, arcs


def _project(point, transform):
    order, signs, scale, origin = transform
    return [offset+sign*scale*point[i] for i, sign, offset in zip(order, signs, origin)]


def _matches(sites, rings, transform):
    hits = []
    for point in sites:
        expected = _project(point, transform)
        choices = [i for i, p in enumerate(rings) if math.dist(p, expected) <= _POS]
        if len(choices) != 1 or choices[0] in hits:
            return None
        hits.append(choices[0])
    return hits


def _register(sites, rings, scale):
    if not 3 <= len(sites) <= 128 or not len(sites) <= len(rings) <= 512:
        raise ValueError("insufficient or excessive landmarks")
    solutions = []
    for order, signs in itertools.product(((0, 1), (1, 0)), itertools.product((-1, 1), repeat=2)):
        base = _project(sites[0], (order, signs, scale, (0, 0)))
        for ring in rings:
            origin = [a-b for a, b in zip(ring, base)]
            candidate = (order, signs, scale, origin)
            hits = _matches(sites, rings, candidate)
            if hits:
                errors = [[a-b for a, b in zip(rings[i], _project(p, candidate))]
                          for i, p in zip(hits, sites)]
                refined = [v+sum(col)/len(errors) for v, col in zip(origin, zip(*errors))]
                transform = order, signs, scale, refined
                if _matches(sites, rings, transform) == hits:
                    solutions.append(transform)
    if len(solutions) != 1:
        raise ValueError("missing or ambiguous independent landmark registration")
    return solutions[0]


def _review(members, paths, notes, side, scale, landmark, pilot):
    if (side not in {s+a for s in "+-" for a in "xyz"} or
            not all(math.isfinite(x) and x > 0 for x in (scale, landmark, pilot)) or
            abs(landmark-pilot)*scale <= 2*_DIAM):
        raise ValueError("invalid or indistinguishable landmark and pilot diameters")
    normal = "xyz".index(side[1])
    sites = [(m["body_index"], b, [x for i, x in enumerate(b["mouth_mm"]) if i != normal])
             for m in members for b in m["side_bands"] if b["side"] == side]
    datum = [p for _, b, p in sites if abs(b["diameter_mm"]-landmark) < 1e-5]
    targets = [(idx, b, p) for idx, b, p in sites if abs(b["diameter_mm"]-pilot) < 1e-5]
    rings, arcs = _rings(paths)

    def centers(d):
        return [p for p, width in rings if abs(width-d*scale) <= _DIAM]

    transform = _register(datum, centers(landmark), scale)
    pilots = centers(pilot)
    hits = _matches([p for _, _, p in targets], pilots, transform)
    if not hits or len(hits) > 128:
        raise ValueError("missing or ambiguous pilot circles")
    selected = []
    for note in notes:
        if (note["count"] != len(hits) or abs(note["pilot_mm"]-pilot) > 1e-5
                or not math.isfinite(note["nominal_mm"]) or note["nominal_mm"] <= pilot or "leader" not in note):
            continue
        tip = note["leader"]["tip_mm"]
        near = [p for p, width in rings if abs(math.dist(p, tip)-width/2) <= _POS]
        if len(near) != 1 or near[0] not in [pilots[i] for i in hits]:
            continue
        matches = []
        for i, (idx, band, point) in zip(hits, targets):
            outer = [width for p, width in arcs if math.dist(p, pilots[i]) <= _POS
                     and abs(width-note["nominal_mm"]*scale) <= _DIAM and width > pilot*scale]
            if len(outer) != 1:
                break
            matches.append(dict(body_index=idx, mouth_mm=band["mouth_mm"], sheet_mm=pilots[i],
                                leader_target=near[0] == pilots[i],
                                residual_sheet_mm=math.dist(_project(point, transform), pilots[i])))
        else:
            selected.append((note, matches))
    if len(selected) != 1:
        raise ValueError("missing or ambiguous thread callout, leader or outer arcs")
    note, matched = selected[0]
    return dict(callout=note, sites=matched, landmark_count=len(datum), transform=transform,
                thread_confirmed=False, production_release=False)


def review_member_threads(step, pdf, sha256, definition, part_no, side, scale, landmark, pilot, *,
                          depth_tail=None, expected_pdf_sha256=None):
    import pypdfium2 as pdfium

    with pdf.open("rb") as stream:
        data = stream.read(32*1024**2 + 1)
    if len(data) > 32*1024**2:
        raise ValueError("oversized drawing")
    pdf_digest = hashlib.sha256(data).hexdigest()
    if expected_pdf_sha256 is not None and pdf_digest != expected_pdf_sha256:
        raise SourceMismatch("PDF digest mismatch")
    if not data.startswith(b"%PDF-"):
        raise ValueError("missing PDF header")
    bodies = [] if depth_tail is not None else None
    item, = review_leaf_solids(step, [definition], sha256, members=True, _capture=bodies)["solids"]
    if "unresolved" in item:
        raise ValueError(item["unresolved"])
    if not part_no or item["name"].split()[0] != part_no:
        raise ValueError("part number mismatch")
    with pdfium.PdfDocument(data) as doc:
        if len(doc) != 1:
            raise ValueError("expected one unrotated sheet")
        page = doc[0]
        if page.get_rotation():
            raise ValueError("expected one unrotated sheet")
        text = page.get_textpage()
        content = text.get_text_range()
        if not re.search(r"(?<![\w.-])"+re.escape(part_no)+r"(?![\w.-])", content):
            raise ValueError("drawing number not found")
        annotations = [(dict(count=int(m[2]), nominal_mm=float(m[3]), grade=m[4],
                             pilot_mm=float(m[5]), text=m[0]), anchor(text, m))
                       for m in _NOTE.finditer(content)]
        paths = list(_paths(page))
        trace(paths, annotations)
        report = _review(item["member_candidates"], paths, [a for a, _ in annotations],
                         side, scale, landmark, pilot)
        if depth_tail is not None:
            from .member_depth import review_depth
            report["landmark_depth"] = review_depth(bodies, item["member_candidates"], text, content,
                                                    paths, report["transform"], side, landmark, depth_tail)
    return dict(**report, sha256=sha256, pdf_sha256=pdf_digest,
                definition=definition, part_no=part_no, side=side, landmark_mm=landmark)


def thread_support(solids, origin, inward, depth, inner_diameter, outer_diameter, tail):
    """Inspect model material around a pilot, without inferring usable engagement."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from .step_pair import _common, _require_solid

    if (not solids or len(origin) != 3 or len(inward) != 3
            or not all(math.isfinite(v) for v in (*origin, *inward, depth, tail, inner_diameter, outer_diameter))
            or not math.isclose(math.hypot(*inward), 1., abs_tol=1e-9)
            or not 0 < tail <= depth or not 0 < inner_diameter < outer_diameter):
        raise ValueError("invalid thread support witness")

    def cylinder(diameter, start, length):
        p = [v+start*d for v, d in zip(origin, inward)]
        return BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(*p), gp_Dir(*inward)), diameter/2, length).Shape()

    def check(length):
        outer = cylinder(outer_diameter, depth-length, length)
        inner = cylinder(inner_diameter, depth-length-1, length+2)
        cut = BRepAlgoAPI_Cut(outer, inner)
        if not cut.IsDone():
            raise ValueError("failed to construct thread witness")
        ring = cut.Shape()
        area = math.pi*(outer_diameter**2-inner_diameter**2)/4
        return [_common(_require_solid(body), ring)/area for body in solids]

    # Per-body intersections are not a union when bodies overlap.
    return dict(equivalent_mm_by_body=check(depth), tail_mm_by_body=check(tail),
                thread_confirmed=False, production_release=False)
