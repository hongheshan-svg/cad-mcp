import math

import pytest

from cadmcp.changeset import _sha256
from cadmcp.detailing import plan_part_drawing
from cadmcp.ir import DrawingSpec, PartSpec
from cadmcp.ir.resolve import resolve_part
from test_process_line import call, example


def _write(path, shape):
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.Interface import Interface_Static
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    writer = STEPControl_Writer()
    previous = Interface_Static.IVal_s("write.surfacecurve.mode")
    try:
        assert Interface_Static.SetIVal_s("write.surfacecurve.mode", 0)
        assert writer.Transfer(shape, STEPControl_AsIs) == IFSelect_RetDone
        assert writer.Write(str(path)) == IFSelect_RetDone
    finally:
        Interface_Static.SetIVal_s("write.surfacecurve.mode", previous)
    return dict(file=str(path), sha256=_sha256(path))


def _module(path, pitch=36, *, both=False, radius=2, width=24):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from itertools import product

    body = BRepPrimAPI_MakeBox(gp_Pnt(-width/2, -26, -44), width, 52, 44).Solid()
    for y, side in product((-pitch/2, pitch/2), (1, -1) if both else (1,)):
        origin = 0 if side == 1 else -44
        for sign in (1, -1):
            # Two semicircular trims, as in the supported split-wall dialect.
            top = gp_Ax2(gp_Pnt(0, y, origin+side), gp_Dir(0, 0, -side), gp_Dir(sign, 0, 0))
            end = gp_Ax2(gp_Pnt(0, y, origin-12*side), gp_Dir(0, 0, -side), gp_Dir(sign, 0, 0))
            for cutter in (BRepPrimAPI_MakeCylinder(top, radius, 13, math.pi),
                           BRepPrimAPI_MakeCone(end, radius, 0, 1.2, math.pi)):
                body = BRepAlgoAPI_Cut(body, cutter.Shape()).Shape()
    return dict(_write(path, body), outward="+z")


def _export(path, shift, *, seated=False, radius=2.75):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    body = BRepPrimAPI_MakeBox(gp_Pnt(-95.5, -41, 0), 191, 82, 11 if seated else 9).Solid()
    for x in (-72, -36, 0, 36, 72):
        for y in (-18, 18):
            axis = gp_Ax2(gp_Pnt(x + shift, y, -1), gp_Dir(0, 0, 1))
            hole = BRepPrimAPI_MakeCylinder(axis, radius if seated else 2, 13)
            body = BRepAlgoAPI_Cut(body, hole.Shape()).Shape()
            if seated:
                seat = gp_Ax2(gp_Pnt(x + shift, y, 12.5), gp_Dir(0, 0, -1))
                body = BRepAlgoAPI_Cut(body, BRepPrimAPI_MakeCylinder(seat, 5, 7.2).Shape()).Shape()
    return _write(path, body)


