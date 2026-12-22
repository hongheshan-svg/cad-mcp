"""Drawing-space witness points for the X-axis turned review. Units are mm."""
from .turned_sheet import _scale, chamfered_spacer, flanged_locator


def section_layout(rows, section_x, axial, evidence, comparisons=()):
    outer = [r for r in rows if r[0] == "外圆"]
    first, last = outer[0][3], outer[-1][4]
    length = last-first
    diameter = max(max(r[5:]) for r in outer)
    spacer = chamfered_spacer(rows)
    locator = flanged_locator(rows)
    # A short ring has no shoulder dimensions below the section. At 76 mm
    # the view fits y=178..254, overall dimension y=270, parent y=66..142.
    k = _scale(length, diameter, 146, 76 if spacer else 72)
    if not k or min(length, diameter)*k < (6 if locator else 12) or not first < section_x < last:
        raise ValueError("review_view_scale")
    cx, cy, top = 125., 216., 104.
    def sx(x):
        return cx+(x-(first+last)/2)*k

    edges = [(a, b) for loop in axial for a, b in zip(loop, loop[1:]+loop[:1])]
    def picks(r, lo, hi):
        # An actual pair of opposed straight section edges, clear of tangent arcs.
        candidates = []
        for sign in (-1, 1):
            matches = [(max(lo, min(x, u)), min(hi, max(x, u))) for (x, y), (u, v) in edges
                       if abs(y-sign*r) < 1e-7 and abs(v-sign*r) < 1e-7]
            candidates.append(matches)
        spans = [(max(a, c), min(b, d)) for a, b in candidates[0] for c, d in candidates[1]]
        if not spans:
            raise ValueError("missing_section_witness")
        a, b = max(spans, key=lambda span: span[1]-span[0])
        if (b-a)*k < 2:
            raise ValueError("short_section_witness")
        return [[sx((a+b)/2), cy+sign*r*k] for sign in (-1, 1)]

    targets = [dict(ref="overall_x", axis="x", orient="h", value=length,
                    pos=[cx, cy+diameter*k/2+16], part_extent=True, shaft_end_rims=True)]
    flats = sorted(r for r in rows if r[0].startswith("F"))
    if len(flats) == 2:
        _, _, _, lo, hi, z, end = flats[0]
        if z == end and z < 0 and tuple(flats[1][3:]) == (lo, hi, -z, -z):
            targets.append(dict(ref="turned_flats", axis="z", orient="v", value=-2*z,
                                pts=picks(-z, lo, hi), pos=[sx(last)+16, cy]))
    bands = [r for r in rows if r[0].startswith("B") and r[1:3] == ("X", 0) and r[5] == r[6]]
    tolerances = {(t.bore, t.diameter_mm): t.plus_minus_mm for t in evidence.bore_tolerances} if evidence else {}
    if len(bands) > 2 or any(not any((r[0], r[5]) == key for r in bands) for key in tolerances):
        raise ValueError("unsupported_bore_layout")
    for i, (bore, _, _, lo, hi, d, _) in enumerate(sorted(bands, key=lambda row: row[3])):
        position = sx(first)-17 if not i else sx(last)+34
        target = dict(ref=f"turned_{bore}_{i+1}", axis="z", orient="v", value=d,
                      pts=picks(d/2, lo, hi), pos=[position, cy], prefix="<MOD-DIAM>")
        if (bore, d) in tolerances:
            target["plus_minus_mm"] = tolerances[bore, d]
        targets.append(target)
    if spacer:
        targets.append(dict(ref="turned_spacer_od", axis="z", orient="v", value=diameter,
                            pts=picks(diameter/2, outer[1][3], outer[1][4]),
                            pos=[sx(last)+17, cy], prefix="<MOD-DIAM>"))
    if locator:
        high = locator["flange_side"] == "high_x"
        flange, neck = (outer[3], outer[1]) if high else (outer[1], outer[3])
        for ref, row, column in (("flange", flange, sx(first)-35), ("neck", neck, sx(last)+17)):
            targets.append(dict(ref="locator_"+ref, axis="z", orient="v", value=row[5],
                                pts=picks(row[5]/2, row[3], row[4]), pos=[column, cy], prefix="<MOD-DIAM>"))

        def end_pick(x):
            spans = [(y, v) for (u, y), (w, v) in edges
                     if abs(u-x) < 1e-7 and abs(w-x) < 1e-7 and max(y, v) < 0 and abs(y-v)*k >= 2]
            if len(spans) != 1:
                raise ValueError("missing_locator_shoulder")
            return [sx(x), cy+sum(spans[0])*k/2]

        # The native B-B caption sits 16 mm above the section. Keep the
        # overall dimension line below it even when its text is moved out.
        targets[0]["pos"][1] = cy+diameter*k/2+8
        if length*k < 15:
            targets[0]["pos"][0] = sx(last)+14
        targets.append(dict(ref="locator_thickness", axis="x", orient="h", value=locator["flange_length_mm"],
                            pts=[end_pick(last if high else first), end_pick(locator["shoulder_x_mm"])],
                            pos=[sx(first)-14, cy-diameter*k/2-12]))
    matching = {r["feature"] for r in comparisons if r["status"] == "nominal_match"}
    if matching.intersection({"flat_length", "flat_from_low", "flat_from_high"}):
        _, _, _, left, right, z, _ = flats[0]

        def shoulder(x):
            # The bore shoulder can share X with a milled shoulder. Stay outside the flat.
            spans = [(max(-diameter/2, min(y, v)), min(z, max(y, v))) for (u, y), (w, v) in edges
                     if abs(u-x) < 1e-7 and abs(w-x) < 1e-7]
            if x in (first, last):
                spans = [(min(y, v), max(y, v)) for (u, y), (w, v) in edges
                         if abs(u-x) < 1e-7 and abs(w-x) < 1e-7 and max(y, v) <= 0]
            usable = [(a, b) for a, b in spans if (b-a)*k >= 2]
            if len(usable) != 1:
                raise ValueError("ambiguous_flat_shoulder")
            a, b = usable[0]
            return [sx(x), cy+(a+b)*k/2]

        candidates = [("flat_length", left, right), ("flat_from_low", first, left),
                      ("flat_from_high", right, last)]
        # Keep the overall dimension independent of the two flat dimensions.
        for key, a, b in candidates:
            if key not in matching:
                continue
            if key == "flat_from_high" and {"flat_length", "flat_from_low"} <= matching:
                continue
            if (b-a)*k < 8:
                raise ValueError("flat_dimension_space")
            targets.append(dict(ref="turned_"+key, axis="x", orient="h", value=round(b-a, 6),
                                pts=[shoulder(a), shoulder(b)],
                                pos=[sx((a+b)/2), cy-diameter*k/2-16]))
    return dict(scale=k, top=[cx, top], front=[cx, cy], right=[319., top],
                longitudinal=[[sx(first)-8, top], [sx(last)+8, top]],
                transverse=[[sx(section_x), top+diameter*k/2+8], [sx(section_x), top-diameter*k/2-8]],
                dimensions=targets)
