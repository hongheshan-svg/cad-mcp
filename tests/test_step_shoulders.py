import hashlib

import pytest

from cadmcp.learn.step_shoulders import measure_step_shoulders, review_step_shoulders


def sample(*, blind=False, junction=None, split=False, external=False, shifted=False, plate=False, bore=False, sleeve=False, side=False, offset_x=15,
           opposed=False, rounded=False, free_sheet=None, chamfer=False, disk=False, cross=False, tip=False, stepped_tip=False, raised=False, ledge=False, arm=False,
           sheets=(), slope=None):
    # Minimal face neighbourhood. Two half cylinders per bore flank a shared plane.
    rows = []

    def add(value):
        key = f"#{len(rows)+1}"
        rows.append(f"{key}={value};")
        return key

    unit = add("(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.))")
    context = add(f"(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNIT_ASSIGNED_CONTEXT(({unit})))")
    axis = add("DIRECTION('',(0.,0.,1.))")
    x = add("DIRECTION('',(1.,0.,0.))")

    def place(z):
        p = add(f"CARTESIAN_POINT('',(0.,0.,{z}))")
        return add(f"AXIS2_PLACEMENT_3D('',{p},{axis},{x})")

    def vertex(r, z):
        point = add(f"CARTESIAN_POINT('',({r},0.,{z}))")
        return add(f"VERTEX_POINT('',{point})")

    def edge(a, b, curve):
        return add(f"EDGE_CURVE('',{a},{b},{curve},.T.)")

    def bound(edges, reverse=()):
        oriented = [add(f"ORIENTED_EDGE('',*,*,{e},{'.F.' if e in reverse else '.T.'})") for e in edges]
        loop = add(f"EDGE_LOOP('',({','.join(oriented)}))")
        return add(f"FACE_BOUND('',{loop},.T.)")

    center = place(0)
    plane = add(f"PLANE('',{place(1) if shifted else center})")
    faces, bounds, openings = [], [], {}
    for r, height in [(5, -5.7), (2.75, 4.3)]:
        surface = add(f"CYLINDRICAL_SURFACE('',{center},{r})")
        arc = add(f"CIRCLE('',{center},{r})")
        v, w = vertex(r, 0), vertex(-r, 0)
        rims = [edge(v, w, arc), edge(w, v, arc)]
        bounds.append(bound(rims))
        end_arc = add(f"CIRCLE('',{place(height)},{r})")
        a, b = vertex(r, height), vertex(-r, height)
        line = add(f"LINE('',{v},{axis})")
        seams = [edge(v, a, line), edge(w, b, line)]
        for index in range(2):
            far = [edge(b, a, end_arc) if blind and index else edge(a, b, end_arc)]
            if slope is not None and r == 2.75:
                sign = 1 if index == 0 or slope == "same_half" else -1
                poles = []
                for u, v0 in [(r, 0.), (r, sign*11/3), (-r, sign*11/3), (-r, 0.)]:
                    z = height + v0*.75
                    if slope == "off_plane" and v0:
                        z += .1
                    poles.append(add(f"CARTESIAN_POINT('',({u},{v0},{z}))"))
                curve = add(f"B_SPLINE_CURVE_WITH_KNOTS('',3,({','.join(poles)}),.UNSPECIFIED.,.F.,.F.,"
                            "(4,4),(0.,1.),.UNSPECIFIED.)")
                far = [edge(a, b, curve)]
            openings.setdefault(height, []).extend(far)
            if split and r == 5 and index == 1:
                other = add(f"CIRCLE('',{place(-4.2)},{r})")
                high_a, high_b = vertex(r, -4.2), vertex(-r, -4.2)
                far = [edge(a, high_a, line), edge(high_a, high_b, other), edge(high_b, b, line)]
            loop = bound([rims[index], *seams, *far])
            sense = ".T." if external else ".F."
            faces.append(add(f"ADVANCED_FACE('',({loop}),{surface},{sense})"))
    normal_sense = ".F." if blind else ".T."
    faces.append(add(f"ADVANCED_FACE('',({','.join(bounds)}),{plane},{normal_sense})"))
    y = add("DIRECTION('',(0.,1.,0.))") if side else None

    def cylinder(offset, radius, start, end, target):
        rings, vertices = {}, []
        for height in (start, end):
            def point_at(u):
                coords = f"{u},{height},0." if side else f"{u},0.,{height}"
                if arm:
                    coords = f"{height},{u},-1.7"
                return add(f"CARTESIAN_POINT('',({coords}))")

            normal, ref = (x, y) if arm else (y if side else axis, x)
            frame = add(f"AXIS2_PLACEMENT_3D('',{point_at(offset)},{normal},{ref})")
            circle = add(f"CIRCLE('',{frame},{radius})")
            a, b = [add(f"VERTEX_POINT('',{point_at(offset+sign*radius)})") for sign in (1, -1)]
            rings[height] = [edge(a, b, circle), edge(b, a, circle)]
            vertices.append((a, b))
        wall = add(f"CYLINDRICAL_SURFACE('',{frame},{radius})")
        lines = [edge(a, b, line) for a, b in zip(*vertices)]
        for i in (0, 1):
            loop = bound([rings[start][i], *lines, rings[end][i]])
            target.append(add(f"ADVANCED_FACE('',({loop}),{wall},.F.)"))
        return rings

    if slope is not None:
        normal = add("DIRECTION('',(0.,-0.6,0.8))")
        origin = add("CARTESIAN_POINT('',(0.,0.,4.3))")
        pose = add(f"AXIS2_PLACEMENT_3D('',{origin},{normal},{x})")
        exit_plane = add(f"PLANE('',{pose})")
        outer = bound([edge(a, b, line) for _ in range(4)])
        sense = ".F." if slope == "flipped" else ".T."
        faces.append(add(f"ADVANCED_FACE('',({outer},{bound(openings[4.3])}),{exit_plane},{sense})"))
    if opposed:
        rings = cylinder(0, 4, 4.3, 6.3, faces)
        floor = add(f"PLANE('',{place(4.3)})")
        faces.append(add(f"ADVANCED_FACE('',({bound(rings[4.3])},{bound(openings.pop(4.3))}),{floor},.F.)"))
        openings[6.3] = rings[6.3]
    extra = cylinder(15, 1.6, -5.7, 4.3, faces) if bore else {}
    if arm:
        lateral = cylinder(17, 1.6, -6, 6, faces)
    elif cross:
        near = cylinder(offset_x, 3, -13, -9, faces)
        far = cylinder(offset_x, 1.6, -9, 21, faces)
        point = add(f"CARTESIAN_POINT('',({offset_x},-9.,0.))")
        frame = add(f"AXIS2_PLACEMENT_3D('',{point},{y},{x})")
        shoulder = add(f"PLANE('',{frame})")
        faces.append(add(f"ADVANCED_FACE('',({bound(near[-9])},{bound(far[-9])}),{shoulder},.F.)"))
        lateral = {-13: near[-13], 21: far[21]}
    else:
        lateral = cylinder(offset_x, 1.6, -13, 21, faces) if side else {}
    if side and sleeve:
        tube = []
        if arm:
            cylinder(17, 2, -6, 6, tube)
        else:
            cylinder(offset_x, 2, -13, 21, tube)
        add(f"OPEN_SHELL('',({','.join(tube)}))")
    elif sleeve:
        skins = []
        rims = cylinder(15, 2, 0, 4.3, skins)
        origin = add("CARTESIAN_POINT('',(15,0.,0.))")
        placement = add(f"AXIS2_PLACEMENT_3D('',{origin},{axis},{x})")
        inner = add(f"CIRCLE('',{placement},1.6)")
        a, b = vertex(16.6, 0), vertex(13.4, 0)
        annulus = bound([edge(a, b, inner), edge(b, a, inner)])
        skins.append(add(f"ADVANCED_FACE('',({bound(rims[0])},{annulus}),{plane},.T.)"))
        add(f"OPEN_SHELL('',({','.join(skins)}))")
    if free_sheet is not None:
        skins = []
        cylinder(free_sheet, 2, -5.7, 4.3, skins)
        add(f"OPEN_SHELL('',({','.join(skins)}))")
    if chamfer or raised or ledge or arm:
        import math
        verts, lines = {}, {}
        def polygon(points, normal, arcs=None):
            ids, rev = [], []
            for a, b in zip(points, points[1:]+points[:1]):
                if a not in verts:
                    pt = add(f"CARTESIAN_POINT('',{a})")
                    verts[a] = (pt, add(f"VERTEX_POINT('',{pt})"))
            for a, b in zip(points, points[1:]+points[:1]):
                if (b, a) in lines:
                    rev.append(lines[b, a])
                    ids.append(lines[b, a])
                else:
                    lines[a, b] = edge(verts[a][1], verts[b][1], line)
                    ids.append(lines[a, b])
            direction = add(f"DIRECTION('',{normal})")
            frame = add(f"AXIS2_PLACEMENT_3D('',{verts[points[0]][0]},{direction},{x})")
            surface = add(f"PLANE('',{frame})")
            extra_loop = ","+bound(arcs) if arcs else ""
            faces.append(add(f"ADVANCED_FACE('',({bound(ids, rev)}{extra_loop}),{surface},.T.)"))

    if arm:
        z0, z1 = -5.7, 4.3
        top = [(-20, 8), (-20, -13), (35, -13), (35, 8)]
        bottom = top+[(5, 8), (5, 26), (-5, 26), (-5, 8)]
        polygon([(*p, z0) for p in bottom[::-1]], (0, 0, -1), openings[z0])
        polygon([(*p, z1) for p in top], (0, 0, 1), openings[z1])
        for i, n in enumerate([(-1, 0, 0), (0, -1, 0), (1, 0, 0)]):
            a, b = top[i:i+2]
            polygon([(*a, z0), (*b, z0), (*b, z1), (*a, z1)], n)
        section = [(-5, z0), (5, z0), (6, -4.7), (6, 1.3), (5, 2.3), (-5, 2.3), (-6, 1.3), (-6, -4.7)]
        near, far = [[(u, v, h) for u, h in section] for v in (8, 26)]
        polygon(far[::-1], (0, 1, 0))
        polygon([(*top[-1], z0), *near[1:], near[0], (*top[0], z0), (*top[0], z1), (*top[-1], z1)], (0, 1, 0))
        q = math.sqrt(.5)
        normals = [(q, 0, -q), (1, 0, 0), (q, 0, q), (0, 0, 1), (-q, 0, q), (-1, 0, 0), (-q, 0, -q)]
        for i, n in enumerate(normals, 1):
            j = (i+1) % 8
            polygon([near[i], far[i], far[j], near[j]], n, lateral.get(n[0]*6))
    if ledge:
        section = [(-13, -5.7), (21, -5.7), (21, 2.3), (8, 2.3), (8, 4.3), (-13, 4.3)]
        left, right = [[(u, v, z) for v, z in section] for u in (-20, 35)]
        polygon(left[::-1], (-1, 0, 0))
        polygon(right, (1, 0, 0))
        normals = [(0, 0, -1), (0, 1, 0), (0, 0, 1), (0, 1, 0), (0, 0, 1), (0, -1, 0)]
        holes = [openings[-5.7], lateral[21], None, None, openings[4.3], lateral[-13]]
        for i, normal in enumerate(normals):
            j = (i+1) % len(left)
            polygon([left[i], left[j], right[j], right[i]], normal, holes[i])
    if raised:
        outline = [(-6, 10), (-20, 10), (-20, -13), (35, -13), (35, 10), (6, 10)]
        z0, z1 = -5.7, 4.3
        lower = [(*p, z0) for p in outline]+[(6, 29, z0), (-6, 29, z0)]
        ledge = [(*p, z1) for p in outline]+[(6, 16, z1), (-6, 16, z1)]
        polygon(lower[::-1], (0, 0, -1), openings[z0])
        polygon(ledge, (0, 0, 1), openings[z1])
        for i, normal in enumerate([(0, 1, 0), (-1, 0, 0), (0, -1, 0), (1, 0, 0), (0, 1, 0)]):
            polygon([lower[i], lower[i+1], ledge[i+1], ledge[i]], normal)
        section = [(29, z0), (30, -4.7), (30, 9.3), (29, 10.3), (17, 10.3), (16, 9.3), (16, z1)]
        left, right = [[(x, y, z) for y, z in section] for x in (-6, 6)]
        polygon([lower[5], *right, ledge[5]], (1, 0, 0))
        polygon([ledge[0], *left[::-1], lower[0]], (-1, 0, 0))
        q = math.sqrt(.5)
        for i, normal in enumerate([(0, q, -q), (0, 1, 0), (0, q, q), (0, 0, 1), (0, -q, q), (0, -1, 0)]):
            polygon([right[i], left[i], left[i+1], right[i+1]], normal)
    if chamfer:
        profile = [(-20, -5.7), (35, -5.7), (35, 3.3), (34, 4.3), (-20, 4.3)]
        front, back = [[(u, y, v) for u, v in profile] for y in (-13, 21)]
        polygon(front, (0, -1, 0))
        polygon(back[::-1], (0, 1, 0))
        h = math.sqrt(.5)
        for i, normal in enumerate([(0, 0, -1), (1, 0, 0), (h, 0, h), (0, 0, 1), (-1, 0, 0)]):
            j = (i+1) % len(front)
            polygon([front[j], front[i], back[i], back[j]], normal,
                    openings.get(front[i][2]) if i in (0, 3) else None)
    if stepped_tip:
        tip = True
        outer = cylinder(0, 7, -8., -5.7, faces)
        step = add(f"PLANE('',{place(-5.7)})")
        inner = openings.pop(-5.7)
        faces.append(add(f"ADVANCED_FACE('',({bound(outer[-5.7])},{bound(inner)}),{step},.F.)"))
        openings[-8.] = outer[-8.]
    if tip:
        angle = add("(NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.))")
        context = add(f"(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNIT_ASSIGNED_CONTEXT(({unit},{angle})))")
        down = add("DIRECTION('',(0.,0.,-1.))")
        point = add("CARTESIAN_POINT('',(0.,0.,4.3))")
        pose = add(f"AXIS2_PLACEMENT_3D('',{point},{down},{x})")
        surface = add(f"CONICAL_SURFACE('',{pose},2.75,0.7853981633974483)")
        apex = vertex(0., 7.05)
        seams = [edge(v, apex, line) for v in (a, b)]
        for arc in openings.pop(4.3):
            loop = bound([arc, *seams])
            faces.append(add(f"ADVANCED_FACE('',({loop}),{surface},.F.)"))
        openings[9.3] = []
    if plate:
        ends = []
        y = add("DIRECTION('',(0.,1.,0.))")
        for height, arcs in openings.items():
            vertices, points = [], []
            outline = [(-20, -13), (35, -13), (35, 21), (-20, 21)]
            if rounded:
                outline[2:3] = [(35, 16), (30, 21)]
                origin = add(f"CARTESIAN_POINT('',(30,16,{height}))")
                placement = add(f"AXIS2_PLACEMENT_3D('',{origin},{axis},{x})")
                curve = add(f"CIRCLE('',{placement},5)")
            n = len(outline)
            for u, v in outline:
                point = add(f"CARTESIAN_POINT('',({u},{v},{height}))")
                points.append(point)
                vertices.append(add(f"VERTEX_POINT('',{point})"))
            rim = [edge(vertices[i], vertices[(i+1)%n], curve if rounded and i == 2 else line)
                   for i in range(n)]
            ends.append((vertices, rim))
            cap = add(f"PLANE('',{place(height)})")
            additional = "," + bound(extra[height]) if extra else ""
            sense = ".F." if (cross or tip) and height < 0 else ".T."
            opening = "," + bound(arcs) if arcs else ""
            faces.append(add(f"ADVANCED_FACE('',({bound(rim)}{opening}{additional}),{cap},{sense})"))
        (lower, bottom), (upper, top) = ends
        vertical = [edge(a, b, line) for a, b in zip(lower, upper)]
        for i in range(n):
            normal = x if (i - int(rounded and i > 2)) % 2 else y
            frame = add(f"AXIS2_PLACEMENT_3D('',{points[i]},{normal},{axis})")
            side_plane = add(f"PLANE('',{frame})")
            loop = bound([bottom[i], vertical[(i+1)%n], top[i], vertical[i]], [top[i], vertical[i]])
            if rounded and i == 2:
                wall = add(f"CYLINDRICAL_SURFACE('',{placement},5)")
                faces.append(add(f"ADVANCED_FACE('',({loop}),{wall},.T.)"))
                continue
            extra_loop = "," + bound(lateral[-13 if i == 0 else 21]) if lateral and i in (0, 2) else ""
            sense = ".F." if cross and i == 0 else ".T."
            faces.append(add(f"ADVANCED_FACE('',({loop}{extra_loop}),{side_plane},{sense})"))
    if disk:
        angle = add("(NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.))")
        context = add(f"(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNIT_ASSIGNED_CONTEXT(({unit},{angle})))")
        rims = []
        for height, radius in [(-5.7, 10), (3.3, 10), (4.3, 9)]:
            curve = add(f"CIRCLE('',{place(height)},{radius})")
            a, b = vertex(radius, height), vertex(-radius, height)
            arcs = [edge(a, b, curve), edge(b, a, curve)]
            rims.append(([a, b], arcs))
            if height in openings:
                end = add(f"PLANE('',{place(height)})")
                faces.append(add(f"ADVANCED_FACE('',({bound(arcs)},{bound(openings[height])}),{end},.T.)"))
        down = add("DIRECTION('',(0.,0.,-1.))")
        point = add("CARTESIAN_POINT('',(0.,0.,4.3))")
        pose = add(f"AXIS2_PLACEMENT_3D('',{point},{down},{x})")
        surfaces = [add(f"CYLINDRICAL_SURFACE('',{center},10)"),
                    add(f"CONICAL_SURFACE('',{pose},9,0.7853981633974483)")]
        for i, surface in enumerate(surfaces):
            a, b = rims[i], rims[i+1]
            seams = [edge(v, w, line) for v, w in zip(a[0], b[0])]
            for j in range(2):
                loop = bound([a[1][j], seams[1-j], b[1][j], seams[j]], [b[1][j], seams[j]])
                faces.append(add(f"ADVANCED_FACE('',({loop}),{surface},.T.)"))
    if junction:
        origin = add("CARTESIAN_POINT('',(0.,0.,0.))")
        lateral = add(f"AXIS2_PLACEMENT_3D('',{origin},{x},{axis})")
        left = add(f"CYLINDRICAL_SURFACE('',{center},3)")
        right = add(f"CYLINDRICAL_SURFACE('',{center if junction == 'parallel' else lateral},3)")
        u = vertex(3, 3)
        v = vertex(-3, 3 if junction != "off_wall" else 5)
        normal = add("DIRECTION('',(0.707106781,0.,-0.707106781))")
        major = add("DIRECTION('',(0.707106781,0.,0.707106781))")
        frame = add(f"AXIS2_PLACEMENT_3D('',{origin},{normal},{major})")
        curve = add(f"ELLIPSE('',{frame},4.242640687,3)")
        shared = edge(u, u if junction == "collapsed" else v, curve)
        other = edge(v, u, curve) if junction == "separate" else shared
        sense = ".T." if junction == "outer" else ".F."
        left_bounds = [bound([shared])]
        if junction.startswith("rim"):
            seat = place(9)
            land = add(f"PLANE('',{seat})")
            arc = add(f"CIRCLE('',{seat},3)")
            a, b = vertex(3, 9), vertex(-3, 9)
            pair = [edge(a, b, arc), edge(b, a, arc) if junction != "rim_repeat" else edge(a, b, arc)]
            orientation = ".F." if junction == "rim_reverse" else ".T."
            faces.append(add(f"ADVANCED_FACE('',({bound(pair)}),{land},{orientation})"))
            left_bounds.append(bound(pair[:1]))
            opposite = right if junction == "rim_wrong_wall" else left
            faces.append(add(f"ADVANCED_FACE('',({bound(pair[1:])}),{opposite},.F.)"))
        faces.append(add(f"ADVANCED_FACE('',({','.join(left_bounds)}),{left},.F.)"))
        faces.append(add(f"ADVANCED_FACE('',({bound([other], [other])}),{right},{sense})"))
        if junction == "extra":
            faces.append(add(f"ADVANCED_FACE('',({bound([shared])}),{plane},.T.)"))
    shell = add(f"CLOSED_SHELL('',({','.join(faces)}))")
    solid = add(f"MANIFOLD_SOLID_BREP('ignore #999;',{shell})")
    if sheets:
        skins = []
        for span, offset, bore in sheets:
            sides = []
            ends = cylinder(offset, 3, 0., span, sides)
            point = add(f"CARTESIAN_POINT('',({offset},0.,{span}))")
            frame = add(f"AXIS2_PLACEMENT_3D('',{point},{axis},{x})")
            arc = add(f"CIRCLE('',{frame},{bore})")
            a, b = vertex(offset+bore, span), vertex(offset-bore, span)
            inside = bound([edge(a, b, arc), edge(b, a, arc)])
            floor = add(f"PLANE('',{frame})")
            sides.append(add(f"ADVANCED_FACE('',({bound(ends[span])},{inside}),{floor},.T.)"))
            skins.append(add(f"OPEN_SHELL('',({','.join(sides)}))"))
        model = add(f"SHELL_BASED_SURFACE_MODEL('',({','.join(skins)}))")
        frame = place(0.)
        parent = add(f"SHAPE_REPRESENTATION('',({frame}),{context})")
        base = add(f"ADVANCED_BREP_SHAPE_REPRESENTATION('',({frame},{solid}),{context})")
        sheet = add(f"MANIFOLD_SURFACE_SHAPE_REPRESENTATION('',({frame},{model}),{context})")
        for rep in (base, sheet):
            add(f"SHAPE_REPRESENTATION_RELATIONSHIP('','',{parent},{rep})")
    else:
        add(f"ADVANCED_BREP_SHAPE_REPRESENTATION('',({solid}),{context})")
    return ("ISO-10303-21;HEADER;ENDSEC;DATA;" + "".join(rows) + "ENDSEC;END-ISO-10303-21;").encode()


