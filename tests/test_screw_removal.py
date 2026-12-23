import anyio
import pytest
from pydantic import ValidationError

from cadmcp.assembly_order import plan_order
from cadmcp.gateway.server import init
from cadmcp.ir import AssemblySpec, PartSpec
from cadmcp.ir.assembly_resolve import part_revolve
from cadmcp.ir.resolve import resolve_part
from cadmcp.socket_access import SocketAccess, plan_socket_access
from cadmcp.socket_sweep import SocketSweep, plan_socket_sweep
import retired_entries as retired


def access():
    return dict(basis="test fixture only", socket_flats_min_mm=5.02, straight_start_mm=.2,
                straight_end_mm=3.2, insertion_mm=2.8, depth_error_mm=.1, engagement_min_mm=2.2,
                bottom_gap_mm=.2, centering_mm=.01, phase_error_deg=.2, passage_gap_mm=.2,
                withdrawal_mm=6, drivers=[dict(code="Bit", flats_max_mm=4.95, straight_mm=18,
                    tail=[dict(length_mm=45, diameter_max_mm=14)], cost=1)],
                layers=[dict(owner="Carrier", span_mm=[0, 2.7], bore_min_mm=11, offset_max_mm=.1),
                        dict(owner="Ring", span_mm=[2.9, 5.9], bore_min_mm=8, offset_max_mm=.1)],
                preassembly_excludes=["Ring"],
                removal=dict(seat_layer=0, overall_max_mm=26.3, head_diameter_max_mm=10.2, follow_mm=40))


def sweep(data):
    return SocketSweep.model_validate(dict(access=data, driver_code="Bit", head_height_mm=6, face_error_mm=.1,
        offset_mm=.1, prefix="Pull", sites=[dict(plate="Carrier", tap="Disk", entry_mm=[120, 35, 0],
            inward=[0, 0, -1], drill_diameter_mm=5, drill_depth_mm=15, clearance_diameter_mm=6.6,
            web_mm=9.4, seat_depth_mm=8.6, seat_diameter_mm=11)]))


def test_head_blocked_even_if_socket_driver_alone_fits():
    data = access()
    result = plan_socket_sweep(sweep(data))
    assert result["status"] == "hold"
    row = result["access"]
    assert row["preassembly"]["feasible"] and row["installed"]["blockers"] == ["Ring"]
    blocked, = [c for c in row["checks"] if c["blocked"]]
    assert blocked["section"] == "screw" and blocked["gap_mm"] == -1.2
    assert blocked["retreat_mm"] == [2.9, 32.2]
    assert row["installed"]["screw_clearance_mm"] == 7.8
    assert result["components"][0]["place"]["offset"] == [120, 35, 9.4]
    part = resolve_part(PartSpec.model_validate(result["probe"]))
    assert part.shaft_steps == [(21, 10.8), (91.4, 14.6)]
    data.update(removal=None, withdrawal_mm=30)
    assert plan_socket_sweep(sweep(data))["status"] == "review_only"


def test_follow_and_separation_are_not_interchangeable():
    data = access()
    data["layers"].pop()
    data["preassembly_excludes"] = []
    data["withdrawal_mm"] = 2.9
    data["removal"]["follow_mm"] = 29
    result = plan_socket_sweep(sweep(data))
    assert result["status"] == "hold"
    assert set(result["access"]["installed"]["failures"]) == {"screw_not_clear", "driver_not_separated"}
    data["withdrawal_mm"] = 3
    data["removal"]["follow_mm"] = 29.1
    result = plan_socket_sweep(sweep(data))
    assert result["status"] == "review_only"
    assert result["access"]["installed"]["driver_separation_mm"] == .1
    assert result["access"]["installed"]["screw_clearance_mm"] == .1
    assert result["seats"][0]["outside_margin_mm"] == 57.4


@pytest.mark.parametrize("bad", ["layer", "span", "bore", "diameter", "length", "owner", "offset", "excluded"])
def test_removal_requires_a_matching_shoulder(bad):
    data = access()
    seat = data["layers"][0]
    if bad == "layer":
        data["removal"]["seat_layer"] = 2
    if bad == "span":
        seat["span_mm"] = [0, 2.6]
    if bad == "bore":
        seat["bore_min_mm"] = 12
    if bad == "diameter":
        data["removal"]["head_diameter_max_mm"] = 6
    if bad == "length":
        data["removal"]["overall_max_mm"] = 6.1
    if bad == "owner":
        seat["owner"] = "Disk"
    if bad == "offset":
        seat["offset_max_mm"] = .09
    if bad == "excluded":
        data["preassembly_excludes"].append("Carrier")
    with pytest.raises(ValidationError):
        sweep(data)


def tree():
    return dict(components=dict(Disk=[0, 1, 0, 1, -15, 0], Carrier=[0, 1, 0, 1, 0, 18],
                                Ring=[0, 1, 0, 1, 18.3, 21.3]),
                joins=[dict(id="Station", children=["Disk", "Carrier"], moving="Carrier", offset_mm=[0, 0, 60]),
                       dict(id="Top", children=["Station", "Ring"], moving="Ring", offset_mm=[0, 0, 60])],
                fastenings=[dict(id="Bolt", basis="test", required=["Disk", "Carrier"],
                                  blockers=[], socket_access=access())])


