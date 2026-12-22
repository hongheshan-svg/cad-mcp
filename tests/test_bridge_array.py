from types import SimpleNamespace as Obj

import pytest

from cadmcp.bridge_array import plan_array, verify_array
from cadmcp.ir.assembly_resolve import matmul, translate


def _plan():
    option = dict(park_offset_y_mm=-140, pitch_x_mm=160, receiver_bank=dict(bridge=dict(
        slide_z_mm=-60, post_screws=dict(selected=dict(set_count=4)),
        tray_mount=dict(selected=dict(supply=dict(required=8))))))
    study = dict(status="screened", selected=0, cells=2, assumptions=dict(gap_mm=50), options=[option])
    bridge = dict(assembly=dict(name="ReceiverBridge", part_no="S", components=[
        dict(source="part:Clip"), dict(source="part:Clip")]),
        assembly_drawing=dict(title_block=dict(Project="Test")), jobs=[],
        standard_parts=[dict(name="Clip", part_no="C")])
    result = dict(parallel_cells=study, bridge_check=dict(matched=True, measured_bounds_mm=[[-15,-20,0],[15,80,60]]),
                  occupancy=["A","B"], bridge_trial=bridge, poses=dict(parallel=dict(part_no="R")))
    report = dict(drive=dict(traverse=dict(transfer=dict(handoff=dict(station_x_mm=[-20,20])))))
    return (Obj(part_no="T", revision="1"), report, result,
            Obj(cells=2, gap_mm=5, gap_loss_mm=2, width_mm=32), Obj(assembly_sha256="src", configuration="d"))


def test_array_expands_at_nominal_park_and_separates_counts():
    a = plan_array(*_plan())
    assert [s["offset_mm"] for s in a["sites"]] == [[x,-140,-60] for x in (-20,20,140,180)]
    assert a["quantity"] == 4 and a["leaf_count"] == 8 and a["parts"][0]["total"] == 8
    assert a["bounds_mm"] == [[-35,-160,-60],[195,-60,0]]
    assert len(a["gaps"]) == 6 and min(c["gap_mm"] for c in a["gaps"]) == 10
    assert a["drawing"]["title_block"]["designer"] == "AI"
    assert not a["motion_verified"] and not a["production_release"]


@pytest.mark.parametrize("issue", ["height","cells","intra","inter","stock","number","unit"])
def test_array_refuses_unbound_or_crowded_sites(issue):
    args = _plan()
    result, bank = args[2:4]
    opt = result["parallel_cells"]["options"][0]
    if issue == "height":
        opt["receiver_bank"]["bridge"]["slide_z_mm"] -= 1
    if issue == "cells":
        bank.cells = 3
    if issue == "intra":
        bank.gap_loss_mm = 6
    if issue == "inter":
        opt["pitch_x_mm"] = 95
    if issue == "stock":
        opt["receiver_bank"]["bridge"]["post_screws"]["selected"]["set_count"] = 8
    if issue == "number":
        args[0].part_no = "s"
    if issue == "unit":
        result["bridge_check"]["matched"] = False
    with pytest.raises(ValueError):
        plan_array(*args)


def _tree(name, hashes, rows):
    native = [dict(path=[], definition=name+"|d")]
    locations = []
    for path, file, frame in rows:
        record = dict(path=path, definition=file+"|d")
        native.append(record)
        locations.append(dict(**record, matrix_mm=frame))
    return dict(ok=True, configuration="d", suppressed=[], native=native,
                locations=locations[::-1], native_sha256=hashes)


def _case():
    args = _plan()
    a = plan_array(*args)
    root, unit, clip = "BridgeBank.SLDASM", "ReceiverBridge.SLDASM", "Clip.SLDPRT"
    children = [(["Clip-1"],clip,translate(-2,0,0)), (["Clip-2"],clip,translate(2,0,0))]
    single = _tree(unit, {unit:"src",clip:"part"}, children)
    rows, mapping = [], {}
    for i, site in enumerate(a["sites"]):
        path = "Module-"+str(8-i)
        mapping[site["id"]] = path
        transform = translate(*site["offset_mm"])
        rows.append(([path],unit,transform))
        rows.extend(([path,*child],file,matmul(transform,local)) for child,file,local in children)
    tree = _tree(root, {root:"top",unit:"copy",clip:"part"}, rows)
    build = dict(ok=True, file=root, rules=dict(passed=True), regen=dict(status="ok"),
                 summary=dict(part_no="T",instances=4), measured=dict(bbox_bounds_mm=[-35,195,-160,-60,-60,0],
                    saved_workspace_occurrences=dict(nested_members=8, occurrences=mapping)),
                 bom=[dict(part_no="S",kind="assembly",qty=4,instances=list(mapping))])
    return a, Obj(configuration="d", assembly_sha256="top", module_sha256="copy"), tree, build, args[-1], single


def test_native_parent_identity_from_world_frame_not_list_position():
    result = verify_array(*_case())
    assert result["matched"] and result["sites"][0]["path"] == ["Module-8"]
    assert result["quantity"] == 4 and result["leaf_count"] == 8 and not result["motion_verified"]


@pytest.mark.parametrize("issue", ["missing","suppressed","part","parent","copy","leaf","cfg","mapping",
                                  "size","duplicate","qty","module","nonrigid"])
def test_native_rejects_swapped_reference_counts_and_pose(issue):
    args = _case()
    tree, build = args[2:4]
    rows = tree["locations"]
    if issue == "missing":
        rows.pop()
    if issue == "suppressed":
        tree["suppressed"].append("Clip-3")
    if issue == "part":
        rows[0]["matrix_mm"][0][3] += .02
    if issue == "parent":
        rows[-1]["matrix_mm"][0][3] += .02
    if issue == "copy":
        tree["native_sha256"]["ReceiverBridge.SLDASM"] = "src"
    if issue == "leaf":
        tree["native_sha256"]["Clip.SLDPRT"] = "other"
    if issue == "cfg":
        rows[0]["definition"] = tree["native"][-1]["definition"] = "Clip.SLDPRT|other"
    if issue == "mapping":
        build["measured"]["saved_workspace_occurrences"]["occurrences"]["Cell1_Station1"] = "Module-7"
    if issue == "size":
        build["measured"]["bbox_bounds_mm"][0] = -34
    if issue == "duplicate":
        rows[0] = rows[1]
    if issue == "qty":
        build["bom"][0]["qty"] = 8
    if issue == "module":
        build["bom"][0]["part_no"] = "other"
    if issue == "nonrigid":
        rows[0]["matrix_mm"][0][0] = .999
    with pytest.raises(ValueError):
        verify_array(*args)
