import asyncio
import hashlib
import json
import math
import re

import pytest

from cadmcp.adapters.solidworks.compile import compile_part
from cadmcp.cli import main
from cadmcp.ir import PartSpec
from cadmcp.ir.resolve import resolve_part
from test_step_shoulders import sample


def run(path):
    return main(["learn", "step-plate", str(path), "--name", "Review", "--material", "Q235"])


def test_bottom_entry_and_editable_draft(tmp_path, capsys):
    path = tmp_path / "plate.stp"
    data = sample(plate=True)
    path.write_bytes(data)
    assert run(path) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["step_sha256"] == hashlib.sha256(data).hexdigest()
    assert result["production_release"] is False
    assert result["material_basis"] == "trial_only"
    assert result["drawing"]["title_block"]["designer"] == "AI"
    assert "禁止投产" in result["drawing"]["notes"][0]
    assert result["source_z_offset_mm"] == -5.7
    assert result["registration"]["status"] == "unique"
    part = result["part"]
    assert part["features"][0]["face"] == "bottom"
    assert part["features"][0]["positions"] == [[0, 0]]
    assert result["volume_mm3"] == pytest.approx(55*34*10 - math.pi*(25*5.7 + 2.75**2*4.3))
    part["parameters"]["Depth1"] = 4.7
    spec = PartSpec.model_validate(part)
    resolved = resolve_part(spec)
    assert resolved.volume_mm3 == pytest.approx(result["volume_mm3"] + math.pi*(25 - 2.75**2))
    assert [op.op for op in compile_part(spec, resolved)].count("extrude_cut") == 2


@pytest.mark.parametrize("data", [
    sample(),
    sample(plate=True, external=True),
    sample(plate=True, split=True),
    sample(plate=True).replace(b"35,21,4.3", b"36,21,4.3"),
    sample(plate=True).replace(b"-20,", b"-4,"),
])
def test_rejects_incomplete_or_incompatible_plate(tmp_path, capsys, data):
    path = tmp_path / "invalid.stp"
    path.write_bytes(data)
    assert run(path) == 2
    output = capsys.readouterr()
    assert not output.out and "step-plate" in output.err


def test_mcp_draft_policy_identity_and_build(tmp_path, monkeypatch):
    from cadmcp.gateway import server
    from cadmcp.gateway.service import CadService

    source = tmp_path / "archive"
    source.mkdir()
    path = source / "original.STP"
    data = sample(plate=True)
    path.write_bytes(data)
    svc = CadService.from_config(None, workspace_root=str(tmp_path / "work"))
    monkeypatch.setattr(server, "_svc", svc)
    args = dict(file=str(path), name="Trial", material="Q235")

    async def call(tool="cad_draft_step_plate", **kwargs):
        reply = await server.mcp.call_tool(tool, kwargs)
        return reply.structured_content

    async def exercise():
        assert (await call(**args))["error"]["code"] == "POLICY_DENIED"
        svc.policy.read_allow.append(source)
        assert (await call(**args, expected_sha256="0"*64))["error"]["code"] == "CHECKS_NOT_PASSED"
        assert (await call(**dict(args, file="relative.step")))["error"]["code"] == "SPEC_INVALID"
        draft = await call(**args, expected_sha256=hashlib.sha256(data).hexdigest())
        checked = await call(**args, reference_layout=draft["part"])
        assert 0 in checked["layout_check"]["matching_rotations_deg"]
        altered = dict(draft["part"], parameters=dict(draft["part"]["parameters"], Thickness=15.))
        mismatch = await call(**args, reference_layout=altered)
        assert mismatch["layout_check"]["status"] == "outline_mismatch"
        assert mismatch["status"] == mismatch["part"]["properties"]["CADMCP_REVIEW"] == "hold"
        assert mismatch["part"]["properties"]["CADMCP_LAYOUT_SHA256"] == mismatch["layout_check"]["reference_sha256"]
        assert "厚度" in mismatch["drawing"]["notes"][-1]
        assert draft["ok"] and draft["production_release"] is False
        assert not svc.sessions
        assert (await call("cad_change_begin", project="Test", target="mock-sw2024"))["ok"]
        for kind in ("part", "drawing"):
            result = await call("cad_build_" + kind, spec=draft[kind])
            assert result["ok"], result
        assert path.read_bytes() == data

    asyncio.run(exercise())