@pytest.fixture
def board(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    request = example(tmp_path, monkeypatch)
    request["service"]["trial_counts"] = [5]
    request["board"] = dict(part_no="TEST-20", basis="trial", active=5, material="AL6061",
                            interfaces=[_module(tmp_path / "ws" / "ref.step")], envelope_x_mm=29, envelope_y_mm=64,
                            min_gap_mm=5, gap_loss_mm=1.4, pitch_increment_mm=4, end_margin_mm=9,
                            min_web_mm=11, web_loss_mm=.3, thickness_mm=9, max_length_mm=194, max_width_mm=82)
    return request


def test_process_to_pattern_and_export(board, tmp_path):
    info = call(board)
    assert not info["production_release"] and not info["board"]["issues"]
    assert info["board"]["pitch_mm"] == 36 and info["board"]["net_gap_mm"] == pytest.approx(5.6)
    assert info["board"]["interfaces"][0]["straight_depths_mm"] == [12, 12]
    job, = info["jobs"]
    drawing = DrawingSpec(**job["drawing"])
    assert drawing.title_block["designer"] == "AI"
    sheet = plan_part_drawing(drawing, resolve_part(PartSpec(**job["part"])))
    assert [(r["x"], r["y"]) for r in sheet.hole_table] == [
        (x, y) for x in (23.5, 59.5, 95.5, 131.5, 167.5) for y in (23, 59)]
    for tag in (t for t in sheet.dims if t.kind == "tag"):
        x, y, r = tag.extra["hole_rim_mm"]
        start, top = tag.extra["sheet_at"]
        assert start >= x + r + 4 and top >= y + 3
    for shift in (0, .5):
        board["board"]["built"] = _export(tmp_path / "ws" / "actual.step", shift)
        report = call(board)
        assert report["board"]["export_check"]["matched"] == (shift == 0)
        assert bool(report["jobs"]) == (shift == 0)


def test_shared_tester_blocks_board_until_routing_is_feasible(board):
    board["service"]["shared_stage"] = dict(basis="trial", name="tester", channels=3, routing="fixed",
                                            offset_ms=800, busy_ms=9300, recovery_ms=700)
    result = call(board)
    assert not result["jobs"] and "capacity" in result["board"]["issues"]
    board["service"]["shared_stage"]["routing"] = "switchable"
    assert call(board)["jobs"]


def test_network_gates_board_and_reorders_when_only_one_route_can_connect(board):
    board["service"]["cases"][0]["return_ms"] = 650
    board["service"]["shared_stage"] = dict(basis="test", name="tester", channels=4, routing="switchable",
                                            offset_ms=800, busy_ms=9300, recovery_ms=700)
    cfg = board["board"]
    cfg["traverse"] = dict(basis="trial", speed_mm_s=260, acceleration_mm_s2=1200, settle_ms=0,
                           usable_stroke_mm=230, end_allowance_mm=0, order="reorder_allowed")
    net = cfg["channel_network"] = dict(basis="test", allowed=[[3], [1, 2], [1, 2], [1, 2], [4]],
                                      max_rounds=2, max_links=8)
    result = call(board)
    assert result["service"]["excludes_channel_network"]
    assert result["jobs"] and result["board"]["traverse"]["selected"] == 1
    net["max_links"] = 7
    result = call(board)
    assert not result["jobs"] and "connection_limit" in result["board"]["issues"]
    assert all("lot" not in r for r in result["board"]["traverse"]["alternatives"])
    del board["service"]["shared_stage"]
    assert call(board)["error"]["code"] == "SPEC_INVALID"


def test_rewire_alone_never_creates_board_or_changes_original_connections(board):
    board["service"]["cases"][0]["return_ms"] = 650
    board["service"]["shared_stage"] = dict(basis="test", name="tester", channels=4, routing="switchable",
                                            offset_ms=800, busy_ms=9300, recovery_ms=700)
    cfg = board["board"]
    cfg["traverse"] = dict(basis="trial", speed_mm_s=260, acceleration_mm_s2=1200, settle_ms=0,
                           usable_stroke_mm=230, end_allowance_mm=0, order="sequential")
    rewire = dict(basis="hypothesis", reachable=[[1, 2, 3, 4]]*5, keep=[[]]*5, max_replacements=3,
                  preserve_station_counts=False)
    net = cfg["channel_network"] = dict(basis="installed", allowed=[[3], [1, 2], [1, 2], [1, 2], [4]],
                                       max_rounds=2, max_links=8, rewire=rewire)
    result = call(board)
    assert not result["jobs"] and "no_periodic_route" in result["board"]["issues"]
    study = result["board"]["traverse"]["rewire_review"]
    assert study["status"] == "review" and study["minimum_replacements"] > 0
    assert net["allowed"] == [[3], [1, 2], [1, 2], [1, 2], [4]]
    rewire["reachable"] = [[1, 2, 3, 4, 5]]*5
    assert call(board)["error"]["code"] == "SPEC_INVALID"
    del net["rewire"]
    net["allowed"] = study["proposal"]["installed"]
    assert call(board)["jobs"]


def test_module_board_rejects_unusable_inputs(board, tmp_path):
    config = board["board"]
    for key, value, issue in (("active", 2, "capacity"), ("envelope_x_mm", 19, "envelope"),
                              ("max_length_mm", 190, "space"), ("web_loss_mm", 12, "web")):
        report = call(dict(board, board={**config, key: value}))
        assert issue in report["board"]["issues"] and not report["jobs"]
    config["interfaces"].append(_module(tmp_path / "ws" / "other.step", 33))
    report = call(board)
    assert report["board"]["issues"] == ["interface_mismatch"] and not report["jobs"]
    config["interfaces"][1]["outward"] = "-z"
    assert "error" in call(board)
    config["interfaces"][1].update(outward="+z", sha256="1"*64)
    assert "error" in call(board)


def _stack(board, path):
    board["board"].update(interfaces=[_module(path / "two.step", both=True)], stack=dict(
        basis="sizing only", assembly_part_no="PAIR", riser_part_no="POST", material="AL6061",
        height_mm=86, height_tolerance_mm=.17, plate_tolerance_mm=.06, riser_tolerance_mm=.05,
        max_riser_spread_mm=.1, tip_overrun_mm=.3, min_tip_web_mm=4))


def test_two_board_trial_and_limits(board, tmp_path):
    config = board["board"]
    single = config["interfaces"]
    _stack(board, tmp_path / "ws")
    info = call(board)
    assert len(info["jobs"]) == 2 and len(info["assembly"]["components"]) == 7
    assert not info["production_release"] and not info["stack"]["fastening_verified"]
    assert info["stack"]["source_length_mm"] == pytest.approx(44)
    assert info["stack"]["length_mm"] == 68
    assert info["stack"]["height_error_mm"] == .17
    assert info["stack"]["min_tip_web_mm"] == pytest.approx(40.95)
    assert [j["drawing"]["title_block"]["Quantity"] for j in info["jobs"]] == ["2", "5"]
    assert info["jobs"][1]["drawing"]["overall_plus_minus_mm"] == {"x": .05}
    from cadmcp.detailing import dim_text_pos, text_width
    from cadmcp.adapters.solidworks.compile import compile_drawing

    plate = info["jobs"][0]
    board_plan = plan_part_drawing(DrawingSpec(**plate["drawing"]), resolve_part(PartSpec(**plate["part"])))
    thickness, = [d for d in board_plan.dims if d.ref == "overall_z"]
    y0 = min(pt[1] for pt in thickness.extra["sheet_pts"])
    assert dim_text_pos(thickness.extra)[1] + text_width("9 ±0.06", 3.5)/2 < y0 - 2
    op, = [v for v in compile_drawing(board_plan, "ModuleBoard.SLDPRT")
           if v.op == "overall_dimension" and v.args["ref"] == "overall_z"]
    assert op.args["pos"] == dim_text_pos(thickness.extra)
    assert op.args["plus_minus_mm"] == .06
    assert info["assembly_drawing"]["balloon_view"] == "left"
    job = info["jobs"][1]
    sheet = DrawingSpec(**job["drawing"])
    part = PartSpec(**job["part"])
    plan = plan_part_drawing(sheet, resolve_part(part))
    notes = [d for d in plan.dims if d.kind == "callout"]
    assert len(notes) == 1 and notes[0].text == "两侧各 2×Φ4 ↧12"
    assert notes[0].view == "left" and notes[0].extra["visible_hole_rim"] == 4
    for change in (dict(depth=9), dict(size=3.5), dict(drill_point_angle=110),
                   dict(positions=[(-18, 10), (13, 10)])):
        changed = part.model_copy(deep=True)
        changed.features[1] = changed.features[1].model_copy(update=change)
        notes = [d.text for d in plan_part_drawing(sheet, resolve_part(changed)).dims if d.kind == "callout"]
        assert len(notes) == 2 and not any("两侧各" in label for label in notes)
    for key, value, issue in (("height_mm", 42, "opposed_drills"), ("height_tolerance_mm", .169, "height"),
                              ("max_riser_spread_mm", .099, "spread")):
        trial = dict(config, stack={**config["stack"], key: value})
        report = call(dict(board, board=trial))
        assert issue in report["stack"]["issues"] and not report["jobs"] and "assembly" not in report
    # A single matching end is enough for a pattern, insufficient for a stack.
    config["interfaces"] = single
    report = call(board)
    assert report["stack"]["issues"] == ["reference_geometry"] and not report["jobs"]


@pytest.mark.parametrize("seated", [False, True])
def test_readback_binds_every_station_to_all_parts(board, tmp_path, seated):
    import json
    from cadmcp.riser_stack import _reference

    root = tmp_path / "ws"
    if seated:
        _fastening(board, root)["stack"]["fastening"]["alternative_thicknesses_mm"] = []
    else:
        _stack(board, root)
    cfg = board["board"]
    profile = call(board)["stack"]["profile"]
    cfg["built"] = _export(root / "board.step", 0, seated=seated)
    riser = _write(root / "riser.step", _reference(64 if seated else 68, **profile))
    assembly, plate, post = (root / n for n in ("stack.SLDASM", "plate.SLDPRT", "post.SLDPRT"))
    for file in (assembly, plate, post):
        file.write_bytes(file.name.encode())
    digests = {str(f): _sha256(f) for f in (assembly, plate, post)}
    rows = [dict(path=[], definition=str(assembly)+"|Main")]
    positions = []
    for i, x in enumerate((72, 0, -72, 36, -36)):
        positions.append(dict(path=[str(i)], definition=str(post)+"|P",
                              matrix_mm=[[0, 0, 1, x-12], [0, 1, 0, 0], [-1, 0, 0, 43], [0, 0, 0, 1]]))
    for z, sign in ([(75, 1), (11, -1)] if seated else [(77, 1), (0, 1)]):
        positions.append(dict(path=[f"plate{z}"], definition=str(plate)+"|B",
                              matrix_mm=[[1, 0, 0, 0], [0, sign, 0, 0], [0, 0, sign, z], [0, 0, 0, 1]]))
    if seated:
        from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
        from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder

        gauge = root / "gauge.SLDPRT"
        gauge.write_bytes(b"test gauge")
        digests[str(gauge)] = _sha256(gauge)
        # Overlapping cylinders from the head datum, independently of the screen.
        shape = BRepPrimAPI_MakeCylinder(4.25, 5).Solid()
        for radius, height in ((2.5, 10.3), (2.1, 19)):
            shape = BRepAlgoAPI_Fuse(shape, BRepPrimAPI_MakeCylinder(radius, height).Solid()).Shape()
        step = _write(root / "gauge.step", shape)
        for z, sign in ((.7, 1), (85.3, -1)):
            for x in range(-72, 73, 36):
                for y in (18, -18):
                    positions.append(dict(path=[f"g{len(positions)}"], definition=str(gauge)+"|G",
                                          matrix_mm=[[sign, 0, 0, x], [0, 1, 0, y],
                                                     [0, 0, sign, z], [0, 0, 0, 1]]))
    rows.extend(dict(path=r["path"], definition=r["definition"]) for r in reversed(positions))
    path = root / "read.json"

    def capture():
        path.write_text(json.dumps(dict(ok=True, configuration="Main", suppressed=[], native_sha256=digests,
                                        native=rows, locations=positions)), "utf8")
        cfg["stack"]["capture"] = dict(structure=str(path), structure_sha256=_sha256(path),
            assembly_sha256=digests[str(assembly)], configuration="Main", board_native_sha256=digests[str(plate)],
            riser_native_sha256=digests[str(post)], board_configuration="B", riser_configuration="P",
            riser_step=riser["file"], riser_step_sha256=riser["sha256"])
        if seated:
            cfg["stack"]["capture"]["gauge"] = dict(
                native_sha256=digests[str(gauge)], configuration="G", step=step["file"], step_sha256=step["sha256"])
        return call(board)

    out = capture()
    assert not out["stack"]["issues"] and out["stack"]["pose_check"]["matched"]
    assert len(out["stack"]["joint_check"]["pairs"]) == 20
    assert out["stack"]["joint_check"]["max_mismatch_mm"] == 0
    if seated:
        assert out["stack"]["gauge_export_check"]["matched"]
        assert len(out["stack"]["pose_check"]["matched_instances"]) == 27
        positions[-1]["matrix_mm"][2][3] += .02
        assert capture()["stack"]["issues"] == ["pose_check"]
        positions[-1]["matrix_mm"][2][3] -= .02
        bottom = positions[6]["matrix_mm"]
        positions[6]["matrix_mm"] = [[1, 0, 0, 0], [0, 1, 0, 0], [0, 0, 1, 0], [0, 0, 0, 1]]
        assert capture()["stack"]["issues"] == ["pose_check"]
        positions[6]["matrix_mm"] = bottom
        missing, removed = positions.pop(), rows.pop(1)
        assert capture()["stack"]["issues"] == ["pose_check"]
        positions.append(missing)
        rows.insert(1, removed)
    positions[0]["matrix_mm"][0][3] -= 36
    moved = capture()
    assert moved["stack"]["issues"] == ["pose_check"] and not moved["jobs"] and "assembly" not in moved
    post.write_bytes(b"revised")
    assert "error" in call(board)


def _fastening(board, root):
    from test_guide_mount import mount_inputs
    _stack(board, root)
    cfg = board["board"]
    cfg.update(interfaces=[_module(root / "pilots.step", both=True, radius=2.1)], thickness_mm=11)
    screws = mount_inputs()["screws"]
    screws.update(min_overlap_mm=6.0, options=[dict(screws["options"][0], code=f"L{n}", length_mm=n)
                                             for n in (10, 12, 14, 16, 18)])
    cfg["stack"]["fastening"] = dict(
        basis="pilot does not identify a thread", thread="M5", thread_depth_mm=10.4,
        min_edge_web_mm=3, edge_loss_mm=.2, pilot_depth_mm=14, screws=screws,
        alternative_thicknesses_mm=[8.5, 12, 14, 11])
    return cfg


def test_double_sided_gauges_and_alternative_stocks(board, tmp_path):
    cfg = _fastening(board, tmp_path / "ws")
    out = call(board)
    assert len(out["jobs"]) == 3 and len(out["assembly"]["components"]) == 27
    stack = out["stack"]
    assert stack["source_profile"]["depth"] == 12 and stack["profile"]["depth"] == 14
    assert stack["length_mm"] == 64 and not stack["fastening_verified"]
    assert out["board"]["diameter_mm"] == 5.5 and out["board"]["pilot_mm"] == 4.2
    assert out["board"]["net_web_mm"] == pytest.approx(17.7)
    assert not out["stock_screen"]["purchase_authorized"]
    trials = out["stock_screen"]["trials"]
    assert [t["candidates"] for t in trials] == [["L14"], [], [], []]
    assert "thin_web" in trials[1]["rejected"]["L14"]
    assert "insufficient_overlap" in trials[0]["rejected"]["L12"]
    assert "thread_reserve" in trials[0]["rejected"]["L16"]
    sites = out["assembly"]["mounting_sites"]
    assert len(sites) == 20 and "required_mounting_sites" not in out
    required = [dict(plate=name, tap=f"Riser_{i}", entry_mm=[x, y, z], inward=[0, 0, sign],
                     drill_diameter_mm=4.2, drill_depth_mm=14, clearance_diameter_mm=5.5,
                     seat_diameter_mm=10, seat_depth_mm=5.7, web_mm=5.3)
                for name, z, sign in (("Upper", 75, -1), ("Lower", 11, 1))
                for y in (18, -18) for i, x in enumerate(range(-72, 73, 36), 1)]
    fit = cfg["stack"]["fastening"]
    fit["required_sites"] = required
    paired = call(board)
    assert paired["stack"]["schedule_matched"] and paired["assembly"] == out["assembly"]
    required[0]["seat_depth_mm"] = 5.6
    bad = call(board)
    assert bad["stack"]["issues"] == ["mounting_schedule"] and not bad["jobs"]
    del fit["required_sites"]
    assert sites[0]["inward"] == [0, 0, 1] and sites[1]["inward"] == [0, 0, -1]
    assert sites[0]["web_mm"] == 5.3 and sites[0]["drill_depth_mm"] == 14
    assert out["assembly"]["components"][0]["place"]["rotate"] == [180, 0, 0]
    assert [j["drawing"]["title_block"]["Quantity"] for j in out["jobs"]] == ["2", "5", "20"]
    assert {h["type"] for h in out["jobs"][1]["part"]["features"]} == {"tapped"}
    cfg["thickness_mm"] = 5
    out = call(board)
    assert out["board"]["issues"] == ["seat_depth"] and not out["jobs"] and "assembly" not in out
    assert out["stock_screen"]["trials"][-1]["candidates"] == ["L14"]


def test_double_sided_limits_block_jobs(board, tmp_path):
    cfg = _fastening(board, tmp_path / "ws")
    fit = cfg["stack"]["fastening"]
    fit["alternative_thicknesses_mm"] = []
    for target, key, value, issue in (
        (fit, "min_edge_web_mm", 8, "thread_edge_web"), (fit, "thread", "M4", "thread_identity"),
        (fit["screws"], "pilot_depth_error_mm", .4, "inconsistent_limits"),
        (fit["screws"], "grip_error_mm", .05, "inconsistent_limits"),
        (fit["screws"]["options"][0], "root_mm", None, "root_unknown"),
        (fit, "pilot_depth_mm", 34, "opposed_drills"),
        (fit, "pilot_depth_mm", 10.2, "screw_fit")):
        previous = target[key]
        target[key] = value
        out = call(board)
        assert issue in out["stack"]["issues"] and not out["jobs"] and "assembly" not in out
        target[key] = previous


def _cap(path, *, flats=4):
    """Sharp shoulder, two chamfers and a hex socket bounded by two cones."""
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepBuilderAPI import BRepBuilderAPI_MakeFace, BRepBuilderAPI_MakePolygon
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder, BRepPrimAPI_MakePrism
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt, gp_Vec

    def at(z):
        return gp_Ax2(gp_Pnt(0, 0, z), gp_Dir(0, 0, 1))

    shape = BRepPrimAPI_MakeCone(at(0), 4.05, 4.25, .2).Solid()
    for tool in (BRepPrimAPI_MakeCylinder(at(.2), 4.25, 4.8),
                 BRepPrimAPI_MakeCylinder(at(5), 2.5, 13.75),
                 BRepPrimAPI_MakeCone(at(18.75), 2.5, 2.25, .25)):
        shape = BRepAlgoAPI_Fuse(shape, tool.Solid()).Shape()
    polygon = BRepBuilderAPI_MakePolygon()
    radius = flats/math.sqrt(3)
    for i in range(6):
        angle = .32+i*math.pi/3
        polygon.Add(gp_Pnt(radius*math.cos(angle), radius*math.sin(angle), -1))
    polygon.Close()
    tool = BRepPrimAPI_MakePrism(BRepBuilderAPI_MakeFace(polygon.Wire()).Face(), gp_Vec(0, 0, 6)).Shape()
    lead = flats/3
    bottom = BRepPrimAPI_MakeCone(at(-1), (3.5+lead)*math.sqrt(3), 0, 3.5+lead).Solid()
    shape = BRepAlgoAPI_Cut(shape, BRepAlgoAPI_Common(tool, bottom).Shape()).Shape()
    entrance = BRepPrimAPI_MakeCone(at(-1), (1+lead)*math.sqrt(3), 0, 1+lead).Solid()
    return _write(path, BRepAlgoAPI_Cut(shape, entrance).Shape())


def _socket_trial(board, tmp_path):
    root = tmp_path / "ws"
    cfg = _fastening(board, root)
    fit = cfg["stack"]["fastening"]
    fit["alternative_thicknesses_mm"] = []
    fit["clearance_search"] = dict(basis="new plate", extra_diameters_mm=[5.6, 5.8, 6, 6.2, 6.4],
                                   bearing_diameter_min_mm=8.2, min_root_gap_mm=.1, min_bearing_width_mm=.9)
    tools = dict(basis="worst corridor on each side", socket_flats_min_mm=3.99,
                 straight_start_mm=.2, straight_end_mm=2.45, insertion_mm=2.1, depth_error_mm=.05,
                 engagement_min_mm=1.8, bottom_gap_mm=.2, centering_mm=.005, phase_error_deg=.1,
                 passage_gap_mm=.1, withdrawal_mm=3, follow_mm=21, overall_max_mm=19.3,
                 head_diameter_max_mm=8.6, seat_loss_mm=.05, lower=dict(height_mm=60, diameter_mm=18),
                 upper=dict(height_mm=80, diameter_mm=22),
                 drivers=[dict(code=code, flats_max_mm=width, straight_mm=length, cost=1,
                               tail=[dict(length_mm=18, diameter_max_mm=12)])
                          for code, width, length in (("large", 4, 14), ("long", 3.96, 35), ("ok", 3.96, 14))])
    sample = _cap(root / "screw.step")
    fit["sample"] = dict(basis="simplified socket", code="L14", tools=tools, **sample)
    return root, cfg, fit, tools, sample


def test_socket_sample_and_clearance_jointly_control_the_drawing(board, tmp_path):
    root, cfg, fit, tools, sample = _socket_trial(board, tmp_path)
    result = call(board)
    cap = result["stack"]["cap_check"]
    assert cap["geometry"]["root_mm"] is None and not cap["physical_root_verified"]
    assert cap["geometry"]["socket_flats_mm"] == 4 and cap["common_drivers"] == ["ok"]
    assert cap["external_checks"][-2]["axial_gap_mm"] == 6.65
    assert result["board"]["diameter_mm"] == 6
    assert {s["clearance_diameter_mm"] for s in result["assembly"]["mounting_sites"]} == {6}
    job = result["jobs"][0]
    assert job["part"]["features"][0]["size"] == 6
    hole, = resolve_part(PartSpec(**job["part"])).holes
    assert hole.drill == 6
    cfg["built"] = _export(root / "old.step", 0, seated=True)
    original_bore = call(board)
    assert not original_bore["jobs"] and original_bore["board"]["issues"] == ["export_mismatch"]
    cfg["built"] = _export(root / "new.step", 0, seated=True, radius=3)
    assert call(board)["board"]["export_check"]["matched"]
    del cfg["built"]
    tools["lower"]["height_mm"] = 45
    assert call(board)["stack"]["issues"] == ["tool_access"]
    tools["lower"]["height_mm"] = 60
    fit["sample"]["code"] = "L16"
    assert call(board)["stack"]["issues"] == ["sample_identity"]
    fit["sample"]["code"] = "L14"
    fit["sample"].update(_cap(root / "different.step", flats=3.8))
    assert call(board)["stack"]["issues"] == ["socket_limits"]
    fit["sample"]["sha256"] = sample["sha256"]
    assert "error" in call(board)


def test_neighbor_sweep_checks_holes_offsets_both_sides_and_driver_cost(board, tmp_path):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Pnt

    root, cfg, fit, tools, _ = _socket_trial(board, tmp_path)
    # Both boxes meet the sweep but the registered 13 mm openings clear it.
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-10, -10, 0), 20, 20, 4).Solid()
    source = _write(root / "fixture.step", BRepAlgoAPI_Cut(
        plate, BRepPrimAPI_MakeCylinder(6.5, 5).Solid()).Shape())
    below = dict(id="Below", pose=[[1, 0, 0, -72], [0, 1, 0, 18], [0, 0, 1, -49]], **source)
    above = dict(id="Above", pose=[[1, 0, 0, 36], [0, -1, 0, -18], [0, 0, -1, 135]], **source)
    scene = tools["scene"] = dict(basis="two guides", neighbors=[below, above], position_error_mm=.05)
    first = call(board)
    cap = first["stack"]["cap_check"]
    trial, = cap["scene_check"]["trials"]
    assert trial["clear"] and trial["sites_checked"] == 20 and trial["exact_checks"] == 2
    assert trial["bands"][-1]["end_mm"] == pytest.approx(59.2)
    assert cap["lowest_input_cost_driver"] == "ok" and not cap["access_verified"]
    below["pose"][0][3] += .4
    blocked = call(board)
    assert not blocked["jobs"] and "assembly" not in blocked and blocked["stack"]["issues"] == ["tool_access"]
    hit, = blocked["stack"]["cap_check"]["scene_check"]["trials"][0]["hits"]
    assert (hit["plate"], hit["neighbor"], hit["tap"]) == ("Lower", "Below", "Riser_1")
    assert hit["status"] == "blocked" and hit["common_mm3"] > 0
    # With no corridor assumptions both eligible lengths encounter the displaced upper opening.
    del tools["upper"], tools["lower"]
    below["pose"][0][3] = -72
    above["pose"][0][3] += .4
    cfg["stack"]["fastening"]["alternative_thicknesses_mm"] = [8.5]
    blocked = call(board)
    assert not blocked["jobs"] and not blocked["stock_screen"]["trials"][0]["candidates"]
    trials = blocked["stack"]["cap_check"]["scene_check"]["trials"]
    assert len(trials) == 2 and all(t["hits"][0]["plate"] == "Upper" for t in trials)
    tools["drivers"].append(dict(tools["drivers"][-1], code="short", straight_mm=4))
    short = call(board)
    assert not short["jobs"]
    last = short["stack"]["cap_check"]["scene_check"]["trials"][-1]
    assert last["stroke_clear"] and not last["clear"]
    obstruction, = last["continuation"]["hits"]
    assert obstruction["neighbor"] == "Above" and obstruction["status"] == "blocked"
    tools["drivers"].extend([dict(tools["drivers"][-1], code=code, cost=cost,
                                  tail=[dict(length_mm=18, diameter_max_mm=10)])
                             for code, cost in (("premium", 5), ("slim", 2))])
    out = call(board)
    cap = out["stack"]["cap_check"]
    assert cap["common_drivers"] == ["premium", "slim"] and cap["lowest_input_cost_driver"] == "slim"
    assert out["jobs"] == first["jobs"] and not out["production_release"]
    scene["neighbors"][0]["sha256"] = "0"*64
    assert "error" in call(board)