def test_rim_to_trim_projection_uses_oriented_plane_not_cylinder_origin():
    hit, = measure_step_shoulders(sample(junction="rim"))["cross_drill_edges"]
    rim, = hit["rim_depths"]
    assert rim["rim_center_mm"] == (0, 0, 9)
    assert rim["inward"] == (0, 0, -1)
    assert rim["endpoint_depths_mm"] == [6, 6]
    assert rim["uninterrupted_wall_upper_bound_mm"] == 6


@pytest.mark.parametrize("case", ["rim_reverse", "rim_repeat", "rim_wrong_wall"])
def test_invalid_rim_keeps_intersection_only(case):
    hit, = measure_step_shoulders(sample(junction=case))["cross_drill_edges"]
    assert hit["rim_depths"] == []


def test_cross_drill_trim_evidence():
    report = measure_step_shoulders(sample(junction="shared"))
    edge, = report["cross_drill_edges"]
    assert edge["axis_distance_mm"] == 0
    assert edge["endpoints_mm"] == [(3, 0, 3), (-3, 0, 3)]
    assert [wall["radius_mm"] for wall in edge["walls"]] == [3, 3]
    assert not report["production_release"]


@pytest.mark.parametrize("case", ["parallel", "outer", "separate", "collapsed", "off_wall", "extra"])
def test_cross_drill_rejects_unconfirmed_trims(case):
    assert measure_step_shoulders(sample(junction=case))["cross_drill_edges"] == []


