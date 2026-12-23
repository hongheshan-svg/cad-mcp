"""Screen the entire range of readings separately from one selected spacer."""
import hashlib
import math

import pytest
import retired_entries as retired

from cadmcp.register_drive import DriveThread, RegisterDrive, _uncovered, screen_axial_play, screw_offsets


def test_interval_endpoints():
    assert not _uncovered(.3, .3, [(.1+.2, .5)])
    assert not _uncovered(.1, .5, [(.3, .5), (.05, .3)])
    assert _uncovered(.1, .5, [(.31, .5), (.05, .3)]) == [[.3, .31]]
    assert _uncovered(.1, .1, []) == [[.1, .1]]


def thread():
    return dict(basis="test", major_mm=8, pilot_mm=6.6, pitch_mm=1., starts=1, hand="right",
                span_mm=(-20, 22), lost_mm=1., minimum_mm=16.)


def test_lead_sign_and_starts():
    for hand, sign in (("left", -1), ("right", 1)):
        t = DriveThread.model_validate(thread() | dict(hand=hand, starts=2))
        offsets = screw_offsets(t, -2.4, -.4)
        assert offsets["turns"] == sign
        assert offsets["phase_deg"] == pytest.approx(0.)


@pytest.fixture(scope="module")
def assembly():
    pytest.importorskip("OCP")
    from test_slide_register import make_register_fixture
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.learn.channel_export import _solid
    from cadmcp.learn.port_body import _cut, _turned
    from cadmcp.learn.register_drive import _cyl, _ring
    from cadmcp.learn.step_pair import _read, _write_step

    source, mechanism = make_register_fixture()
    blobs = source.copy()
    axis = (6., -10.)

    def ref(key, body):
        blobs[key] = _write_step(body)
        return dict(part=dict(file=key, sha256=hashlib.sha256(blobs[key]).hexdigest()), pose=translate(0., 0., 0.))

    mechanism = mechanism | dict(max_reversal_deg=.27)
    for key, d in (("slide", 6.6), ("frame", 8.)):
        mechanism[key] = ref(key, _cut(_read(source[key]), _cyl(axis, d, -40, 40)))
    rod = _solid(_turned((0., *axis), (1., 0., 0.),
                         [(-44, 6), (-38, 6), (-38, 4), (38.3, 4), (38.3, 2.5), (46, 2.5)]))
    nut = _ring(axis, 4., 12., 38.3, 46.)
    raw = dict(mechanism=mechanism, basis="fixture", rod=ref("rod", rod), nut=ref("nut", nut),
               drive=thread(), retention=thread() | dict(major_mm=5, pilot_mm=4, span_mm=(38.3, 45.5), minimum_mm=6),
               shoulder_limits_mm={"short": [76.3, 76.31], "long": [76.5, 76.51]}, frame_pm_mm=.01,
               min_float_mm=.01, reading_pm_mm=.003, shim_pm_mm=.002, shim_stock_mm=[.28],
               shim_material="SUS304", shim_part_no="ring", shim_id_mm=8.4, shim_od_mm=11., radial_allowance_mm=.05)
    return blobs, raw


def run(assembly, **overrides):
    from cadmcp.learn.register_drive import check_register_drive
    blobs, raw = assembly
    return check_register_drive(RegisterDrive.model_validate(raw | overrides), lambda ref: blobs[ref.file])


def test_selective_stock_is_not_interchangeability(assembly):
    q = RegisterDrive.model_validate(assembly[1] | dict(shim_stock_mm=[i/1000 for i in range(250, 331, 5)]))
    fit = dict(derivative_lower_mm_per_rad=50*math.cos(math.radians(10)), candidates={"trial": {"total_play_mm": .2}})
    result = screen_axial_play(q, fit, 76, .3)
    assert result["revisions"]["short"]["selective_coverage"]
    assert not result["revisions"]["long"]["selective_coverage"]
    assert not result["revisions"]["short"]["single_shims_mm"]
    assert result["trial"] and not result["actual_reading_verified"]
    fit["candidates"]["trial"]["total_play_mm"] = .23
    assert screen_axial_play(q, fit, 76, .3)["trial"] is None