def test_exit_continues_head_through_the_neck_and_outside_the_last_band():
    pytest.importorskip("OCP")
    from cadmcp.learn.tool_neighbors import _continuation

    bands = [dict(start_mm=0, end_mm=31, diameter_mm=11), dict(start_mm=31, end_mm=47, diameter_mm=6),
             dict(start_mm=47, end_mm=93, diameter_mm=15), dict(start_mm=93, end_mm=106, diameter_mm=8)]
    assert list(_continuation(bands, 120)) == [(0, 31, 47), (2, 93, 120)]
    assert list(_continuation(bands, 39)) == [(0, 31, 39)]


def _workpieces(request, root):
    from pathlib import Path

    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from test_station_input import slides

    def part(name, length, width, x, y):
        shape = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -width/2, 0), length, width, 8).Solid()
        return dict(_write(root / (name + ".step"), shape), name=name, pose_basis="single datum",
                    transform=[1, 0, 0, 0, 1, 0, 0, 0, 1, x/1000, y/1000, 0, 1, 0, 0, 0])

    flow = Path(request["process"])
    flow.write_bytes(slides(actions=["复检", "要求节拍≤4.5秒", "上料储料时间≥2分钟", "3组检测模块", "兼容2款规格"]))
    request["process_sha256"] = _sha256(flow)
    cfg = request["board"]
    for field in ("active", "envelope_x_mm", "envelope_y_mm"):
        del cfg[field]
    cfg["max_width_mm"] = 100
    cfg["product_row"] = dict(basis="XY trial", datum_xy_mm=[0, 3], process_x_along=["X", "Y"],
                              edge_allowance_mm=.3, span_increment_mm=1, offsets_xy_mm=[],
                              variants=[part("A", 68, 26, 0, 0), part("B", 74, 28, .6, 3)])
    return cfg, part


def test_traverse_reorders_only_with_permission_and_rechecks_changed_product(board, tmp_path):
    root = tmp_path / "ws"
    cfg, part = _workpieces(board, root)
    board["service"].pop("count_anchor")
    board["service"]["cases"][0].update(return_ms=2000, autonomous_ms=15200)
    cfg.update(max_length_mm=400, min_gap_mm=5, gap_loss_mm=1)
    cfg["traverse"] = dict(basis="synthetic slide", order="reorder_allowed", speed_mm_s=140,
                           acceleration_mm_s2=500, settle_ms=80, usable_stroke_mm=180, end_allowance_mm=9)
    result = call(board)
    row = result["product_row"]
    assert result["service"]["excludes_traverse"] and row["active"] == 4
    x, y = row["options"]
    assert x["issues"] == ["axis_stroke", "axis_cycle"] and not y["issues"]
    assert y["traverse"] == result["board"]["traverse"]
    motion = y["traverse"]
    assert motion["selected"] == 1 and not motion["timing_verified"] and not motion["path_verified"]
    assert motion["max_travel_in_budget_mm"] == pytest.approx(89.6) and motion["required_stroke_mm"] == 138
    seq, alt = motion["alternatives"]
    assert seq["legs"][-1] == dict(start=4, end=1, delta_mm=-120, profile="trapezoidal",
                                   travel_ms=1138, handler_ms=4718, slack_ms=-218)
    assert alt["stations"] == [1, 3, 4, 2] and alt["slack_ms"] == 68
    assert [leg["travel_ms"] for leg in alt["legs"]] == [852, 566, 852, 566]
    assert seq["travel_per_round_mm"] == alt["travel_per_round_mm"] == 240
    assert result["jobs"][0]["part"]["parameters"]["Pitch"] == 40
    cfg["traverse"]["order"] = "sequential"
    stopped = call(board)
    assert not stopped["jobs"] and stopped["product_row"]["options"][1]["issues"] == ["axis_cycle"]
    cfg["traverse"].update(order="reorder_allowed", usable_stroke_mm=137.999)
    stopped = call(board)
    assert not stopped["jobs"] and stopped["product_row"]["options"][1]["issues"] == ["axis_stroke"]
    cfg["traverse"]["usable_stroke_mm"] = 180
    cfg["product_row"]["variants"][0] = part("centered", 68, 26, 0, 3)
    cfg["product_row"]["variants"][1] = part("narrow", 74, 22, .6, 3)
    narrow = call(board)
    assert narrow["jobs"][0]["part"]["parameters"]["Pitch"] == 36
    assert narrow["board"]["traverse"]["required_stroke_mm"] == 126
    cfg["product_row"]["variants"][1] = part("wide", 74, 42, .6, 3)
    wide = call(board)
    assert not wide["jobs"] and wide["product_row"]["options"][1]["issues"] == ["axis_cycle"]


def test_axis_move_boundaries_and_closed_visits():
    from fractions import Fraction
    from cadmcp.row_traverse import RowTraverse, _move, screen_traverse

    assert _move(Fraction(36), Fraction(180), Fraction(900)) == ("triangular", 400)
    assert _move(Fraction("36.00000001"), Fraction(180), Fraction(900)) == ("trapezoidal", 401)
    assert _move(Fraction("9.00000001"), Fraction(180), Fraction(900)) == ("triangular", 201)
    axis = RowTraverse(basis="trial", speed_mm_s=180, acceleration_mm_s2=900, settle_ms=0,
                       usable_stroke_mm=1000, end_allowance_mm=0, order="reorder_allowed")
    service = dict(handler_free_ms=40, pitch_limit_ms=440, process_complete_ms=400)
    for count in range(2, 25):
        travel = screen_traverse(axis, Fraction("14.5"), count, service)
        assert travel["max_travel_in_budget_mm"] == 36
        assert travel["selected"] == int(count > 3)
        leg_list = travel["alternatives"][travel["selected"]]["legs"]
        assert sorted(b["start"] for b in leg_list) == list(range(1, count+1))
        assert [b["end"] for b in leg_list] == [b["start"] for b in leg_list[1:]+leg_list[:1]]
        assert sum(b["delta_mm"] for b in leg_list) == 0
        assert max(abs(b["delta_mm"]) for b in leg_list) <= 29
    assert screen_traverse(axis, 11, 6, dict(service, pitch_limit_ms=900))["selected"] == 0
    slow = screen_traverse(axis, 10, 5, dict(service, pitch_limit_ms=10))
    assert slow["selected"] is None and slow["issues"] == ["axis_cycle", "nest"]


def _axis_study(board, root):
    face = _module(root/"carriage.step", pitch=42)
    tool = _module(root/"tool.step", pitch=43)
    rating = dict(carriage=face, speed_mm_s=120, acceleration_mm_s2=400, usable_stroke_mm=180,
                  settle_ms=100, payload_kg=4, peak_n=6, peak_duration_ms=400, continuous_n=4,
                  position_error_mm=.04)
    review = dict(basis="test", cost_basis="installed", safety_checks=["moment"], options=[])

    def value(n):
        return dict(value=n, evidence="trial")

    ratings = {}

    def add(name, cost, risk=1, make=1, fit=1, **changes):
        ratings[name] = dict(rating, **changes)
        checks = {k: dict(status="pass", evidence="test") for k in (
            "function", "interface", "manufacturable", "installable", "moment")}
        review["options"].append(dict(model=name, source="test", checks=checks, residual_risk=value(risk),
                                      total_cost_minor=value(cost), manufacturing_difficulty=value(make),
                                      installation_difficulty=value(fit)))

    add("payload", 11, payload_kg=2.94)
    add("access", 13, carriage=_module(root/"small.step", pitch=30))
    add("stroke", 17, usable_stroke_mm=100)
    add("cycle", 19, speed_mm_s=35)
    add("peak", 23, peak_n=4.5)
    add("duration", 29, peak_duration_ms=250)
    add("thermal", 31, continuous_n=3.1)
    add("position", 37, position_error_mm=.06)
    add("risk", 41, risk=2)
    add("expensive", 83)
    add("manufacture", 67, make=2)
    add("install", 67, fit=2)
    add("chosen", 67)
    board["service"]["cases"][0].update(return_ms=1900, autonomous_ms=15500)
    req = board["board"]["drive"] = dict(
        basis="horizontal", order="reorder_allowed", end_allowance_mm=10,
        payload_kg=3, resistance_n=2, force_factor=1.5, position_budget_mm=.08, other_error_mm=.03,
        adapter=dict(part_no="AP", material="AL6061", tool=tool, thickness_mm=9, stock_increment_mm=4,
                     passage_mm=5.5, access_radius_mm=5, minimum_land_mm=2, max_length_mm=76, max_width_mm=72),
        ratings=ratings, review=review)
    return req


def test_drive_handles_all_directions_and_follows_four_priorities(board, tmp_path):
    root = tmp_path / "ws"
    cfg, _ = _workpieces(board, root)
    board["service"].pop("count_anchor")
    cfg.update(max_length_mm=400, min_gap_mm=5, gap_loss_mm=1)
    req = _axis_study(board, root)
    result = call(board)
    drive = result["drive"]
    trials = drive["trials"]
    assert drive["selected"] == "chosen" and not drive["issues"]
    assert not drive["purchase_authorized"] and not drive["production_release"]
    assert drive["direction"] == "Y" and result["product_row"]["options"][0]["issues"] == ["drive_selection"]
    assert drive["traverse"]["selected"] == 1 and len(result["jobs"]) == 1
    assert trials["access"]["issues"] == ["driver_access"]
    assert trials["position"]["issues"] == ["axis_position"]
    assert trials["payload"]["issues"] == ["axis_payload"]
    for model, issue in [("stroke", "axis_stroke"), ("cycle", "axis_cycle"), ("peak", "axis_peak"),
                         ("duration", "peak_duration"), ("thermal", "axis_rms")]:
        assert issue in trials[model]["by_direction"]["Y"]["issues"]
    assert [list(r["excluded"]) for r in drive["comparison"]["comparisons"]] == [
        ["risk"], ["expensive"], ["manufacture"], ["install"]]
    study = trials["chosen"]
    assert study["payload_bound_kg"] == pytest.approx(3.081648)
    assert study["peak_bound_n"] == pytest.approx(1.5*(2+.4*3.081648))
    trip = drive["traverse"]["alternatives"][1]
    assert trip["rms_bound_n"] == pytest.approx(math.sqrt((600*study["peak_bound_n"]**2+3900*9)/4500))
    assert drive["job"]["part"]["parameters"]["SlidePitch"] == 42
    assert drive["job"]["drawing"]["title_block"]["designer"] == "AI"
    req["review"]["options"][-1].pop("total_cost_minor")
    blocked = call(board)
    assert not blocked["jobs"] and blocked["drive"]["issues"] == ["incomplete_comparison"]
    assert "job" not in blocked["drive"]
    req["adapter"]["tool"]["sha256"] = "0"*64
    assert "error" in call(board)


def _moving_load(board, root):
    cfg, part = _workpieces(board, root)
    board["service"].pop("count_anchor")
    cfg.update(max_length_mm=400, min_gap_mm=5, gap_loss_mm=1)
    row = cfg["product_row"]
    cap = part("cap", 12, 12, 0, 3)
    cap["transform"][11] = .012
    row["shared"] = [cap]
    drive = _axis_study(board, root)
    del drive["payload_kg"]
    drive["ratings"]["payload"]["carriage"] = _module(root/"light.step", pitch=46)

    def evidence(item):
        return dict(material="AL6061", sha256=item["sha256"], density_upper_kg_m3=2750,
                    volume_allowance_percent=1, basis="uniform test piece")

    drive["payload_from_steps"] = dict(
        single_product=True, basis="one product with cap, holder and cables", additional_upper_kg=2.64,
        products={v["name"]: evidence(v) for v in [*row["variants"], cap]},
        tool=evidence(drive["adapter"]["tool"]), adapter_density_upper_kg_m3=2750,
        adapter_volume_allowance_percent=1)
    return drive


def test_step_payload_reselects_axis_and_regenerates_holes(board, tmp_path):
    req = _moving_load(board, tmp_path/"ws")
    a = call(board)["drive"]
    load = a["payload"]
    assert a["selected"] == "payload" and load["governing_variants"] == ["B"]
    assert load["products"]["B"]["volume_mm3"] == pytest.approx(74*28*8)
    assert load["tool"]["volume_mm3"] == pytest.approx(24*52*44 - 2*math.pi*4*(12+1.2/3))
    fixed = 2.64 + load["tool"]["upper_kg"] + .0032
    assert load["common_upper_kg"] == pytest.approx(fixed)
    assert load["by_variant_kg"] == pytest.approx({"A": fixed+.039285, "B": fixed+.04604})
    trial = a["trials"]["payload"]
    assert trial["adapter"]["blank_upper_kg"] == pytest.approx(.089991)
    assert a["trials"]["chosen"]["adapter"]["blank_upper_kg"] == pytest.approx(.083992)
    assert trial["payload_bound_kg"] == pytest.approx(fixed+.04604+.089991)
    assert trial["payload_margin_kg"] > 0
    assert a["job"]["part"]["parameters"]["SlidePitch"] == 46
    req["payload_from_steps"]["products"]["A"].update(material="SUS304", density_upper_kg_m3=8000)
    b = call(board)["drive"]
    assert b["payload"]["governing_variants"] == ["A"]
    assert b["trials"]["payload"]["issues"] == ["axis_payload"]
    assert b["trials"]["payload"]["payload_margin_kg"] < 0
    assert b["selected"] == "chosen" and b["job"]["part"]["parameters"]["SlidePitch"] == 42
    req["payload_kg"] = 3.2
    c = call(board)["drive"]
    assert c["payload"]["applied_kg"] == 3.2 and c["payload"]["computed_kg"] < 3.2
    req["payload_kg"] = .1
    req["payload_from_steps"]["additional_upper_kg"] = 5
    blocked = call(board)
    assert blocked["drive"]["payload"]["applied_kg"] > 5
    assert "job" not in blocked["drive"] and not blocked["jobs"]


def test_step_payload_requires_complete_revision_bound_sources(board, tmp_path):
    from cadmcp.line_plan import ProcessLine

    drive = _moving_load(board, tmp_path/"ws")
    load = drive.pop("payload_from_steps")
    with pytest.raises(ValueError, match="total payload"):
        ProcessLine(**board)
    drive["payload_from_steps"] = load
    load["single_product"] = False
    with pytest.raises(ValueError, match="one product"):
        ProcessLine(**board)
    load["single_product"] = True
    drive["payload_kg"] = 3
    cap = load["products"].pop("cap")
    assert "error" in call(board)
    load["products"]["cap"] = cap
    for item in (load["tool"], load["products"]["A"]):
        original = item["sha256"]
        item["sha256"] = "0"*64
        assert "error" in call(board)
        item["sha256"] = original
    cap.update(material="Al6061", density_upper_kg_m3=2600)
    assert "error" in call(board)
    cap["density_upper_kg_m3"] = 2750
    board["board"]["product_row"]["shared"][0]["transform"][11] = 0
    assert "error" in call(board)


def _moment_study(req):
    req["moments"] = dict(basis="horizontal test", product_datum_mm=[0, 0, 20],
                           additional_center_mm=[0, 0, 40], additional_half_span_mm=[0, 0, 0],
                           resistance_at_mm=[0, 0, 0], arm_error_mm=0, gravity_m_s2=10)
    for rating in req["ratings"].values():
        rating["moments"] = dict(basis="synthetic catalog", reference_mm=[0, 0, 0],
                                 static_nm=[1, 1, 1], dynamic_nm=[1, 1, 1],
                                 interaction="sum_absolute_ratios")


