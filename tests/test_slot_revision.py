import hashlib
import math
from types import SimpleNamespace

import pytest

from cadmcp.adapters.solidworks.hole_callout import read
from cadmcp.learn.slot_revision import compare_slots


def _part(tmp_path, name, slots, *, extra=False, blind=False, bore_z=None):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
    from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs

    stock = BRepPrimAPI_MakeBox(80, 50, 2).Shape()
    if bore_z is not None:
        axis = gp_Ax2(gp_Pnt(60, 30, bore_z), gp_Dir(0, 0, 1))
        stock = BRepAlgoAPI_Cut(stock, BRepPrimAPI_MakeCylinder(axis, 2, 4).Shape()).Shape()
    for x, y in slots:
        z = 1 if blind else -1
        rect = BRepPrimAPI_MakeBox(gp_Pnt(x, y-2, z), 12, 4, 4).Shape()
        stock = BRepAlgoAPI_Cut(stock, rect).Shape()
        for u in (x, x+12):
            axis = gp_Ax2(gp_Pnt(u, y, z), gp_Dir(0, 0, 1))
            stock = BRepAlgoAPI_Cut(stock, BRepPrimAPI_MakeCylinder(axis, 2, 4).Shape()).Shape()
    if extra:
        stock = BRepAlgoAPI_Cut(stock, BRepPrimAPI_MakeBox(3, 3, 4).Shape()).Shape()
    writer = STEPControl_Writer()
    writer.Transfer(stock, STEPControl_AsIs)
    path = tmp_path / (name+".step")
    writer.Write(str(path))
    return path.read_bytes()


def test_retained_bore_can_govern_adjustment_and_block_slot_recut(tmp_path):
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.slot_mount import SlotMount

    data = _part(tmp_path, "mixed", [(10, 10)], bore_z=-1)
    blind = _part(tmp_path, "blind_bore", [(10, 10)], bore_z=1)
    mount = SlotMount(
        basis="centred rods", reference_sha256="a"*64, reference_configuration="test",
        reference_to_assembly_mm=translate(0, 0, 0), plate_to_assembly_mm=translate(0, 0, 0),
        travel_direction_plate=[1, 0, 0], trial_rod_diameter_mm=3,
        rims=[dict(name=kind, plate_opening=kind, contact_mm=[x, y, 0], back_mm=[x, y, -2],
                   axis=[0, 0, 1], radius_mm=1.6) for kind, x, y in [("round", 60, 30), ("slot", 16, 10)]],
        limits=dict(basis="synthetic", required_mm=[-1, 1], rod_diameter_growth_mm=0,
                    reference_diameter_loss_mm=0, reference_eccentricity_mm=0, width_loss_mm=.2,
                    pitch_loss_mm=.1, axial_error_mm=.05, transverse_error_mm=.24, radial_reserve_mm=0,
                    web_trial=dict(pitch_step_mm=.1, min_web_mm=2, web_loss_mm=.1)))
    report = compare_slots(data, blind, mount)
    test = report["mount"]["before"]
    assert len(report["before"]) == 1
    assert test["travel"]["interval_mm"] == pytest.approx([-.5, .5])
    assert test["bounded"]["interval_mm"] == pytest.approx([-.27, .27])
    assert test["bounded"]["issues"] == ["retained_bore_limits_travel"]
    assert "symmetric_pitch_increase_mm" not in test["bounded"]["axes"][0]
    assert test["web_trial"]["changes"] == []
    assert test["web_trial"]["issues"] == ["resolve_fit_first"]
    assert "no_matching_bore" in report["mount"]["after"]["issues"]
    assert report["mount"]["after"]["travel"] is None
    mount.limits.required_mm = (-.25, .25)
    trial = compare_slots(data, data, mount)["mount"]["before"]["web_trial"]
    assert not trial["issues"] and trial["bounded"]["covers_required"]
    assert [change["name"] for change in trial["changes"]] == ["slot"]


