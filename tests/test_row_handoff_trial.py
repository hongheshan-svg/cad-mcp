import json
from copy import deepcopy

import pytest

from cadmcp.changeset import _sha256
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.line_plan import ProcessLine
from test_module_board import _axis_plate, _handoff, _write, board
from test_process_line import call


def _pose(item):
    place = item["place"]
    return matmul(translate(*place["offset"]), rotate_xyz(*place["rotate"]))


def _readback(root, asm):
    path = root/(asm["name"]+".SLDASM")
    path.write_bytes(b"trial assembly")
    snapshot = dict(ok=True, configuration="Main", suppressed=[], native_sha256={str(path): _sha256(path)},
                    native=[dict(path=[], definition=str(path)+"|Main")], locations=[])
    for v in asm["components"]:
        part = root/(v["source"].split(":")[1]+".SLDPRT")
        part.write_bytes(part.name.encode())
        snapshot["native_sha256"][str(part)] = _sha256(part)
        entry = dict(path=[v["id"]+"-native"], definition=str(part)+"|A")
        snapshot["native"].append(entry)
        snapshot["locations"].insert(0, dict(entry, matrix_mm=_pose(v)))
    record = root/"assembly.json"
    record.write_text(json.dumps(snapshot), encoding="utf8")
    return dict(configuration="Main", assembly_sha256=_sha256(path), structure=str(record),
                structure_sha256=_sha256(record))


def _stack_trial(request, root, *, transport=None, bank=None):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt

    from cadmcp.learn.step_access import _cylinder
    from cadmcp.opposed_pilots import opposed_solid
    from cadmcp.row_rest import _reference

    req = _handoff(request, root)
    if transport:
        row = request["board"]["product_row"]
        row.pop("shared")
        req["payload_from_steps"]["products"].pop("cap")
        row["rest"]["transport"] = transport
    request["service"]["cases"][0]["return_ms"] = 1750
    req["ratings"]["payload"]["payload_kg"] = 1.3
    req["adapter"]["built"] = _axis_plate(root)
    if bank:
        request["board"]["receiver_bank"] = bank
        # The longer interval now admits the slower, lower-cost drive with
        # the same mounting pattern. Bind the sample to that trial.
        req["adapter"]["built"]["model"] = "cycle"
        req["ratings"]["cycle"]["speed_mm_s"] = 57
    first = call(request)
    b, layout = request["board"], first["board"]
    size = layout["length_mm"], layout["width_mm"]
    thick = b["thickness_mm"]
    body = BRepPrimAPI_MakeBox(gp_Pnt(-size[0]/2, -size[1]/2, 0), *size, thick).Solid()
    for x, y in layout["centers_mm"]:
        hole = _cylinder((x, y, 0), (0, 0, 1), layout["diameter_mm"]/2, -1, thick+1)
        body = BRepAlgoAPI_Cut(body, hole).Shape()
    b["built"] = _write(root/"board.step", body)
    riser = _write(root/"riser.step", opposed_solid(first["stack"]["length_mm"], **first["stack"]["profile"]))
    rest = _reference(ProcessLine(**request).board.product_row.rest, first["product_row"]["options"][0]["rest"])
    pad = _write(root/"rest.step", rest)
    raw = _readback(root, first["assembly"])
    b["stack"]["capture"] = dict(**raw, board_configuration="A", riser_configuration="A",
         board_native_sha256=_sha256(root/"ModuleBoard.SLDPRT"), riser_native_sha256=_sha256(root/"StationRiser.SLDPRT"),
         riser_step=riser["file"], riser_step_sha256=riser["sha256"],
         rest=dict(native_sha256=_sha256(root/"StationRest.SLDPRT"), step=pad["file"],
                   step_sha256=pad["sha256"], configuration="A"))
    return first


def test_closest_index_bounds_cover_endpoint_reverse_and_missed_midpoint(monkeypatch):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from OCP.gp import gp_Pnt
    from cadmcp import handoff_sweep as sweep

    def box(x, y):
        return BRepPrimAPI_MakeBox(gp_Pnt(x, y, 0), .2, .2, .2).Solid()

    moving = {"finger": box(0, 0)}
    fixed = {"far": box(0, 50), "near": box(7.3, 2)}
    for interval in [(-10., 10.), (10., -10.)]:
        r = sweep.closest_index(moving, fixed, interval, .5)
        assert r["status"] == "separated" and r["against"] == "near"
        assert r["lower_bound_mm"] <= 1.8 <= r["distance_mm"]+1e-8
        assert r["distance_mm"]-r["lower_bound_mm"] <= .05
        assert r["offset_mm"] == pytest.approx(interval[0]+r["fraction"]*(interval[1]-interval[0]))
    edge = sweep.closest_index(moving, {"end": box(10.7, 0)}, (-10, 10), .2)
    assert edge["status"] == "separated" and edge["lower_bound_mm"] <= .5 <= edge["distance_mm"]
    thin = sweep.closest_index(moving, {"pin": box(3.41, 0)}, (-10, 10), .01)
    assert thin["status"] == "gap_review" and 3.19 < thin["offset_mm"] < 3.63
    assert sweep.closest_index(moving, fixed, (-10, 10), .5, budget=1)["status"] == "unresolved"

    def failed(*args):
        raise ValueError("no result")

    monkeypatch.setattr(sweep, "_separation", failed)
    assert sweep.closest_index(moving, fixed, (-10, 10), .5)["status"] == "unresolved"
