import pytest

from cadmcp.changeset import _sha256
from cadmcp.ir.assembly_resolve import matmul, rotate_xyz, translate
from cadmcp.row_footprint import _same, check_footprint, screen_stock
from cadmcp.row_registration import _row
from test_row_registration import _plate, setup_rows  # noqa: F401


def test_work_seat_step_in_gateway(setup_rows):
    root, rows, reg, plan = setup_rows
    native = root/"seat.SLDPRT"
    native.write_bytes(b"seat")
    seat = reg["work_seat"] = dict(model=str(native), native_sha256=_sha256(native), configuration="A",
                                    step=_plate(root/"seat.step", gauge=True))
    rows.append(dict(instance="seat-1", saved_path=str(native), loaded=str(native), suppressed=False,
                     configuration="A", transform_mm=rows[3]["transform_mm"]))
    assert plan()["work_seat"]["issues"] == ["insufficient_repeated_holes"]
    rows[0]["transform_mm"][1][3] += 32
    rows[2]["transform_mm"][1][3] -= 32
    out = plan()["work_seat"]
    assert out["per_station_by_kind"] == {"through": 2}
    assert out["disjoint_group_upper_bound"] == 3
    assert not out["issues"] and not out["fit_verified"]
    assert all(t["matched_holes"] == 6 and not t["missing"] for t in out["trials"])
    seat["step"]["sha256"] = "0"*64
    assert plan()["error"]["code"] == "CHECKS_NOT_PASSED"


def test_blind_holes_limit_reuse_even_where_through_holes_continue(monkeypatch):
    from cadmcp.learn import step_shoulders

    # Local X maps to world Y. Three observed modules, five possible positions.
    def wall(x, z):
        return dict(rim_center_mm=(x, 0, z), pilot_diameter_mm=5, straight_depth_mm=14,
                    identified_shoulder=False)

    measured = dict(sha256="0"*64, plane_to_plane_bores=[(wall(i*95, 0), wall(i*95, 14)) for i in range(5)],
                    blind_pilots=[dict(wall(i*95+7, 0), tip=dict(apex_mm=(i*95+7, 0, 15.5))) for i in range(3)])
    monkeypatch.setattr(step_shoulders, "measure_step_shoulders", lambda data: measured)
    frame = matmul(translate(23, 17, 0), rotate_xyz(0, 0, 90))
    modules = _row({str(i): (23, 17+i*95, 0) for i in range(3)})
    supports = _row({str(i): (23, -63+i*171, 10) for i in range(3)})
    registration = dict(modules=modules, supports=supports, different_pitch=True)
    result = check_footprint(registration, frame, b"", 5)
    first, last, mid, support = result["trials"]
    assert [x["complete"] for x in (first, last, mid, support)] == [[1, 2, 3], [3, 4, 5], [2, 3, 4], []]
    assert first["missing"] == [dict(station=i, holes=1, pattern_indices=[1]) for i in (4, 5)]
    assert support["first_shift_mm"] == pytest.approx(-99)
    assert result["disjoint_group_upper_bound"] == 3 and "insufficient_identified_holes" in result["issues"]
    measured["blind_pilots"][1]["straight_depth_mm"] -= .2
    assert check_footprint(registration, frame, b"", 5)["issues"] == ["insufficient_repeated_holes"]
    measured["plane_to_plane_bores"].append(measured["plane_to_plane_bores"][1])
    with pytest.raises(ValueError, match="ambiguous"):
        check_footprint(registration, frame, b"", 5)


def test_through_hole_order_and_blind_direction():
    for kind in ("through", "blind"):
        ref = (kind, 6, (0, 0, 0), (0, 0, 9), 9)
        reverse = (kind, 6, (13, 0, 9), (13, 0, 0), 9)
        assert _same(ref, reverse, [13, 0, 0]) == (kind == "through")
        assert not _same(ref, reverse, [13, .2, 0])


def test_unmatched_positions_distinguish_existing_void_partial_solid_and_outside(tmp_path):
    pytest.importorskip("OCP")
    path = tmp_path/"actual.step"
    _plate(path, gauge=True)
    holes = [dict(start_local_mm=[x, 14, 0], end_local_mm=[x, 14, 8], diameter_mm=4.2,
                  straight_depth_mm=8) for x in (0, 5, 16, 103)]
    missing = dict(station=2, holes=4, pattern_indices=list(range(4)))
    study = dict(trials=[dict(first_shift_mm=-76, missing=[missing])], axis_local=[1, 0, 0],
                 pattern=holes, issues=[])
    screen_stock(study, 76, path.read_bytes())
    assert [h["status"] for h in missing["stock"]] == ["empty", "partial", "solid", "outside_bounds"]
    assert 0 < missing["stock"][1]["material_mm3"] < missing["stock"][1]["probe_mm3"]
    missing["holes"] = 129
    screen_stock(study, 76, b"")
    assert study["issues"] == ["stock_screen_limit"]
