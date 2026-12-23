import asyncio
import json
from pathlib import Path

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.learn.screw_routes import ScrewRouteStudy, limit_clearance, registered_parts
from cadmcp.policy import Policy


@pytest.fixture
def study(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    root = tmp_path/"fixture.SLDASM"
    root.write_bytes(b"fixture")
    structure = tmp_path/"assembly.json"
    snapshot = dict(ok=True, configuration="C", suppressed=[], native=[dict(path=[], definition=f"{root}|C")],
                    native_sha256={str(root): _sha256(root)}, locations=[])
    exports = []
    for name, solid, pose in [
        ("bolt", BRepPrimAPI_MakeCylinder(2., 8.).Shape(), [[1, 0, 0, 0], [0, 0, 1, 0], [0, -1, 0, 0]]),
        ("wall", BRepPrimAPI_MakeBox(2., 1., 1.).Shape(), [[1, 0, 0, 5], [0, 1, 0, -19], [0, 0, 1, 2.5]]),
    ]:
        native = tmp_path/(name+".SLDPRT")
        native.write_text(name, encoding="utf-8")
        step = tmp_path/(name+".step")
        writer = STEPControl_Writer()
        writer.Transfer(solid, STEPControl_AsIs)
        writer.Write(str(step))
        exports.append(dict(native=str(native), native_sha256=_sha256(native), configuration="A",
                            step=str(step), sha256=_sha256(step)))
        row = dict(path=[name+"-1"], definition=f"{native}|A")
        snapshot["native"].append(row)
        snapshot["locations"].append(dict(row, matrix_mm=pose+[[0, 0, 0, 1]]))
        snapshot["native_sha256"][str(native)] = _sha256(native)
    structure.write_text(json.dumps(snapshot), encoding="utf-8")
    return ScrewRouteStudy(basis="test", structure=str(structure), structure_sha256=_sha256(structure),
                           assembly_sha256=_sha256(root), configuration="C", exports=exports, screws=["bolt-1"],
                           head_diameter_mm=4, overall_length_mm=8, driver_radius_mm=1, driver_length_mm=5,
                           handle=dict(radius_mm=4, length_mm=14), required_gap_mm=.2, straight_stroke_mm=16,
                           pulls_mm=[10, 12], side_mm=12, azimuths_deg=[0, 180])


def test_reject_inconsistent_or_incomplete_structure(study):
    for fault in ("suppressed", "missing", "reflection", "alias", "configuration", "duplicate"):
        data = json.loads(Path(study.structure).read_text(encoding="utf-8"))
        if fault == "suppressed":
            data["suppressed"] = ["hidden"]
        if fault == "missing":
            data["locations"].pop()
        if fault == "reflection":
            data["locations"][0]["matrix_mm"][0][0] = -1
        if fault == "alias":
            data["locations"][0]["definition"] = data["locations"][1]["definition"]
        if fault == "configuration":
            data["configuration"] = "B"
        if fault == "duplicate":
            data["native"][1]["path"] = data["native"][2]["path"]
        with pytest.raises(ValueError):
            registered_parts(data, study)


def test_square_and_reversed_parts_cannot_pass_as_head_envelope():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone
    from OCP.gp import gp_Pnt
    from cadmcp.learn.screw_routes import _check_envelope

    with pytest.raises(ValueError, match="radial"):
        _check_envelope(BRepPrimAPI_MakeBox(gp_Pnt(-2, -2, 0), 4., 4., 8.).Shape(), 2., 8.)
    with pytest.raises(ValueError, match="head rim"):
        _check_envelope(BRepPrimAPI_MakeCone(1., 2., 8.).Shape(), 2., 8.)


def test_common_moves_require_equal_world_vectors_and_keep_different_pulls():
    from cadmcp.learn.screw_routes import _common_moves

    def site(name, angle, side, outward, pulls):
        rows = [dict(pull_mm=p, minimum_mm=.5, rejected_by=[] if p in pulls else ["handle"])
                for p in (14, 15, 20)]
        d = dict(azimuth_deg=angle, side_mm=side, options=rows, exit_bound=dict(min_margin_mm=.4))
        return dict(screw=name, outward=outward, directions=[d])

    a = site("a", 0, [20, 0, 0], [0, 0, 1], [14, 15])
    b = site("b", 90, [20, 0, 0], [0, 0, 1], [20])
    group, = _common_moves([a, b])
    assert group["same_pull"] == []
    assert [m["pull_mm"] for m in group["individual_pulls"]] == [14, 20]
    c = site("c", 0, [20, 0, 0], [0, 0, 1], [15, 20])
    assert _common_moves([a, c])[0]["same_pull"] == [dict(pull_mm=15, clearance_mm=.4)]
    assert not _common_moves([a, dict(c, outward=[0, 0, -1])])
    assert not _common_moves([a, site("d", 0, [0, 20, 0], [0, 0, 1], [15])])
