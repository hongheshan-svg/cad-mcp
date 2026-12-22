import asyncio
import io
import json
from zipfile import ZipFile

import pytest

from cadmcp.changeset import _sha256
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.station import plan_station
from cadmcp.station_input import slide_text

P = "http://schemas.openxmlformats.org/presentationml/2006/main"
A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


def slides(*, hidden=False, external=False, group_hidden=False, cycle="节拍≤6s", buffer="储料时间不少于2分钟",
           actions=None):
    out = io.BytesIO()
    with ZipFile(out, "w") as f:
        f.writestr("ppt/presentation.xml", f'<p:presentation xmlns:p="{P}" xmlns:r="{R}">'
                   '<p:sldIdLst><p:sldId r:id="b"/><p:sldId r:id="a"/></p:sldIdLst></p:presentation>')
        mode = "External" if external else "Internal"
        f.writestr("ppt/_rels/presentation.xml.rels", '<Relationships>'
                   f'<Relationship Id="a" Type="{R}/slide" Target="slides/slide1.xml"/>'
                   f'<Relationship Id="b" Type="{R}/slide" Target="slides/slide2.xml" TargetMode="{mode}"/>'
                   '</Relationships>')
        for i, texts in enumerate([["出料"], actions or ["装夹", cycle, buffer]], 1):
            body = "".join(f'<a:p><a:r><a:t>{text}</a:t></a:r></a:p>' for text in texts)
            f.writestr(f"ppt/slides/slide{i}.xml", f'<p:sld xmlns:p="{P}" xmlns:a="{A}" show="{int(not hidden)}">'
                       f'<p:cSld><p:spTree><p:grpSp><p:nvGrpSpPr><p:cNvPr id="2" hidden="{int(group_hidden)}"/>'
                       '</p:nvGrpSpPr><p:sp><p:nvSpPr><p:cNvPr id="9"/></p:nvSpPr>'
                       f'<p:txBody>{body}</p:txBody></p:sp></p:grpSp></p:spTree></p:cSld></p:sld>')
    return out.getvalue()


def setup(tmp_path, monkeypatch):
    root = tmp_path / "ws"
    root.mkdir()
    svc = CadService.from_config(None, workspace_root=str(root))
    monkeypatch.setattr(server, "_svc", svc)
    product, child, flow, snapshot = [root / n for n in ["Sample.SLDASM", "A.SLDPRT", "Flow.pptx", "record.json"]]
    product.write_bytes(b"assembly")
    child.write_bytes(b"part")
    flow.write_bytes(slides())
    row = dict(source="solidworks", kind="assembly", status="ok", name="Sample", size=8, configuration="A",
               readback_snapshot=dict(method="flat_assembly_mirror", source_sha256=_sha256(product),
                                      loaded_part_sha256={str(child): _sha256(child)}),
               bbox_mm=[10, 20, 30], references=[str(child)], unresolved_references=[],
               components=[dict(name="A1", file=str(child), configuration="X", suppressed=False)])
    snapshot.write_text(json.dumps(row), "utf8")
    args = dict(product=str(product), process=str(flow), snapshot=str(snapshot),
                request=dict(product_sha256=_sha256(product), process_sha256=_sha256(flow),
                             snapshot_sha256=_sha256(snapshot), project="P", station="load", revision="R",
                             pages=[1, 2], feed_window=dict(cycle_anchor="1/9/2", buffer_anchor="1/9/3"),
                             scenarios=[dict(name="OK", steps=[dict(id="exit", anchor="2/9/1", after=["load"]),
                                                               dict(id="load", anchor="1/9/1")])]))

    def call():
        return asyncio.run(server.mcp.call_tool("cad_read_station_inputs", args)).structured_content

    return call, row, args, product, child, flow, snapshot


def test_source_bound_station_draft(tmp_path, monkeypatch):
    call, *_ = setup(tmp_path, monkeypatch)
    r = call()
    assert r["ok"] and not r["geometry_verified"] and not r["production_release"]
    assert r["feed_window"]["minimum_cycles_at_limit"] == 20
    route, = r["scenarios"]
    report = plan_station(route["brief"], route["proposal"])
    assert report == route["review"] and report["status"] == "hold"
    assert report["drawing_tasks"] == [] and report["cycle_margin_s"] is None
    assert [a["objective"] for a in report["schedule"]] == ["装夹", "出料"]
    assert report["schedule"][0]["source"].endswith("#1/9/1")
    assert not r["process_order_verified"] and not r["native_executed"]


@pytest.mark.parametrize("case", ["product", "part", "flow", "record", "missing_anchor", "cycle",
                                  "ambiguous", "outside", "inactive", "unresolved", "unused", "invalid_bbox"])
def test_reject_inconsistent_station(tmp_path, monkeypatch, case):
    call, row, args, product, child, flow, snapshot = setup(tmp_path, monkeypatch)
    request = args["request"]
    if case in ("product", "part", "flow", "record"):
        dict(product=product, part=child, flow=flow, record=snapshot)[case].write_bytes(b"modified")
    elif case == "missing_anchor":
        request["scenarios"][0]["steps"][0]["anchor"] = "2/9/99"
    elif case == "cycle":
        request["scenarios"][0]["steps"][1]["after"] = ["exit"]
    elif case == "ambiguous":
        flow.write_bytes(slides(cycle="预计节拍≤7.5s，暂定"))
        request["process_sha256"] = _sha256(flow)
    else:
        if case == "outside":
            other = tmp_path / "outside.SLDPRT"
            other.write_bytes(child.read_bytes())
            row["components"][0]["file"] = str(other)
            row["references"] = [str(other)]
            row["readback_snapshot"]["loaded_part_sha256"] = {str(other): _sha256(other)}
        if case == "inactive":
            row["components"][0]["suppressed"] = True
        if case == "unresolved":
            row["unresolved_references"] = ["missing"]
        if case == "unused":
            row["references"].append("other")
        if case == "invalid_bbox":
            row["bbox_mm"][0] = -10
        snapshot.write_text(json.dumps(row), "utf8")
        request["snapshot_sha256"] = _sha256(snapshot)
    result = call()
    assert not result["ok"] and "scenarios" not in result
    assert result["error"]["code"] in ("CHECKS_NOT_PASSED", "SPEC_INVALID", "POLICY_DENIED")


def test_discovery_does_not_infer_order(tmp_path, monkeypatch):
    call, row, args, _, child, _, snapshot = setup(tmp_path, monkeypatch)
    row = dict(source="solidworks", kind="part", status="ok", name="A", size=4, bbox_mm=[1, 2, 3],
               readback_snapshot=dict(method="standalone_part", source_sha256=_sha256(child)))
    snapshot.write_text(json.dumps(row), "utf8")
    args["product"] = str(child)
    args["request"].update(product_sha256=_sha256(child), snapshot_sha256=_sha256(snapshot),
                           scenarios=[], feed_window=None)
    r = call()
    assert r["ok"] and r["scenarios"] == [] and r["paragraphs"]["1/9/1"] == "装夹"
    assert r["product"]["configuration_verified"] is False


@pytest.mark.parametrize("options,pages", [({"hidden": True}, [1]), ({"group_hidden": True}, [1]),
                                            ({"external": True}, [1]), ({}, [1, 1]), ({}, [3])])
def test_reject_invalid_slide(options, pages):
    with pytest.raises(ValueError):
        slide_text(slides(**options), pages)


def _symbol(n, x, y, kind="roundRect", text="", width=100, height=100, transform=""):
    return (f'<p:sp><p:nvSpPr><p:cNvPr id="{n}"/></p:nvSpPr><p:spPr><a:xfrm {transform}>'
            f'<a:off x="{x}" y="{y}"/><a:ext cx="{width}" cy="{height}"/></a:xfrm>'
            f'<a:prstGeom prst="{kind}"/></p:spPr>'
            f'<p:txBody><a:p><a:r><a:t>{text}</a:t></a:r></a:p></p:txBody></p:sp>')


def _fork():
    return (_symbol(20, 180, 100, text="检测") + _symbol(10, 0, 100, text="装夹")
            + _symbol(60, 350, 165, text="返工") + _symbol(50, 350, 35, text="合格")
            + _symbol(30, 120, 130, "rightArrow", width=45, height=40)
            + _symbol(40, 315, 75, "rightBrace", width=35, height=150, transform='rot="10800000"'))


def _diagram_call(tmp_path, monkeypatch, symbols, *, hidden=False, extra=""):
    call, _, args, _, _, flow, _ = setup(tmp_path, monkeypatch)
    with ZipFile(io.BytesIO(slides())) as original, ZipFile(flow, "w") as z:
        for name in original.namelist():
            raw = original.read(name)
            if name.endswith("slide2.xml"):
                raw = (f'<p:sld xmlns:p="{P}" xmlns:a="{A}"><p:cSld><p:spTree><p:grpSp>'
                       f'<p:nvGrpSpPr><p:cNvPr id="81" hidden="{int(hidden)}"/></p:nvGrpSpPr>'
                       f'{symbols}</p:grpSp>{extra}</p:spTree></p:cSld></p:sld>').encode()
            z.writestr(name, raw)
    req = args["request"]
    req.update(process_sha256=_sha256(flow), scenarios=[], feed_window=None, flow_diagram={"page": 1})
    return call, req


