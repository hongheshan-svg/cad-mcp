from hashlib import sha256

import pytest
from pydantic import ValidationError

from cadmcp.pickup_closure import PickupClosure, _window
from cadmcp.pickup_plate import PickupPlate
from test_pickup_search import study  # noqa: F401
from test_station_input import product_inputs, slides  # noqa: F401


def setup_study():
    return dict(basis="test", join_anchor="1/9/1", resolution_mm=.01, offsets_mm=[.2, .5, .55],
                compression_mm=[.3, .9], z_error_mm=.1)


@pytest.fixture
def closing(study, product_inputs):
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

    deck, write, _, plan, request = product_inputs
    deck.write_bytes(slides(actions=["扣装上盖", "兼容2款产品", "真空取走组件"]))
    request.update(process_sha256=sha256(deck.read_bytes()).hexdigest(), operation_anchor="1/9/3")
    _, t, _ = study
    t.pop("search")
    duty = t["duty"]
    lid = write("cap", BRepPrimAPI_MakeBox(30, 16, 2).Solid())
    pose = [1, 0, 0, 0, 1, 0, 0, 0, 1, .005, .001, .0035, 1, 0, 0, 0]

    def mass(part):
        return dict(basis="uniform", allowance_percent=5, center_error_mm=[.1]*3,
                    sha256=part["sha256"], density_upper_kg_m3=1000)

    duty.update(contact_part="cap", common_parts=[dict(lid, name="cap", transform=pose,
                pose_basis="test", payload=mass(lid))], closure=setup_study(),
                payloads={p["name"]: mass(p) for p in request["variants"]})
    return plan, t, duty, pose


def test_joint_and_pickup_operations_are_distinct(closing):
    plan, _, duty, pose = closing
    r = plan()
    assert not r["jobs"] and not r["production_release"]
    c = r["pickup"]["closure"]
    assert (c["join"], c["pickup"]) == ("扣装上盖", "真空取走组件")
    assert not c["machine_setting_verified"] and not c["process_state_verified"]
    assert len(c["variants"]) == 2
    for case in c["variants"].values():
        lo, hi = case["first_surface_z_mm"]
        assert lo <= 6 <= hi and hi-lo <= .010001
        assert case["registered_height_mm"] == pytest.approx(5.5)
        rows = case["samples"]
        assert [s["relation"] for s in rows] == ["overlap", "overlap", "within_guard", "separated"]
        assert rows[-1]["distance_mm"] == pytest.approx(.05)
        assert [s["volume_mm3"] for s in rows] == pytest.approx([240, 144, 0, 0])
        assert all(s["matched"] for s in rows)
    assert c["registered"]["free_lip_z_mm"] == pytest.approx([4.7, 5.1])
    assert c["both_states"]["free_lip_z_mm"] is None
    assert c["both_states"]["span_deficit_mm"] == pytest.approx(.1, abs=.01)
    assert pose == r["request"]["pickup_plate"]["duty"]["common_parts"][0]["transform"]
    assert duty["closure"]["compression_mm"] == [.3, .9]


def test_clear_to_reference_is_not_evidence_of_first_contact(closing):
    plan, _, duty, pose = closing
    pose[11] = .0045
    duty["closure"]["offsets_mm"] = []
    r = plan()
    assert not r["jobs"] and not r["pickup"]["carried_conflicts"]
    c = r["pickup"]["closure"]
    assert "both_states" not in c and "first_contact" not in c
    assert all(v["issue"] == "first_contact_unresolved" for v in c["variants"].values())


def test_disagreement_blocks_stroke_result(closing, monkeypatch):
    from cadmcp.learn import overlap_regions

    plan, _, _, _ = closing
    monkeypatch.setattr(overlap_regions, "describe_overlap", lambda *a: dict(matched=False))
    c = plan()["pickup"]["closure"]
    assert "both_states" not in c
    assert all(v["issue"] == "inconsistent_intersection" for v in c["variants"].values())


@pytest.mark.parametrize("anchor", ["1/9/3", "1/9/2", "missing"])
def test_bad_join_binding(closing, anchor):
    plan, _, duty, _ = closing
    duty["closure"]["join_anchor"] = anchor
    result = plan()
    assert not result["ok"] and "distinct process paragraph" in str(result)


def test_no_selection_in_closure_mode(closing):
    from test_pickup_search import grid

    _, t, _, _ = closing
    with pytest.raises(ValidationError, match="separate closure"):
        PickupPlate(**dict(t, search=grid()))


@pytest.mark.parametrize("change", [dict(compression_mm=[.9, .2]), dict(z_error_mm=-.1),
                                    dict(offsets_mm=[.3, .3]), dict(offsets_mm=[.4, .2]),
                                    dict(offsets_mm=[0.]), dict(resolution_mm=0.)])
def test_invalid_setup(change):
    with pytest.raises(ValidationError):
        PickupClosure(**dict(setup_study(), **change))


def test_lip_window_covers_both_extremes():
    s = PickupClosure(**setup_study())
    r = _window(s, [[10., 10.1], [9.8, 9.9]])
    assert r["free_lip_z_mm"] == pytest.approx([9.3, 9.4])
    assert r["required_compression_span_mm"] == pytest.approx(.5)
    assert r["span_deficit_mm"] == 0