@pytest.mark.parametrize("split", [False, True])
def test_step_shoulder_levels(tmp_path, split):
    data = sample(split=split)
    path = tmp_path / "plate.step"
    path.write_bytes(data)
    report = review_step_shoulders(path)
    assert report["sha256"] == hashlib.sha256(data).hexdigest()
    assert not report["production_release"]
    candidate, = report["candidates"]
    assert candidate["observed_depths_mm"] == ([4.2, 5.7] if split else [5.7])
    assert candidate["observed_webs_mm"] == [4.3]
    junction = candidate["bore_junction"]
    assert junction["transition"] == "sharp_as_modelled" and not junction["tolerance_verified"]
    assert len(set(junction["inner_edges"])) == 2
    assert junction["adjacent_cylinder_faces"] == candidate["inner_faces"]
    assert candidate["seat_diameter_mm"] == 10 and candidate["bore_diameter_mm"] == 5.5


def test_external_steps_are_separate_model_evidence():
    data = sample(external=True)
    report = measure_step_shoulders(data)
    assert not report["candidates"] and not report["production_release"]
    step, = report["external_steps"]
    assert step["transition"] == "sharp_as_modelled" and not step["tolerance_verified"]
    assert step["outward"] == (0, 0, 1)
    assert (step["outer_diameter_mm"], step["inner_diameter_mm"]) == (10, 5.5)
    assert (step["large_wall_span_mm"], step["small_wall_span_mm"]) == (5.7, 4.3)
    assert len(set(step["large_faces"] + step["small_faces"])) == 4
    assert not measure_step_shoulders(sample())["external_steps"]
    assert not measure_step_shoulders(sample(external=True, shifted=True))["external_steps"]
    assert not measure_step_shoulders(sample(external=True, split=True))["external_steps"]