def test_axis_moments_screen_lighter_variant_before_cost(board, tmp_path):
    req = _moving_load(board, tmp_path/"ws")
    _moment_study(req)
    # Both individual moments are below the rating, but together they exceed the limit.
    req["ratings"]["payload"]["moments"]["dynamic_nm"] = [.0005, .08, 1]
    result = call(board)
    drive = result["drive"]
    assert drive["selected"] == "chosen"
    assert drive["job"]["part"]["parameters"]["SlidePitch"] == 42
    cheap = drive["trials"]["payload"]
    assert cheap["payload_margin_kg"] > 0
    route = cheap["by_direction"]["Y"]
    assert route["issues"] == ["axis_dynamic_moment"] and route["selected"] is None
    moments = route["moments"]
    assert drive["payload"]["governing_variants"] == ["B"]
    assert moments["governing_variants"]["static"] == "A"
    assert moments["products"]["A"]["initial_center_mm"] == pytest.approx([3, 0, 24])
    assert moments["products"]["B"]["initial_center_mm"] == pytest.approx([0, .6, 24])
    assert moments["products"]["cap"]["initial_center_mm"] == pytest.approx([0, 0, 36])
    assert 31 < moments["tool"]["center_mm"][2] < 32
    a, b = (moments["by_variant"][k] for k in ("A", "B"))
    assert a["static"]["bound_nm"] == pytest.approx([0, .039285*3*10*1.5/1000, 0])
    assert a["dynamic"]["passed"] and not b["dynamic"]["passed"]
    assert max(b["dynamic"]["ratios"]) < 1 < b["dynamic"]["utilization"]
    assert b["dynamic"]["bound_nm"][2] == pytest.approx(.04604*.6*.4*1.5/1000)
    for r in req["ratings"].values():
        r["moments"]["static_nm"] = [1, .0006, 1]
    fail = call(board)
    assert not fail["jobs"] and "job" not in fail["drive"]
    assert "axis_static_moment" in fail["drive"]["trials"]["chosen"]["by_direction"]["Y"]["issues"]


def test_axis_moments_follow_path_orientation_and_force_arm(board, tmp_path):
    req = _moving_load(board, tmp_path/"ws")
    _moment_study(req)
    board["board"]["product_row"]["offsets_xy_mm"] = [[0, 2], [0, -1]]
    req["moments"].update(arm_error_mm=.25, additional_half_span_mm=[1, 2, 3],
                          resistance_at_mm=[0, 6, 12])
    req["payload_kg"] = 3.1
    req["ratings"]["chosen"]["moments"]["reference_mm"] = [0, 1, -5]
    drive = call(board)["drive"]
    trial = drive["trials"]["chosen"]["by_direction"]
    x, y = (trial[k]["moments"] for k in ("X", "Y"))
    assert x["products"]["A"]["arm_bound_mm"] == pytest.approx([.25, 5.25, 29.25])
    assert y["products"]["A"]["arm_bound_mm"] == pytest.approx([4.25, 1.25, 29.25])
    assert y["additional"]["upper_kg"] == pytest.approx(2.64+3.1-drive["payload"]["computed_kg"])
    assert y["additional"]["arm_bound_mm"] == pytest.approx([1.25, 3.25, 48.25])
    case = y["by_variant"]["B"]
    fx, fy, fz = case["first_moment_bound_kg_mm"]
    assert case["dynamic"]["bound_nm"] == pytest.approx([
        1.5*10*fy/1000, 1.5*(10*fx+.4*fz+2*17.25)/1000, 1.5*(.4*fy+2*5.25)/1000])


def test_moment_recovery_tests_all_variants_and_requires_new_selection(board, tmp_path):
    req = _moving_load(board, tmp_path/"ws")
    _moment_study(req)
    q = req["moments"]
    q.update(product_datum_mm=[0, 8, 20], alternate_datums_mm=[[0, 12, 20], [0, 0, 20], [0, -1, 20]])
    for rating in req["ratings"].values():
        rating["moments"]["static_nm"] = [.001, 1, 1]
    held = call(board)
    assert not held["jobs"] and "job" not in held["drive"]
    check = held["drive"]["trials"]["payload"]["by_direction"]["Y"]["moments"]
    adj = check["adjustment"]
    assert not adj["applied"] and adj["requires_replan"]
    assert adj["best_for_review"] == 1 and adj["alternatives"][0]["issues"]
    assert check["products"]["cap"]["initial_center_mm"][1] == 8
    q.update(product_datum_mm=adj["alternatives"][1]["product_datum_mm"], alternate_datums_mm=[])
    replay = call(board)["drive"]
    assert replay["selected"] == "payload"
    m = replay["traverse"]["moments"]
    assert m["products"]["cap"]["initial_center_mm"][1] == pytest.approx(0, abs=1e-10)
    assert m["peak_utilization"] == pytest.approx(adj["alternatives"][1]["peak_utilization"])
    assert "adjustment" not in m


def test_moments_reject_partial_ratings_or_missing_registered_load(board, tmp_path):
    from cadmcp.line_plan import ProcessLine

    req = _moving_load(board, tmp_path/"ws")
    _moment_study(req)
    req["ratings"]["chosen"].pop("moments")
    with pytest.raises(ValueError, match="every axis"):
        ProcessLine(**board)
    req.pop("moments")
    with pytest.raises(ValueError, match="every axis"):
        ProcessLine(**board)
    _moment_study(req)
    req.pop("payload_from_steps")
    req["payload_kg"] = 3
    with pytest.raises(ValueError, match="registered STEP masses"):
        ProcessLine(**board)


def _transfer(board, root):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    req = _moving_load(board, root)
    _moment_study(req)
    row = board["board"]["product_row"]
    row["process_x_along"] = ["Y"]
    row["variants"][0]["transform"][10] = .003
    req["moments"]["product_datum_mm"] = [0, 0, 67]

    def item(name, size, at):
        shape = BRepPrimAPI_MakeBox(gp_Pnt(*(-d/2 for d in size)), *size).Solid()
        return dict(_write(root/(name+".step"), shape), name=name, pose_basis="registered test",
                    transform=[1, 0, 0, 0, 1, 0, 0, 0, 1, *(d/1000 for d in at), 1, 0, 0, 0])

    req["transfer"] = dict(
        basis="horizontal test", stroke_mid_x_mm=0, gap_mm=.5,
        install_y_mm=[-20, 20], install_z_mm=[-72, -55],
        obstacles=[item("stop", (3, 4, 4), (0, -40, -62))],
        jaws=dict(basis="pads included", stroke_each_mm=5, minimum_patch_mm2=30,
                  negative=item("left", (2, 20, 4), (-18, 0, 71)),
                  positive=item("right", (2, 20, 4), (18, 0, 71))))
    return req


def test_transfer_excludes_mid_travel_collision_and_replans(board, tmp_path):
    req = _transfer(board, tmp_path/"ws")
    req["moments"].update(product_datum_mm=[0, 15, 67], alternate_datums_mm=[
        [0, 14, 67], [0, 0, 67], [0, 25, 67], [0, 0, 47], [60, 0, 67]])
    held = call(board)
    drive = held["drive"]
    assert not held["jobs"] and "job" not in drive
    route = drive["trials"]["payload"]["by_direction"]["Y"]
    finding = route["transfer"]["failures"][0]
    assert finding["moving"] == "adapter_stock" and finding["against"] == "stop"
    assert finding["offset_mm"] == 0 and finding["common_mm3"] == pytest.approx(48)
    assert "transfer_blocked" in route["issues"]
    adj = route["moments"]["adjustment"]
    assert adj["best_for_review"] == 1 and not adj["applied"]
    alts = adj["alternatives"]
    assert "transfer_blocked" in alts[0]["issues"]
    assert "transfer_installation" in alts[2]["issues"]
    assert "transfer_blocked" in alts[3]["issues"]
    vertical = alts[3]["transfer"]["vertical"]
    assert vertical["signed_gap_mm"] == pytest.approx(-6)
    assert vertical["raise_group_by_mm"] == 7 and not vertical["applied"]
    assert "transfer_stroke" in alts[4]["issues"]
    req["moments"].update(product_datum_mm=alts[1]["product_datum_mm"], alternate_datums_mm=[])
    result = call(board)
    assert result["jobs"] and result["drive"]["selected"] == "payload"
    path = result["drive"]["traverse"]["transfer"]
    assert path["carriage_yz_mm"] == [0, -67] and not path["issues"]
    assert path["grips"]["A"]["stroke_mm"] == pytest.approx([4, 4])
    assert path["grips"]["B"]["stroke_mm"] == pytest.approx([3, 3])
    assert path["grips"]["A"]["contact_mm2"] == pytest.approx([80, 80])
    assert path["clear_pairs_lower_bound_mm"] > .5
    assert not path["grips"]["A"]["holding_force_verified"] and not path["production_release"]


def test_jaw_travel_area_center_and_source_binding(board, tmp_path):
    req = _transfer(board, tmp_path/"ws")
    jaws = req["transfer"]["jaws"]

    def rejected(reason):
        out = call(board)
        assert not out["jobs"]
        assert reason in out["drive"]["trials"]["payload"]["by_direction"]["Y"]["issues"]

    jaws["stroke_each_mm"] = 3.5
    rejected("jaw_travel")
    jaws.update(stroke_each_mm=5, minimum_patch_mm2=90)
    rejected("jaw_patch")
    jaws["minimum_patch_mm2"] = 30
    jaws["negative"]["transform"][9] = -.0185
    rejected("jaw_center")
    jaws["negative"]["transform"][9] = -.018
    jaws["positive"]["sha256"] = "a"*64
    assert "error" in call(board)


def test_transfer_fails_closed_for_inconclusive_sweep_and_unsupported_pose(board, tmp_path, monkeypatch):
    from cadmcp.learn import shim_entry
    from cadmcp.line_plan import ProcessLine

    req = _transfer(board, tmp_path/"ws")
    req["transfer"]["obstacles"][0]["transform"][10] = -.025
    monkeypatch.setattr(shim_entry, "_support_path", lambda *args: dict(status="unresolved"))
    held = call(board)
    assert not held["jobs"]
    assert "transfer_unresolved" in held["drive"]["trials"]["payload"]["by_direction"]["Y"]["issues"]
    board["board"]["product_row"]["offsets_xy_mm"] = [[1, 0]]
    with pytest.raises(ValueError, match="fixed product pose"):
        ProcessLine(**board)
    board["board"]["product_row"]["offsets_xy_mm"] = []
    req.pop("moments")
    with pytest.raises(ValueError, match="requires a moment study"):
        ProcessLine(**board)


def _holding(board, root):
    req = _transfer(board, root)
    jaws = req["transfer"]["jaws"]
    jaws["holding"] = dict(
        basis="trial", pads_sha256=[jaws[k]["sha256"] for k in ("negative", "positive")],
        products={p["name"]: dict(sha256=p["sha256"], basis="test", friction_min=.3, mean_limit_mpa=1)
                  for p in board["board"]["product_row"]["variants"]},
        split_y_mm=0, pressure_mpa=[.42, .55], projection_mm=36, load_factor=1.8, stop_accel_mm_s2=2400,
        hold_seconds=25, center_error_mm=0, arm_loss_mm=0, usable_area_fraction=.8)
    for name, r in req["ratings"].items():
        r["gripper"] = dict(model="test-"+name, basis="synthetic", convention="symmetric_pair_total",
                            pressure_mpa=[.35, .6], projection_limit_mm=45, stroke_each_mm=5,
                            minimum_n=24, maximum_n=48, retention=dict(basis="test", minimum_n=18, seconds=40))
    return req


def _lift(board, root):
    req = _holding(board, root)
    board["service"]["cases"][0]["return_ms"] = 1750
    req["transfer"]["lift"] = dict(basis="top exchange", drop_mm=6, end_allowance_mm=1.5,
                                   moving_hardware_kg=.4, resistance_n=1.2, other_unload_ms=195, other_load_ms=0)
    for r in req["ratings"].values():
        r["lift"] = dict(model="Z", basis="test", usable_stroke_mm=22, speed_mm_s=150,
                         acceleration_mm_s2=1500, settle_ms=8, open_ms=25, close_ms=25,
                         working_n=28, carriage_normal_limit_n=90,
                         retention=dict(basis="test", stop_accel_mm_s2=3000, stopping_n=36,
                                        holding_n=24, hold_seconds=30))
    return req


def test_lift_retimes_each_visit_and_checks_joint_loads(board, tmp_path):
    req = _lift(board, tmp_path/"ws")
    result = call(board)
    route = result["drive"]["traverse"]
    lift = route["lift"]
    timing = lift["timing"]
    assert timing["travel_ms"] == 127 and len(timing["sequence"]) == 8
    assert (timing["unload_ms"], timing["load_ms"], timing["added_ms"]) == (515, 1000, 15)
    assert timing["occupied_ms"] == result["service"]["process_complete_ms"]+15
    assert timing["handler_before_x_ms"] == result["service"]["handler_free_ms"]+15
    assert lift["moving_mass_kg"] == pytest.approx(.4+.0032+.04604)
    assert lift["forces"]["stopping"]["required_n"] == pytest.approx(1.5*(13*lift["moving_mass_kg"]+1.2))
    loss = route["transfer"]["holding"]["by_variant"]["A"]["lift_air_loss"]
    assert loss["load_bound_n"] == pytest.approx([0, 0, 1.8*(.039285+.0032)*13])
    assert "lifting" in route["moments"]["governing_variants"]
    req["transfer"]["lift"]["other_load_ms"] = 3000
    blocked = call(board)["drive"]
    assert "job" not in blocked
    assert "axis_cycle" in blocked["trials"]["payload"]["by_direction"]["Y"]["issues"]


def test_lift_blocks_brake_hold_and_grip_independently(board, tmp_path):
    req = _lift(board, tmp_path/"ws")
    req["ratings"]["payload"]["lift"].pop("retention")
    req["ratings"]["chosen"]["lift"]["retention"]["stop_accel_mm_s2"] = 100000
    for key, r in req["ratings"].items():
        if key not in ("payload", "chosen"):
            r["lift"].update(usable_stroke_mm=8.5, working_n=2.5, carriage_normal_limit_n=6)
            r["lift"]["retention"].update(stopping_n=2.5, holding_n=2.5, hold_seconds=24)
    drive = call(board)["drive"]
    trials = drive["trials"]
    assert "job" not in drive and "lift_retention_unknown" in trials["payload"]["issues"]
    assert "grip_lift_air_loss" in trials["chosen"]["by_direction"]["Y"]["issues"]
    assert {"lift_stroke", "lift_working", "lift_carriage_normal", "lift_stopping", "lift_holding",
            "lift_hold_duration"} <= set(trials["expensive"]["issues"])