def test_order_rechecks_proposal_without_releasing():
    data = tree()
    plan = plan_order(**data)
    assert plan["status"] == "hold"
    assert any(i["reason"] == "socket_in_place" for i in plan["issues"])
    op, = plan["steps"][0]["fastenings"]
    trial, = op["removal_trials"]
    assert trial["absent"] == ["Ring"] and not trial["removal_path_verified"]
    assert trial["reduced_stack"]["screw_clearance_mm"] == 11
    data["fastenings"][0]["required"].append("Ring")
    late = plan_order(**data)["steps"][1]["fastenings"][0]
    assert not late["removal_trials"] and late["socket_access"]["preassembly"] is None
    data["fastenings"][0]["required"].remove("Carrier")
    with pytest.raises(ValueError):
        plan_order(**data)


def test_axial_limit_without_diameter_blocker_and_unsolved_case():
    data = tree()
    a = data["fastenings"][0]["socket_access"]
    a["layers"][1]["bore_min_mm"] = 18
    a["removal"]["follow_mm"] = 31
    op = plan_order(**data)["steps"][0]["fastenings"][0]
    assert op["removal_trials"][0]["absent"] == ["Ring"]
    a["withdrawal_mm"] = 1
    assert not plan_order(**data)["steps"][0]["fastenings"][0]["removal_trials"]


def ring(name, bores):
    return PartSpec.model_validate(dict(name=name, title="通道", part_no=name, material="S45C",
        base=dict(type="shaft", steps=[dict(length=10, diameter=18)], bores=bores)))


def test_annular_sections_follow_actual_bore_depths():
    part = ring("Bush", [dict(diameter=7), dict(diameter=10, length=3), dict(diameter=9, length=2, side="end")])
    assert part_revolve(resolve_part(part))[0] == [(0, 3, 18, 10), (3, 8, 18, 7), (8, 10, 18, 9)]


@pytest.mark.parametrize("probe,depth,expected", [(6.32,None,False), (10.8,None,True), (8,6,True), (8,None,False)])
def test_ring_and_blind_bottom(svc, probe, depth, expected):
    svc.change_begin("ring")
    svc.build(ring("Bush", [dict(diameter=8, length=depth)]))
    svc.build(PartSpec.model_validate(dict(name="Pin", part_no="Pin", title="规", material="S45C",
        base=dict(type="shaft", steps=[dict(length=12, diameter=probe)]))))
    result = svc.build(AssemblySpec.model_validate(dict(name="Test", title="检查", part_no="Test",
        components=[dict(id=n, source="part:"+n) for n in ("Bush","Pin")])))
    errors = [f for f in result["rules"]["findings"] if f["rule"] == "A007"]
    assert bool(errors) == expected
    if probe == 10.8:
        assert "1.40 mm" in errors[0]["message"]


def test_removal_through_mcp(svc):
    server = retired.init(svc)

    async def run():
        for name, req, expected in [("access", SocketAccess.model_validate(access()), plan_socket_access),
                                    ("sweep", sweep(access()), plan_socket_sweep)]:
            response = await server.call_tool("cad_plan_socket_"+name, {"request": req.model_dump(mode="json")})
            assert response.structured_content == expected(req)
        check = await server.call_tool("cad_plan_assembly_order", tree())
        assert check.structured_content["status"] == "hold"

    anyio.run(run)


def seating():
    data = tree()
    data["fastenings"][0]["socket_access"]["layers"][1]["bore_min_mm"] = 15
    data["joins"][0]["final_contacts"] = [
        dict(moving="Carrier", stationary="Disk", plane_mm=0, basis="joint plane")]
    return data


@pytest.mark.parametrize("reverse", [True, False])
def test_endpoint_requires_explicit_pair_and_preserves_evidence(reverse):
    data = seating()
    join = data["joins"][0]
    if reverse:
        join.update(moving="Disk", offset_mm=[0, 0, -60])
        join["final_contacts"][0].update(moving="Disk", stationary="Carrier")
    report = plan_order(**data)
    assert report["status"] == "review_only" and not report["production_release"]
    check = report["steps"][0]["approach"]
    assert check["unresolved"] == 1 and check["contact_review"]["other_unresolved"] == 0
    assert not check["contact_review"]["native_contact_verified"]
    join.pop("final_contacts")
    assert plan_order(**data)["status"] == "hold"


@pytest.mark.parametrize("fault", ["wrong plane", "scrape", "penetration", "gap", "wrong approach", "edge"])
def test_declared_contact_cannot_excuse_other_conditions(fault):
    data = seating()
    join = data["joins"][0]
    box = data["components"]["Carrier"]
    if fault == "wrong plane":
        join["final_contacts"][0]["plane_mm"] = .01
    if fault == "scrape":
        join["offset_mm"] = [60, 0, 0]
    if fault == "penetration":
        box[4] = -1e-16  # interval_t rounds to [1, 1]
    if fault == "gap":
        box[4] = .02
    if fault == "wrong approach":
        join["offset_mm"] = [0, 0, -60]
    if fault == "edge":
        box[:2] = [1, 2]
    report = plan_order(**data)
    assert report["status"] == "hold"
    assert any(i["reason"] == "final_contact_mismatch" for i in report["issues"])


def test_unrelated_collision_still_blocks_contact_and_duplicates_rejected():
    data = seating()
    data["components"]["Wall"] = [0, 1, 0, 1, 30, 31]
    data["joins"][0]["children"].append("Wall")
    report = plan_order(**data)
    assert report["steps"][0]["approach"]["contact_review"]["other_unresolved"] == 1
    assert report["status"] == "hold"
    data["joins"][0]["final_contacts"] *= 2
    with pytest.raises(ValueError):
        plan_order(**data)
