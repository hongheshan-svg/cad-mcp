"""Symmetric spanner flats on cylindrical stock with optional stepped bore."""
from __future__ import annotations

import math

from ..errors import CAPABILITY_UNSUPPORTED, SPEC_INVALID, CadError


def _open_end(base, f, length, r, half, start, inner, mouth, shoulder, finishes, ev):
    """45-degree bore transition and entry break on a sleeve milled to the end."""
    c = ev(base.chamfer)
    lip = ev(f.open_end.mouth_chamfer)
    transition = mouth-inner
    if (finishes or not (0 < inner < mouth and 0 < transition < shoulder
                         and 0 < lip < length-shoulder and mouth+lip < half
                         and 0 <= c < min(start, length-start, r-half))):
        raise CadError(SPEC_INVALID, "check open flats, bore transition and chamfer lands")
    # Correct the two approximate OD chamfers already subtracted by resolve_part.
    removed = -2*math.pi*c**3/3
    for radius, height in ((inner, transition), (mouth, lip)):
        removed += math.pi*height**2*(radius+height/3)

    def caps(radius):
        return 2*(radius**2*math.acos(half/radius)-half*math.sqrt(radius**2-half**2))

    removed += (length-start-c)*caps(r)
    # Integral of both circular caps as the blank radius shrinks across C.
    def primitive(radius):
        y = math.sqrt(radius**2-half**2)
        return 2/3*(radius**3*math.acos(half/radius)-2*half*radius*y
                    + half**3*math.acosh(radius/half))

    removed += primitive(r)-primitive(r-c)
    profile = [(shoulder-transition, inner), (shoulder, mouth),
               (length-lip, mouth), (length, mouth+lip)]
    return dict(kind="opposed_flats", name="SpannerFlats", step=0, z0=start, z1=length,
                length=length-start, across=2*half, d=2*r, bore_profile=profile), removed


def _end_flats(base, f, steps, bores, finishes, ev):
    """阶梯轴末段的削平面一直铣到端面（削边定位销）：只支持末段、无内孔、无边圆角。
    平面位于 x = ±across/2（normal="x"），主视图上外形仍是整径、平面朝向读者，直径尺寸标在实际外形上。"""
    total, (last, diameter) = sum(n for n, _ in steps), steps[-1]
    start, span, half = ev(f.offset), ev(f.length), ev(f.across) / 2
    r = diameter / 2
    if not (total - last - 1e-9 <= start < total and abs(start + span - total) <= 1e-9 and 0 < half < r):
        raise CadError(SPEC_INVALID, "end flats must lie on the last step and reach its end face")
    if bores or finishes:
        raise CadError(CAPABILITY_UNSUPPORTED, "end flats on a stepped shaft support no bore or rim fillet")
    feature = dict(kind="opposed_flats", name="SpannerFlats", step=len(steps) - 1, z0=start, z1=total,
                   length=span, across=2*half, d=diameter, normal="x")
    if f.side is None:
        return feature, 2 * span * (r*r*math.acos(half/r) - half*math.sqrt(r*r-half*half))
    # 菱形截面：刃带端点 (±b/2, ±y0) 到侧尖 (±B/2, 0) 为直线。单侧切除面积
    # ∫(√(r²−y²) − x(y))dy（y = −y0…y0）= r²·asin(y0/r) − y0·B/2；B = b 时退化为弓形。
    wing, y0 = ev(f.side) / 2, math.sqrt(r*r - half*half)
    if not half < wing < r:
        raise CadError(SPEC_INVALID, "diamond side width must lie between the land width and the diameter")
    feature.update(side=2*wing, angle=round(math.degrees(math.atan2(wing - half, y0)), 2))
    return feature, 2 * span * (r*r*math.asin(y0/r) - y0*wing)


def resolve_flats(base, steps, bores, finishes, ev):
    f = base.opposed_flats
    plain = not (base.end_tapers or base.center_holes or base.flange_holes or base.cross_holes
                 or base.end_holes or ev(base.shoulder_fillet))
    if len(steps) > 1 and plain and f.open_end is None:
        return _end_flats(base, f, steps, bores, finishes, ev)
    if f.side is not None:
        raise CadError(CAPABILITY_UNSUPPORTED, "diamond section is only supported on the end step of a stepped shaft")
    if (len(steps) != 1 or base.end_tapers or base.center_holes or base.flange_holes or base.cross_holes
            or base.end_holes or ev(base.shoulder_fillet) or any(b["kw"] or b["spl"] for b in bores)):
        raise CadError(CAPABILITY_UNSUPPORTED, "opposed flats require a single plain cylinder")
    length, diameter = steps[0]
    start, span, across = ev(f.offset), ev(f.length), ev(f.across)
    end = start + span
    r, half = diameter/2, across/2
    valid_end = abs(end-length) <= 1e-9 if f.open_end else end < length
    if not (0 < start < end and valid_end and 0 < half < r and all(map(math.isfinite, (length, diameter)))):
        raise CadError(SPEC_INVALID, "opposed flats must lie strictly inside the shaft length and diameter")
    pilot = [b for b in bores if b["through"]]
    counter = [b for b in bores if not b["through"]]
    if bores and (len(pilot) != 1 or len(counter) > 1 or (counter and counter[0]["side"] != "end")):
        raise CadError(CAPABILITY_UNSUPPORTED, "flats support a through bore and optional end counterbore")
    inner = pilot[0]["d"]/2 if pilot else 0
    mouth = counter[0]["d"]/2 if counter else inner
    shoulder = counter[0]["z0"] if counter else length
    if not (0 <= inner <= mouth < half) or (counter and inner == mouth):
        raise CadError(SPEC_INVALID, "check counterbore diameter and remaining wall under flats")
    if f.open_end:
        return _open_end(base, f, length, r, half, start, inner, mouth, shoulder, finishes, ev)
    # Area of each removed circular segment, times both sides and the axial cut.
    removed = 2 * span * (r*r*math.acos(half/r) - half*math.sqrt(r*r-half*half))
    # Keys for supported convex circular edges. Sign denotes material side.
    rims = {(r, length): -1}
    if pilot:
        rims[mouth, length] = 1
    if counter:
        rims[inner, shoulder] = 1
    sizes = {}
    for finish in finishes:
        for x, y, z in finish["edge_points"]:
            key = (math.hypot(x, y), z)
            if finish["type"] != "fillet" or key not in rims or key in sizes:
                raise CadError(CAPABILITY_UNSUPPORTED, "expected distinct end or bore shoulder rim fillets")
            size = sizes[key] = finish["size"]
            # Rotate the square minus a quarter disk, including its first moment.
            removed += 2*math.pi*size**2 * (key[0]*(1-math.pi/4) + rims[key]*size*(5/6-math.pi/4))
    outer = sizes.get((r, length), 0)
    lip = sizes.get((mouth, length), 0)
    root = sizes.get((inner, shoulder), 0) if counter else 0
    if (outer >= length-end or outer+lip >= r-mouth or root >= shoulder or
            (counter and (root >= mouth-inner or lip >= length-shoulder))):
        raise CadError(SPEC_INVALID, "rim fillet consumes a land or reaches the flats")
    return dict(kind="opposed_flats", name="SpannerFlats", step=0, z0=start, z1=end,
                length=span, across=across, d=diameter), removed