def test_external_step_rejects_reversed_plane_or_duplicate_half():
    import re

    data = sample(external=True)
    for entity in (b"ADVANCED_FACE", b"EDGE_CURVE"):
        entries = re.findall(entity + rb"[^;]+;", data)
        row = entries[-1] if entity == b"ADVANCED_FACE" else entries[0]
        bad = data.replace(row, row.replace(b".T.", b".F."), 1)
        assert data != bad and not measure_step_shoulders(bad)["external_steps"]


@pytest.mark.parametrize("fault", ["external", "shifted"])
def test_non_matching_shoulder(fault):
    assert not measure_step_shoulders(sample(**{fault: True}))["candidates"]


def test_step_units_and_broken_references():
    with pytest.raises(ValueError, match="millimetre"):
        measure_step_shoulders(sample().replace(b".MILLI.", b"$"))
    with pytest.raises(ValueError, match="invalid STEP"):
        measure_step_shoulders(sample().replace(b"MANIFOLD_SOLID_BREP('ignore #999;',#", b"MANIFOLD_SOLID_BREP('',#99"))


def _insert(data, rows):
    return data.replace(b"ENDSEC;END-ISO", rows + b"ENDSEC;END-ISO")


def test_repeated_ptc_length_units_are_scoped_to_the_solid():
    raw = sample()
    more = _insert(raw, b"#880=(LENGTH_UNIT()NAMED_UNIT(*)SI_UNIT(.MILLI.,.METRE.));")
    result = measure_step_shoulders(more)
    assert result["length_binding"]["unit"] == 1
    assert result["candidates"] == measure_step_shoulders(raw)["candidates"]
    with pytest.raises(ValueError, match="one assigned"):
        measure_step_shoulders(more.replace(b"CONTEXT((#1))", b"CONTEXT((#1,#880))"))
    with pytest.raises(ValueError, match="millimetre"):
        measure_step_shoulders(more.replace(b".MILLI.", b"$", 1))


