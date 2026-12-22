import math

import pytest

from cadmcp.adapters.solidworks.plate_drawing_check import check_plate_drawing
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from cadmcp.learn.plate_readback import check_saved_plate
from cadmcp.learn.step_plate import draft_plate
from cadmcp.section import auto_section, geometry


def _sample(offset=24, *, sites=None, solid_hub=False):
    """Synthetic split STEP and independent whole-face observations in the same frame."""
    rows, faces = [], []
    data = dict(planes=[], walls=[], annuli=[], perforated=[], outer_cones=[], inner_cones=[], other_faces=0)

    def add(text):
        key = f"#{len(rows)+1}"
        rows.append(f"{key}={text};")
        return key

    up = add("DIRECTION('',(0.,0.,1.))")
    down = add("DIRECTION('',(0.,0.,-1.))")
    x = add("DIRECTION('',(1.,0.,0.))")

    cy = 0

    def point(cx, z):
        return add(f"CARTESIAN_POINT('',({cx},{cy},{z}))")

    def pose(cx, z, axis=up):
        return add(f"AXIS2_PLACEMENT_3D('',{point(cx, z)},{axis},{x})")

    def edge(a, b, curve):
        return add(f"EDGE_CURVE('',{a},{b},{curve},.T.)")

    def bound(edges, reverse=()):
        ids = [add(f"ORIENTED_EDGE('',*,*,{e},{'.F.' if e in reverse else '.T.'})") for e in edges]
        loop = add(f"EDGE_LOOP('',({','.join(ids)}))")
        return add(f"FACE_BOUND('',{loop},.T.)")

    def face(bounds, surface, reverse=False):
        faces.append(add(f"ADVANCED_FACE('',({','.join(bounds)}),{surface},{'.F.' if reverse else '.T.'})"))

    def band(cx, profile, internal):
        rings = []
        for z, r in profile:
            circle = add(f"CIRCLE('',{pose(cx, z)},{r})")
            a, b = [add(f"VERTEX_POINT('',{point(cx+s*r, z)})") for s in (1, -1)]
            rings.append(([a, b], [edge(a, b, circle), edge(b, a, circle)],
                          dict(center_mm=[cx, cy, z], diameter_mm=2*r)))
        for i, ((a, r), (b, s)) in enumerate(zip(profile, profile[1:])):
            lo, hi = rings[i:i+2]
            line = add(f"LINE('',{point(cx+r, a)},{up})")
            seams = [edge(v, w, line) for v, w in zip(lo[0], hi[0])]
            area = math.pi*(r+s)*math.hypot(b-a, r-s)
            if r == s:
                surface = add(f"CYLINDRICAL_SURFACE('',{pose(cx, a)},{r})")
                data["walls"].append(dict(diameter_mm=2*r, area_mm2=area, closed=True, lines=[],
                                          arcs=[lo[2], hi[2]], reversed=internal))
            else:
                frame = pose(cx, a) if r < s else pose(cx, b, down)
                surface = add(f"CONICAL_SURFACE('',{frame},{min(r,s)},{math.pi/4})")
                rims = [dict(center_mm=[cx, 0, z], axis=[0, 0, 1], radius_mm=v) for z, v in ((a, r), (b, s))]
                data["inner_cones" if internal else "outer_cones"].append(dict(area_mm2=area, circular_rims=rims))
            for j in range(2):
                loop = bound([lo[1][j], seams[1-j], hi[1][j], seams[j]], [hi[1][j], seams[j]])
                face([loop], surface, internal)
        return rings[0], rings[-1]

    def plane(z, rings, sign=1):
        face([bound(ring[1]) for ring in rings], add(f"PLANE('',{pose(0,z)})"), sign < 0)
        arcs = [ring[2] for ring in rings]
        area = math.pi/4*(arcs[0]["diameter_mm"]**2-sum(a["diameter_mm"]**2 for a in arcs[1:]))
        if len(arcs) == 2:
            data["annuli"].append(dict(center_mm=arcs[0]["center_mm"], normal=[0, 0, sign], area_mm2=area,
                                       inner_diameter_mm=arcs[1]["diameter_mm"], outer_diameter_mm=arcs[0]["diameter_mm"]))
        else:
            data["perforated"].append(dict(normal=[0, 0, sign], arcs=arcs, area_mm2=area))

    plate = band(0, [(0, 29), (1, 30), (6, 30), (8, 28)], False)
    hub = band(0, [(8, 21), (11.5, 21), (12, 20.5)], False)
    if solid_hub:
        plane(8, [plate[1], hub[0]])
        bottom, top = [plate[0]], [hub[1]]
        sites = sites or [(-6, 10), (-6, -10), (6, 10), (6, -10)]
        for cx, cy in sites:
            seat = band(cx, [(9, 3), (12, 3)], True)
            pilot = band(cx, [(0, 2), (9, 2)], True)
            plane(9, [seat[0], pilot[1]])
            bottom.append(pilot[0])
            top.append(seat[1])
        for cx, cy in [(18, 0), (0, 18), (-18, 0), (0, -18)]:
            hole = band(cx, [(0, 1.5), (12, 1.5)], True)
            bottom.append(hole[0])
            top.append(hole[1])
    else:
        bore = band(0, [(0, 14), (1, 13), (10, 13), (12, 15)], True)
        bottom, top = [plate[0], bore[0]], [plate[1], hub[0]]
        plane(12, [hub[1], bore[1]])
        sites = sites or [(-offset, 0), (offset, 0)]
        for cx, cy in sites:
            seat = band(cx, [(0, 3), (4, 3)], True)
            pilot = band(cx, [(4, 2), (8, 2)], True)
            plane(4, [seat[1], pilot[0]], -1)
            bottom.append(seat[0])
            top.append(pilot[1])
    cy = 0
    plane(0, bottom, -1)
    plane(12 if solid_hub else 8, top)
    unit = add("(LENGTH_UNIT() NAMED_UNIT(*) SI_UNIT(.MILLI.,.METRE.))")
    angle = add("(NAMED_UNIT(*) PLANE_ANGLE_UNIT() SI_UNIT($,.RADIAN.))")
    ctx = add(f"(GEOMETRIC_REPRESENTATION_CONTEXT(3) GLOBAL_UNIT_ASSIGNED_CONTEXT(({unit},{angle})))")
    shell = add(f"CLOSED_SHELL('',({','.join(faces)}))")
    solid = add(f"MANIFOLD_SOLID_BREP('',{shell})")
    add(f"ADVANCED_BREP_SHAPE_REPRESENTATION('',({solid}),{ctx})")
    removed = (len(sites)*(3*9+9*4)+4*12*1.5**2 if solid_hub else
               13**2*9+(14**2+14*13+13**2)/3+2*(13**2+13*15+15**2)/3+len(sites)*4*(9+4))
    data["volume_mm3"] = math.pi*(30**2*5+(29**2+29*30+30**2)/3+2*(30**2+30*28+28**2)/3
                                  +21**2*3.5+(21**2+21*20.5+20.5**2)/6
                                  -removed)
    return ("ISO-10303-21;HEADER;ENDSEC;DATA;"+"".join(rows)+"ENDSEC;END-ISO-10303-21;").encode(), data