def test_changed_slots_and_other_edits(tmp_path):
    before = _part(tmp_path, "a", [(10, 10)])
    after = _part(tmp_path, "b", [(10, 10), (10, 30)])
    both = compare_slots(before, after)
    assert len(both["before"]) == 1 and len(both["after"]) == 2
    assert both["added"][0]["center_mm"] == pytest.approx([16, 30, 1])
    assert both["delta_volume_mm3"] == pytest.approx(-2*(48+4*math.pi))
    assert both["issues"] == ["slot_layout_changed"] and not both["production_release"]
    assert compare_slots(after, before)["removed"] == both["added"]
    moved = compare_slots(before, _part(tmp_path, "moved", [(11, 10)]))
    assert len(moved["added"]) == len(moved["removed"]) == 1
    assert moved["issues"] == ["slot_layout_changed"]
    other = compare_slots(before, _part(tmp_path, "c", [(10, 10), (10, 30)], extra=True))
    assert "unexplained_geometry" in other["issues"]
    assert compare_slots(before, before)["issues"] == []
    with pytest.raises(ValueError, match="opposed"):
        compare_slots(before, _part(tmp_path, "blind", [(10, 10)], blind=True))


def test_slot_comparison_requires_identity(tmp_path):
    from cadmcp.gateway.service import CadService
    from cadmcp.errors import CadError

    svc = CadService.from_config(None, None, str(tmp_path))
    p = tmp_path / "source.step"
    p.write_bytes(b"stale file")
    digest = hashlib.sha256(p.read_bytes()).hexdigest()
    with pytest.raises(CadError, match="frame"):
        svc.compare_step_slots(str(p), str(p), digest, digest, " ")
    with pytest.raises(CadError, match="mismatch"):
        svc.compare_step_slots(str(p), str(p), digest, "0"*64, "same origin")


def test_read_displayed_quantity_not_number_of_leaders():
    ex = SimpleNamespace(_qi=lambda obj, _: obj, _native_annotation_visible=lambda _: True,
                         _native_annotation_targets=lambda _: ["edge"])
    ann = SimpleNamespace(GetName=lambda: "RD5", GetPosition=lambda: None)
    runs = ["3 x ", "5.5 X 23.5 完全贯穿"]
    display = SimpleNamespace(IsHoleCallout=lambda: True, GetAnnotation=lambda: ann,
                              GetDisplayData=lambda: SimpleNamespace(GetTextCount=lambda: 2, GetTextAtIndex=runs.__getitem__))
    row, = read(ex, SimpleNamespace(Name="front"), 1, [display])
    assert row["display_text_runs"] == runs and row["associative"]
    del display.GetDisplayData
    row, = read(ex, SimpleNamespace(Name="front"), 1, [display])
    assert "display_text_runs" not in row


def test_purchase_quantity_and_length_are_independent_of_leader_count():
    from cadmcp.learn.slot_revision import compare_slot_labels

    slots = [dict(width_mm=5.4999999999, length_mm=23.5)]*6
    line = "3 x 5.5 X 23.5 完全贯穿"
    assert compare_slot_labels(slots, [line])["status"] == "different"
    assert compare_slot_labels(slots, [line, line])["status"] == "candidate_match"
    assert compare_slot_labels(slots, ["6 × 5.5 × 18 完全贯穿"])["status"] == "different"
    assert compare_slot_labels(slots, ["6 × 5.5 × 23.5"])["status"] == "unread"
    assert compare_slot_labels(slots, ["旧版 "+line])["status"] == "unread"


def test_slot_gateway_rejects_substituted_pdf(tmp_path):
    from cadmcp.gateway.service import CadService
    from cadmcp.errors import CadError

    svc = CadService.from_config(None, None, str(tmp_path))
    data = _part(tmp_path, "input", [(10, 10)])
    p = str(tmp_path / "input.step")
    digest = hashlib.sha256(data).hexdigest()
    pdf = tmp_path / "purchase.pdf"
    pdf.write_bytes(b"substitution")
    with pytest.raises(CadError, match="purchase PDF size or SHA-256"):
        svc.compare_step_slots(p, p, digest, digest, "same frame", str(pdf), "0"*64)


def test_mount_on_added_slot(tmp_path):
    from cadmcp.gateway.service import CadService
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.slot_mount import SlotMount

    svc = CadService.from_config(None, None, str(tmp_path))
    a = _part(tmp_path, "one", [(10, 10)])
    b = _part(tmp_path, "two", [(10, 10), (10, 30)])
    mount = SlotMount(basis="saved pose", reference_sha256="b"*64, reference_configuration="default",
                      reference_to_assembly_mm=translate(0, 20, 0), plate_to_assembly_mm=translate(0, 0, 0),
                      travel_direction_plate=[1, 0, 0], trial_rod_diameter_mm=3,
                      rims=[dict(name="axis", contact_mm=[16, 10, 0], back_mm=[16, 10, -2],
                                 axis=[0, 0, 1], radius_mm=1.6)])
    result = svc.compare_step_slots(str(tmp_path/"one.step"), str(tmp_path/"two.step"),
                                    hashlib.sha256(a).hexdigest(), hashlib.sha256(b).hexdigest(),
                                    "same origin", mount=mount)
    assert "before_mount_review" in result["issues"]
    assert result["mount"]["before"]["travel"] is None
    assert result["mount"]["after"]["travel"]["span_mm"] == pytest.approx(13)


