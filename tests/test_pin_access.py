import hashlib

import pytest
from pydantic import ValidationError

from cadmcp.gateway.step_review import _worker
from cadmcp.learn.pin_access import PinAccess


def _manifest(tmp_path):
    pytest.importorskip("OCP")
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer

    path = tmp_path / "probe.step"
    w = STEPControl_Writer()
    w.Transfer(BRepPrimAPI_MakeCylinder(1, 5).Shape(), STEPControl_AsIs)
    w.Write(str(path))
    sha = hashlib.sha256(path.read_bytes()).hexdigest()
    # Local +Z points along world +X. The second identical cylinder starts 2 mm past the pin.
    parts = [dict(id=name, file=path.name, sha256=sha, pose=[[0, 0, 1, x], [1, 0, 0, 3], [0, 1, 0, 2]])
             for name, x in (("pin", 10), ("stop", 17))]
    scene = dict(kind="pin_access", parts=parts, pins=[dict(component="pin", diameter_mm=2, length_mm=5)],
                 outside_mm=1, radial_growth_mm=.1)
    return dict(root=str(tmp_path), allowed=[str(path)], scene=scene, full=False)


def test_rotated_pin_and_complete_exit(tmp_path):
    request = _manifest(tmp_path)
    result = _worker(request)
    assert result["ok"] and result["status"] == "screened"
    assert not result["production_release"] and not result["removal_sequence_verified"]
    pin, = result["pins"]
    assert pin["tail_mm"] == (10, 3, 2) and pin["tip_mm"] == (15, 3, 2)
    assert pin["tip_first"]["blockers"] == ["stop"]
    assert pin["tip_first"]["hits"][0]["first_contact_mm"] == pytest.approx(2, abs=1e-5)
    assert pin["tip_first"]["travel_mm"] >= 13
    assert pin["tail_first"]["status"] == pin["tail_first"]["expanded"]["status"] == "clear"


def test_tiny_lateral_miss_not_clear_after_growth(tmp_path):
    request = _manifest(tmp_path)
    request["scene"]["parts"][1]["pose"][1][-1] += 2.05
    route = _worker(request)["pins"][0]["tip_first"]
    assert route["status"] == "clear"
    assert route["expanded"]["blockers"] == ["stop"]


def test_pin_source_verification_and_bindings(tmp_path):
    request = _manifest(tmp_path)
    scene = request["scene"]
    with pytest.raises(ValidationError):
        PinAccess.model_validate(scene | dict(pins=scene["pins"]*2))
    with pytest.raises(ValidationError):
        PinAccess.model_validate(scene | dict(outside_mm=0))
    scene["pins"][0]["diameter_mm"] = 3
    assert _worker(request)["error"]["code"] == "SPEC_INVALID"
    request["allowed"] = []
    assert _worker(request)["error"]["code"] == "SPEC_INVALID"


def test_coincident_seam_does_not_hide_a_positive_hit(tmp_path, monkeypatch):
    request = _manifest(tmp_path)
    from cadmcp.learn import step_access

    original = step_access._check
    calls = []

    def simulate(*args):
        calls.append(1)
        if len(calls) == 1:
            return dict(status="contact")
        return original(*args)

    monkeypatch.setattr(step_access, "_check", simulate)
    route = _worker(request)["pins"][0]["tip_first"]
    assert route["status"] == "blocked"
    assert route["hits"][0]["seam_checks"] == ["contact", "blocked"]


def _driver_request(tmp_path):
    request = _manifest(tmp_path)
    parts = request["scene"]["parts"]
    # Looking along -X from x=10, a neighboring head reaches x=8, offset by 2.5.
    parts[1]["pose"][0][-1] = 3
    parts[1]["pose"][1][-1] += 2.5
    drivers = [dict(name=str(length), radial_growth_mm=0., sections=[
        dict(name="tip", length_mm=length, diameter_mm=2),
        dict(name="holder", length_mm=2, diameter_mm=4)]) for length in (1, 7, 8)]
    request["scene"] = dict(kind="driver_access", parts=parts, heads=["pin"], drivers=drivers,
                            outside_mm=1, basis="trial")
    return request