def test_lift_detects_intermediate_station_and_relative_collision(board, tmp_path):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    root = tmp_path/"ws"
    req = _lift(board, root)
    tr = req["transfer"]
    tr["lift"]["drop_mm"] = 12
    tr["obstacles"][0]["transform"][10] = -.09
    route = call(board)["drive"]["traverse"]
    x = route["transfer"]["vertical"]["station_x_mm"][1]
    stop = tr["obstacles"][0]
    # An 8 mm thick part clears this obstacle at both end poses.
    stop.update(_write(root/"mid.step", BRepPrimAPI_MakeBox(gp_Pnt(-.5, -.5, -.5), 1, 1, 1).Solid()))
    stop["transform"][9:12] = [x/1000, .025, -.002]
    blocked = call(board)["drive"]
    assert "job" not in blocked
    path = blocked["trials"]["payload"]["by_direction"]["Y"]["transfer"]
    assert any(f["scope"] == "world_z" and f["station_x_mm"] == x and f["status"] == "blocked"
               and f["moving"] == "product/A" for f in path["failures"])
    tr["lift"]["drop_mm"] = 18
    path = call(board)["drive"]["trials"]["payload"]["by_direction"]["Y"]["transfer"]
    assert path["vertical"]["lower_signed_gap_mm"] < 0
    assert any(f["scope"] == "relative_z" and f["against"] == "tool" for f in path["failures"])


def test_lift_rejects_partial_rating_or_unallocated_hardware(board, tmp_path):
    from cadmcp.row_drive import AxisStudy

    req = _lift(board, tmp_path/"ws")
    req["transfer"]["lift"]["moving_hardware_kg"] = 3
    with pytest.raises(ValueError, match="mass budget"):
        AxisStudy(**req)
    req["ratings"]["chosen"].pop("lift")
    with pytest.raises(ValueError, match="lift ratings"):
        AxisStudy(**req)


def _handoff(board, root):
    req = _lift(board, root)
    _stack(board, root)
    board["service"]["cases"][0]["return_ms"] = 1500
    row = board["board"]["product_row"]
    row["rest"] = dict(basis="three-contact test", material="AL6061", part_no="REST-2",
                       pad_diameter_mm=4.5, pad_height_mm=3.5, base_thickness_mm=7, inset_mm=2.4,
                       passage_mm=9, clearance_loss_mm=.12, min_land_mm=1.2, pad_error_mm=.15,
                       minimum_depth_mm=.9, minimum_margin_mm=1.6, pitch_xy_mm=[2, 1], compact_step_mm=4)
    req["moments"]["product_datum_mm"][2] = -110
    tr = req["transfer"]
    tr["install_z_mm"] = [110, 110]
    tr["obstacles"][0]["transform"][10] = -.2
    for k in ("negative", "positive"):
        tr["jaws"][k]["transform"][11] = -.106
    tr["lift"]["drop_mm"] = 19
    return req


def test_handoff_registers_y_row_loads_and_rechecks_occupied_neighbors(board, tmp_path):
    req = _handoff(board, tmp_path/"ws")
    result = call(board)
    route = result["drive"]["traverse"]
    contact = route["transfer"]["handoff"]
    assert not contact["failed_checks"] and not contact["load_verified"]
    assert contact["contact_z_mm"] == -19 and contact["deck_z_mm"] == -29.5
    assert contact["occupied_top_z_mm"] == pytest.approx(1)
    assert contact["overhead_gap_mm"] == pytest.approx(1)
    assert sum(contact["gravity_reactions_at_pad_centers_n"]["A"]) == pytest.approx((.039285+.0032)*10)
    assert min(contact["gravity_reactions_at_pad_centers_n"]["B"]) > 0
    window = route["alternatives"][route["selected"]]["drop_window"]
    assert window["has_overlap"] and not window["applied"]
    assert window["sufficient_for_overflight_mm"] == 19 and window["max_for_stroke_and_time_mm"] == 19
    rest = result["product_row"]["options"][0]["rest"]
    assert rest["rotation_deg"] == 90 and rest["stock"]["axis"] == "x"
    assert rest["size_xy_mm"][0] == rest["stock"]["chosen_mm"]
    assert rest["pad_land_mm"] >= 1 and not result["production_release"]
    req["transfer"]["lift"]["drop_mm"] = 18
    blocked = call(board)
    assert not blocked["jobs"] and "job" not in blocked["drive"]
    path = blocked["drive"]["trials"]["payload"]["by_direction"]["Y"]["transfer"]
    assert "station_handoff" in path["issues"]
    assert any(v["against"] == "occupied/cap" and v["phase"] == "index" for v in path["failures"])


def test_handoff_holds_on_stack_intrusion_and_limits_recovery_by_timing(board, tmp_path):
    req = _handoff(board, tmp_path/"ws")
    req["transfer"]["obstacles"][0]["transform"][10] = 0.
    for r in req["ratings"].values():
        r["lift"]["speed_mm_s"] = 10
    result = call(board)
    assert not result["jobs"]
    route = result["drive"]["trials"]["payload"]["by_direction"]["Y"]
    assert any(f["against"] == "stack_keepout" and f["phase"] == "installation"
               for f in route["transfer"]["failures"])
    assert all(not r["drop_window"]["has_overlap"] for r in route["alternatives"])


def test_rest_stock_cannot_trim_guides(board, tmp_path):
    from cadmcp.row_rest import RowRest

    row = _guided_row(board, tmp_path/"ws")
    with pytest.raises(ValueError, match="plain three-pad"):
        RowRest(**row["rest"], compact_step_mm=5)


def test_grip_load_reconciles_two_force_conventions_and_actual_patches(board, tmp_path):
    req = _holding(board, tmp_path/"ws")
    result = call(board)["drive"]
    tr = result["traverse"]["transfer"]
    assert result["selected"] == "payload"
    frame = tr["grips"]["A"]["contact_frame"]
    assert frame["center_mm"] == pytest.approx([0, 0, 71])
    assert frame["half_y_mm"] == pytest.approx(5) and frame["half_x_mm"] == pytest.approx(13)
    assert frame["bands"][1][1]["area_mm2"] == pytest.approx(40)
    assert tr["holding"]["status"] == "review_only" and not tr["grips"]["A"]["holding_force_verified"]
    trial = tr["holding"]["by_variant"]["A"]["air_loss"]
    mass = .039285 + .0032
    assert trial["mass_upper_kg"] == pytest.approx(mass)
    assert trial["available_per_finger_n"] == 9
    # The raised cap contributes an inertial moment despite the centered main part.
    assert trial["moment_bound_nmm"] == pytest.approx([0, .165888, 0])
    assert trial["required_per_finger_n"] == pytest.approx(2.16*mass+(18*mass+.165888/13)/.6)
    assert trial["mean_bound_mpa"] == pytest.approx((24+2.16*mass)/(.8*80))
    req["ratings"]["payload"]["gripper"].update(convention="per_finger", minimum_n=12, maximum_n=24,
                                                 retention=dict(basis="per finger", minimum_n=9, seconds=40))
    assert call(board)["drive"]["traverse"]["transfer"]["holding"]["by_variant"]["A"]["air_loss"] == trial


def test_pressure_loss_rejects_cheapest_or_all_and_cannot_borrow_geometry_cache(board, tmp_path):
    req = _holding(board, tmp_path/"ws")
    req["ratings"]["payload"]["gripper"]["retention"]["minimum_n"] = 0
    result = call(board)["drive"]
    assert result["selected"] == "chosen"
    failure = result["trials"]["payload"]["by_direction"]["Y"]["transfer"]["holding"]
    assert failure["issues"] == ["grip_air_loss"]
    assert failure["by_variant"]["B"]["air_loss"]["minimum_half_y_mm"] is None
    for r in req["ratings"].values():
        r["gripper"].pop("retention")
    blocked = call(board)
    assert not blocked["jobs"] and "job" not in blocked["drive"]
    assert "grip_retention_unknown" in blocked["drive"]["trials"]["chosen"]["by_direction"]["Y"]["issues"]


def test_gripper_envelope_and_candidate_datums(board, tmp_path):
    req = _holding(board, tmp_path/"ws")
    req["ratings"]["payload"]["gripper"].update(pressure_mpa=[.48, .6], stroke_each_mm=3,
                                                 projection_limit_mm=32, maximum_n=150,
                                                 retention=dict(basis="test", minimum_n=14, seconds=6))
    result = call(board)["drive"]
    issues = result["trials"]["payload"]["by_direction"]["Y"]["issues"]
    assert set(issues) >= {"grip_pressure_range", "grip_stroke", "grip_projection", "grip_mean_pressure",
                           "grip_hold_duration"}
    req["moments"]["alternate_datums_mm"] = [[0, 6, 67]]
    req["ratings"]["chosen"]["gripper"]["retention"]["minimum_n"] = 6
    tr = call(board)["drive"]["trials"]["chosen"]["by_direction"]["Y"]
    assert not tr["transfer"]["holding"]["issues"]
    assert "grip_air_loss" in tr["moments"]["adjustment"]["alternatives"][0]["issues"]


def test_hold_rejects_mismatched_revisions_unbalanced_patch_and_partial_catalog(board, tmp_path):
    from cadmcp.line_plan import ProcessLine

    req = _holding(board, tmp_path/"ws")
    study = req["transfer"]["jaws"]["holding"]
    study["split_y_mm"] = 1
    result = call(board)
    assert not result["jobs"]
    assert "jaw_contact_unresolved" in result["drive"]["trials"]["chosen"]["by_direction"]["Y"]["issues"]
    study["split_y_mm"] = 0
    study["products"]["A"]["sha256"] = "0"*64
    with pytest.raises(ValueError, match="payload revisions"):
        ProcessLine(**board)
    del study["products"]["A"]
    assert "error" in call(board)
    req["ratings"]["payload"].pop("gripper")
    with pytest.raises(ValueError, match="every candidate"):
        ProcessLine(**board)
    study["pads_sha256"][1] = "0"*64
    with pytest.raises(ValueError, match="both installed pads"):
        ProcessLine(**board)


def test_grip_pad_rework_binds_original_then_checks_full_length_series(board, tmp_path):
    from cadmcp.row_pad import GripPadSeries, _pad

    root = tmp_path/"ws"
    req = _holding(board, root)
    req["moments"]["product_datum_mm"][1] = 7
    for rating in req["ratings"].values():
        rating["gripper"]["retention"]["minimum_n"] = 7
    jaws = req["transfer"]["jaws"]
    spec = jaws["extensions"] = dict(
        basis="fixed finish", candidate="payload", direction="Y", part_no="Replacement", material="AL6061",
        surface_treatment="none", original_length_mm=22, lengths_mm=[27, 34, 46], width_mm=7,
        thickness_mm=3, pitch_mm=12, bore_mm=2.2, pair_mass_budget_kg=.004, density_upper_kg_m3=2750,
        volume_allowance_percent=1)
    pad = _write(root/"pad.step", _pad(GripPadSeries(**spec), 22))
    for key, sign in (("negative", -1), ("positive", 1)):
        jaws[key].update(**pad, transform=[0, 1, 0, 0, 0, sign, sign, 0, 0, sign*.015, 0, .071, 1, 0, 0, 0])
    jaws["holding"]["pads_sha256"] = [pad["sha256"]]*2
    report = call(board)
    drive = report["drive"]
    search = drive["pad_search"]
    assert not report["jobs"] and "job" not in drive
    assert search["requires_replan"] and not search["applied"]
    assert search["trials"][-1]["issues"] == ["pad_mass"]
    assert search["selected_length_mm"] == 27
    assert search["job"]["drawing"]["title_block"]["designer"] == "AI"
    assert search["job"]["part"]["parameters"]["Length"] == search["selected_length_mm"]
    old = drive["trials"]["payload"]["by_direction"]["Y"]["transfer"]["holding"]["by_variant"]["B"]
    assert old["air_loss"]["minimum_half_y_mm"] > 4.9
    assert any(not t["issues"] and t["transfer"]["holding"]["status"] == "review_only" for t in search["trials"])
    req["review"]["options"][0]["checks"]["interface"]["status"] = "unknown"
    assert "job" not in call(board)["drive"]["pad_search"]
    req["review"]["options"][0]["checks"]["interface"]["status"] = "pass"
    spec.update(lengths_mm=[42], pair_mass_budget_kg=.006)
    assert call(board)["drive"]["pad_search"]["job"]["drawing"]["scale"] == 2
    spec["pitch_mm"] = 10
    assert "error" in call(board)


def _axis_plate(root):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    plate = BRepPrimAPI_MakeBox(gp_Pnt(-30, -28, 0), 60, 56, 9).Solid()
    for x, y in [(-21.5, 0), (21.5, 0), (0, -21), (0, 21)]:
        cutter = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(x, y, -1), gp_Dir(0, 0, 1)), 2.75, 11)
        plate = BRepAlgoAPI_Cut(plate, cutter.Shape()).Shape()
    return dict(model="chosen", **_write(root/"adapter.step", plate))


def test_drive_retains_reserve_and_reselects_after_load_checks(board, tmp_path):
    drive = _axis_study(board, tmp_path/"ws")
    drive["order"] = "min_round_travel"
    result = call(board)
    timing = result["drive"]["traverse"]
    route = timing["alternatives"][timing["selected"]]
    assert result["jobs"] and route["max_move_mm"] == 72
    drive["handler_reserve_ms"] = route["handler_slack_ms"] + 1
    stopped = call(board)
    chosen = stopped["drive"]["trials"]["chosen"]["by_direction"]["fixed"]
    assert chosen["selected"] is None and "handler_reserve" in chosen["issues"]


def test_drive_fixed_layout_checks_pairing_and_export(board, tmp_path):
    root = tmp_path / "ws"
    req = _axis_study(board, root)
    adapter = req["adapter"]
    adapter["built"] = _axis_plate(root)
    checked = call(board)["drive"]
    assert checked["direction"] == "fixed" and checked["export_check"]["matched"]
    for info in checked["mount_check"].values():
        assert info["matched"] and not info["contact_load_verified"]
        assert info["contact_area_mm2"] == pytest.approx(24*52-2*math.pi*2.75**2)
    adapter["built"]["model"] = "expensive"
    assert call(board)["drive"]["issues"] == ["adapter_model"]
    adapter["built"]["model"] = "chosen"
    adapter["thickness_mm"] = 10
    mismatch = call(board)["drive"]
    assert mismatch["issues"] == ["adapter_export"] and "job" not in mismatch
    adapter.update(thickness_mm=9, tool=_module(root/"narrow-tool.step", pitch=39, width=14))
    changed = call(board)["drive"]
    assert changed["selected"] == "access" and changed["issues"] == ["adapter_model"]
    del adapter["built"]
    new = call(board)["drive"]
    assert new["trials"]["access"]["adapter"]["access_gaps_mm"] == [2.5, 3]
    assert new["job"]["part"]["parameters"]["SlidePitch"] == 30
    assert new["job"]["part"]["parameters"]["ToolPitch"] == 39
    req["ratings"] = {"chosen": req["ratings"]["chosen"]}
    req["review"]["options"] = req["review"]["options"][-1:]
    fixed = call(board)["drive"]["job"]["part"]["parameters"]
    assert fixed["SlidePitch"] == 42 and fixed["ToolPitch"] == 39
    req["order"] = "sequential"
    result = call(board)
    assert not result["jobs"] and result["drive"]["issues"] == ["no_eligible_option"]


