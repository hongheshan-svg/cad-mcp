import math

import anyio
import pytest

from cadmcp.gateway.server import init
from cadmcp.slot_readback import SlotReadback, check_slot_readback
import retired_entries as retired


def frame(x=0, y=0):
    return [[1, 0, 0, x], [0, 1, 0, y], [0, 0, 1, 0], [0, 0, 0, 1]]


def example():
    observations = []
    for shift in (0, -7.34, 7.34, -7.66, 7.66):
        hits = [dict(components=["post", "rod"], volume_mm3=12)]
        if abs(shift) > 7.5:
            # 超出端圆 0.16：杆圆减去槽端圆的月牙形，体积和形心另行积分得出
            hits.append(dict(components=["rod", "slide"], volume_mm3=14.029847172794,
                             centroid_mm=[3.711142145759 if shift < 0 else -3.711142145759, 0, 11]))
        observations.append(dict(name=str(shift), transforms_mm={"slide": frame(shift), "rod": frame()},
                                 method="exact", count=len(hits), hits=hits, unconfirmed_count=0))
    return dict(basis="isolated slot probes", plate="slide", thickness_mm=22,
                axis=[1, 0, 0], inward=[0, 0, 1], observations=observations,
                slots=[dict(rod="rod", width_mm=9, center_distance_mm=14, rod_diameter_mm=8,
                            midpoint_mm=[0, 0, 0], ends_mm=[[0, 0, 22], [0, 0, -1]])])


def check(data):
    return check_slot_readback(SlotReadback.model_validate(data))


def test_readback_keeps_background_and_requires_both_sides():
    data = example()
    result = check(data)
    assert result["observed_slots_match"] and not result["missing_probes"]
    assert not result["production_release"]
    assert all(o["other_hit_indices"] == [0] for o in result["observations"])
    obs = data["observations"]
    obs.pop()
    obs[1]["transforms_mm"]["slide"] = frame(-7.5)
    assert check(data)["missing_probes"] == ["lower_inside", "upper_outside"]


@pytest.mark.parametrize("issue", ["volume", "centroid_location", "missing_centroid", "hit_count"])
def test_match_by_pair_volume_and_centroid(issue):
    data = example()
    hit = data["observations"][-1]["hits"][-1]
    hit.update(dict(volume=dict(volume_mm3=5), centroid_location=dict(centroid_mm=[-3.6, 0, 11]),
                    missing_centroid=dict(centroid_mm=None), hit_count=dict(components=["other", "rod"]))[issue])
    result = check(data)
    assert not result["observed_slots_match"]
    assert result["missing_probes"] == ["upper_outside"]
    assert result["observations"][-1]["slots"][0]["issues"] == [issue]


def test_oblique_slot_and_full_disk():
    data = example()
    data["axis"] = [.6, .8, 0]
    obs = data["observations"]
    del obs[2:]
    obs[1].update(transforms_mm={"slide": frame(10.2, 13.6), "rod": frame()},
                  count=1, hits=[dict(components=["slide", "rod"], volume_mm3=math.pi * 4**2 * 22,
                                      centroid_mm=[0, 0, 11])])
    assert check(data)["observed_slots_match"]
    obs[1]["unconfirmed_count"] = 1
    assert not check(data)["observed_slots_match"]


@pytest.mark.parametrize("fault", ["short", "moving", "side", "count", "reflection", "tilt"])
def test_invalid_readback(fault):
    data = example()
    obs = data["observations"][-1]
    if fault == "short":
        data["slots"][0]["ends_mm"][0][2] = 21
    elif fault == "moving":
        obs["transforms_mm"]["rod"] = frame(7.66)
    elif fault == "side":
        obs["transforms_mm"]["slide"] = frame(7.66, .01)
    elif fault == "count":
        obs["count"] = 0
    elif fault == "reflection":
        obs["transforms_mm"]["slide"][0][0] = -1
    else:
        data["slots"][0]["ends_mm"][0][0] = 1
    with pytest.raises(ValueError):
        check(data)


