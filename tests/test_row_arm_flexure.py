from types import SimpleNamespace

import pytest

from cadmcp.arm_flexure import ArmStudy, _with_joint, beam_response, screen_arm
from test_row_receiver_bridge import _bridge, _layout, _moments


def _study(**kw):
    return dict(dict(basis="synthetic", modulus_mpa=66000, allowable_normal_mpa=45, max_tip_mm=.11,
                     width_loss_mm=.12, thickness_loss_mm=.12, bore_growth_mm=.12, length_growth_mm=1.5), **kw)


def test_hand_cases_and_joint_threshold():
    # 6 x 20 section, E=70 GPa, L=200, EI=2.8e8 N mm²
    c = beam_response(6, 20, 200, 70000, 7, .05, 600, 240)
    assert c["inertia_mm4"] == 4000
    assert c["tip_terms_mm"] == pytest.approx(dict(end_force=1/15, self_weight=1/28, end_moment=3/70))
    assert c["root_moment_nmm"] == 3000
    assert c["normal_mpa"] == 9.5
    _with_joint(c, 200, .2, None)
    assert c["min_joint_stiffness_nm_rad"] == pytest.approx(252000/23)
    assert c["joint_angle_rad"] is None
    _with_joint(c, 200, .2, 252000/23)
    assert c["total_tip_mm"] == pytest.approx(.2)
    _with_joint(c, 200, .12, 9000)
    assert c["min_joint_stiffness_nm_rad"] is None
    assert c["total_tip_mm"] > .2


def _check(sign=1, *, width=38, thickness=17, gap=4.7, reach=34, **kw):
    props = _moments(attachments_upper_kg=.27, attachment_extent_mm=[19, 142, 160])
    spec = _bridge(arm_width_mm=width, arm_thickness_mm=thickness, moments=props, flexure=_study(**kw),
                   tandem=dict(nominal_stroke_mm=500, center_pitch_mm=120, platform_length_mm=46),
                   post_offset_mm=98)
    h = _layout(spec, sign)
    h["sweep"] = [dict(lower_bound_mm=gap)]
    parts = [dict(name="arm", upper_kg=.26),
             dict(name="work", upper_kg=.42, center_mm=[0,-sign*(82+reach),185]),
             dict(name="tray", upper_kg=.08, center_mm=[0,-sign*82,160]),
             dict(name="attachments", upper_kg=.27, center_mm=None, bounds_mm=[[-21,-138,-155],[21,138,155]])]
    h["moments"] = dict(stations=[dict(station=1, product="sample", parts=parts)])
    cycle = SimpleNamespace(acceleration_mm_s2=550, stop_acceleration_mm_s2=650)
    return screen_arm(spec, h, 9, cycle, 9.80665)


def test_weakest_section_and_coupled_rejections():
    result = _check()
    assert not result["issues"] and not result["root_verified"] and not result["joint_included"]
    assert result["net_width_mm"] == pytest.approx(38-.12-2*4.62)
    assert result["max_tip_mm"] == pytest.approx(.07463, abs=.0001)
    assert _check(-1)["max_tip_mm"] == result["max_tip_mm"]
    assert _check(reach=45)["max_tip_mm"] > result["max_tip_mm"]
    assert _check(thickness=14, width=34)["issues"] == ["arm_deflection"]
    assert _check(thickness_loss_mm=17)["issues"] == ["arm_net_section"]
    assert _check(bore_growth_mm=14)["issues"] == ["arm_net_section"]
    assert _check(allowable_normal_mpa=1)["issues"] == ["arm_normal_stress"]
    assert _check(gap=3.55)["issues"] == ["arm_gap_reserve"]
    k = result["min_joint_stiffness_nm_rad"]
    assert _check(joint_stiffness_nm_rad=.99*k)["issues"] == ["arm_joint_rotation"]
    assert not _check(joint_stiffness_nm_rad=1.01*k)["issues"]


def test_inputs_require_load_model_and_bounded_section_list():
    with pytest.raises(ValueError, match="moment study"):
        _bridge(flexure=_study())
    for values in (dict(alternatives_mm=[(39,18)]*2), dict(modulus_mpa=0), dict(joint_stiffness_nm_rad=-1),
                   dict(alternatives_mm=[(39,i+1) for i in range(13)])):
        with pytest.raises(ValueError):
            ArmStudy(**_study(**values))


