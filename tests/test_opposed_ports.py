import pytest
from pydantic import ValidationError

from cadmcp.opposed_ports import OpposedPorts, PortCoupon, ThreadedCup, plan_coupon, port_check


def ends():
    common = dict(maker="Test", source="fixture", male_thread="M5", projection_error_mm=.2,
                  lost_thread_mm=1, min_engagement_mm=3, wrench_flats_mm=8, tool_radius_mm=6)
    return dict(basis="trial", thickness_loss_mm=.2, min_end_gap_mm=1, radial_error_mm=.15,
                front=dict(common, part_number="F", projection_mm=4.7),
                rear=dict(common, part_number="R", projection_mm=4.5))


def test_worst_end_gap_and_engagement_are_independent():
    ports = OpposedPorts(**ends())
    boundary = port_check(ports, 10.8)
    assert boundary["minimum_gap_mm"] == 1 and not boundary["issues"]
    assert port_check(ports, 10.799)["issues"] == ["end_gap"]
    assert boundary["ends"]["rear"]["engagement_margin_mm"] == .3
    data = ends()
    data["rear"]["lost_thread_mm"] = 1.4
    assert port_check(OpposedPorts(**data), 20)["issues"] == ["rear_engagement"]


@pytest.mark.parametrize("changes", [dict(male_thread="M6"), dict(male_thread="M5bad"),
                                    dict(projection_error_mm=4.5), dict(lost_thread_mm=-1),
                                    dict(tool_radius_mm=4.5), dict(tool_radius_mm=float("inf"))])
def test_bad_port_data(changes):
    data = ends()
    data["rear"].update(changes)
    with pytest.raises(ValidationError):
        OpposedPorts(**data)


def test_coarse_and_fine_are_incompatible():
    data = ends()
    data["front"]["male_thread"] = "M8"
    data["rear"]["male_thread"] = "M8x1"
    with pytest.raises(ValidationError, match="same thread"):
        OpposedPorts(**data)


def test_coupon_is_only_a_digital_trial():
    data = dict(project="Test", part_no="P", revision="A", material="AL6061", length_mm=48,
                width_mm=30, pitch_mm=14, edge_reserve_mm=3, position_error_mm=.2,
                stock_mm=[8, 10, 12, 15], ports=ends())
    result = plan_coupon(PortCoupon(**data))
    assert [row["minimum_gap_mm"] for row in result["checks"]] == [-1.8, .2, 2.2, 5.2]
    assert result["selected_mm"] == 12 and result["pilot_mm"] == 4.2
    job, = result["jobs"]
    assert job["part"]["features"][0]["size"] == "M5"
    assert job["drawing"]["title_block"]["designer"] == "AI"
    assert not any(result[k] for k in ("production_release", "purchase_authorized", "lifting_verified"))
    for change in (dict(stock_mm=[8, 10]), dict(pitch_mm=12), dict(width_mm=12)):
        assert not plan_coupon(PortCoupon(**{**data, **change}))["jobs"]


def test_joint_report_bound_to_catalog_item():
    rating = dict(maker="Test", part_number="F", report_sha256="0"*64, basis="trial", evidence="trial",
                  vacuum_required_kpa=60, normal_N=1, lateral_N=.5, roll_Nmm=2, residual_risk=1)
    cup = dict(name="F", ports=ends(), nominal_lip_mm=6, max_lip_mm=6.8, theoretical_normal_N=1.4,
               reference_vacuum_kpa=60, reference_surface="test")
    assert ThreadedCup(**cup, capacity=rating).bore_mm == 5
    for change in (dict(part_number="R"), dict(maker="Other"), dict(normal_N=1.5), dict(report_sha256="")):
        with pytest.raises(ValidationError):
            ThreadedCup(**cup, capacity={**rating, **change})