def test_conversion_requires_exact_scale_and_si_base():
    data = sample().replace(b"CONTEXT((#1))", b"CONTEXT((#882))")
    data = _insert(data, b"#881=LENGTH_MEASURE_WITH_UNIT(LENGTH_MEASURE(1.0000),#1);"
                         b"#882=(CONVERSION_BASED_UNIT('MILLIMETRE',#881)LENGTH_UNIT()NAMED_UNIT(*));")
    binding = measure_step_shoulders(data)["length_binding"]
    assert (binding["unit"], binding["si_mm"]) == (882, 1)
    for factor in (b"25.4", b"0.001", b"1.00000000000000001"):
        with pytest.raises(ValueError, match="one-to-one"):
            measure_step_shoulders(data.replace(b"1.0000", factor))
    with pytest.raises(ValueError, match="millimetre"):
        measure_step_shoulders(data.replace(b".MILLI.", b"$"))


def test_representation_cannot_borrow_a_different_context():
    data = sample().replace(b"ADVANCED_BREP_SHAPE_REPRESENTATION", b"OTHER_REPRESENTATION")
    with pytest.raises(ValueError, match="shape representation"):
        measure_step_shoulders(data)


@pytest.mark.parametrize("surface", [b"CONICAL_SURFACE", b"SPHERICAL_SURFACE", b"TOROIDAL_SURFACE", b"PLANE"])
def test_vertex_loop_is_not_a_hole(surface):
    data = sample().replace(b"CLOSED_SHELL('',(", b"CLOSED_SHELL('',(#886,")
    data = _insert(data, b"#881=CARTESIAN_POINT('',(0.,0.,9.));#882=VERTEX_POINT('',#881);"
                         b"#883=VERTEX_LOOP('',#882);#884=FACE_BOUND('',#883,.T.);"
                         b"#885=" + surface + b"('',#3,5.);#886=ADVANCED_FACE('',(#884),#885,.T.);")
    if surface == b"PLANE":
        with pytest.raises(ValueError, match="boundary"):
            measure_step_shoulders(data)
        return
    result = measure_step_shoulders(data)
    assert result["vertex_only_trims"] == [882]
    assert result["frame"]["observed_bounds_mm"][2][-1] == 9
    assert result["candidates"] == measure_step_shoulders(sample())["candidates"]