def test_flow_routes_follow_arrows_and_keep_source_bounds(tmp_path, monkeypatch):
    call, req = _diagram_call(tmp_path, monkeypatch, _fork())
    r = call()
    d = r["flow_diagram"]
    assert d["used_for_briefs"] and d["group_id"] == "81" and d["matches_explicit_topology"] is None
    assert not r["process_order_verified"] and not d["verified"] and not r["production_release"]
    assert [e["basis"] for e in d["edges"]] == ["block_arrow", "brace_candidate", "brace_candidate"]
    assert "diagram_candidate=1/81" in r["sources"]
    assert len(r["scenarios"]) == 2
    for s, last in zip(r["scenarios"], ["合格", "返工"]):
        assert [a["objective"] for a in s["brief"]["actions"]] == ["装夹", "检测", last]
        assert s["brief"]["actions"][0]["source"] == req["process_sha256"] + "#1/10/1"
        assert s["review"]["status"] == "hold" and not s["review"]["drawing_tasks"]
    req["scenarios"] = d["routes"][::-1]
    req["scenarios"][0]["steps"].reverse()
    req["scenarios"][0]["name"] = "指定"
    checked = call()
    assert checked["flow_diagram"]["matches_explicit_topology"]
    assert not checked["flow_diagram"]["used_for_briefs"]
    req["scenarios"][0]["steps"][0]["after"] = ["s10"]
    mismatch = call()
    assert mismatch["flow_diagram"]["matches_explicit_topology"] is False
    assert mismatch["flow_diagram"]["relation_deltas"] == [
        dict(before="1/10/1", after="1/60/1", diagram_count=0, explicit_count=1),
        dict(before="1/20/1", after="1/60/1", diagram_count=1, explicit_count=0)]
    specified = mismatch["scenarios"][0]
    assert specified["name"] == "指定" and specified["brief"]["actions"][0]["after"] == ["s10"]
    assert any("不一致" in v for v in specified["brief"]["unresolved"])
    req["flow_diagram"]["page"] = 3
    assert not call()["ok"]


@pytest.mark.parametrize("kind,first", [("leftArrow", "右"), ("rightArrow", "左"),
                                       ("downArrow", "左"), ("upArrow", "右")])
def test_flow_directions(tmp_path, monkeypatch, kind, first):
    dx, dy = (1, 0) if kind in ("leftArrow", "rightArrow") else (0, 1)
    call, _ = _diagram_call(tmp_path, monkeypatch, _symbol(21, 0, 0, text="左")
                            + _symbol(22, dx*180, dy*180, text="右")
                            + _symbol(23, 25 + 90*dx, 25 + 90*dy, kind, width=50, height=50))
    assert call()["scenarios"][0]["brief"]["actions"][0]["objective"] == first


@pytest.mark.parametrize("case", ["hidden", "duplicate_target", "unlinked", "flipped", "backwards",
                                  "overlap", "annotated", "nested", "wrong_group", "multiple_groups"])
def test_incomplete_diagram_does_not_guess(tmp_path, monkeypatch, case):
    shape = _fork()
    extra = ""
    if case == "duplicate_target":
        shape += _symbol(77, 180, 101, text="另检")
    elif case == "unlinked":
        shape += _symbol(77, 1050, 0, text="未连接")
    elif case == "flipped":
        shape = shape.replace('rot="10800000"', 'flipH="1"')
    elif case == "backwards":
        shape = shape.replace("rightArrow", "leftArrow")
    elif case == "overlap":
        shape = shape.replace('x="120"', 'x="95"')
    elif case == "annotated":
        shape = shape.replace("<a:t></a:t>", "<a:t>条件</a:t>", 1)
    elif case == "nested":
        shape += "<p:grpSp/>"
    elif case == "multiple_groups":
        extra = _symbol(88, 0, 0, "downArrow")
    call, req = _diagram_call(tmp_path, monkeypatch, shape, hidden=case == "hidden", extra=extra)
    if case == "wrong_group":
        req["flow_diagram"]["group_id"] = 99
    r = call()
    assert r["ok"] and r["paragraphs"] and not r["scenarios"]
    assert r["flow_diagram"]["reason"] and not r["flow_diagram"]["edges"]
    if case == "multiple_groups":
        req["flow_diagram"]["group_id"] = 81
        assert len(call()["scenarios"]) == 2


def test_separate_equipment_labels_from_flow(tmp_path, monkeypatch):
    def connector(key, links, arrow="tailEnd", hidden=0):
        return (f'<p:cxnSp><p:nvCxnSpPr><p:cNvPr id="{key}" hidden="{hidden}"/>'
                f'<p:cNvCxnSpPr>{links}</p:cNvCxnSpPr></p:nvCxnSpPr>'
                f'<p:spPr><a:ln><a:{arrow} type="arrow"/></a:ln></p:spPr></p:cxnSp>')

    start, end = '<a:stCxn id="90" idx="1"/>', '<a:endCxn id="91" idx="1"/>'
    extra = (_symbol(90, 0, 500, text="7组工装") + _symbol(91, 800, 500, text="检测机构")
             + connector(92, start) + connector(93, end, "headEnd") + connector(94, start + end)
             + connector(95, start, hidden=1) + connector(96, end) + connector(97, "")
             + '<p:grpSp><p:nvGrpSpPr><p:cNvPr id="98" hidden="1"/></p:nvGrpSpPr>'
             + connector(99, start) + '</p:grpSp>')
    call, _ = _diagram_call(tmp_path, monkeypatch, _fork(), extra=extra)
    r = call()
    d = r["flow_diagram"]
    assert d["linked_labels"] == [
        dict(anchor="1/90/1", connector_id="92", attached_end="start", target_verified=False),
        dict(anchor="1/91/1", connector_id="93", attached_end="end", target_verified=False)]
    assert len(d["edges"]) == 3
    assert all(len(s["brief"]["components"]) == 1 for s in r["scenarios"])


def _support_case(tmp_path, monkeypatch):
    _, _, args, _, child, _, _ = setup(tmp_path, monkeypatch)
    manifest = child.with_name("exports.json")
    step = child.with_name("piece.step")
    step.write_bytes(b"placeholder")
    args["request"]["scenarios"].append(dict(name="stop", steps=[dict(id="receive", anchor="1/9/1")]))
    row = dict(name="A1", configuration="X", sha256=_sha256(child), hidden=False, suppressed=False,
               step=step.name, step_sha256=_sha256(step), bbox_mm=[-14, 50, 2, 14, 70, 6],
               transform=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, .06, .002, 1, 0, 0, 0])
    task = dict(anchor="1/9/1", alternatives=["A1"], basis="trial", contact_side="-Z",
                grid=dict(origin_xy_mm=[0, 60], pad_diameter_mm=6, edge_allowance_mm=.4,
                          minimum_depth_mm=1, minimum_margin_mm=1, pitch_mm=1),
                model="TestSeat", part_no="T-01", title="试验座", material="AL6061",
                stock_edge_mm=2, base_thickness_mm=6, pad_height_mm=3)
    args.update(exports=str(manifest), batch=dict(tasks=[task], envelope_tolerance_mm=.01))

    def call():
        manifest.write_text(json.dumps([row]), "utf8")
        args["batch"].setdefault("export_sha256", _sha256(manifest))
        return asyncio.run(server.mcp.call_tool("cad_plan_station_supports", args)).structured_content

    return call, args, row, step


@pytest.mark.parametrize("case", ["unbound", "duplicate", "config", "hidden", "digest", "step_digest",
                                  "manifest", "escape", "branch", "flow_conflict", "duplicate_task"])
def test_station_support_rejects_unbound_input(tmp_path, monkeypatch, case):
    call, args, row, step = _support_case(tmp_path, monkeypatch)
    task, = args["batch"]["tasks"]
    if case == "unbound":
        task["anchor"] = "1/9/2"  # real paragraph, not an action
    elif case == "duplicate":
        task["alternatives"].append("A1")
    elif case == "config":
        row["configuration"] = "Y"
    elif case == "hidden":
        row["hidden"] = True
    elif case == "digest":
        row["sha256"] = "0"*64
    elif case == "step_digest":
        step.write_bytes(b"changed STEP")
    elif case == "manifest":
        args["batch"]["export_sha256"] = "1"*64
    elif case == "escape":
        row["step"] = "../piece.step"
    elif case == "branch":
        args["request"]["scenarios"][1]["steps"].append(dict(id="other", anchor="2/9/1"))
    elif case == "flow_conflict":
        args["request"]["flow_diagram"] = dict(page=1)
    else:
        args["batch"]["tasks"].append(task)
    r = call()
    assert not r["ok"] and "trial_jobs" not in r
    assert r["error"]["code"] in ("SPEC_INVALID", "CHECKS_NOT_PASSED")


