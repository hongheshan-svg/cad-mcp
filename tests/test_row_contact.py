import math
from types import SimpleNamespace as NS

import pytest
from pydantic import ValidationError

from cadmcp.errors import CadError
from cadmcp.gateway import drawing_pool
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.learn import row_contact as contact
from cadmcp.seat_trial import SeatTrial


def test_contact_needs_cases():
    with pytest.raises(ValidationError, match="requires row load cases"):
        SeatTrial(model="test", basis="test", contact=True)


def test_signed_limit_not_whole_width():
    case = dict(case="left", unresolved_moment_Nmm=[0, -35, 0], additional_support_required=True)
    row = (0, 1, 0)
    assert contact._bound(case, row, (0, 14))["status"] == "no_opposing_arm"
    assert contact._bound(case, row, (-5, 14))["compression_lower_bound_N"] == 7
    case.update(additional_support_required=False, unresolved_moment_Nmm=[0, 0, 0])
    assert "compression_lower_bound_N" not in contact._bound(case, row, (-5, 14))


@pytest.mark.parametrize("dz", [0, .003, -.003])
def test_rotated_trimmed_face_and_invalid_contact(monkeypatch, dz):
    pytest.importorskip("OCP")
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.gp import gp_Pnt

    tap = BRepPrimAPI_MakeBox(gp_Pnt(-8, -13, -6), 21., 26., 6.).Shape()
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-4, -13, 0), 13., 26., 5.).Shape()
    plate = BRepAlgoAPI_Cut(plate, BRepPrimAPI_MakeCylinder(2.5, 5.).Shape()).Shape()
    monkeypatch.setattr(contact, "_read", {b"t": tap, b"p": plate}.__getitem__)
    pose = matmul(translate(40, -15, 70), rotate_xyz(0, 90, 0))
    pair = NS(mate=NS(pose=pose), base=NS(pose=matmul(pose, translate(0, 0, dz))))
    response = dict(row_axis=(0, 1, 0), outward=(1, 0, 0), center_mm=(40, -15, 70),
                    cases=[dict(case="right", unresolved_moment_Nmm=[0, 27, 0], additional_support_required=True)])
    if dz:
        with pytest.raises(ValueError, match="intersect" if dz < 0 else "no measurable"):
            contact.row_contact(response, pair, b"t", b"p")
        return
    result = contact.row_contact(response, pair, b"t", b"p")
    assert result["transverse_axis"] == (0, 0, -1)
    assert result["area_mm2"] == pytest.approx(338-6.25*math.pi)
    assert result["transverse_limits_mm"] == pytest.approx((-4, 9))
    assert result["cases"][0]["compression_lower_bound_N"] == pytest.approx(3)
    assert not result["production_release"] and not result["preload_screened"]


@pytest.mark.parametrize("mode", ["empty", "geometry", "ok"])
def test_ephemeral_export(svc, tmp_path, monkeypatch, mode):
    monkeypatch.setattr(drawing_pool, "_available", lambda: dict(available_ram_mb=24000, available_commit_mb=24000))
    pair = NS(mate=NS(configuration="T"), base=NS(configuration="P"))
    exports = []

    def export(path, config, dest):
        exports.append((path, config, dest))
        dest.write_bytes(b"" if mode == "empty" else config.encode())

    def measure(response, installed, tap, plate):
        assert response == {} and installed is pair and (tap, plate) == (b"T", b"P")
        if mode == "geometry":
            raise ValueError("gap")
        return dict(status="nominal_only")

    monkeypatch.setattr(contact, "row_contact", measure)
    adapter = NS(export_contact_step=export)
    if mode == "empty":
        with pytest.raises(CadError, match="empty"):
            svc._row_contact(adapter, tmp_path, pair, "tap", "plate", {})
    else:
        result = svc._row_contact(adapter, tmp_path, pair, "tap", "plate", {})
        assert result["status"] == ("unverified" if mode == "geometry" else "nominal_only")
        assert [(p, c) for p, c, _ in exports] == [("tap", "T"), ("plate", "P")]
    assert exports and not any(dest.parent.exists() for _, _, dest in exports)