def _two_solids():
    import re

    # Independent solid definitions with identical local coordinates.
    second = sample().split(b"DATA;")[1].split(b"ENDSEC;")[0]
    second = re.sub(rb"#(\d+)", lambda m: b"#" + str(int(m[1])+1000).encode(), second)
    return _insert(sample(), second)


def test_solids_never_pool_coincident_holes(tmp_path, capsys):
    import json
    from cadmcp.cli import main

    data = _two_solids()
    with pytest.raises(ValueError, match="found 2"):
        measure_step_shoulders(data)
    path = tmp_path / "two.stp"
    path.write_bytes(data)
    assert main(["learn", "step-shoulders", str(path), "--all-solids"]) == 0
    report = json.loads(capsys.readouterr().out)
    first, second = report["solids"]
    assert "candidates" not in report
    assert first["solid"] + 1000 == second["solid"]
    assert [r["length_binding"]["unit"] for r in report["solids"]] == [1, 1001]
    assert all(len(r["candidates"]) == 1 for r in report["solids"])
    assert main(["learn", "step-shoulders", str(path), "--solid", str(second["solid"])]) == 0
    selected = json.loads(capsys.readouterr().out)
    assert selected["source_solid_count"] == 2
    assert selected["candidates"] == second["candidates"]
    with pytest.raises(ValueError, match="unknown STEP solid"):
        measure_step_shoulders(data, solid_id=99999)
    assert main(["learn", "step-shoulders", str(path), "--all-solids", "--spec", "any.yaml"]) == 2
    assert "requires one solid" in capsys.readouterr().err


