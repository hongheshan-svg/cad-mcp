"""Stock search, worst-case fit, local review and optional OCCT pin sweep."""
from hashlib import sha256
import json
from types import SimpleNamespace

import pytest

from cadmcp.clevis_design import ClevisDesign, ClevisFits, fit_screen, size_blank, walls
from cadmcp.errors import CadError
from cadmcp.gateway import clevis_design as gateway
from cadmcp.policy import Policy


def options(**update):
    source = dict(length_mm=92, width_mm=28, base_mm=18, corner_mm=5, web_mm=10,
                  ear_width_mm=28, ear_thickness_mm=11, gap_mm=15, height_mm=42, tip_chamfer_mm=4,
                  axle_z_mm=31, axle_bore_mm=10, pitch_mm=68, clearance_bore_mm=11,
                  head_bore_mm=18, recess_mm=11)
    return ClevisDesign(**(dict(basis="trial", pitch=dict(file="pitch.json", sha256="0"*64),
                                source=source, row_y_mm=7, number="TEST", material="Q235",
                                increment_mm=2, max_length_mm=106, max_width_mm=40,
                                wall_loss_mm=.4, tool_extra_mm=12) | update))


def fits(**update):
    return ClevisFits(**(dict(basis="trial", gap_mm=[15.062, 15.094], flat_mm=[14.917, 14.944],
                              bore_mm=[10.013, 10.035], pin_mm=[9.938, 9.966], ear_mm=[10.94, 10.97],
                              shoulders_mm=[36.96, 37.08], groove_mm=[1.12, 1.27], ring_mm=[.96, 1.0]) | update))


def test_stock_and_unchanged_ears():
    d, report = size_blank(options())
    assert (d.length_mm, d.width_mm, d.ear_width_mm) == (98, 30, 28)
    assert report["remaining_mm"] == pytest.approx(5.6)
    assert (report["original"]["end_mm"], report["original"]["side_mm"]) == (3, 5)
    assert size_blank(options(source=d))[0] == d


@pytest.mark.parametrize("corner", [5, 10, 11])
def test_cheapest_rectangular_blank_matches_brute_force(corner):
    src = options().source.model_copy(update=dict(corner_mm=corner))
    chosen, _ = size_blank(options(source=src))
    valid = [x*y for x in range(92, 107, 2) for y in range(28, 41, 2)
             if min(walls(src.model_copy(update=dict(length_mm=x, width_mm=y))).values()) >= 5.9]
    assert chosen.length_mm*chosen.width_mm == min(valid)


def test_no_fix_outside_stock_or_with_internal_conflict():
    with pytest.raises(ValueError, match="stock"):
        size_blank(options(max_width_mm=29))
    with pytest.raises(ValueError, match="slot"):
        size_blank(options(source=options().source.model_copy(update=dict(gap_mm=40))))


def test_fits_are_limit_stacks_never_a_retention_approval():
    data = fit_screen(fits())
    assert data["side_total_mm"] == [.118, .177]
    assert data["pin_diametral_mm"] == [.047, .097]
    assert data["outer_stop_float_mm"] == [.166, .758]
    assert not data["retention_verified"] and "eye_limits_missing" in data["issues"]
    assert "limits_missing" in fit_screen(None)["issues"]
    assert "ring_limits_missing" in fit_screen(fits(ring_mm=None))["issues"]
    assert {"ring_binding", "no_axial_float", "eye_binding", "fork_binding"} <= set(fit_screen(
        fits(ring_mm=[1.1, 1.2], eye_mm=[9.93, 9.99], flat_mm=[15.05, 15.11]))["issues"])
    with pytest.raises(ValueError):
        fits(ear_mm=[11.2, 10.7])