def test_flange(tmp_path):
    path = tmp_path/"flange.step"
    step, data = _sample()
    path.write_bytes(step)
    draft = draft_plate(path, name="Fixture", material="AL6061")
    part = resolve_part(PartSpec.model_validate(draft["part"]))
    assert draft["status"] == "hold" and not draft["production_release"]
    assert sorted(h.depth for h in part.holes) == [8, 12]
    assert part.volume_mm3 == pytest.approx(data["volume_mm3"])
    assert check_plate_drawing(draft)["status"] == "compiled"
    section = geometry(part, auto_section(part))
    assert len(section["solid"]) == 1 and len(section["voids"]) == 3
    assert (20.5, 0, 12) in section["solid"][0]
    assert any((15, 0, 12) in v and (14, 0, 0) in v for v in section["voids"])
    result = check_saved_plate(part, data)
    assert result["status"] == "review_only", result
    for key in ("walls", "annuli", "inner_cones", "outer_cones", "perforated"):
        for face in data[key]:
            saved = face["area_mm2"]
            face["area_mm2"] *= .9
            assert check_saved_plate(part, data)["status"] == "hold"
            face["area_mm2"] = saved
    data["perforated"][0]["arcs"][-1]["center_mm"][0] += .1
    assert "flange_opening_mismatch" in check_saved_plate(part, data)["issues"]


def test_flange_rejects_intersection(tmp_path):
    path = tmp_path/"collision.step"
    path.write_bytes(_sample(offset=22)[0])
    with pytest.raises(ValueError, match="flange clearances"):
        draft_plate(path, name="Fixture", material="AL6061")


def _circle(count, angle, center=(0, 0)):
    return [(round(center[0]+24*math.cos(math.radians(angle+360*i/count)), 6),
             round(center[1]+24*math.sin(math.radians(angle+360*i/count)), 6)) for i in range(count)]


@pytest.mark.parametrize("angle", [0, 17.25, -15])
def test_pitch_circle_draft(tmp_path, angle):
    from cadmcp.learn.plate_pdf import compare_text
    from test_plate_pdf import sheet

    path = tmp_path/"plate.step"
    sites = _circle(6, angle)
    step, data = _sample(sites=sites[::-1])
    path.write_bytes(step)
    draft = draft_plate(path, name="Fixture", material="Q235")
    circle, = draft["bolt_circles"]
    assert circle["pcd_mm"] == pytest.approx(48, abs=2e-6)
    assert circle["start_deg"] == pytest.approx(angle % 60, abs=2e-6)
    assert circle["step_deg"] == 60 and circle["max_error_mm"] < 2e-6
    assert sorted(circle["measured_uv_mm"]) == sorted(sites)
    assert "positions" not in draft["part"]["features"][1]
    part = resolve_part(PartSpec.model_validate(draft["part"]))
    assert check_saved_plate(part, data)["status"] == "review_only"
    result = check_plate_drawing(draft)
    assert result["status"] == "compiled", result
    pdf = compare_text(draft, "plate", sheet("6- Φ6 4\nΦ4 THRU"))
    assert pdf["step_seats"][0]["count"] == 6
    draft["part"]["parameters"]["Seats1PCD"] += .25
    changed = resolve_part(PartSpec.model_validate(draft["part"]))
    assert check_saved_plate(changed, data)["status"] == "hold"