def test_bounded_caps_against_solid_intersection():
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common, BRepAlgoAPI_Cut
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
    from OCP.GProp import GProp_GProps
    from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.slot_mount import SlotMount, screen_mount

    # Build the smallest allowed slot and sweep the largest rod plus radial reserve.
    mount = SlotMount(
        basis="parallel", reference_sha256="a"*64, reference_configuration="test",
        reference_to_assembly_mm=translate(0, 0, 0), plate_to_assembly_mm=translate(0, 0, 0),
        travel_direction_plate=[1, 0, 0], trial_rod_diameter_mm=4,
        rims=[dict(name="pin", contact_mm=[0, 0, 0], back_mm=[0, 0, -3], axis=[0, 0, 1], radius_mm=2.2)],
        limits=dict(basis="synthetic bounds", required_mm=[-9, 9], rod_diameter_growth_mm=.03,
                    reference_diameter_loss_mm=.03, reference_eccentricity_mm=.03, width_loss_mm=.07,
                    pitch_loss_mm=.2, axial_error_mm=.12, transverse_error_mm=.08, radial_reserve_mm=.03))
    openings = [dict(center_mm=[0, 0, z], end_centers_mm=[[-9, 0, z], [9, 0, z]]) for z in (0, 3)]
    slot = dict(openings=openings, width_mm=4.5, center_mm=[0, 0, 1.5])
    bounds = screen_mount([slot], mount)["bounded"]["interval_mm"]

    def cylinder(x, y, r):
        axis = gp_Ax2(gp_Pnt(x, y, -1), gp_Dir(0, 0, 1))
        return BRepPrimAPI_MakeCylinder(axis, r, 5).Shape()

    plate = BRepPrimAPI_MakeBox(gp_Pnt(-15, -6, 0), 30, 12, 3).Shape()
    strip = BRepPrimAPI_MakeBox(gp_Pnt(-8.9, -2.215, -1), 17.8, 4.43, 5).Shape()
    plate = BRepAlgoAPI_Cut(plate, strip).Shape()
    for x in (-8.9, 8.9):
        plate = BRepAlgoAPI_Cut(plate, cylinder(x, 0, 2.215)).Shape()
    for sign, limit in zip((-1, 1), bounds, strict=True):
        for step in (-.005, .005):
            rod = cylinder(limit + sign * (.12 + step), .08, 2.045)
            hit = BRepAlgoAPI_Common(plate, rod).Shape()
            props = GProp_GProps()
            BRepGProp.VolumeProperties_s(hit, props)
            assert (props.Mass() > 1e-8) == (step > 0)


def _offset_pattern(offsets, reverse=False):
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.slot_mount import SlotMount

    rims, slots = [], []
    for i, offset in enumerate(offsets):
        y = 30*i
        rims.append(dict(name=f"axis{i}", contact_mm=[0, y+offset, 0], back_mm=[0, y+offset, -2],
                         axis=[0, 0, 1], radius_mm=3.6))
        mouths = [dict(center_mm=[0, y, z], end_centers_mm=[[-6, y, z], [6, y, z]]) for z in (0, 2)]
        slots.append(dict(openings=mouths, width_mm=6.6, center_mm=[0, y, 1]))
    mount = SlotMount(basis="fixed axes", reference_sha256="b"*64, reference_configuration="A",
                      reference_to_assembly_mm=translate(4, 5, 6), plate_to_assembly_mm=translate(4, 5, 6),
                      travel_direction_plate=[-1 if reverse else 1, 0, 0], trial_rod_diameter_mm=6., rims=rims)
    return slots, mount