@pytest.mark.parametrize("orientation", [b".F.", b".T."])
def test_excludes_cavity_even_with_matching_shoulder(orientation):
    import re

    data = _two_solids()
    shells = re.findall(rb"#(\d+)=CLOSED_SHELL", data)
    data = re.sub(rb"#\d+=MANIFOLD_SOLID_BREP\([^;]*;[^;]*;", b"", data.replace(b"ignore #999;", b""))
    data = _insert(data, b"#2001=ORIENTED_CLOSED_SHELL('',*,#" + shells[1] + b"," + orientation + b");"
                         b"#2002=BREP_WITH_VOIDS('',#" + shells[0] + b",(#2001));"
                         b"#2003=ADVANCED_BREP_SHAPE_REPRESENTATION('',(#2002),#2);")
    measured = measure_step_shoulders(data)
    assert measured["excluded_void_shells"] == [int(shells[1])]
    assert measured["candidates"] == measure_step_shoulders(sample())["candidates"]
    with pytest.raises(ValueError, match="distinct closed"):
        measure_step_shoulders(data.replace(b"*,#" + shells[1] + b",", b"*,#" + shells[0] + b","))


def test_open_surface_is_not_a_part_without_holes():
    data = sample().replace(b"MANIFOLD_SOLID_BREP", b"SHELL_BASED_SURFACE_MODEL").replace(b"CLOSED_SHELL", b"OPEN_SHELL")
    result = measure_step_shoulders(data, all_solids=True)
    assert result["status"] == "no_supported_solid" and result["solids"] == []
    assert len(result["excluded_open_shells"]) == 1