def test_moved_seat_keeps_measured_coordinates(tmp_path):
    sites = _circle(6, 0)
    sites[0] = (24, .01)
    path = tmp_path/"moved.step"
    path.write_bytes(_sample(sites=sites)[0])
    draft = draft_plate(path, name="Fixture", material="Q235")
    assert draft["bolt_circles"] == []
    assert draft["part"]["features"][1]["positions"] == sorted(sites)


def test_bolt_circle_requires_complete_stations():
    from cadmcp.learn.step_flange import measured_circle

    center = (-20, 14)
    sites = _circle(7, 30, center)
    circle = measured_circle(sites[::-1], center)
    assert circle["start_deg"] == pytest.approx(30, abs=2e-6)
    for points in (sites[:2], sites[:-1], sites+[sites[0]], sites[:-1]+sites[:1]):
        assert measured_circle(points, center) is None
    assert measured_circle(sites, (0, 0)) is None


@pytest.mark.parametrize("error", ["missing", "diameter", "phase", "anchor", "spacing", "double", "rim", "export"])
def test_pitch_annotation_validation(tmp_path, monkeypatch, error):
    from cadmcp.adapters.solidworks import plate_drawing_check as check

    path = tmp_path/"plate.step"
    path.write_bytes(_sample(sites=_circle(6, 0))[0])
    draft = draft_plate(path, name="Fixture", material="Q235")
    compile_drawing = check.compile_drawing

    def altered(*args):
        ops = compile_drawing(*args)
        note, = [o for o in ops if o.args.get("ref") == "Seats1.pcd"]
        if error == "missing":
            ops.remove(note)
        elif error == "double":
            ops.append(note)
        elif error == "rim":
            note.args["exit_rim"]["center_mm"][2] += 1.
        elif error == "export":
            export, = [o for o in ops if o.op == "export"]
            export.args["reverse_counterbores"] = []
        elif error == "anchor":
            note.args["at_model"] = (24, 0)
        elif error == "spacing":
            call, = [o for o in ops if o.args.get("ref") == "Seats1"]
            call.args["text"] = call.args["text"].replace("均布", "")
        else:
            a, b = ("Φ48", "Φ46") if error == "diameter" else ("0°", "5°")
            note.args["text"] = note.args["text"].replace(a, b)
        return ops

    monkeypatch.setattr(check, "compile_drawing", altered)
    result = check_plate_drawing(draft)
    assert "hole_callout:Seats1" in result["issues"] and result["status"] == "hold"


def test_solid_hub_through_both_levels(tmp_path):
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec
    from cadmcp.sleeve_wall import sleeve_walls

    path = tmp_path/"disc.step"
    step, data = _sample(solid_hub=True)
    path.write_bytes(step)
    draft = draft_plate(path, name="Disc", material="Q235")
    part = resolve_part(PartSpec.model_validate(draft["part"]))
    assert draft["status"] == "hold" and not draft["production_release"]
    assert part.thickness == 8 and len(part.finishes) == 3
    assert [(h.face, h.depth) for h in part.holes] == [("top", 12)]*2
    assert part.volume_mm3 == pytest.approx(data["volume_mm3"])
    circle, = draft["bolt_circles"]
    assert circle["pcd_mm"] == 36 and circle["count"] == 4
    plan = plan_part_drawing(DrawingSpec.model_validate(draft["drawing"]), part)
    section, = plan.sections
    assert section.view == "left" and section.path[0][-1] == 6
    assert len(section.geometry["voids"]) == 2
    contour, = section.geometry["solid"]
    assert max(y for _, y, _ in contour) == pytest.approx(math.sqrt(30**2-6**2))
    result = check_plate_drawing(draft)
    assert all(g["matched"] for g in result["groups"]) and len(result["groups"]) == 2, result
    evidence = dict(shell=1, center_xy_mm=[18, 0], bore_mm=3, surface_diameter_mm=4)
    wall, = sleeve_walls(part, [evidence])
    assert (wall["pilot_wall_mm"], wall["envelope_wall_mm"], wall["assessment"]) == (1, .5, "thin")
    assert check_saved_plate(part, data)["status"] == "review_only"
    data["perforated"][1]["arcs"][1]["diameter_mm"] = 4
    assert "flange_opening_mismatch" in check_saved_plate(part, data)["issues"]


def test_reject_seat_outside_register(tmp_path):
    path = tmp_path/"disc.step"
    path.write_bytes(_sample(solid_hub=True, sites=[(-15, -11), (15, 11)])[0])
    with pytest.raises(ValueError, match="flange clearances"):
        draft_plate(path, name="Disc", material="Q235")