def test_four_positions_and_model_job(assembly):
    r = run(assembly)
    assert not r["issues"] and r["status"] == "hold"
    assert "zero_nominal_journal_clearance" in r["pending"]
    assert r["budget"]["trial"]["float_limits_mm"] == pytest.approx([.015, .025])
    assert r["budget"]["trial_reversal_upper_deg"] < .27 < r["budget"]["bare_reversal_upper_deg"]
    assert r["job"]["volume_mm3"] == pytest.approx(math.pi*.28*(11**2-8.4**2)/4)
    assert not r["production_release"] and not r["assembly_release"] and not r["thread_verified"]
    assert len(r["states"]) == 4
    for state in r["states"].values():
        assert state["solid_count"] == 8 and state["readback"] and "step_base64" not in state
    assert r["states"]["opposite_stop"]["motion"]["rod_offset_mm"] == pytest.approx(-.02)


@pytest.mark.parametrize("changes,reason", [
    (dict(shim_od_mm=12), "insufficient_thrust_land"),
    (dict(shim_stock_mm=[.31]), "no_shim_for_registered_gap"),
    (dict(drive=thread() | dict(span_mm=[-14, 18])), "insufficient_thread_coverage"),
])
def test_no_job_when_either_stop_fails(assembly, changes, reason):
    r = run(assembly, **changes)
    assert reason in r["issues"] and "states" not in r and "job" not in r


def test_mcp_offline_planning_and_changed_input(assembly, tmp_path, monkeypatch):
    import asyncio
    from copy import deepcopy

    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService
    from cadmcp.policy import Policy

    policy = Policy(tmp_path/"work", tmp_path/"hold", read_allow=[tmp_path])
    monkeypatch.setattr(server, "_svc", CadService(policy, []))
    blobs, raw = assembly
    q = deepcopy(raw)
    for key, data in blobs.items():
        path = tmp_path/(key+".step")
        path.write_bytes(data)
        (q if key in ("rod", "nut") else q["mechanism"])[key]["part"]["file"] = str(path)

    api = retired.init(server._svc)

    async def call(tool, **kwargs):
        target = api if tool == "cad_check_register_drive" else server.mcp
        return (await target.call_tool(tool, kwargs)).structured_content

    tool = "cad_check_register_drive"
    flow = asyncio.run(call("cad_plan_workflow", specs=[], activities=["register-drive"]))
    assert "method/option-compare" in str(flow)
    assert asyncio.run(call("cad_get_workflow", topics=flow["topics"]))["ok"]
    result = asyncio.run(call(tool, request=q, solidworks_plan=True))
    assert result["ok"] and result["status"] == "hold"
    plan = result["solidworks"]
    assert plan["part"] and plan["drawing"] and not plan["executed"] and not plan["production_release"]
    assert plan["save_target"] == result["job"]["drawing"]["name"]+".SLDDRW" == "TrialThrustShim_Review.SLDDRW"
    pdf, = [op["args"] for op in plan["drawing"] if op["op"] == "export" and op["args"]["format"] == "pdf"]
    assert pdf["reopen_saved"] and pdf["expected_hole_dimensions"]["annular"]
    brief = asyncio.run(call(tool, request=q, detail=False))
    assert brief["summary"] and brief["checks"] == result["job"]["checks"]
    assert brief["budget"]["trial"] == result["budget"]["trial"]
    assert "inventory" not in brief["budget"] and brief["pending"] == result["pending"]
    assert not brief["production_release"] and not brief["thread_verified"]
    refused = asyncio.run(call(tool, request=q | dict(shim_stock_mm=[.31]), detail=False))
    assert refused["summary"] and refused["issues"] == ["no_shim_for_registered_gap"]
    (tmp_path/"rod.step").write_bytes(blobs["nut"])
    failed = asyncio.run(call(tool, request=q, solidworks_plan=True))
    assert not failed["ok"] and "solidworks" not in failed and "states" not in failed