def test_common_station_support_from_source_to_drawing_job(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    call, args, row, step = _support_case(tmp_path, monkeypatch)
    writer = STEPControl_Writer()
    solid = BRepPrimAPI_MakeBox(gp_Pnt(-14, -10, 0), 28, 20, 4).Solid()
    assert writer.Transfer(solid, STEPControl_AsIs) == IFSelect_RetDone
    assert writer.Write(str(step)) == IFSelect_RetDone
    row["step_sha256"] = _sha256(step)
    for side in ("-Z", "+Z"):
        args["batch"]["tasks"][0]["contact_side"] = side
        result = call()
        assert result["ok"] and not result["production_release"] and not result["binding_verified"]
        item, = result["results"]
        assert item["routes"] == ["OK", "stop"] and item["checks"]["passed"]
        contact, = item["pad_contacts"]
        assert contact["occurrence"] == "A1" and contact["half_turn_touches_all"]
        assert contact["normal_mm2"] == pytest.approx(contact["half_turn_mm2"])
        assert item["layout"]["plane_z_mm"] == pytest.approx([-2 if side == "-Z" else 6])
        assert result["unassigned"] == {"2/9/1": "出料"}
        job, = result["trial_jobs"]
        assert job["drawing"]["title_block"]["designer"] == "AI"
        assert job["drawing"]["general_geometric_tolerance"] is None
        assert job["drawing"]["surface_finish"] is None
        from cadmcp.detailing import plan_part_drawing
        from cadmcp.gateway.drawing_pool import DrawingJob
        from cadmcp.ir.resolve import resolve_part
        spec = DrawingJob.model_validate(job)
        plan = plan_part_drawing(spec.drawing, resolve_part(spec.part))
        assert [d.text for d in plan.dims if d.kind == "callout"] == ["3×Φ6 高3"]
        assert not any("1184" in line for line in plan.notes)
        spec.part.features[1].height = 4
        unequal = plan_part_drawing(spec.drawing, resolve_part(spec.part))
        assert [d.text for d in unequal.dims if d.kind == "callout"] == ["Φ6 高3", "Φ6 高4", "Φ6 高3"]
        assert job["part"]["parameters"]["Width"] == 24
        assert job["part"]["parameters"]["Length"] == 32
        assert [f["profile"]["center"] for f in job["part"]["features"]] == item["layout"]["plate_xy_mm"]
        compiled = asyncio.run(server.mcp.call_tool("cad_preflight_sw_queue",
                               dict(jobs=[job], frame_left_mm=10))).structured_content
        assert compiled["errors"] == 0 and compiled["status"] == "compiled"
    task = args["batch"]["tasks"][0]
    task["direction"] = dict(basis="flat test piece", max_recess_mm=.5, grid_step_mm=.25, search_steps=4,
                             position_error_mm=.05, shift_mm=.25, yaw_deg=1, minimum_web_mm=1,
                             key_diameter_mm=1.5, height_error_mm=.025, required_gap_mm=.05,
                             required_block_mm=.12, allow_measurement_holes=True, hole_diameter_mm=1.5,
                             beam_radius_mm=.15, height_error_per_channel_mm=.02, additional_difference_mm=.025)
    unresolved = call()
    assert not unresolved["trial_jobs"]
    item, = unresolved["results"]
    assert item["reason"] == "direction_unresolved" and item["direction"]["method"] == "hold"
    assert all(s >= .25 for s in item["layout"]["pad_sweep_mm"])
    del task["direction"]
    task["grid"]["minimum_depth_mm"] = 10
    assert call()["trial_jobs"] == []
    row["transform"][10] += .01
    del args["batch"]["export_sha256"]
    assert "envelope" in str(call()["error"])


def _clamp_inputs():
    return dict(basis="synthetic vertical load", model="TestHead", part_no="T-02", title="试验压头",
                material="AL6061", tip_diameter_mm=6, web_thickness_mm=6, stock_edge_mm=4,
                top_gap_mm=8, minimum_depth_mm=1, max_recess_mm=10, position_error_mm=0,
                shift_mm=.25, yaw_deg=1, half_spans_mm=[9], offsets_y_mm=[0],
                max_tip_share=.5, minimum_reaction_n=.5, pad_mean_limit_mpa=1, tip_mean_limit_mpa=1,
                cases=[dict(name="base", downward_n=0, mx_nmm=0, my_nmm=0)], force_bands_n=[[6, 8]])


def test_clamp_trial_from_step_and_native_dimension_picks(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.gateway.drawing_pool import DrawingJob
    from cadmcp.ir.resolve import resolve_part

    call, args, row, step = _support_case(tmp_path, monkeypatch)
    writer = STEPControl_Writer()
    assert writer.Transfer(BRepPrimAPI_MakeBox(gp_Pnt(-14, -10, 0), 28, 20, 4).Solid(),
                           STEPControl_AsIs) == IFSelect_RetDone
    assert writer.Write(str(step)) == IFSelect_RetDone
    row["step_sha256"] = _sha256(step)
    args["batch"]["clamp"] = trial = _clamp_inputs()
    for side in ("+Z", "-Z"):
        args["batch"]["tasks"][0]["contact_side"] = side
        result = call()
        clamp = result["clamp"]
        assert not clamp["load_verified"] and not clamp["production_release"]
        assert clamp["contacts"][0]["head_rx180_translation_mm"] == pytest.approx([0, 0, 18])
        _, head = result["trial_jobs"]
        job = DrawingJob(**head)
        plan = plan_part_drawing(job.drawing, resolve_part(job.part))
        dims = {d.ref: d.extra["sheet_pts"] for d in plan.dims if d.ref in ("overall_x", "overall_z")}
        left, right = dims["overall_x"]
        low, high = dims["overall_z"]
        assert abs(high[0]-(left[0]+right[0])/2) == 18
        assert left[1]-low[1] == 6 and high[1]-low[1] == 28
    for key, value, reason in [("minimum_depth_mm", 5, "access_or_depth"),
                               ("half_spans_mm", [11], "face_or_port"),
                               ("force_bands_n", [[6, 500]], "force")]:
        args["batch"]["clamp"] = {**trial, key: value}
        failed = call()
        assert not failed["trial_jobs"] and failed["clamp"]["rejected"] == {reason: 1}
    travel = dict(basis="trial only", strokes_mm=[15, 5, 1], lift_error_mm=.25, loading_gap_mm=2,
                  overhead_z_mm=30, fixed_gap_mm=1, keepouts=[])
    args["batch"]["clamp"] = dict(trial, travel=travel)
    report = call()
    assert len(report["trial_jobs"]) == 2
    move = report["clamp"]["travel"]
    assert move["selected_mm"] == 5 and not move["actuation_authorized"]
    assert [opt["rejected_by"] for opt in move["options"]] == [["loading"], [], ["overhead"]]
    variant, = move["variants"]
    assert variant["half_turn_same_stop_possible"] and variant["pre_contact_check"] == "unresolved"
    assert move["fixed_boxes_checked"] == 0 and not move["surroundings_verified"]
    for pose in ("forward", "half_turn"):
        assert variant[pose]["full_contact"] and variant[pose]["swept_overlap_mm3"] == [0, 0]
    # Neither the down nor the up position touches this obstacle. The middle of the stroke does.
    travel.update(strokes_mm=[10], keepouts=[dict(name="bracket", low_mm=[-1, -1, 19], high_mm=[1, 1, 20])])
    blocked = call()
    assert not blocked["trial_jobs"] and blocked["clamp"]["rejected"] == {"travel": 1}
    option, = blocked["clamp"]["failed_travel"][0]["window"]["options"]
    assert option["rejected_by"] == ["fixed_obstacle"]
    assert option["nearest"]["gap_mm"] == 0 and option["nearest"]["part"] == "web"
    guides = dict(basis="test", plate_size_mm=[40, 32], guide_diameter_mm=4, radial_float_mm=.01,
                  projection_above_support_mm=5, minimum_gap_mm=.03, maximum_gap_mm=.3,
                  minimum_edge_mm=1, minimum_spacing_mm=.5, x_range_mm=[15, 15],
                  y_range_mm=[11.8, 11.8], pitch_mm=1, yaw_probe_deg=4, offset_probe_mm=[1, 1],
                  pose_limit=dict(shift_mm=.25, yaw_deg=2), bore_mm=3.01, stem_mm=3,
                  stem_length_mm=5, model="GuidePin", title="导向销", part_no="T-03", material="AL6061")
    args["batch"]["guides"] = guides
    args["batch"]["clamp"] = dict(trial, yaw_deg=2, travel=dict(travel, keepouts=[], strokes_mm=[5]))
    guided = call()
    assert guided["results"][0]["guides"]["seated_boundary_covered"]
    assert guided["clamp"]["failed_travel"][0]["window"]["minimum_lift_mm"] == pytest.approx(7.25)
    assert not guided["trial_jobs"]
    args["batch"]["clamp"]["travel"]["strokes_mm"] = [10]
    guided = call()
    assert guided["clamp"]["contacts"][0]["guide_gap_bound_mm"] > 1
    seat, pin, _ = guided["trial_jobs"]
    assert len(seat["part"]["features"][-1]["positions"]) == 4
    assert pin["part"]["base"]["steps"][-1]["length"] == 8
    assembly, = guided["guide_assemblies"]
    assert assembly["components"][0]["source"] == "part:TestSeat"
    assert all(c["source"] == "part:GuidePin" and c["place"]["offset"][2] == 1
               for c in assembly["components"][1:])
    assert len(assembly["components"]) == 5
    guides["fit"] = dict(basis="hypothesis", bore=dict(lower=-.001, upper=0),
                         stem=dict(lower=.001, upper=.002), guide=dict(lower=-.002, upper=0),
                         minimum_diametral_clearance_mm=.001, position_xy_mm=[0, 0], axis_offset_mm=.001,
                         front_setback_mm=.25, engaged_span_mm=4.5, axial_allowance_mm=.02)
    rejected = call()
    assert rejected["results"][0]["reason"] == "guide_fit_unresolved"
    assert not rejected["trial_jobs"] and not rejected.get("guide_assemblies")
    guides["fit"]["stem"] = dict(lower=.007, upper=.008)
    fitted = call()
    layout = fitted["results"][0]["guides"]
    assert layout["common_core_radius_mm"] == pytest.approx(1.989)
    assert layout["outer_radius_mm"] > 2.01
    assert fitted["clamp"]["travel"]["minimum_lift_mm"] == pytest.approx(7.27)
    seat, pin, _ = fitted["trial_jobs"]
    for feature, key in zip([seat["part"]["features"][-1], *pin["part"]["base"]["steps"]],
                            ["bore", "stem", "guide"], strict=True):
        tol = feature["diameter_tolerance"]
        assert {k: tol[k] for k in ("lower", "upper")} == guides["fit"][key]
    # Keep the same product. Install a larger hollow guide and one strip per side.
    previous = guides.copy()
    guides.update(plate_size_mm=[65, 47], guide_diameter_mm=10, stem_mm=7.9, bore_mm=7.91,
                  x_range_mm=[17]*2, y_range_mm=[14.06]*2)
    guides["retainer"] = dict(basis="trial", model="Bar", title="压条", material="AL6061",
                              part_no="T-05", strip_width_mm=12, strip_length_mm=40, strip_thickness_mm=8,
                              rear_space_mm=11, thread="M4", full_thread_lengths_mm=[16, 20, 25],
                              head_diameters_mm=[6.78, 7.22], head_height_max_mm=4,
                              passage_mm=4.5, passage_error_mm=.08, radial_error_mm=.12,
                              stack_error_mm=.2, thread_loss_mm=.7, minimum_engagement_mm=4,
                              minimum_wall_mm=1.5, minimum_bearing_mm=.8)
    args["batch"]["clamp"]["travel"].update(strokes_mm=[10, 12], overhead_z_mm=40)
    held = call()
    assert held["clamp"]["travel"]["minimum_lift_mm"] == pytest.approx(11.47)
    retainer = held["results"][0]["guides"]["retainer"]
    assert retainer["selected_length_mm"] == 20 and not retainer["screws_modelled"]
    seat, bush, bar, head = held["trial_jobs"]
    assert bush["part"]["base"]["bores"][0]["diameter"] == 4.5
    assert bar["part"]["features"][0]["positions"] == [[0, -14.06], [0, 14.06]]
    assembly, = held["guide_assemblies"]
    assert [p["place"]["offset"] for p in assembly["components"][5:]] == [[-17, 0, -8], [17, 0, -8]]
    guides["retainer"]["screw"] = dict(model="TrialM4", part_no="TEST-20", material="SUS304", basis="test",
                                       thread="M4", length_mm=20, pitch_mm=.7, socket_flats_mm=3,
                                       socket_depth_mm=2)
    bolted = call()
    assert bolted["trial_jobs"] == held["trial_jobs"]
    assert bolted["guide_screw"]["checks"]["passed"]
    assert bolted["guide_screw"]["part"]["category"] == "standard"
    mount, = bolted["guide_mounts"]
    assert mount["shoulder_z_mm"] == 14 and mount["tail_z_mm"] == 1
    installed, = bolted["guide_assemblies"]
    assert installed["name"] == mount["assembly"] and len(installed["components"]) == 11
    service, = bolted["service_trials"]
    lifted = service["assembly"]
    assert lifted["components"][:-1] == installed["components"] and service["lift_mm"] == 12
    assert not service["product_included"] and not service["actuation_authorized"]
    assert service["mount"]["assembly"] == lifted["name"] != mount["assembly"]
    head = lifted["components"][-1]
    assert head["source"] == "part:" + trial["model"] and head["place"]["rotate"] == [180, 0, 0]
    task = args["batch"]["tasks"][0]
    tx, ty, tz = bolted["clamp"]["contacts"][0]["head_rx180_translation_mm"]
    assert head["place"]["offset"] == service["mount"]["raised_head_mm"]
    assert head["place"]["offset"] == pytest.approx([tx, ty, tz+task["base_thickness_mm"]+task["pad_height_mm"]+12])
    for guide, screw in zip(installed["components"][1:5], installed["components"][7:], strict=True):
        assert screw["place"]["offset"] == [*guide["place"]["offset"][:2], 18]
        assert screw["place"]["rotate"] == [180, 0, 0]
    guides["retainer"]["screw"]["length_mm"] = 25
    mismatch = call()
    assert not mismatch["trial_jobs"] and "guide_mounts" not in mismatch
    assert "screw_length_mismatch" in mismatch["results"][0]["guides"]["retainer"]["rejected_by"]
    del guides["retainer"]["screw"]
    guides["retainer"]["rear_space_mm"] = 8
    blocked = call()
    assert blocked["results"][0]["reason"] == "guide_retainer_unresolved" and not blocked["trial_jobs"]
    guides.update(previous)
    del guides["retainer"], guides["fit"]
    guides["bore_mm"] = 3.1
    assert "float allowance" in str(call()["error"])
    del args["batch"]["guides"]
    args["batch"]["clamp"] = dict(trial, model="testseat")
    assert "duplicate clamp" in str(call()["error"])
    args["batch"]["clamp"] = trial
    args["batch"]["tasks"][0]["grid"]["minimum_depth_mm"] = 10
    fail = call()
    assert fail["clamp"]["reason"] == "seat_unresolved" and not fail["trial_jobs"]


def test_clamp_moments_load_imbalance_and_negative_slope():
    from cadmcp.learn.rest_clamp import ClampTrial, force_window

    seats = [("seat", [(-2, -1), (2, -1), (0, 1)], 6)]
    spec = _clamp_inputs()
    spec["cases"] = [dict(name="load", downward_n=8, mx_nmm=2, my_nmm=2)]
    spec["force_bands_n"] = [[1, 2], [4, 6]]
    # Solve independently. R3=(8-2)/2=3, R2-R1=1. At y=-2, dR3/dF=-1/2.
    solution = force_window(seats, ClampTrial(**spec), 9, -2)
    assert solution["total_force_n"] == pytest.approx([0, 5])
    assert [b["contained"] for b in solution["bands"]] == [True, False]
    assert [r["intercept_n"] for r in solution["reactions"]] == pytest.approx([2, 3, 3])
    assert solution["reactions"][2]["reaction_n"] == pytest.approx([.5, 3])
    assert force_window(seats, ClampTrial(**_clamp_inputs()), 9, -1) is None
    skew = dict(_clamp_inputs(), max_tip_share=.6, position_error_mm=.1)
    assert force_window(seats, ClampTrial(**skew), 9, 0) is None
    for invalid in (dict(max_tip_share=1), dict(force_bands_n=[[7, 5]]), dict(half_spans_mm=[2]),
                    dict(cases=spec["cases"]*2), dict(tip_mean_limit_mpa=float("nan"))):
        with pytest.raises(ValueError):
            ClampTrial(**{**spec, **invalid})


def test_overlap_witness_is_not_a_volume_or_clearance_certificate():
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.gp import gp_Pnt
    from cadmcp.learn.step_pair import shared_interior

    def box(x, side):
        return BRepPrimAPI_MakeBox(gp_Pnt(x, x, x), side, side, side).Solid()

    a, b = box(0, 10), box(2, 6)
    row = shared_interior(a, b, margin_mm=.1)
    assert row["point_mm"] == [5, 5, 5]
    assert row["distances_mm"] == pytest.approx([5, 3])
    assert row["volume_mm3"] is None and not row["production_release"]
    hollow = TopExp_Explorer(BRepAlgoAPI_Cut(a, b).Shape(), TopAbs_SOLID).Current()
    for x, y in ((a, box(10, 2)), (a, box(11, 2)), (hollow, box(4, 2))):
        assert shared_interior(x, y, margin_mm=.1)["status"] == "inconclusive"
    assert shared_interior(a, b, margin_mm=4)["status"] == "inconclusive"
    with pytest.raises(ValueError):
        shared_interior(a, b, margin_mm=float("nan"))


@pytest.fixture
def product_inputs(tmp_path, monkeypatch):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    def write(name, body):
        file = tmp_path / (name + ".step")
        writer = STEPControl_Writer()
        assert writer.Transfer(body, STEPControl_AsIs) == IFSelect_RetDone
        assert writer.Write(str(file)) == IFSelect_RetDone
        return dict(file=str(file), sha256=_sha256(file))

    def tool(name, **args):
        return asyncio.run(server.mcp.call_tool(name, args)).structured_content

    def plan(**changes):
        return tool("cad_plan_product_family", request={**request, **changes})

    monkeypatch.setattr(server, "_svc", CadService.from_config(None, workspace_root=str(tmp_path)))
    deck = tmp_path / "method.pptx"
    deck.write_bytes(slides(actions=["水平直通进料", "兼容2款", "单侧间隙≥0.35 mm", "横向总游隙不超过3毫米"]))
    a = dict(write("A", BRepPrimAPI_MakeBox(40, 18, 4).Solid()), name="A", pose_basis="X feed",
             transform=[1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0])
    b = dict(write("B", BRepPrimAPI_MakeBox(18.2, 41, 5).Solid()), name="B", pose_basis="Y feed",
             transform=[0, -1, 0, 1, 0, 0, 0, 0, 1, .01, 0, 0, 1, 0, 0, 0])
    request = dict(project="P", revision="B", process=str(deck), process_sha256=_sha256(deck),
                   pages=[1], variants=[a, b])
    return deck, write, tool, plan, request


def test_learning_cuts_compare_material_not_volume_or_filename(product_inputs, monkeypatch):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from cadmcp.learn import product_bands

    _, write, _, plan, request = product_inputs
    a = request["variants"][0]
    variants = [a]
    for name, y in [("first", 2), ("second", 10), ("first_again", 2)]:
        stock = BRepPrimAPI_MakeBox(38 if name == "first_again" else 40, 18, 4).Solid()
        tool = BRepPrimAPI_MakeBox(gp_Pnt(29 if name == "first_again" else 31, y, -1), 4, 3, 6).Solid()
        solid = TopExp_Explorer(BRepAlgoAPI_Cut(stock, tool).Shape(), TopAbs_SOLID).Current()
        variants.append(dict(a, **write(name, solid), name=name))
    # Distinct STEP bytes, same material in the last region.
    variants[-1]["transform"] = [1, 0, 0, 0, 1, 0, 0, 0, 1, .002, 0, 0, 1, 0, 0, 0]
    request.update(variants=variants, learning_cuts_x_mm=[20])
    r = plan()
    assert r["ok"] and not r["jobs"] and not r["production_release"]
    left, right = r["learning"]["bands"]
    assert [x["action"] for x in left["items"]] == ["baseline", "reuse", "reuse", "study"]
    assert [x["action"] for x in right["items"]] == ["baseline", "study", "study", "reuse"]
    assert right["items"][-1]["reference"] == "first"
    assert right["items"][1]["volume_mm3"] == pytest.approx(right["items"][2]["volume_mm3"])

    def invalid(*args):
        raise ValueError("contradictory intersection")

    monkeypatch.setattr(product_bands, "_compare_solid", invalid)
    r = plan()
    assert r["learning"]["bands"][0]["items"][1]["action"] == "verify_input"


def test_end_plate_approach_and_returned_solid(product_inputs):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from cadmcp.end_plate import EndPlate, _expected

    _, write, _, plan, request = product_inputs
    a = request["variants"][0]
    b = dict(a, **write("wide", BRepPrimAPI_MakeBox(40, 6, 4).Solid()), name="wide")
    c = dict(a, **write("narrow", BRepPrimAPI_MakeBox(40, 4, 4).Solid()), name="narrow")
    sites = [dict(side=side, inner_x_mm=x, center_yz_mm=[2, 2])
             for side, x in [("-X", 5), ("+X", 35)]]
    t = dict(basis="bench", part_no="Test", material="AL6061", sites=sites, width_mm=52,
             height_mm=26, thickness_mm=6, pitch_mm=36, mounting_diameter_mm=4.5, min_web_mm=3,
             axial_loss_mm=.2, radial_loss_mm=.1, bore_deviation_mm=.05, gap_mm=.2,
             bores_mm=[25, 7, 10])
    request.update(variants=[c, b], end_plate=t)
    assert not plan()["jobs"]
    request.update(operation_anchor="1/9/1", count_anchor="1/9/2")
    r = plan()
    assert r["status"] == "hold" and not r["production_release"]
    trials = r["end_clearance"]["trials"]
    assert trials[0]["issue"] == "invalid_radius_or_web"
    assert trials[1]["fits"] == [True, True, False, False]
    assert trials[2]["fits"] == [True]*4
    assert r["jobs"][0]["part"]["parameters"]["Bore"] == 10
    assert r["jobs"][0]["drawing"]["title_block"]["designer"] == "AI"
    assert not plan(end_plate=dict(t, radial_loss_mm=2))["jobs"]
    for d in [10, 11]:
        expected = _expected(EndPlate(**t), d)
        export = write(f"plate{d}", TopExp_Explorer(expected, TopAbs_SOLID).Current())
        checked = plan(built_end_plate=export)
        check = checked["end_clearance"]["export_check"]
        assert check["overlap_mm3"] == [0]*4
        assert check["matched"] == bool(checked["jobs"]) == (d == 10)


def test_end_plate_checks_approach_not_just_final_pose(product_inputs):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    _, write, _, plan, request = product_inputs
    a = request["variants"][0]
    stock = BRepPrimAPI_MakeBox(40, 3, 3).Solid()
    tab = BRepPrimAPI_MakeBox(gp_Pnt(36, 2, 0), 2, 4, 3).Solid()
    tip = TopExp_Explorer(BRepAlgoAPI_Fuse(stock, tab).Shape(), TopAbs_SOLID).Current()
    request.update(variants=[dict(a, **write("smooth", stock)),
                             dict(a, **write("tab", tip), name="tab")],
                   operation_anchor="1/9/1", count_anchor="1/9/2")
    t = dict(basis="review", part_no="Trial", material="AL6061",
             sites=[dict(side="+X", inner_x_mm=25, center_yz_mm=[1.5, 1.5])],
             width_mm=52, height_mm=26, thickness_mm=6, pitch_mm=36, mounting_diameter_mm=4.5,
             min_web_mm=3, axial_loss_mm=.1, radial_loss_mm=.12, bore_deviation_mm=.05,
             gap_mm=.2, bores_mm=[6])
    r = plan(end_plate=t)
    assert not r["jobs"]
    assert r["end_clearance"]["trials"][0]["fits"] == [True, False]


def test_learning_refines_only_failed_regions_and_preserves_changed_sibling(product_inputs, monkeypatch):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from cadmcp.learn import product_bands

    _, write, _, plan, request = product_inputs
    a = request["variants"][0]
    b = dict(a, **write("longer", BRepPrimAPI_MakeBox(45, 18, 4).Solid()), name="longer")
    request.update(variants=[a, b], learning_cuts_x_mm=[20], learning_refinement=1)
    compare = product_bands._compare_solid

    def ambiguous(left, right):
        lo, hi = product_bands._bounds(left)
        if lo[0] < 1 and hi[0] > 19:
            raise ValueError("contradictory intersection")
        return compare(left, right)

    monkeypatch.setattr(product_bands, "_compare_solid", ambiguous)
    learn = plan()["learning"]
    split, = learn["splits"]
    assert split["issues"] == {"longer": "contradictory intersection"}
    assert [b["items"][1]["action"] for b in learn["bands"]] == ["reuse", "reuse", "study"]
    assert all(b["items"][1]["comparisons"][0]["directional_cuts_checked"] for b in learn["bands"][:2])
    original = plan(learning_refinement=0)["learning"]
    assert original["bands"][0]["items"][1]["action"] == "verify_input"
    assert not original["splits"]
    assert not learn["production_release"]


def test_pickup_plate_requires_both_discs_on_every_variant_and_checks_orientation(product_inputs):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from cadmcp.pickup_plate import PickupPlate, _expected

    _, write, _, plan, request = product_inputs
    a = request["variants"][0]
    box = BRepPrimAPI_MakeBox(40, 18, 4).Solid()
    recess = BRepPrimAPI_MakeBox(gp_Pnt(31, 8, 3.9), 2, 2, 2).Solid()
    cut = BRepAlgoAPI_Cut(box, recess)
    b = dict(a, **write("recess", TopExp_Explorer(cut.Shape(), TopAbs_SOLID).Current()), name="B")
    request.update(variants=[a, b], operation_anchor="1/9/1", count_anchor="1/9/2")
    opt = dict(name="Small", basis="test", max_lip_mm=6, stem_min_mm=7.98, stem_max_mm=8,
               bore_mm=8.5, bore_deviation_mm=.05, tool_radius_mm=8)
    key = dict(xy_mm=[23, 11.5], pin_max_mm=4, bore_mm=4.6, deviation_mm=.05, error_mm=.12)
    t = dict(basis="test", part_no="T", material="AL6061", center_xy_mm=[20, 9],
             length_mm=78, width_mm=34, thickness_mm=8, mount_pitch_mm=60, mount_bore_mm=4.5,
             mount_radius_mm=5, min_web_mm=2, min_radial_fit_mm=.1, position_error_mm=.2,
             edge_reserve_mm=.25, backing_depth_mm=1, key=key,
             options=[dict(opt, name="Tight", bore_mm=8.1), opt],
             patterns=[dict(pitch_mm=20, shift_x_mm=x) for x in (0, -5)])
    request["pickup_plate"] = t
    assert not plan(count_anchor=None)["jobs"]
    report = plan()
    result = report["pickup"]
    assert report["status"] == "hold" and not report["production_release"] and not result["lifting_verified"]
    tight, centered, shifted = result["trials"]
    assert tight["issue"] == "stem_fit"
    assert centered["issue"] == "edge_or_recess" and centered["contacts"][-1]["margin_mm"] < 0
    assert all(c["backed"] for c in shifted["contacts"])
    assert shifted["key"]["passes"] and not shifted["key"]["mating_pin_verified"]
    assert result["reversed_margin_mm"] < 0 and result["selected"]["pattern"] == 1
    job, = report["jobs"]
    assert job["part"]["parameters"]["ShiftX"] == -5 and job["drawing"]["title_block"]["designer"] == "AI"
    assert not plan(pickup_plate=dict(t, key=dict(key, xy_mm=[0, 11.5])))["jobs"]
    assert not plan(pickup_plate=dict(t, backing_depth_mm=5))["jobs"]
    assert not plan(variants=[a, dict(b, transform=b["transform"][:11]+[.001, 1, 0, 0, 0])])["jobs"]
    trial = PickupPlate(**t)
    for shift in (-5, 5):
        solid = _expected(trial, trial.options[1], [shift-10, shift+10])
        export = write(f"export{shift}", TopExp_Explorer(solid, TopAbs_SOLID).Current())
        r = plan(built_pickup_plate=export)
        assert r["pickup"]["export_check"]["matched"] == bool(r["jobs"]) == (shift < 0)


def test_pickup_duty_controls_layout_and_missing_evidence_stops_jobs(product_inputs):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    _, write, _, plan, request = product_inputs
    a = request["variants"][0]
    b = dict(a, **write("short", BRepPrimAPI_MakeBox(39, 18, 4).Solid()), name="short")
    request.update(variants=[a, b], operation_anchor="1/9/1", count_anchor="1/9/2")
    payloads = {v["name"]: dict(sha256=v["sha256"], basis="test", mass_upper_kg=.01,
                                center_mm="uniform_step_centroid", center_error_mm=[.1, .1, .1])
                for v in (a, b)}
    duty = dict(basis="test", evidence="trial", payloads=payloads, accel_abs_mm_s2=[2000, 1000, 4000],
                factor=2, vacuum_min_kpa=45)
    opt = dict(name="A", basis="test", max_lip_mm=6, stem_min_mm=7.98, stem_max_mm=8,
               bore_mm=8.5, bore_deviation_mm=.05, tool_radius_mm=8)
    t = dict(basis="test", part_no="T", material="AL6061", center_xy_mm=[20, 9],
             length_mm=78, width_mm=34, thickness_mm=8, mount_pitch_mm=60, mount_bore_mm=4.5,
             mount_radius_mm=5, min_web_mm=2, min_radial_fit_mm=.1, position_error_mm=.2,
             edge_reserve_mm=.25, backing_depth_mm=1, duty=duty, options=[opt],
             patterns=[dict(pitch_mm=20, shift_x_mm=x) for x in (-3, 0)])
    request["pickup_plate"] = t
    demands = plan()
    assert not demands["jobs"]
    load = demands["pickup"]["trials"][0]["load"]
    assert load["issues"] == ["missing_joint_capacity"]
    assert load["cases"]["short"]["center_mm"][0] == pytest.approx(19.5)
    cap = dict(basis="test", evidence="trial", vacuum_required_kpa=46, normal_N=1, lateral_N=1,
               roll_Nmm=5, residual_risk=1, manufacturing=1, installation=1)
    opt["capacity"] = cap
    assert not plan()["jobs"]
    cap["vacuum_required_kpa"] = 45
    duty["preserve"] = dict(option="A", pattern=0)
    r = plan()
    assert r["jobs"] and not r["production_release"]
    assert r["pickup"]["selected"]["pattern"] == 1
    assert r["pickup"]["preservation"]["status"] == "compared"
    assert not r["pickup"]["lifting_verified"]
    # Two passing offers without comparable prices cannot produce a winner.
    t["options"].append(dict(opt, name="B", capacity=dict(cap, total_cost_minor=15)))
    assert not plan()["jobs"]
    cap["total_cost_minor"] = 20
    assert plan()["pickup"]["selected"]["option"] == "B"
    duty["accel_abs_mm_s2"][2] = 10000
    assert not plan()["jobs"]


def test_threaded_catalog_separates_reference_force_from_joint_capacity(product_inputs):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    _, write, _, plan, request = product_inputs
    a = request["variants"][0]
    b = dict(a, **write("short", BRepPrimAPI_MakeBox(39, 18, 4).Solid()), name="short")
    request.update(variants=[a, b], operation_anchor="1/9/1", count_anchor="1/9/2")
    payloads = {v["name"]: dict(sha256=v["sha256"], basis="test", mass_upper_kg=.01,
                                center_mm="uniform_step_centroid", center_error_mm=[.1]*3)
                for v in (a, b)}
    duty = dict(basis="test", evidence="trial", payloads=payloads, accel_abs_mm_s2=[2000, 1000, 4000],
                factor=2, vacuum_min_kpa=45, preserve=dict(option="A", pattern=0))
    common = dict(maker="Test", source="fixture", male_thread="M5", projection_error_mm=.2,
                  lost_thread_mm=1, min_engagement_mm=3, wrench_flats_mm=8, tool_radius_mm=6)
    ports = dict(basis="trial", thickness_loss_mm=.2, min_end_gap_mm=1, radial_error_mm=.15,
                 front=dict(common, part_number="F", projection_mm=4.7),
                 rear=dict(common, part_number="R", projection_mm=4.5))
    opt = dict(name="A", ports=ports, nominal_lip_mm=6, max_lip_mm=6.8, theoretical_normal_N=1.4,
               reference_vacuum_kpa=60, reference_surface="test")
    t = request["pickup_plate"] = dict(
        basis="test", part_no="T", material="AL6061", center_xy_mm=[20, 9], length_mm=78,
        width_mm=34, thickness_mm=8, mount_pitch_mm=60, mount_bore_mm=4.5, mount_radius_mm=5,
        min_web_mm=2, position_error_mm=.2, edge_reserve_mm=.25, backing_depth_mm=1, duty=duty,
        options=[opt], patterns=[dict(pitch_mm=14, shift_x_mm=0)])
    blocked = plan()
    assert not blocked["jobs"] and blocked["pickup"]["trials"][0]["issue"] == "opposed_ports"
    t["thickness_mm"] = 12
    result = plan()
    review = result["pickup"]["catalog"]["A"]
    assert not result["jobs"] and not review["reference_pressure_reached"]
    assert not review["theoretical_force_used_as_rating"] and not review["joint_rating_supplied"]
    assert review["requests"][0]["single_cup_maxima"]["shear_upper_N"] > 0
    assert result["pickup"]["trials"][0]["required_radius_mm"] == pytest.approx(4)
    opt["capacity"] = dict(maker="Test", part_number="F", report_sha256="1"*64, evidence="trial",
                           basis="test", vacuum_required_kpa=40, normal_N=1, lateral_N=1,
                           roll_Nmm=5, residual_risk=1)
    trial = plan()
    assert trial["pickup"]["preservation"]["floors"]["gap_margin_mm"] == 1.2
    assert not trial["production_release"]
    hole = trial["jobs"][0]["part"]["features"][0]
    assert hole["type"] == "tapped" and hole["size"] == "M5"


def test_pickup_model_sources_are_bound_before_search(product_inputs):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    deck, write, _, plan, request = product_inputs
    a = request["variants"][0]
    b = dict(a, **write("short", BRepPrimAPI_MakeBox(18, 39, 4).Solid()), name="short",
             transform=[0, -1, 0, 1, 0, 0, 0, 0, 1, 0, .018, 0, 1, 0, 0, 0])
    request.update(variants=[a, b], operation_anchor="1/9/1", count_anchor="1/9/2")
    path = deck.with_suffix(".SLDPRT")
    path.write_bytes(b"saved part")
    frame = dict(configuration="A", configurations=["A"], material="test", database="base",
                 override_mass=False, mass_kg=.002808, sha256=_sha256(path), volume_mm3=2808,
                 bodies=[dict(volume_mm3=2808, area_mm2=1860)],
                 center_mm=[9, 19.5, 2], solid_center_mm=[9, 19.5, 2], inertia_diagonal_kg_m2=[1, 2, 2])
    common = dict(basis="uniform", allowance_percent=5, center_error_mm=[.1]*3)
    native = dict(common, sha256=b["sha256"], native=str(path), native_sha256=frame["sha256"],
                  configuration="A", frame=frame, volume_tolerance_mm3=.01, center_tolerance_mm=.001)
    estimated = dict(common, sha256=a["sha256"], density_upper_kg_m3=1000)
    duty = dict(basis="test", evidence="trial", payloads={"A": estimated, "short": native},
                accel_abs_mm_s2=[2000, 1000, 4000], factor=2, vacuum_min_kpa=45)
    cap = dict(basis="test", evidence="trial", vacuum_required_kpa=40, normal_N=1, lateral_N=1,
               roll_Nmm=5, residual_risk=1)
    opt = dict(name="A", basis="test", max_lip_mm=6, stem_min_mm=7.98, stem_max_mm=8,
               bore_mm=8.5, bore_deviation_mm=.05, tool_radius_mm=8, capacity=cap)
    request["pickup_plate"] = dict(
        basis="trial", part_no="T", material="AL6061", center_xy_mm=[20, 9],
        length_mm=78, width_mm=34, thickness_mm=8, mount_pitch_mm=60, mount_bore_mm=4.5,
        mount_radius_mm=5, min_web_mm=2, min_radial_fit_mm=.1, position_error_mm=.2,
        edge_reserve_mm=.25, backing_depth_mm=1, duty=duty, options=[opt],
        patterns=[dict(pitch_mm=20, shift_x_mm=0)])
    r = plan()
    assert r["jobs"] and not r["production_release"]
    t = r["pickup"]
    data = t["model_payloads"]["short"]
    assert data["center_mm"] == pytest.approx([19.5, 9, 2])
    assert data["mass_upper_kg"] == pytest.approx(.002808*1.05)
    cases = t["trials"][0]["load"]["cases"]
    assert cases["short"]["center_mm"] == data["center_mm"]
    assert cases["A"]["mass_upper_kg"] == pytest.approx(.00288*1.05)
    limit = cases["A"]["exclusive_density_limit_kg_m3"]
    for ratio in (1.001, .999):
        estimated["density_upper_kg_m3"] = limit*ratio
        assert bool(plan()["jobs"]) == (ratio < 1)
    estimated["density_upper_kg_m3"] = 1000
    lid = write("lid", BRepPrimAPI_MakeBox(10, 10, 1).Solid())
    pose = [1, 0, 0, 0, 1, 0, 0, 0, 1, .015, .004, -.001, 1, 0, 0, 0]
    duty["common_parts"] = [dict(lid, name="lid", transform=pose, pose_basis="attached",
                                 payload=dict(common, sha256=lid["sha256"], density_upper_kg_m3=1000))]
    loaded = plan()
    assert loaded["jobs"] and not loaded["pickup"]["carried_conflicts"]
    cases = loaded["pickup"]["trials"][0]["load"]["cases"]
    assert cases["short"]["mass_upper_kg"] == pytest.approx(.002908*1.05)
    assert cases["A"]["mass_upper_kg"] == pytest.approx(.00298*1.05)
    assert "exclusive_density_limit_kg_m3" not in cases["A"]
    assert cases["A"]["height_max_mm"] > cases["A"]["at_upper_masses"]["height_max_mm"]
    pose[11] = -.0005
    conflict = plan()
    assert not conflict["jobs"] and conflict["pickup"]["selected"] is None
    assert [x["volume_mm3"] for x in conflict["pickup"]["carried_conflicts"]] == pytest.approx([50, 50])
    assert conflict["pickup"]["trials"][0]["load"]["cases"]  # diagnostics survive
    pose[11] = .004
    assert plan()["pickup"]["carried_conflicts"][0]["issue"] == "reaches_contact_plane"
    duty["contact_part"] = "lid"
    # The small lid cannot support the two cups, even though the body below could.
    narrow = plan()
    assert narrow["pickup"]["top_z_mm"] == pytest.approx([5, 5])
    assert not narrow["jobs"] and narrow["pickup"]["trials"][0]["issue"] == "edge_or_recess"
    wide = write("wide", BRepPrimAPI_MakeBox(32, 18, 2).Solid())
    pose[9:12] = [.004, 0, .004]
    duty["common_parts"][0].update(wide)
    duty["common_parts"][0]["payload"]["sha256"] = wide["sha256"]
    duty["half_turn"] = dict(basis="two feed directions", pivot_xy_mm=[20, 9])
    duty["motion_study"] = dict(basis="stop", floor_mm_s2=[1000, 500, 2000])
    both = plan()
    assert both["jobs"] and both["pickup"]["top_z_mm"] == pytest.approx([6, 6])
    row = both["pickup"]["trials"][0]
    assert len(row["contacts"]) == 8 and all(c["contact_part"] == "lid" for c in row["contacts"])
    assert row["surface_lip_limit_mm"] == pytest.approx(2*(6-.285-.2-.25))
    assert row["load"]["maximum_use"] == max(o["maximum_use"] for o in row["load"]["orientations"].values())
    duty["half_turn"]["pivot_xy_mm"] = [23, 9]
    missed = plan()
    row = missed["pickup"]["trials"][0]
    assert not missed["jobs"] and row["issue"] == "edge_or_recess"
    assert all(c["orientation"] == "turned" for c in row["contacts"] if c["margin_mm"] < 0)
    pose[11] = -.002
    assert plan()["pickup"]["carried_conflicts"][0]["issue"] == "reaches_contact_plane"
    duty.pop("contact_part")
    duty.pop("motion_study")
    duty.pop("half_turn")
    duty.pop("common_parts")
    # The model agrees internally, but not with the registered STEP centroid.
    frame.update(center_mm=[9, 19.51, 2], solid_center_mm=[9, 19.51, 2])
    mismatch = plan()
    assert not mismatch["jobs"] and not mismatch["pickup"]["trials"]
    assert mismatch["pickup"]["model_payloads"]["short"]["issue"] == "native_step_mismatch"
    path.write_bytes(b"edited")
    assert plan()["error"]["code"] == "CHECKS_NOT_PASSED"


def test_real_product_family_mcp_and_export_readback(product_inputs):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer

    deck, write, tool, plan, request = product_inputs
    a, b = request["variants"]
    discovery = plan()
    assert discovery["paragraphs"]["1/9/1"] == "水平直通进料"
    assert discovery["limits"]["candidates"] == {
        "count_anchor": {"1/9/2": 2}, "gap_anchor": {"1/9/3": .35}, "play_anchor": {"1/9/4": 3}}
    assert discovery["jobs"] == [] and discovery["variants"][1]["size_xyz_mm"] == pytest.approx([41, 18.2, 5])
    assert discovery["variants"][1]["center_xyz_mm"] == pytest.approx([30.5, -9.1, 2.5])
    guide = dict(part_no="PG", material="AL6061", basis="trial", length_mm=80, side_mm=9, depth_mm=7,
                 floor_mm=6, profile_error_mm=.1, center_error_mm=.05, yaw_deg=0, width_deviation_mm=.05,
                 nominal_increment_mm=.1, length_loss_mm=1, depth_loss_mm=.5)
    request.update(operation_anchor="1/9/1", count_anchor="1/9/2", gap_anchor="1/9/3", play_anchor="1/9/4",
                   guide=guide)
    result = plan()
    assert result["status"] == "hold" and not result["production_release"]
    assert result["nominal_limits_mm"] == pytest.approx([19.25, 20.75])
    assert result["jobs"][0]["part"]["parameters"]["SlotW"] == 20
    assert result["choice"] == dict(nominal_mm=20, lower_reserve_mm=.75, upper_reserve_mm=.75)
    assert result["minimum_side_gap_mm"] == pytest.approx(.725)
    assert result["maximum_total_play_mm"] == pytest.approx(2.25)
    assert tool("cad_preflight_sw_queue", jobs=result["jobs"])["status"] == "compiled"
    larger = dict(b, **write("C", BRepPrimAPI_MakeBox(21, 41, 5).Solid()), name="C")
    split = plan(variants=[larger, a])
    assert split["status"] == "unproven" and not split["jobs"]
    assert split["groups"] == [dict(variants=["A"], nominal_limits_mm=[19.1, 20.7]),
                               dict(variants=["C"], nominal_limits_mm=[22.1, 23.7])]
    for changes in (dict(variants=[a]), dict(operation_anchor=None), dict(play_anchor=None),
                    dict(play_anchor=None, guide=dict(guide, max_total_play_mm=7)),
                    dict(guide=dict(guide, depth_mm=5)), dict(guide=dict(guide, length_mm=42)),
                    dict(guide=dict(guide, nominal_increment_mm=3)), dict(guide=dict(guide, yaw_deg=5))):
        held = plan(**changes)
        assert held["status"] == "unproven" and not held["jobs"] and held["pending"]
    for changes in (dict(guide=dict(guide, min_side_gap_mm=.2)), dict(gap_anchor="2/9/9"),
                    dict(variants=[a, dict(b, sha256="0"*64)])):
        assert plan(**changes)["error"]["code"] == "SPEC_INVALID"

    def export(width):
        stock = BRepPrimAPI_MakeBox(gp_Pnt(-40, -19, 0), 80, 38, 13).Solid()
        slot = BRepPrimAPI_MakeBox(gp_Pnt(-41, -width/2, 6), 82, width, 8).Solid()
        cut = BRepAlgoAPI_Cut(stock, slot).Shape()
        return write("guide", TopExp_Explorer(cut, TopAbs_SOLID).Current())

    actual = plan(built_guide=export(20))
    assert actual["export_check"]["matched"] and actual["jobs"]
    assert len(actual["export_check"]["centered_trials"]) == 2
    wrong = plan(built_guide=export(22))
    assert not wrong["jobs"] and not wrong["export_check"]["matched"]
    assert all(r["overlap_mm3"] == 0 for r in wrong["export_check"]["centered_trials"])
    collision = plan(built_guide=export(17))
    assert all(r["overlap_mm3"] > 0 for r in collision["export_check"]["centered_trials"])
    deck.write_bytes(slides())
    assert plan()["error"]["code"] == "CHECKS_NOT_PASSED"


def test_mounted_product_family(product_inputs):
    from itertools import product
    import math

    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.TopAbs import TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from mcp.server.mcpserver.exceptions import ToolError
    from cadmcp.detailing import plan_part_drawing
    from cadmcp.ir import DrawingSpec, PartSpec
    from cadmcp.ir.resolve import resolve_part
    from test_guide_mount import mount_inputs

    _, write, tool, plan, request = product_inputs
    guide = dict(part_no="PG", material="AL6061", basis="trial", length_mm=80, side_mm=9, depth_mm=11,
                 floor_mm=6, profile_error_mm=.1, center_error_mm=.05, yaw_deg=0, width_deviation_mm=.05,
                 nominal_increment_mm=.1, length_loss_mm=1, depth_loss_mm=.5)
    mount = mount_inputs()
    request.update(operation_anchor="1/9/1", count_anchor="1/9/2", gap_anchor="1/9/3", play_anchor="1/9/4",
                   guide=guide, mount=mount)
    result = plan()
    assert result["status"] == "hold" and not result["production_release"]
    assert len(result["jobs"]) == 3 and len(result["assembly"]["components"]) == 6
    assert len(result["required_mounting_sites"]) == 4
    for job in result["jobs"][:2]:
        drawing = DrawingSpec(**job["drawing"])
        sheet = plan_part_drawing(drawing, resolve_part(PartSpec(**job["part"])))
        tags = [d.extra for d in sheet.dims if d.kind == "tag"]
        assert len(tags) == 4
        for tag in tags:
            x, _, radius = tag["hole_rim_mm"]
            start = tag["sheet_at"][0]
            assert start >= x + radius + 4 or start + 4 <= x - radius - 4
            center = start + 2
            assert abs(center-x) == min(abs(center-t["hole_rim_mm"][0]) for t in tags)
    args = {k: result[k] for k in ("jobs", "assembly", "assembly_drawing", "required_mounting_sites")}
    assert tool("cad_preflight_sw_queue", **args, quantity_per_assembly=True)["status"] == "compiled"
    search = dict(basis="trial", extra_diameters_mm=[5.8, 5.9, 6, 6.2], bearing_diameter_min_mm=8.2,
                  min_root_gap_mm=.1, min_bearing_width_mm=.9)
    revised = dict(mount, clearance_search=search, screws=dict(mount["screws"], radial_allowance_mm=.12))
    update = plan(mount=revised)
    assert update["mounting"]["screw_screen"]["selected"] == 10
    assert update["assembly"]["mounting_sites"] == update["required_mounting_sites"]
    assert {s["clearance_diameter_mm"] for s in update["required_mounting_sites"]} == {6}
    changed = update["jobs"][0]["part"]
    assert changed["parameters"] == result["jobs"][0]["part"]["parameters"]
    assert resolve_part(PartSpec(**changed)).holes[0].drill == 6
    assert tool("cad_preflight_sw_queue", **{k: update[k] for k in args},
                quantity_per_assembly=True)["status"] == "compiled"
    locked = plan(mount=dict(revised, clearance_search=dict(search, extra_diameters_mm=[])))
    assert not locked["jobs"] and "assembly" not in locked
    failed = plan(mount=dict(mount, base_thicknesses_mm=[18]))
    assert failed["status"] == "unproven" and failed["jobs"] == [] and "assembly" not in failed

    def axis(x, y, z):
        return gp_Ax2(gp_Pnt(x, y, z), gp_Dir(0, 0, 1))

    def export(name, solid):
        return write(name, TopExp_Explorer(solid, TopAbs_SOLID).Current())

    plate = BRepPrimAPI_MakeBox(gp_Pnt(-40, -27, 0), 80, 54, 17).Solid()
    slot = BRepPrimAPI_MakeBox(gp_Pnt(-41, -10, 6), 82, 20, 12).Solid()
    plate = BRepAlgoAPI_Cut(plate, slot).Shape()
    bed = BRepPrimAPI_MakeBox(gp_Pnt(-50, -33, 0), 100, 66, 20).Solid()
    tip = 2.1 / math.tan(math.radians(59))
    for x, y in product((-27, 27), (-18.5, 18.5)):
        for radius, z in ((2.75, -1), (5, 11.3)):
            plate = BRepAlgoAPI_Cut(plate, BRepPrimAPI_MakeCylinder(axis(x, y, z), radius, 20).Solid()).Shape()
        bed = BRepAlgoAPI_Cut(bed, BRepPrimAPI_MakeCylinder(axis(x, y, 6), 2.1, 15).Solid()).Shape()
        bed = BRepAlgoAPI_Cut(bed, BRepPrimAPI_MakeCone(axis(x, y, 6-tip), 0, 2.1, tip).Solid()).Shape()
    gauge = BRepPrimAPI_MakeCylinder(4.25, 5).Solid()
    for radius, z, length in ((2.5, 5, 11.3), (2.1, 16.3, 8.7)):
        gauge = BRepAlgoAPI_Fuse(gauge, BRepPrimAPI_MakeCylinder(axis(0, 0, z), radius, length).Solid()).Shape()
    request.update(built_guide=export("guide", plate))
    with pytest.raises(ToolError, match="all three STEP exports"):
        plan()
    request.update(built_base=export("bed", bed), built_gauge=export("gauge", gauge))
    check = plan()["export_check"]
    assert check["matched"] and len(check["installation"]["pairs"]) == 15
    assert not check["installation"]["thread_verified"]
    stale = plan(mount=revised)
    assert not stale["export_check"]["matched"] and not stale["jobs"] and "assembly" not in stale
    assert stale["export_check"]["solid"]["source_only_mm3"] == pytest.approx(
        4 * math.pi * (3**2 - 2.75**2) * 11.3)
    bad = plan(built_gauge=write("wrong", BRepPrimAPI_MakeCylinder(4.25, 25).Solid()))
    assert not bad["export_check"]["matched"] and not bad["jobs"]
    assert any(pair["overlap_mm3"] > 0 for pair in bad["export_check"]["installation"]["pairs"])
    assert not {"assembly", "assembly_drawing", "required_mounting_sites"}.intersection(bad)