@pytest.mark.parametrize("sign", [-1, 1])
@pytest.mark.parametrize("reverse", [True, False])
def test_common_shift_is_signed_in_plate_frame_and_keeps_original_hold(sign, reverse):
    from cadmcp.slot_mount import screen_mount

    result = screen_mount(*_offset_pattern([sign*.4, sign*.5], reverse))
    assert result["issues"] == ["trial_rod_interference"] and result["travel"] is None
    trial = result["slot_shift_trial"]
    assert trial["shift_plate_mm"] == pytest.approx([0, sign*.45, 0])
    assert trial["slot_indices"] == [0, 1] and not trial["geometry_verified"]
    assert not trial["production_release"]
    replay = screen_mount(*_offset_pattern([-sign*.05, sign*.05], reverse))
    assert not replay["issues"] and "slot_shift_trial" not in replay
    assert replay["travel"]["interval_mm"] == pytest.approx(trial["travel"]["interval_mm"])


def test_shift_respects_rounded_ends_and_bounded_motion():
    from cadmcp.slot_mount import MountLimits, screen_mount

    slots, mount = _offset_pattern([.2, .2])
    mount.limits = MountLimits(basis="test", required_mm=(-6.2, 6.2), rod_diameter_growth_mm=0,
                               reference_diameter_loss_mm=0, reference_eccentricity_mm=0,
                               width_loss_mm=.1, pitch_loss_mm=0, axial_error_mm=0,
                               transverse_error_mm=.05, radial_reserve_mm=0)
    result = screen_mount(slots, mount)
    assert result["issues"] == ["mount_limits_review"]
    trial = result["slot_shift_trial"]
    # At the arc end sqrt(.25²-.20²) - .05 leaves .10 lateral travel either way.
    assert trial["shift_interval_mm"] == pytest.approx([.10, .30])
    assert trial["bounded"]["covers_required"] and not result["bounded"]["covers_required"]
    mount.limits.required_mm = (-6.3, 6.3)
    assert "slot_shift_trial" not in screen_mount(slots, mount)


def test_no_transverse_solution_for_conflicts_or_small_reference():
    from cadmcp.slot_mount import screen_mount

    assert "slot_shift_trial" not in screen_mount(*_offset_pattern([-.4, .4]))
    slots, mount = _offset_pattern([.4, .4])
    mount.rims[0].radius_mm = 2.9
    assert "slot_shift_trial" not in screen_mount(slots, mount)
    mount.rims[0].radius_mm = 3.6
    assert "slot_shift_trial" not in screen_mount(slots + slots, mount)


def test_joint_web_trial(tmp_path):
    from cadmcp.ir.assembly_resolve import translate
    from cadmcp.slot_mount import SlotMount

    data = _part(tmp_path, "paired", [(4, 10), (22, 10)])

    def run(half, minimum):
        mount = SlotMount(
            basis="paired", reference_sha256="a"*64, reference_configuration="test",
            reference_to_assembly_mm=translate(0, 0, 0), plate_to_assembly_mm=translate(0, 0, 0),
            travel_direction_plate=[1, 0, 0], trial_rod_diameter_mm=3,
            rims=[dict(name=str(x), contact_mm=[x, 10, 0], back_mm=[x, 10, -2],
                       axis=[0, 0, 1], radius_mm=1.6) for x in (10, 28)],
            limits=dict(basis="synthetic", required_mm=[-half, half], rod_diameter_growth_mm=0,
                        reference_diameter_loss_mm=0, reference_eccentricity_mm=0, width_loss_mm=0,
                        pitch_loss_mm=0, axial_error_mm=0, transverse_error_mm=0, radial_reserve_mm=0,
                        web_trial=dict(pitch_step_mm=.1, min_web_mm=minimum, web_loss_mm=.1)))
        return compare_slots(data, data, mount)["mount"]["before"]

    result = run(6.58, 1.75)
    trial = result["web_trial"]
    assert "web_trial_review" in result["issues"]
    assert trial["issues"] == ["insufficient_web"] and not trial["production_release"]
    assert trial["bounded"]["covers_required"]
    assert trial["removed_mm3"] == pytest.approx(3.2)
    first, second = trial["changes"]
    assert first["trial"][0]["outer"] == pytest.approx(1.9)
    assert second["trial"][1]["other_opening"] == pytest.approx(1.8)
    assert first["web_margin_mm"] == pytest.approx(-.05)
    assert run(6.58, 1.5)["web_trial"]["issues"] == []
    assert run(6, 1.5)["web_trial"]["removed_mm3"] == pytest.approx(0)
    assert run(8, 1.5)["web_trial"]["issues"] == ["cut_volume_mismatch"]