def test_local_details_require_digest_and_scope(tmp_path):
    service = SimpleNamespace(policy=Policy(tmp_path, tmp_path/"release"))
    folder = tmp_path/"clevis-review-1"
    folder.mkdir()
    path = folder/"review.json"
    path.write_text(json.dumps(dict(fit=dict(issues=["hold"]), native={"operations": ["hidden"]})), encoding="utf-8")
    digest = sha256(path.read_bytes()).hexdigest()
    result = gateway.detail(service, str(path), digest, "fit")
    assert result["evidence"] == {"issues": ["hold"]} and not result["production_release"]
    with pytest.raises(CadError):
        gateway.detail(service, str(path), digest, "native")
    path.write_bytes(b"{}")
    with pytest.raises(CadError):
        gateway.detail(service, str(path), digest, "fit")
    with pytest.raises(CadError):
        gateway.plan(service, str(path), sha256(b"{}").hexdigest())
    assert list(tmp_path.iterdir()) == [folder]


def test_summary_keeps_holds_and_omits_solids():
    row = dict(row_y_mm=0, access=dict(at_neutral_clear=False))
    data = dict(mechanism=dict(rows=[row]), issues=["pin_path_not_checked"], pin_access=None,
                dimensions_mm=dict(length_mm=98, width_mm=30), walls=dict(remaining_mm=5))
    checks = dict(findings=[dict(rule="R011", severity="warning")])
    plan = dict(checks=checks, drawing_preflight=dict(status="compiled", checks=checks), operations=["hidden"])
    result = gateway._brief(data, plan)
    assert result["warnings"] == ["R011"] and "operations" not in result
    assert result["issues"] == ["pin_path_not_checked", "neutral_bolt_access_blocked"]
    assert not result["native_executed"] and not result["production_release"]


def test_pin_sweep_limited_by_both_ribs():
    pytest.importorskip("OCP")
    from cadmcp.learn.clevis_design import insertion
    from cadmcp.learn.clevis_body import make_clevis
    from cadmcp.learn.step_access import _cylinder

    def cyl(a, b):
        return _cylinder((0, 0, 31), (1, 0, 0), 5, a, b)

    models = dict(anchor=make_clevis(**options().source.model_dump()), axle=cyl(-22, 22),
                  left=cyl(-92, -66), right=cyl(66, 92))
    result = insertion(models, (0, 31), 18.5, 10, 10)
    assert result["bare_path"] and not result["extended_path"]
    assert [p["first_overlap_mm"] for p in result["paths"]] == pytest.approx([3.5, 3.5])
    assert insertion(models, (0, 31), 18.5, 10, 3)["extended_path"]
    with pytest.raises(ValueError, match="envelope"):
        insertion(models, (0, 31), 18.5, 9, 3)


def test_transverse_feed_from_outside_scene_and_axial_sweep_are_independent():
    pytest.importorskip("OCP")
    from cadmcp.learn.clevis_design import insertion
    from cadmcp.learn.clevis_body import make_clevis
    from cadmcp.learn.step_access import _cylinder

    def cyl(a, b, y=0):
        return _cylinder((0, y, 31), (1, 0, 0), 5, a, b)

    models = dict(anchor=make_clevis(**options().source.model_dump()), axle=cyl(-22, 22),
                  left=cyl(-92, -66), right=cyl(66, 92), rear=cyl(-53, 53, -70))
    result = insertion(models, (0, 31), 18.5, 10, 10)
    assert result["transverse_candidates"] == [[-1, 1], [1, 1]]
    assert not result["installation_verified"] and not result["extended_path"]
    path = result["paths"][1]
    assert path["staged_pin_x_mm"] == pytest.approx([20.25, 64.25])
    assert path["axial_envelope_x_mm"] == pytest.approx([-22, 64.25])
    negative, positive = path["transverse"]
    assert negative["start_y_mm"] < -80 and negative["envelope_obstacles"] == ["rear"]
    assert positive["start_y_mm"] > 19 and positive["envelope_clear"]
    assert insertion(models, (0, 31), 18.5, 10, 10, margin=2)["transverse_candidates"] == []
    models["front"] = cyl(-53, 53, 60)
    result = insertion(models, (0, 31), 18.5, 10, 10)
    assert result["bare_path"] and not result["transverse_candidates"]
    with pytest.raises(ValueError, match="margin"):
        insertion(models, (0, 31), 18.5, 10, 10, margin=-1)