def _axis_trial(board, root):
    drive = _axis_study(board, root)
    drive["ratings"] = {"chosen": drive["ratings"]["chosen"]}
    drive["review"]["options"] = drive["review"]["options"][-1:]
    drive["trial"] = dict(tool_part_no="T", carriage_part_no="C", assembly_part_no="ASSY",
                          block_material="AL6061", basis="trial solids")
    return drive


def test_axis_trial_rejects_two_rims_without_pilot_tips(board, tmp_path):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    root = tmp_path / "ws"
    drive = _axis_trial(board, root)
    for through in (True, False):
        body = BRepPrimAPI_MakeBox(gp_Pnt(-10, -23, -40), 20, 46, 40).Solid()
        for y in (-19, 19):
            for sign in (-1, 1):
                start = gp_Ax2(gp_Pnt(0, y, 1), gp_Dir(0, 0, -1), gp_Dir(sign, 0, 0))
                cut = BRepPrimAPI_MakeCylinder(start, 2, 42 if through else 11, math.pi)
                body = BRepAlgoAPI_Cut(body, cut.Shape()).Shape()
        drive["adapter"]["tool"] = dict(_write(root / "rims.step", body), outward="+z")
        result = call(board)
        assert "2 个圆口、0 个带钻尖盲孔" in result["error"]["message"] and "jobs" not in result


def test_axis_trial_requires_full_solid_not_just_matching_front_pair(board, tmp_path):
    import asyncio
    from cadmcp.gateway import server

    root = tmp_path / "ws"
    drive = _axis_trial(board, root)
    trial = call(board)["drive"]["trial"]
    assert not trial["issues"] and len(trial["jobs"]) == 3 and not trial["production_release"]
    assert trial["jobs"][1]["part"]["parameters"]["Spacing"] == 43
    for block in trial["jobs"][1:]:
        assert block["drawing"]["scale"] == "auto" and block["drawing"]["hole_table"] is True
        plan = plan_part_drawing(DrawingSpec(**block["drawing"]), resolve_part(PartSpec(**block["part"])),
                                 frame_left_mm=25)
        section, = [view for view in plan.views if view.label == "A-A"]
        assert section.origin_on_sheet[0] - section.size_mm[0]/2 > 85  # inverted number cell
    assert trial["blocks"]["tool"]["edge_screen"]["actual_web_mm"] == 2.5
    assert trial["assembly"]["components"][1]["place"]["rotate"] == [180, 0, 90]
    preflight = asyncio.run(server.mcp.call_tool("cad_preflight_sw_queue", {
        "jobs": trial["jobs"], "quantity_per_assembly": True,
        "stations": [dict(assembly=trial["assembly"], drawing=trial["assembly_drawing"])],
    })).structured_content
    assert preflight["status"] == "compiled" and len(preflight["documents"]) == 8
    assert sum(d["operations"].get("hole_table", 0) for d in preflight["documents"]) == 3
    drive["adapter"]["tool"] = _module(root/"thin.step", pitch=43, radius=2.7)
    thin = call(board)["drive"]["trial"]
    assert thin["issues"] == ["tool_edge"] and "jobs" not in thin
    assert thin["blocks"]["tool"]["edge_screen"]["actual_web_mm"] == pytest.approx(1.8)
    drive["adapter"]["tool"] = _module(root/"paired.step", pitch=43, both=True)
    paired = call(board)["drive"]["trial"]
    tool = paired["blocks"]["tool"]
    assert not paired["issues"] and tool["pattern"] == "opposed"
    assert tool["single_end_check"]["rebuilt_only_mm3"] > 0 and tool["source_check"]["matched"]
    assert tool["tip_gap_mm"] == pytest.approx(17.6)
    assert tool["far_centers_assembly_mm"] == [[-21.5, 0, 53], [21.5, 0, 53]]
    assert [f["face"] for f in paired["jobs"][1]["part"]["features"]] == ["left", "right"]
    # One extra notch must still prevent an opposed-block reconstruction.
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.learn.step_pair import _read
    body = _read((root/"paired.step").read_bytes())
    cut = BRepAlgoAPI_Cut(body, BRepPrimAPI_MakeBox(gp_Pnt(10.5, 10, -27), 2, 4, 5).Solid())
    drive["adapter"]["tool"] = dict(_write(root/"notched.step", cut.Shape()), outward="+z")
    rejected = call(board)["drive"]["trial"]
    assert rejected["issues"] == ["tool_profile"] and "assembly" not in rejected
    assert rejected["blocks"]["tool"]["opposed_check"]["rebuilt_only_mm3"] == pytest.approx(30)
    assert rejected["blocks"]["tool"]["pattern"] == "unknown"
    drive["trial"]["assembly_part_no"] = drive["adapter"]["part_no"]
    assert "error" in call(board)


@pytest.mark.parametrize("both", [True, False])
def test_axis_trial_recovers_local_profile_from_all_six_faces(tmp_path, both):
    pytest.importorskip("OCP")
    from cadmcp.axis_trial import _identify
    from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
    from cadmcp.learn.step_pair import _mounted, _read
    from cadmcp.module_board import measure_end

    ref = tmp_path / "block.step"
    _module(ref, pitch=40, both=both)
    body = _read(ref.read_bytes())
    for face, angles in [("+x", (0, 90, 0)), ("-x", (0, -90, 0)), ("+y", (-90, 0, 0)),
                         ("-y", (90, 0, 0)), ("+z", (0, 0, 90)), ("-z", (180, 0, 90))]:
        path = tmp_path / (face + ".step")
        frame = matmul(translate(127, 43, -90), rotate_xyz(*angles))
        _write(path, _mounted(body, frame[:3]))
        data = path.read_bytes()
        block, _ = _identify(measure_end(data, face), _read(data))
        assert block["source_check"]["matched"]
        assert block["pattern"] == ("opposed" if both else "single")
        profile = block["profile"]
        assert [profile[k] for k in ("width", "length", "height", "pitch")] == pytest.approx([24, 52, 44, 40])


@pytest.mark.parametrize("both", [True, False])
def test_axis_trial_matches_captured_poses_exports_and_files(board, tmp_path, both):
    import json
    from pathlib import Path
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.learn.step_pair import _mounted, _read

    root = tmp_path / "ws"
    drive = _axis_trial(board, root)
    if both:
        drive["adapter"]["tool"] = _module(root/"pair.step", pitch=43, both=True)
        drive["ratings"]["chosen"]["carriage"] = _module(root/"slide.step", pitch=42, both=True)
    built = drive["adapter"]["built"] = _axis_plate(root)
    model = root/"test.SLDASM"
    model.write_bytes(b"test")
    path = root/"pose.json"
    capture = dict(structure=str(path), assembly_sha256=_sha256(model), configuration="A")
    snapshot = dict(ok=True, configuration="A", suppressed=[], native_sha256={str(model): _sha256(model)},
                    native=[dict(path=[], definition=str(model)+"|A")], locations=[])
    for name, ref, pose in [
        ("tool", drive["adapter"]["tool"], [[0, 1, 0, 0], [1, 0, 0, 0], [0, 0, -1, 53], [0, 0, 0, 1]]),
        ("carriage", drive["ratings"]["chosen"]["carriage"], translate(0, 0, -44)),
        ("adapter", built, translate(0, 0, 0)),
    ]:
        if both and name != "adapter":
            from cadmcp.opposed_pilots import opposed_solid
            angle = math.degrees(2*math.atan(2/1.2))
            solid = opposed_solid(44, 52, 24, 43 if name == "tool" else 42, 4, 12, angle)
            ref = _write(root/(name+"-export.step"), solid)
            pose = ([[0, 1, 0, 0], [0, 0, -1, 12], [-1, 0, 0, 31], [0, 0, 0, 1]] if name == "tool"
                    else [[0, 0, -1, 12], [0, 1, 0, 0], [1, 0, 0, -22], [0, 0, 0, 1]])
        elif name != "adapter":
            body = _read(Path(ref["file"]).read_bytes())
            ref = _write(root/(name+"-export.step"), _mounted(body, translate(0, 0, 44)[:3]))
        file = root/(name+".SLDPRT")
        file.write_bytes(name.encode())
        capture[name] = dict(native=str(file), native_sha256=_sha256(file), configuration="B",
                             step=ref["file"], sha256=ref["sha256"])
        snapshot["native_sha256"][str(file)] = _sha256(file)
        occurrence = dict(path=[name+"-1"], definition=str(file)+"|B")
        snapshot["native"].append(occurrence)
        snapshot["locations"].insert(0, dict(occurrence, matrix_mm=pose))

    def verify():
        path.write_text(json.dumps(snapshot), encoding="utf8")
        drive["trial"]["capture"] = dict(capture, structure_sha256=_sha256(path))
        return call(board)

    trial = verify()["drive"]["trial"]
    assert trial["capture"]["matched"] and not any(trial["capture"]["overlaps_mm3"].values())
    assert trial["capture"]["axis_errors_mm"] == {"carriage": [0, 0], "tool": [0, 0]}
    assert trial["capture"]["far_errors_mm"] == ({"carriage": [0, 0], "tool": [0, 0]} if both else {})
    capture["tool"]["configuration"] = "wrong"
    assert "error" in verify()
    capture["tool"]["configuration"] = "B"
    snapshot["locations"][0]["matrix_mm"][0][3] = .1
    bad = verify()["drive"]["trial"]
    assert "adapter_pose" in bad["capture"]["errors"] and "jobs" not in bad
    snapshot["locations"][0]["matrix_mm"][0][3] = 0
    capture["tool"].update(step=capture["carriage"]["step"], sha256=capture["carriage"]["sha256"])
    assert "tool_export" in verify()["drive"]["trial"]["capture"]["errors"]
    model.write_bytes(b"changed")
    assert "error" in verify()


def _row_rest(board, root):
    cfg, part = _workpieces(board, root)
    row = cfg["product_row"]
    row["rest"] = dict(basis="static trial", material="AL6061", part_no="REST-3",
                       pad_diameter_mm=4.5, pad_height_mm=3.5, base_thickness_mm=7, inset_mm=2.4,
                       passage_mm=14, clearance_loss_mm=.12, min_land_mm=1.2, pad_error_mm=.15,
                       minimum_depth_mm=.9, minimum_margin_mm=1.6, pitch_xy_mm=[2, 1])
    return row, part


def _guided_row(board, root):
    _stack(board, root)
    row, part = _row_rest(board, root)
    cover = part("cover", 56, 18, 0, 3)
    cover["transform"][11] = -.008
    row.update(shared=[cover], edge_allowance_mm=.6)
    row["rest"].update(shared_contact="cover", pad_diameter_mm=3.5,
        guides=dict(basis="drop vertically", guide_diameter_mm=5, radial_float_mm=.04,
                    projection_above_support_mm=4.4, height_error_mm=.04,
                    minimum_gap_mm=.05, maximum_gap_mm=.38, x_range_mm=[29.84, 29.84],
                    y_range_mm=[10.84, 10.84], pitch_mm=.1, offset_probe_mm=[.6, .6],
                    yaw_probe_deg=2, pose_limit=dict(shift_mm=.6, yaw_deg=2)))
    return row


def _comparison_board(board, root):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    row = _guided_row(board, root)
    for part, length, width in zip(row["variants"], (68, 74), (26, 28), strict=True):
        x, y = (1000*a for a in part["transform"][9:11])
        box = BRepPrimAPI_MakeBox(gp_Pnt(-length/2, -width/2, 0), length, width, 8).Solid()
        axis = gp_Ax2(gp_Pnt(12-x, -1.5-y, 7.9), gp_Dir(0, 0, 1))
        cut = BRepAlgoAPI_Cut(box, BRepPrimAPI_MakeCylinder(axis, 2, 1).Shape()).Shape()
        part.update(_write(root / (part["name"]+"-recess.step"), cut))
    row["probe"] = dict(basis="independent gauge", part_no="D-7", revision="P2", material="AL6061",
                        thickness_mm=6, leg_diameter_mm=4.5, leg_height_mm=26, bore_diameters_mm=[5.5, 7.5],
                        minimum_web_mm=1.2, minimum_gap_mm=.6, position_error_mm=.12, beam_radius_mm=.3,
                        max_recess_mm=.45, channel_error_mm=.012, common_height_error_mm=.07,
                        differential_error_mm=.018, key_limits=dict(required_block_mm=.11, required_gap_mm=.06,
                                                                    height_error_mm=.022))
    return row["probe"]


def test_row_probe_reusable_plate_and_ordered_measurements(board, tmp_path):
    q = _comparison_board(board, tmp_path / "ws")
    q["readings"] = [dict(station=station, variant=name, distances_mm=ab, setup_confirmed=ok)
                     for station, name, ab, ok in [
                         (1, "A", [6.6, 6.5], True), (2, "B", [6.5, 6.6], True), (3, "A", [6.6, None], True),
                         (1, "A", [6.5, 6.5], True), (2, "B", [7.6, 7.5], True), (1, "A", [6.6, 6.5], False),
                         (4, "A", [6.6, 6.5], True), (1, "C", [6.6, 6.5], True)]]
    res = call(board)
    assert len(res["jobs"]) == 3 and len(res["assembly"]["components"]) == 8
    out = res["probe"]
    assert out["issues"] == [] and not out["production_release"] and not out["permanent_component"]
    assert out["assessments"] == ["forward_candidate", "reverse_candidate", "missing_channel",
                                  "indeterminate", "indeterminate", "unconfirmed_setup", "unknown_setup", "unknown_setup"]
    assert out["selected"]["port_xy_mm"][0] == pytest.approx([12, 4.5])
    assert out["placements"][1]["channel_xy_mm"][0] == pytest.approx([4.5, 12])
    assert out["selected"]["variants"]["B"]["delta_mm"] == pytest.approx([.058, .142])
    assert not out["selected"]["key_screen"]["interval_open"]
    assert not out["sensor_verified"] and out["job"]["drawing"]["title_block"]["Quantity"] == "1"
    part = resolve_part(PartSpec(**out["job"]["part"]))
    assert len(part.bosses) == 3 and len(part.holes) == 2


def test_row_probe_withholds_only_auxiliary_job_on_failure(board, tmp_path):
    root = tmp_path / "ws"
    q = _comparison_board(board, root)
    for changes, reason in [
            (dict(differential_error_mm=.08), "no_distinct_pair"),
            (dict(leg_height_mm=18), "overhead_clearance"),
            (dict(leg_diameter_mm=10), "leg_clearance"),
            (dict(built=dict(file=str(root/"cover.step"), sha256=_sha256(root/"cover.step"))), "probe_export_check")]:
        board["board"]["product_row"]["probe"] = q | changes
        res = call(board)
        assert res["jobs"] and res["probe"]["issues"] == [reason]
        assert "job" not in res["probe"] and "assessments" not in res["probe"]