@pytest.mark.parametrize("sleeve", [False, True])
def test_mixed_bores_keep_solid_diameter(tmp_path, capsys, sleeve):
    path = tmp_path / "mixed.stp"
    path.write_bytes(sample(plate=True, bore=True, sleeve=sleeve))
    assert run(path) == 0
    result = json.loads(capsys.readouterr().out)
    seat, bore = result["part"]["features"]
    assert seat["name"] == "Seats1"
    assert bore["type"] == "simple" and bore["size"] == 3.2
    assert bore["positions"] == [[15, 0]] and bore["depth"] == "through"
    assert result["volume_mm3"] == pytest.approx(55*34*10 - math.pi*(25*5.7 + 2.75**2*4.3 + 1.6**2*10))
    assert result["registration"]["status"] == "unique"
    assert bool(result["coaxial_surfaces"]) == sleeve
    if sleeve:
        evidence, = result["coaxial_surfaces"]
        assert evidence["surface_diameter_mm"] == 4 and evidence["span_mm"] == 4.3
        assert evidence["thread_confirmed"] is False
        assert "螺纹" in result["drawing"]["notes"][-1]


@pytest.mark.parametrize("data", [
    sample(plate=True, sleeve=True),
    sample(plate=True, bore=True).replace(b"16.6,0.,4.3", b"16.7,0.,4.3"),
    sample(plate=True, bore=True, sleeve=True).replace(b"15,0.,0.", b"14,0.,0."),
])
def test_unmatched_wall_or_surface_is_not_discarded(tmp_path, capsys, data):
    path = tmp_path / "mismatch.step"
    path.write_bytes(data)
    assert run(path) == 2
    assert not capsys.readouterr().out


@pytest.mark.parametrize("axis", [0, 1, 2])
def test_source_frame_and_transverse_hole(tmp_path, capsys, axis):
    def rotate(m):
        xyz = m[2].split(b",")
        return m[1] + b",".join(xyz[(i-axis+2) % 3] for i in range(3)) + b"))"

    raw = sample(plate=True, side=True, sleeve=True)
    data = re.sub(rb"((?:CARTESIAN_POINT|DIRECTION)\('',\()([^)]*)\)\)", rotate, raw)
    path = tmp_path / "side.step"
    path.write_bytes(data)
    assert run(path) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["thickness_axis"] == "XYZ"[axis]
    assert result["source_z_offset_mm"] == (-5.7 if axis == 2 else None)
    matrix = result["source_from_part_mm"]
    bore = result["part"]["features"][1]
    assert bore["face"] == "front" and bore["positions"] == [[15, 5.7]]
    for y in (-13, 21):
        transformed = [sum(a*b for a, b in zip(row, (15, y, 5.7, 1))) for row in matrix]
        assert transformed == [[0, 15, y, 1], [y, 0, 15, 1], [15, y, 0, 1]][axis]
    sleeve, = result["coaxial_surfaces"]
    assert sleeve["face"] == "both" and sleeve["axis"] == "Y"
    assert sleeve["span_mm"] == 34 and sleeve["thread_confirmed"] is False
    assert result["volume_mm3"] == pytest.approx(55*34*10 - math.pi*(25*5.7 + 2.75**2*4.3 + 1.6**2*34))


@pytest.mark.parametrize("before,after", [
    (b"17,21,0.", b"18,21,0."),
    (b"15,21,0.", b"14,21,0."),
    (b"15,-13,0.", b"15,-12,0."),
])
def test_rejects_misaligned_side_bore(tmp_path, capsys, before, after):
    path = tmp_path / "bad-side.step"
    path.write_bytes(sample(plate=True, side=True, sleeve=True).replace(before, after))
    assert run(path) == 2
    assert not capsys.readouterr().out


def test_rejects_crossing_side_bore(tmp_path, capsys):
    path = tmp_path / "cross.step"
    path.write_bytes(sample(plate=True, side=True, offset_x=4))
    assert run(path) == 2
    assert "overlapping bore envelopes" in capsys.readouterr().err