def test_named_unit_first_still_requires_millimetres():
    raw = sample().replace(b"LENGTH_UNIT()NAMED_UNIT(*)", b"NAMED_UNIT(*)LENGTH_UNIT()")
    assert measure_step_shoulders(raw)["length_binding"]["si_mm"] == 1
    with pytest.raises(ValueError, match="millimetre"):
        measure_step_shoulders(raw.replace(b".MILLI.", b".CENTI."))


def test_duplicate_half_circle_does_not_prove_full_direct_junction():
    raw = sample()
    candidate, = measure_step_shoulders(raw)["candidates"]
    edge = candidate["bore_junction"]["inner_edges"][0]
    start = raw.index(f"#{edge}=EDGE_CURVE".encode())
    end = raw.index(b";", start)
    modified = raw[:start] + raw[start:end].replace(b".T.", b".F.") + raw[end:]
    assert modified != raw
    assert not any(c["bore_junction"] for c in measure_step_shoulders(modified)["candidates"])


@pytest.mark.parametrize("span", [3., 4.3, 5.])
def test_pilot_surface_is_not_a_thread_callout(span):
    data = sample(blind=True, tip=True, sheets=[(span, 0., 2.75)])
    report = measure_step_shoulders(data)
    hit, = report["pilot_surface_candidates"]
    assert hit["shell"] in report["excluded_open_shells"]
    assert hit["rim_edges"] == report["blind_pilots"][0]["rim_edges"]
    assert hit["surface_diameter_mm"] == 6 and hit["pilot_diameter_mm"] == 5.5
    assert hit["straight_remainder_mm"] == pytest.approx(4.3-span)
    assert hit["within_straight"] == (span < 4.3)
    assert not hit["thread_confirmed"] and not report["production_release"]
    unrelated = data.replace(b"SHAPE_REPRESENTATION_RELATIONSHIP", b"UNRELATED")
    assert not measure_step_shoulders(unrelated)["pilot_surface_candidates"]


@pytest.mark.parametrize("sheets", [[(-3., 0., 2.75)], [(3., .01, 2.75)], [(3., 0., 2.7)],
                                    [(3., 0., 2.75), (2., 0., 2.75)]])
def test_pilot_rejects_reversed_offset_wrong_size_or_ambiguous_sheets(sheets):
    report = measure_step_shoulders(sample(blind=True, tip=True, sheets=sheets))
    assert not report["pilot_surface_candidates"] and len(report["blind_pilots"]) == 1