def test_probe_registration_checks_both_parts_and_rejects_mixed_pair(board, tmp_path):
    root = tmp_path / "ws"
    q = _comparison_board(board, root)
    q.update(position_error_mm=.3, registration=dict(
        basis="trial only", pin_diameters_mm=[3.2, 4.1], diametral_clearance_mm=.12,
        axis_error_mm=.012, feature_error_mm=.045, extension_mm=2.4, axial_error_mm=.09,
        pin_deviation_mm=dict(lower=-.018, upper=0), bore_deviation_mm=dict(lower=0, upper=.022)))
    result = call(board)
    out = result["probe"]
    reg = out["registration"]
    assert not out["issues"] and not out["rest_overlap_mm3"]
    assert reg["half_turn_overlap_mm3"] == pytest.approx(2.4*3.141592653589793*(1.6**2+2.05**2))
    assert reg["min_radial_gap_mm"] == pytest.approx(.048)
    assert reg["swapped_radial_block_mm"] == pytest.approx(.37)
    assert .08 < reg["required_position_budget_mm"] <= .3
    assert not reg["retention_verified"] and not out["mechanical_prevention_verified"]
    assert len(result["assembly"]["components"]) == 8
    rest, = [j for j in result["jobs"] if j["part"]["name"] == "StationRest"]
    plate = resolve_part(PartSpec(**out["job"]["part"]))
    seat = resolve_part(PartSpec(**rest["part"]))
    assert len(plate.bosses) == 5 and sum(len(h.instances) for h in seat.holes) == 4
    assert [h.drill for h in seat.holes[1:]] == pytest.approx([3.32, 4.22])
    assert not reg["both_exports_checked"] and not reg["tolerance_verified"]
    assert reg["pins"][0]["pin_limits_mm"] == pytest.approx([3.182, 3.2])
    assert reg["pins"][1]["bore_limits_mm"] == pytest.approx([4.22, 4.242])
    assert any("Φ14孔仅供避让" in n for n in rest["drawing"]["notes"])
    assert "配合公差待核" in out["job"]["drawing"]["notes"][-1]
    drawing = plan_part_drawing(DrawingSpec(**out["job"]["drawing"]), plate, frame_left_mm=25)
    pins = [d for d in drawing.dims if (d.extra or {}).get("pin_center")]
    assert {d.text for d in pins} == {"Φ3.2 高28.4", "Φ4.1 高28.4"}
    from cadmcp.detailing import _view_box
    high = _view_box(next(v for v in drawing.views if v.type == "top"))[3]
    ports = [d for d in drawing.dims if d.ref in {"PortA", "PortB"} and d.kind == "callout"]
    assert len(ports) == 2
    assert all(abs(d.extra["label"]["elbow"][1]-high) >= 9 for d in ports)
    # Callout placement is checked on an outline chosen apart from the coupled size chain.
    outline = dict(rest["part"], parameters=rest["part"]["parameters"] | dict(Length=104, Width=30))
    rest_plan = plan_part_drawing(DrawingSpec(**rest["drawing"]), resolve_part(PartSpec(**outline)), frame_left_mm=25)
    holes = [d for d in rest_plan.dims if d.ref in {"Socket1", "Socket2"} and d.kind == "callout"]
    assert len(holes) == 2
    top = _view_box(next(v for v in rest_plan.views if v.type == "top"))[3]
    assert all(d.extra["label"]["elbow"][1] >= top+9 for d in holes)
    for pin in reg["pins"]:
        x, y = pin["rest_xy_mm"]
        assert y > 0 and pin["plate_xy_mm"] == [x, -y]
    q["built"] = dict(file=str(root/"cover.step"), sha256=_sha256(root/"cover.step"))
    mismatch = call(board)
    assert mismatch["probe"]["issues"] == ["probe_export_check"]
    assert not mismatch["jobs"] and "assembly" not in mismatch and "assembly_drawing" not in mismatch
    assert "registration_pair" in mismatch["stack"]["issues"]


def test_pin_plate_uses_central_opening_between_foot_ordinates():
    from cadmcp.row_probe import TopProbe, _feet, _job

    q = TopProbe(basis="paper clearance", part_no="T", revision="1", material="AL6061",
                 thickness_mm=6, leg_diameter_mm=5, leg_height_mm=24, bore_diameters_mm=[6, 8],
                 minimum_web_mm=1.2, minimum_gap_mm=.6, position_error_mm=.22, beam_radius_mm=.3,
                 max_recess_mm=.4, channel_error_mm=.012, common_height_error_mm=.07,
                 differential_error_mm=.018, registration=dict(
                     basis="trial", pin_diameters_mm=[3.2, 4.2], diametral_clearance_mm=.12, axis_error_mm=.012,
                     feature_error_mm=.05, extension_mm=2.4, axial_error_mm=.09,
                     pin_deviation_mm=dict(lower=-.018, upper=0), bore_deviation_mm=dict(lower=0, upper=.022)))
    pins = [dict(plate_xy_mm=[x, -7.3], diameter_mm=d) for x, d in [(-44.25, 3.2), (44.25, 4.2)]]
    size = [97, 37]
    job, checks = _job("Trial", q, size, _feet(q, size), [[15, 6.5], [-15, -6.5]], pins)
    assert checks["passed"]
    drawing = plan_part_drawing(DrawingSpec(**job["drawing"]), resolve_part(PartSpec(**job["part"])),
                                frame_left_mm=25)
    centre = next(v.origin_on_sheet[1] for v in drawing.views if v.type == "top")
    ports = [d for d in drawing.dims if d.ref in {"PortA", "PortB"} and d.kind == "callout"]
    assert len(ports) == 2
    assert all(abs(d.extra["label"]["elbow"][1]-centre) <= 6.2 for d in ports)


def test_pin_labels_run_above_plate_toward_centre():
    from cadmcp.detailing import _view_box
    from cadmcp.row_probe import TopProbe, _feet, _job

    q = TopProbe(basis="trial only", part_no="D-7", revision="P2", material="AL6061", thickness_mm=6,
                 leg_diameter_mm=4.5, leg_height_mm=26, bore_diameters_mm=[5.5, 7.5], minimum_web_mm=1.2,
                 minimum_gap_mm=.6, position_error_mm=.3, beam_radius_mm=.3, max_recess_mm=.45,
                 channel_error_mm=.012, common_height_error_mm=.07, differential_error_mm=.018,
                 registration=dict(basis="trial only", pin_diameters_mm=[3.2, 4.1], diametral_clearance_mm=.12,
                                   axis_error_mm=.012, feature_error_mm=.045, extension_mm=2.4, axial_error_mm=.09,
                                   pin_deviation_mm=dict(lower=-.018, upper=0),
                                   bore_deviation_mm=dict(lower=0, upper=.022)))
    size = [88, 32]
    feet = _feet(q, size)
    x, dy = feet[-1][0], round(feet[1][1]/2, 1)
    pins = [dict(plate_xy_mm=[u, -dy], diameter_mm=d) for u, d in ((-x, 3.2), (x, 4.1))]
    job, checks = _job("Trial", q, size, feet, [[12, 4.5], [-12, -4.5]], pins)
    assert checks["passed"]
    drawing = plan_part_drawing(DrawingSpec(**job["drawing"]), resolve_part(PartSpec(**job["part"])),
                                frame_left_mm=25)
    left, _, right, high = _view_box(next(v for v in drawing.views if v.type == "top"))
    labels = [d for d in drawing.dims if (d.extra or {}).get("pin_center")]
    assert len(labels) == 2
    for d in labels:
        label = d.extra["label"]
        assert label["elbow"][1] >= high+6 and left < label["elbow"][0] < right
        assert (label["anchor"][0]-label["elbow"][0])*d.extra["pin_center"][0] > 0
    ports = [d for d in drawing.dims if d.ref in {"PortA", "PortB"} and d.kind == "callout"]
    assert len(ports) == 2
    assert all(abs(d.extra["label"]["elbow"][1]-high) >= 9 for d in ports)


def test_probe_registration_rejects_fit_depth_and_error_budget(board, tmp_path):
    q = _comparison_board(board, tmp_path / "ws")
    q["position_error_mm"] = .3
    reg = dict(basis="trial", pin_diameters_mm=[3.2, 4.1], diametral_clearance_mm=.12,
               axis_error_mm=.012, feature_error_mm=.045, extension_mm=2.4, axial_error_mm=.09,
               pin_deviation_mm=dict(lower=-.018, upper=0), bore_deviation_mm=dict(lower=0, upper=.022))
    for changes, reason in [(dict(axis_error_mm=.06), "registration_fit"),
                            (dict(pin_deviation_mm=dict(lower=-.01, upper=.11)), "registration_fit"),
                            (dict(pin_diameters_mm=[3.2, 3.3]), "registration_fit"),
                            (dict(extension_mm=8), "registration_depth"),
                            (dict(extension_mm=.08), "registration_depth"),
                            (dict(feature_error_mm=.16), "registration_budget"),
                            (dict(pin_diameters_mm=[3.2, 6.5]), "registration_clearance")]:
        q["registration"] = reg | changes
        a = call(board)
        assert not a["jobs"] and "assembly" not in a
        assert any(reason in o["issues"] for o in a["product_row"]["options"]), (reason, changes)
    q["registration"] = reg
    rest = board["board"]["product_row"]["rest"]
    previous = rest["min_land_mm"]
    rest["min_land_mm"] = 1.5
    a = call(board)
    assert not a["jobs"] and "assembly" not in a
    assert any("registration_web" in o["issues"] for o in a["product_row"]["options"])
    rest["min_land_mm"] = previous


def _closure(axis="+Z"):
    return dict(basis="rigid trial", operation_anchor="1/9/1", separation_axis=axis, resolution_mm=.01)


def test_closure_brackets_and_holds_orientation_even_with_matching_difference(board, tmp_path):
    q = _comparison_board(board, tmp_path / "ws")
    row = board["board"]["product_row"]
    row["shared"][0]["transform"][11] = -.0071
    q["readings"] = [dict(variant="A", station=1, setup_confirmed=True, distances_mm=[7.5, 7.4])]
    assert call(board)["probe"]["assessments"] == ["product_state_unresolved"]
    row["closure"] = _closure()
    result = call(board)
    layout, probe = result["product_row"], result["probe"]
    assert probe["assessments"] == ["product_state_unresolved"]
    assert layout["closure"]["binding"]["routes"] == ["OK"]
    assert not layout["closure"]["process_state_verified"]
    for hit in layout["overlaps"]:
        region, = hit["regions"]
        assert region["volume_mm3"] == pytest.approx(56*18*.9)
        assert region["centroid_mm"] == pytest.approx([0, 3, .45])
    assert set(layout["closure"]["variants"]) == {"A", "B"}
    for name, trial in layout["closure"]["variants"].items():
        assert trial["status"] == "bracketed"
        lo, hi = trial["first_contact_offset_mm"]
        assert lo < .9 < hi and hi-lo <= .010001
        assert trial["saved_top_from_base_mm"] == pytest.approx(15.1)
        assert trial["first_top_from_base_mm"] == pytest.approx([15.1+lo, 15.1+hi])
        readout = probe["closure_comparison"][name]
        assert readout["outside_height_budget"] and readout["unchanged_delta_mm"] == pytest.approx(.1)
        assert readout["first_flat_mm"] == pytest.approx([7.4-hi, 7.4-lo])
        assert readout["first_recess_mm"] == pytest.approx([7.5-hi, 7.5-lo])
        assert readout["saved_channel_band_mm"] == pytest.approx([7.3, 7.6])
        assert readout["channel_separation_mm"] == pytest.approx(lo-.1-2*.1)
    q["leg_height_mm"] = 19.6
    blocked = call(board)["probe"]
    assert blocked["issues"] == ["closure_clearance"] and "job" not in blocked


def test_closure_requires_routed_predecessor_and_does_not_extrapolate(board, tmp_path):
    cfg, part = _workpieces(board, tmp_path / "ws")
    row = cfg["product_row"]
    fixed = part("fixed", 40, 18, 0, 0)
    row.update(shared=[fixed], closure=_closure())
    row["closure"]["operation_anchor"] = "2/9/1"
    assert "error" in call(board)
    board["scenarios"][0]["steps"][0]["after"] = []
    assert "error" in call(board)
    board["scenarios"][0]["steps"][1]["after"] = ["exit"]
    fixed["transform"][11] = -.009
    outcomes = call(board)["product_row"]["closure"]["variants"]
    assert all(t["status"] == "clear_to_saved_pose" for t in outcomes.values())
    fixed["transform"][11] = -.008
    outcomes = call(board)["product_row"]["closure"]["variants"]
    assert all(t["reason"] == "no_inner_penetration" for t in outcomes.values())


def test_closure_first_obstacle_even_if_saved_pose_is_clear():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp.product_closure import ClosureStudy, _approach

    moving = BRepPrimAPI_MakeBox(3, 4, 7).Solid()
    fixed = BRepPrimAPI_MakeBox(gp_Pnt(-9, 2, 0), 1, 1, 1).Solid()
    study = ClosureStudy(**_closure("-X"))
    trial = _approach(moving, fixed, study)
    lo, hi = trial["first_contact_offset_mm"]
    assert lo < 12 < hi and trial["inner_overlap_mm3"] == pytest.approx(12-lo)
    assert _approach(moving, fixed, study, budget=1)["reason"] == "distance_budget"
    assert _approach(moving, fixed, ClosureStudy(**_closure("+X")))["status"] == "clear_to_saved_pose"


def _probe_loads(board, root):
    q = _comparison_board(board, root)
    q["readings"] = [dict(station=1, variant="A", distances_mm=[6.6, 6.5], setup_confirmed=True)]
    option = dict(half_span_mm=4, offset_y_mm=.3, tip_diameter_mm=4.5, tip_height_mm=3.5, thickness_mm=4.5,
                  stock_edge_mm=1.2, max_tip_share=.62, force_n=[2.5, 3.5], cost=43)
    q["seating"] = dict(basis="simulated", gravity_m_s2=9.81, reaction_shift_xy_mm=[.35, .35],
                        minimum_reaction_n=.05, pad_mean_limit_mpa=.22, tip_mean_limit_mpa=.22,
                        material="AL6061", revision="Q", access_gap_mm=.45, head_error_mm=.12,
                        cases=[dict(name="level", downward_n=0, mx_nmm=0, my_nmm=0),
                               dict(name="off-axis", downward_n=-.25, mx_nmm=9, my_nmm=4)],
                        candidates=[dict(option, part_no="blocked", half_span_mm=10, cost=0),
                                    dict(option, part_no="weak", force_n=[.05, 3.5], cost=12),
                                    dict(option, part_no="strong", force_n=[2.5, 9], cost=17),
                                    dict(option, part_no="dear", cost=61),
                                    dict(option, part_no="large", thickness_mm=7),
                                    dict(option, part_no="chosen")])
    return q["seating"]