def test_mcp_slot_check(svc):
    server = retired.init(svc)

    async def run():
        tool = next(t for t in await server.list_tools() if t.name == "cad_check_slot_readback")
        assert tool.annotations.read_only_hint
        result = await server.call_tool(tool.name, {"request": example()})
        assert result.structured_content["observed_slots_match"]
    anyio.run(run)


@pytest.mark.parametrize("fault", ["digest", "configuration", "omitted", "missing_part"])
def test_capture_must_use_same_part_versions_and_configurations(fault):
    data = example()
    for obs in data["observations"]:
        obs["parts"] = {name: dict(configuration="A", sha256="a"*64) for name in obs["transforms_mm"]}
    assert check(data)["part_identities_supplied"]
    if fault == "digest":
        obs["parts"]["rod"]["sha256"] = "b"*64
    elif fault == "configuration":
        obs["parts"]["rod"]["configuration"] = "B"
    elif fault == "omitted":
        del obs["parts"]
    else:
        del obs["parts"]["rod"]
    with pytest.raises(ValueError, match="part digest"):
        check(data)


def seven():
    from copy import deepcopy

    data = example()
    data["probe_margin_mm"] = .16
    observations = data["observations"]
    for shift in (-7.5, 7.5):
        contact = deepcopy(observations[0])
        contact["name"] = str(shift)
        contact["transforms_mm"]["slide"] = frame(shift)
        observations.append(contact)
    for obs in observations:
        obs["transforms_mm"]["post"] = frame(10)
        obs["hits"][0]["centroid_mm"] = [1, 0, 3]
        obs["parts"] = {n: dict(configuration="A", sha256="a"*64) for n in obs["transforms_mm"]}
    return data


def test_trial_matches_actual_transforms_and_pair_order():
    data = seven()
    data["observations"][-1]["hits"][0]["components"].reverse()
    data["observations"][3]["hits"].reverse()
    result = check(data)
    assert result["trial_plan"]["complete"] and not result["production_release"]
    assert result["observations"][3]["other_hit_indices"] == [1]
    data["observations"][-1]["transforms_mm"]["slide"] = frame(7.34)
    result = check(data)
    assert not result["missing_probes"]
    assert result["trial_plan"]["missing"] == ["upper_contact"]
    assert not result["trial_plan"]["complete"]


@pytest.mark.parametrize("fault", ["post", "centroid", "volume", "unknown", "duplicate", "missing",
                                   "plate_collision", "unconfirmed", "no_hash"])
def test_seven_poses_do_not_mask_changed_evidence(fault):
    data = seven()
    obs = data["observations"][2]
    hit = obs["hits"][0]
    if fault == "post":
        obs["transforms_mm"]["post"] = frame(10.01)
    elif fault == "centroid":
        hit["centroid_mm"][1] = .1
    elif fault == "volume":
        hit["volume_mm3"] += .01
    elif fault == "unknown":
        hit.pop("centroid_mm")
    elif fault == "duplicate":
        obs["hits"].append(hit)
        obs["count"] += 1
    elif fault == "missing":
        obs.update(hits=[], count=0)
    elif fault == "plate_collision":
        hit["components"] = ["slide", "post"]
    elif fault == "unconfirmed":
        obs["unconfirmed_count"] = 1
    else:
        for item in data["observations"]:
            item.pop("parts")
    result = check(data)
    assert not result["trial_plan"]["complete"]
    if fault not in ("unconfirmed", "no_hash"):
        assert not result["trial_plan"]["fixed_context_consistent"]


def test_rotated_plate_targets_from_installed_coordinates():
    data = seven()
    data["observations"] = data["observations"][:1]
    for matrix in data["observations"][0]["transforms_mm"].values():
        matrix[0], matrix[2] = [-x for x in matrix[2]], matrix[0]
        matrix[2][3] += 63.75
    result = check(data)["trial_plan"]
    assert len(result["missing"]) == 6
    target = next(t for t in result["targets"] if t["role"] == "upper_outside")
    assert target["plate_transform_mm"][2][3] == pytest.approx(71.41)
    assert target["plate_transform_mm"][0][:3] == [0, 0, -1]
    data["probe_margin_mm"] = 7.5
    with pytest.raises(ValueError, match="margin"):
        check(data)