def test_section_search_replays_geometry_and_keeps_request_unchanged(monkeypatch):
    from cadmcp import receiver_bank
    from cadmcp.parallel_cells import _fit_section
    from cadmcp.receiver_bridge import bridge_jobs

    class Record(SimpleNamespace):
        def model_copy(self, *, update):
            return Record(**{**vars(self), **update})

    bridge = _bridge(moments=_moments(), flexure=_study(alternatives_mm=[(36, 17), (40, 17), (40, 19)]))
    cfg = Record(catalog=Record(bridge=bridge), max_cells=2, pitch_step_mm=4, gap_mm=1, envelope_mm=(450,450,450))
    request = Record(project="case", revision="A", board=Record(
        receiver_bank=True, product_row=Record(rest=Record(passage_mm=9))))
    trial = Record(parallel=cfg)
    calls = []

    def bank(req, current, report, base, load, rows, attempt, bounds):
        b = current.parallel.catalog.bridge
        h = _layout(b, mass=1.2)
        calls.append((b.arm_width_mm, b.arm_thickness_mm))
        attempt["receiver_bank"] = dict(bridge=h, issues=["arm_deflection"] if b.arm_thickness_mm < 16 else [],
                                        eligible=["A"])
        return ([0]*3, [90, 520 if b.arm_width_mm == 36 else 210, 90])

    monkeypatch.setattr(receiver_bank, "bank_envelope", bank)
    option = dict(park_offset_y_mm=305)
    _fit_section(request, trial, {}, {}, None, [], option, None, 2, 4, 1)
    assert calls == [(36,13), (36,17), (40,17)]
    assert option["selected_arm"] == 2 and not option["issues"]
    assert option["arm_trials"][1]["issues"] == ["envelope_y"]
    assert bridge.arm_thickness_mm == 13 and bridge.arm_width_mm == 36
    tray = dict(part=dict(name="StationRest", part_no="T"), drawing=dict(title_block={}))
    result = bridge_jobs(request, dict(jobs=[tray]), bridge, option["receiver_bank"]["bridge"])
    assert result["jobs"][1]["part"]["parameters"]["Height"] == 134
    assert result["jobs"][2]["part"]["parameters"] == dict(Length=40, Width=225, Thick=17)
    assert result["assembly"]["components"][3]["place"]["offset"][2] == 162
    cfg.envelope_mm = (40,40,40)
    option = dict(park_offset_y_mm=305)
    _fit_section(request, trial, {}, {}, None, [], option, None, 2, 4, 1)
    assert not option["receiver_bank"]["eligible"] and option["selected_arm"] is None
    assert len(option["arm_trials"]) == 4


@pytest.mark.parametrize("sign", [-1, 1])
def test_solid_section_integral_has_correct_orientation_and_rejects_missing_rims(sign, monkeypatch):
    pytest.importorskip("OCP")
    from cadmcp.arm_flexure import audit_sections
    from cadmcp.learn import step_scene, step_pair

    rims = [((x, sign*y, z), (0, 0, 1), radius)
            for x, y, radius in [(-9, 94.5, 2.25), (9, 94.5, 2.25), (0, -67.5, 4.5), (0, -103.5, 4.5)]
            for z in (0, 17)]
    monkeypatch.setattr(step_scene, "_local_geometry", lambda data: (rims, []))
    monkeypatch.setattr(step_pair, "_bounds", lambda body: ((-19, -112.5, 0), (19, 112.5, 17)))
    report = _check(sign)
    study = ArmStudy(**_study())
    h = dict(sign=sign, flexure=report)
    check = audit_sections(b"", None, study, h)
    assert check["bores_x_from_root_radius_mm"][0] == (-9, 18, 2.25)
    case, = check["cases"]
    assert case["uniform_mm"] == pytest.approx(report["beam_tip_mm"])
    assert 0 < case["varying_mm"] < case["uniform_mm"]
    assert case["refinement_delta_mm"] < 1e-6 and not check["replaces_screen"]
    report["cases"][0]["tip_mm"] *= 2
    with pytest.raises(ValueError, match="reproduce"):
        audit_sections(b"", None, study, h)
    rims.pop()
    with pytest.raises(ValueError, match="matching through"):
        audit_sections(b"", None, study, h)
