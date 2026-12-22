import asyncio
import json
from pathlib import Path

import pytest

from cadmcp.changeset import _sha256
from cadmcp.errors import CadError
from cadmcp.gateway import server
from cadmcp.gateway.service import CadService
from cadmcp.gateway.station_input import screw_routes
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


def test_native_pose_and_handle_transfer_change_route(tmp_path, study):
    api = server.init(CadService(Policy(tmp_path, tmp_path/"release"), []))
    result = asyncio.run(api.call_tool("cad_check_screw_routes", {"request": study.model_dump(mode="json")}))
    report = result.structured_content
    assert report["ok"] and not report["service_authorized"] and not report["production_release"]
    row, = report["sites"]
    assert row["outward"] == pytest.approx([0, -1, 0])
    blocked, clear = row["directions"]
    assert blocked["options"][0]["rejected_by"] == ["handle_shift"]
    assert blocked["options"][0]["handle_shift"]["contacts"] == ["wall-1"]
    assert clear["options"][0]["rejected_by"] == []
    best = row["candidate"]
    assert best["pull_mm"] == 10 and best["azimuth_deg"] == 180
    assert best["swept_bounds_mm"][0] == pytest.approx([-16, -29, -4])
    assert best["swept_bounds_mm"][1] == pytest.approx([4, 8, 4])
    study.handle = None
    study.azimuths_deg = [0]
    run = lambda: screw_routes(Policy(tmp_path, tmp_path/"release"), study)
    assert run()["sites"][0]["candidate"]
    study.side_mm = 8
    assert run()["sites"][0]["directions"][0]["options"][0]["rejected_by"] == ["exit_plane"]


def test_station_limit_includes_shared_corner_and_initial_tool(tmp_path, study):
    args = study.model_dump()
    args["limits"] = [dict(name="side", normal=[-1, 0, 0], limit_mm=16.1)]
    bounded = ScrewRouteStudy(**args)
    r = screw_routes(Policy(tmp_path, tmp_path/"release"), bounded)
    assert r["missing_routes"] == ["bolt-1"]
    row = r["sites"][0]["directions"][1]["options"][0]
    assert row["rejected_by"] == ["station_limit"] and row["limit"]["component"] == "handle"
    assert row["minimum_mm"] == pytest.approx(.1)
    args["limits"] = [dict(name="corner", normal=[-.6, -.8, 0], limit_mm=25)]
    # Moving +X retreats from the plane. The axial endpoint is limiting.
    limit = limit_clearance(ScrewRouteStudy(**args), [0, 0, 0], [0, -1, 0], [12, 0, 0], 10)
    assert limit["minimum_mm"] == pytest.approx(25-.8*29-.6*4)
    args["limits"][0]["normal"] = [0, 2, 0]
    with pytest.raises(ValueError, match="unit"):
        ScrewRouteStudy(**args)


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


@pytest.mark.parametrize("field", ["assembly", "native", "structure", "step"])
def test_changed_inputs_are_not_accepted(tmp_path, study, field):
    target = dict(assembly=tmp_path/"fixture.SLDASM", structure=study.structure,
                  step=study.exports[1].step, native=study.exports[0].native)[field]
    Path(target).write_bytes(b"changed")
    with pytest.raises(CadError, match="changed|hash mismatch"):
        screw_routes(Policy(tmp_path, tmp_path/"release"), study)


def test_square_and_reversed_parts_cannot_pass_as_head_envelope():
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCone
    from OCP.gp import gp_Pnt
    from cadmcp.learn.screw_routes import _check_envelope

    with pytest.raises(ValueError, match="radial"):
        _check_envelope(BRepPrimAPI_MakeBox(gp_Pnt(-2, -2, 0), 4., 4., 8.).Shape(), 2., 8.)
    with pytest.raises(ValueError, match="head rim"):
        _check_envelope(BRepPrimAPI_MakeCone(1., 2., 8.).Shape(), 2., 8.)


def test_measured_rounded_head_recovers_displaced_axis_and_binds_identity(tmp_path, study):
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from cadmcp.learn.step_pair import _mounted
    from cadmcp.screw_rims import reconstruct_faces
    from test_screw_rims import patches, profile, rounded_blank

    bolt = study.exports[0]
    body = _mounted(rounded_blank(), [[0, 0, 1, 50], [1, 0, 0, 20], [0, 1, 0, -8]])
    writer = STEPControl_Writer()
    writer.Transfer(body, STEPControl_AsIs)
    writer.Write(bolt.step)
    bolt.sha256 = _sha256(Path(bolt.step))
    measured = profile(reconstruct_faces(patches())).model_dump(mode="json")
    measured.update(sha256=bolt.native_sha256, configuration=bolt.configuration)
    for face in measured["faces"]:
        face["rims"] = [[50+z, 20, -8, r] for _, _, z, r in face["rims"]]
    data = dict(study.model_dump(), measured_profile=measured, overall_length_mm=14, head_diameter_mm=6,
                side_mm=80, pulls_mm=[15], azimuths_deg=[0, 90])

    def run(**updates):
        return screw_routes(Policy(tmp_path, tmp_path/"release"), ScrewRouteStudy(**{**data, **updates}))

    report = run()
    assert report["profile_comparison"]["step_sha256"] == bolt.sha256
    site, = report["sites"]
    assert site["origin_mm"] == pytest.approx([50, -8, -20])
    assert site["outward"] == pytest.approx([-1, 0, 0])
    assert site["directions"][0]["side_mm"] == pytest.approx([0, 80, 0])
    assert site["directions"][1]["side_mm"] == pytest.approx([0, 0, 80])
    assert not report["production_release"] and report["common_moves"]
    for change in (dict(sha256="0"*64), dict(configuration="another")):
        with pytest.raises(CadError, match="does not match every screw"):
            run(measured_profile={**measured, **change})
    with pytest.raises(CadError, match="does not match every screw"):
        run(screws=["bolt-1", "wall-1"])
    for change in (dict(measured_profile=None), dict(overall_length_mm=13), dict(head_diameter_mm=5.9)):
        with pytest.raises(CadError, match="origin, diameter or length"):
            run(**change)
    for face in measured["faces"]:
        for rim in face["rims"]:
            rim[0] += .1
    with pytest.raises(CadError, match="profiles differ"):
        run()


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