def test_probe_loads_balance_eccentric_force_and_bound_support_shift():
    from cadmcp.probe_seating import PlateLoad, _triangles, reaction_lines

    # Downward 24 N at (5, 8) on a right triangle with 20 mm legs.
    feet = [(0, 0), (20, 0), (0, 20)]
    case = PlateLoad(name="point", downward_n=24, mx_nmm=-192, my_nmm=120)
    rows = list(reaction_lines(feet, [case], 3, 1.5, .7, .4))
    assert [row[2] for row in rows] == pytest.approx([8.4, 6, 9.6])
    assert rows[1][3] == pytest.approx([-.08, .08])
    assert rows[2][3] == pytest.approx([.055, .095])
    assert len(_triangles(feet, [0, .4])) == 8
    assert not _triangles(feet, [12, 0])


def test_probe_loads_omit_extra_hardware_when_unnecessary(board, tmp_path):
    req = _probe_loads(board, tmp_path / "ws")
    req["cases"].pop()
    probe = call(board)["probe"]
    study = probe["seating"]
    assert not study["issues"] and "job" not in study and "job" in probe
    assert study["reason"] == "no_head_required_for_cases"
    assert study["without_head"]["minimum"]["reaction_n"] > .05
    assert study["weight_n"] == pytest.approx(study["plate_mass_kg"]*9.81)
    assert probe["assessments"] == ["forward_candidate"]


def test_probe_bridge_window_cost_mounts_and_export(board, tmp_path):
    root = tmp_path / "ws"
    req = _probe_loads(board, root)
    result = call(board)
    probe = result["probe"]
    study = probe["seating"]
    assert not study["issues"] and not study["load_verified"] and not study["production_release"]
    assert study["gravity_only"]["minimum"]["reaction_n"] > 0
    assert study["without_head"]["minimum"]["reaction_n"] < 0
    assert study["support_combinations"] == 64
    assert study["selected"] == "chosen" and not study["overlap_mm3"]
    assert study["tip_contacts_mm2"] == pytest.approx([2.25**2*math.pi]*2)
    trials = study["alternatives"]
    assert "port_access" in trials[0]["issues"]
    assert "foot_unloaded" in trials[1]["issues"]
    assert {"foot_pressure", "tip_pressure"} <= set(trials[2]["issues"])
    assert all(not t["issues"] for t in trials[3:])
    assert trials[-1]["force_window_n"][0] < 2.5 < 3.5 < trials[-1]["force_window_n"][1]
    assert len(result["jobs"]) == 3 and len(study["placements"]) == 3
    for base, mounted in zip(probe["placements"], study["placements"], strict=True):
        assert mounted["rotate_xyz_deg"] == [180, 0, 90]
        x, y, z = base["offset_mm"]
        assert mounted["offset_mm"] == pytest.approx([x-.3, y, z+8])
    from cadmcp.probe_seating import BridgeOption, _bridge_solid
    req["built"] = dict(part_no="chosen", **_write(root/"bridge.step", _bridge_solid(
        BridgeOption(**req["candidates"][-1]))))
    checked = call(board)["probe"]["seating"]
    assert checked["export_check"]["matched"] and not checked["paired_exports_checked"]
    req["built"] = dict(part_no="chosen", file=str(root/"cover.step"), sha256=_sha256(root/"cover.step"))
    mismatch = call(board)["probe"]
    assert "job" not in mismatch["seating"] and mismatch["seating"]["issues"] == ["bridge_export_check"]
    assert mismatch["assessments"] == ["seating_unresolved"]


def test_probe_bridge_holds_on_unknown_cost_or_rank_loss(board, tmp_path):
    req = _probe_loads(board, tmp_path / "ws")
    req["candidates"][-1].pop("cost")
    for change, issue in [({}, "incomplete_costs"), (dict(candidates=[]), "no_feasible_bridge"),
                          (dict(reaction_shift_xy_mm=[0, 40]), "support_triangle")]:
        req.update(change)
        probe = call(board)["probe"]
        assert probe["seating"]["issues"] == [issue] and "job" not in probe["seating"]
        assert probe["assessments"] == ["seating_unresolved"]


def test_probe_leg_note_clears_top_contour_on_retry():
    from cadmcp.detailing import _view_box
    from cadmcp.row_probe import TopProbe, _job

    q = TopProbe(basis="test", part_no="P-1", revision="T", material="AL6061", thickness_mm=6,
                 leg_diameter_mm=5, leg_height_mm=24, bore_diameters_mm=[6, 8], minimum_web_mm=1.2,
                 minimum_gap_mm=.6, position_error_mm=.12, beam_radius_mm=.3, max_recess_mm=.4,
                 channel_error_mm=.012, common_height_error_mm=.07, differential_error_mm=.018)
    job, checks = _job("Trial", q, [97, 37], [[-44.5, -14.5], [-44.5, 14.5], [44.5, 0]],
                       [[15, 6.5], [-15, -6.5]])
    assert checks["passed"]
    plan = plan_part_drawing(DrawingSpec(**job["drawing"]), resolve_part(PartSpec(**job["part"])),
                             frame_left_mm=25)
    note, = [d for d in plan.dims if d.text == "3×Φ5 高24"]
    left, low, right, high = _view_box(next(v for v in plan.views if v.type == "top"))
    assert note.extra["label"]["elbow"][1] >= high+6
    for label in note.extra.get("_alts", []):
        x, y = label["elbow"]
        end = label["end"][0]
        assert max(x, end) < left-2 or min(x, end) > right+2 or y < low-3 or y >= high+6


def test_guided_row_checks_seated_motion_and_other_solids(board, tmp_path):
    row = _guided_row(board, tmp_path / "ws")
    result = call(board)
    selected = result["product_row"]["options"][1]
    guides = selected["rest"]["guides"]
    assert guides["seated_boundary_covered"] and not guides["clamping_verified"]
    assert guides["other_parts"] == ["A", "B"]
    assert len(guides["other_gaps_by_guide_mm"]) == 4
    assert min(map(min, guides["other_gaps_by_guide_mm"])) > 2
    assert not guides["half_turn_by_variant"][0]["orientation_verified"]
    reverse = guides["reverse_loading"]
    assert reverse["part_names"] == ["A", "B", "cover"] and reverse["overlap_mm3"] == [0, 0, 0]
    assert reverse["nominal_collision_free"] and not reverse["orientation_verified"]
    assert any("180°" in issue for issue in result["unresolved"])
    assert selected["rounded_xy_mm"][0] > 33
    job = result["jobs"][-1]
    part = PartSpec(**job["part"])
    assert len(part.features) == 8
    sheet = DrawingSpec(**job["drawing"])
    plan = plan_part_drawing(sheet, resolve_part(part))
    labels = {v.text for v in plan.dims if v.kind == "callout"}
    assert {"3×Φ3.5 高3.5", "4×Φ5 高7.9"} <= labels
    # Equal diameters at different elevations cannot share a leader.
    part.parameters["GuideD"] = 3.5
    plan = plan_part_drawing(sheet, resolve_part(part))
    assert len([v for v in plan.dims if v.kind == "callout" and v.text.startswith("Φ3.5 高")]) == 7
    g = row["rest"]["guides"]
    g["projection_above_support_mm"] = 8
    blocked = call(board)
    assert not blocked["jobs"] and "assembly" not in blocked
    assert blocked["product_row"]["options"][1]["rest"]["guides"]["blocked_by_other_solids"] == 1
    g["projection_above_support_mm"] = 4.4
    g["pose_limit"]["yaw_deg"] = .1
    blocked = call(board)
    assert not blocked["jobs"] and "guide_layout" in blocked["product_row"]["options"][1]["issues"]


def test_guided_row_rejects_unmodelled_motion_and_disappearing_posts(board, tmp_path):
    from cadmcp.line_plan import ProcessLine
    from pydantic import ValidationError

    row = _guided_row(board, tmp_path / "ws")
    row["offsets_xy_mm"] = [[0, 1]]
    with pytest.raises(ValidationError, match="vertical loading"):
        ProcessLine(**board)
    row.update(offsets_xy_mm=[], edge_allowance_mm=.59)
    with pytest.raises(ValidationError, match="translation bound"):
        ProcessLine(**board)
    row["rest"]["guides"]["height_error_mm"] = 4.4
    with pytest.raises(ValidationError, match="guide projection"):
        ProcessLine(**board)


def test_row_rest_checks_common_face_and_shared_part(board, tmp_path):
    root = tmp_path / "ws"
    _stack(board, root)
    row, part = _row_rest(board, root)
    result = call(board)
    seat = result["product_row"]["options"][1]["rest"]
    assert not seat["issues"] and seat["contact_parts"] == ["A", "B"]
    assert seat["rotation_deg"] == 90 and seat["pad_land_mm"] >= 1
    assert len(seat["contact_areas_mm2"]) == 6 and seat["product_overlap_mm3"] == [0, 0]
    assert len(result["assembly"]["components"]) == 8 and len(result["jobs"]) == 3
    job = result["jobs"][-1]
    assert job["part"]["name"] == "StationRest" and job["drawing"]["title_block"]["Quantity"] == "3"
    cover = part("cover", 46, 28, 0, 3)
    cover["transform"][11] = -.008
    row["shared"] = [cover]
    blocked = call(board)
    assert not blocked["jobs"] and "contact_plane" in blocked["product_row"]["options"][1]["issues"]
    row["rest"]["shared_contact"] = "cover"
    trial = call(board)
    seat = trial["product_row"]["options"][1]["rest"]
    assert seat["process_contact_z_mm"] == -8 and len(seat["contact_areas_mm2"]) == 3
    assert len(seat["support"]["geometric_centers_mm"]) == 3
    assert not seat["load_verified"] and not seat["retention_verified"] and not trial["production_release"]
    row["rest"]["passage_mm"] = 46
    assert "rest_passage" in call(board)["product_row"]["options"][1]["issues"]
    row["rest"].update(passage_mm=14, minimum_depth_mm=8.5)
    assert not call(board)["jobs"]


def test_row_rest_reserves_room_for_driver(board, tmp_path):
    root, *_ = _socket_trial(board, tmp_path)
    row, _ = _row_rest(board, root)
    row["rest"]["passage_mm"] = 11.4
    blocked = call(board)
    assert not blocked["jobs"] and "tool_access" in blocked["stack"]["issues"]
    row["rest"]["passage_mm"] = 14
    trial = call(board)
    assert len(trial["jobs"]) == 4 and all(c["clear"] for c in trial["stack"]["cap_check"]["rest_passage_checks"])


@pytest.mark.parametrize("direction", ["X", "Y"])
def test_row_rest_verifies_passage_alignment_in_board_axes(board, tmp_path, direction):
    from cadmcp.line_plan import ProcessLine
    from cadmcp.riser_stack import _joint_check

    root = tmp_path / "ws"
    _stack(board, root)
    row, _ = _row_rest(board, root)
    row["process_x_along"] = [direction]
    board["board"]["max_length_mm"] = 350
    result = call(board)
    assert result["product_row"]["selected"] == 0
    cfg = ProcessLine(**board).board
    parts = {}
    for comp in result["assembly"]["components"]:
        name, (x, y, z) = comp["id"], comp["place"]["offset"]
        if name.startswith("Riser_"):
            matrix = [[0, 0, 1, x], [0, 1, 0, y], [-1, 0, 0, z]]
        elif name.startswith("Rest_") and direction == "Y":
            matrix = [[0, -1, 0, x], [1, 0, 0, y], [0, 0, 1, z]]
        else:
            matrix = [[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, z]]
        parts[name] = (None, None, matrix)
    matches = {k: k for k in parts}
    joint = _joint_check(result, cfg, parts, matches)
    assert joint["matched"] and len(joint["rest_passages"]) == 6
    parts["Rest_2"][2][0][3] += .02
    assert not _joint_check(result, cfg, parts, matches)["matched"]


def test_product_row_keeps_datum_and_checks_stroke_before_build(board, tmp_path):
    root = tmp_path / "ws"
    _stack(board, root)
    cfg, part = _workpieces(board, root)
    result = call(board)
    row = result["product_row"]
    assert row["count_anchor"] == "1/9/5" and row["active"] == 3
    assert row["process_span_mm"] == [75.8, 32.6] and row["overlaps"] == []
    x, y = row["options"]
    assert row["selected"] == 1 and x["issues"] == ["space"]
    assert y["rounded_xy_mm"] == [33, 76] and y["space_left_xy_mm"] == [63, 6]
    assert y["footprint_capacity"] == 4
    assert x["length_lower_bound_mm"] > cfg["max_length_mm"]
    assert x["length_deficit_before_rounding_mm"] == pytest.approx(x["length_lower_bound_mm"]-cfg["max_length_mm"])
    assert y["length_deficit_before_rounding_mm"] == 0 and y["length_lower_bound_mm"] < y["length_mm"]
    assert y["process_to_board_xy_mm"][0] == [[0, -1, -37], [1, 0, 0]]
    assert result["board"]["pitch_mm"] == 40 and len(result["assembly"]["components"]) == 5
    assert result["jobs"][1]["drawing"]["title_block"]["Quantity"] == "3"
    assert not row["seating_verified"] and not result["production_release"]
    products = cfg["product_row"]
    products["shared"] = [part("cover", 46, 30, 0, 3)]
    result = call(board)
    assert len(result["product_row"]["overlaps"]) == 2
    assert result["board"]["length_mm"] == 131
    products["offsets_xy_mm"] = [[0, 23], [0, 0]]
    blocked = call(board)
    assert not blocked["jobs"] and "assembly" not in blocked
    assert blocked["product_row"]["options"][1]["rounded_xy_mm"] == [77, 76]
    products["offsets_xy_mm"] = []
    cfg["max_length_mm"] = 300
    assert call(board)["product_row"]["selected"] == 1
    cfg.update(envelope_x_mm=27, envelope_y_mm=60)
    report = call(board)
    assert not report["jobs"]
    assert all(t["issues"] == ["envelope_understated"] for t in report["product_row"]["options"])


def test_product_row_binds_variant_count_and_cycle_to_different_sources(board, tmp_path):
    cfg, _ = _workpieces(board, tmp_path / "ws")
    row = cfg["product_row"]
    row["count_anchor"] = board["service"]["count_anchor"]
    assert call(board)["board"]["issues"] == ["variant_count"]
    row["count_anchor"] = "1/9/5"
    other = row["variants"].pop()
    assert call(board)["board"]["issues"] == ["variant_count"]
    row["variants"].append(other)
    board["service"]["cases"][0]["autonomous_ms"] += 1
    blocked = call(board)
    assert not blocked["jobs"] and blocked["board"]["issues"] == ["capacity"]
    # Without a quoted count the planner derives four stations from timing.
    del board["service"]["count_anchor"]
    result = call(board)
    assert result["product_row"]["active"] == 4 and len(result["board"]["centers_mm"]) == 8
    cfg["built"] = _export(tmp_path / "ws" / "stale.step", 0)
    assert call(board)["board"]["issues"] == ["export_mismatch"]
    other["sha256"] = "0"*64
    assert "error" in call(board)