def test_driver_checks_other_heads_and_treats_contact_as_review(tmp_path):
    request = _driver_request(tmp_path)
    report = _worker(request)
    assert report["status"] == "review" and report["clear_for_all_heads"] == ["8"]
    assert not report["engagement_verified"] and not report["production_release"]
    short, flush, long = report["results"]
    assert short["sections"][1]["blockers"] == ["stop"]
    assert flush["sections"][1]["status"] == "contact"
    assert long["clear"] and long["sections"][0]["direction"] == (-1, 0, 0)
    request["scene"]["drivers"] = [dict(request["scene"]["drivers"][-1], radial_growth_mm=.6)]
    tip = _worker(request)["results"][0]["sections"][0]
    assert tip["hits"][0]["seam_checks"] == ["blocked", "blocked"]


def test_driver_mid_stroke_and_hash_validation(tmp_path):
    request = _driver_request(tmp_path)
    request["scene"]["parts"][1]["pose"][0][-1] = -5
    result = _worker(request)["results"][0]
    hit, = result["sections"][1]["hits"]
    assert hit["first_contact_mm"] == pytest.approx(7)
    request["scene"]["parts"][0]["sha256"] = "0"*64
    assert not _worker(request)["ok"]


@pytest.mark.parametrize("case", ["unknown", "duplicate", "driver", "growth"])
def test_driver_manifest_rejects_ambiguous_bindings(tmp_path, case):
    from cadmcp.learn.step_driver import DriverAccess

    scene = _driver_request(tmp_path)["scene"]
    if case == "unknown":
        scene["heads"] = ["unknown"]
    elif case == "duplicate":
        scene["heads"] *= 2
    elif case == "driver":
        scene["drivers"] *= 2
    else:
        scene["drivers"][0]["radial_growth_mm"] = -.1
    with pytest.raises(ValidationError):
        DriverAccess.model_validate(scene)


def _gauge_request(tmp_path):
    request = _driver_request(tmp_path)
    scene = request["scene"]
    scene["drivers"] = [dict(name="slim", radial_growth_mm=0., sections=[
        dict(name="tip", length_mm=2, diameter_mm=1)])]
    scene["gauges"] = {"pin": [dict(name="body", length_mm=5, diameter_mm=2)]}
    return request


def test_driver_clear_does_not_prove_gauge_withdrawal(tmp_path):
    request = _gauge_request(tmp_path)
    clear = _worker(request)
    assert clear["joint_clear_drivers"] == ["slim"]
    assert clear["withdrawals"][0]["travel_mm"] == pytest.approx(13)
    request["scene"]["parts"][1]["pose"][1][-1] = 4.8
    blocked = _worker(request)
    assert blocked["clear_for_all_heads"] == ["slim"] and not blocked["joint_clear_drivers"]
    band, = blocked["withdrawals"][0]["sections"]
    assert band["blockers"] == ["stop"]
    assert band["hits"][0]["first_contact_mm"] == pytest.approx(2)
    assert blocked["status"] == "review"


def test_gauge_contact_remains_review_even_if_subpath_clears(tmp_path):
    request = _gauge_request(tmp_path)
    pose = request["scene"]["parts"][1]["pose"]
    pose[0][-1] = 15
    pose[1][-1] = 3
    report = _worker(request)
    assert report["status"] == "review" and not report["joint_clear_drivers"]
    band, = report["withdrawals"][0]["sections"]
    assert band["status"] == "contact" and band["subpaths"][0]["status"] == "clear"


@pytest.mark.parametrize("case", ["short", "oversize", "wrong_head"])
def test_reject_incomplete_gauge(tmp_path, case):
    request = _gauge_request(tmp_path)
    gauges = request["scene"]["gauges"]
    if case == "wrong_head":
        gauges["stop"] = gauges.pop("pin")
    elif case == "short":
        gauges["pin"][0]["length_mm"] = 4
    else:
        gauges["pin"][0]["diameter_mm"] = 2.1
    assert not _worker(request)["ok"]
