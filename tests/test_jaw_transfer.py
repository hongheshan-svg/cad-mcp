"""A fixture can seat a product but still block a loaded translation."""
from hashlib import sha256
import base64

import pytest
from pydantic import ValidationError

from cadmcp.ir.assembly_resolve import identity, matmul, rotate_xyz, translate
from cadmcp.jaw_family import JawFamily, compare_jaws
from cadmcp.jaw_transfer import TrialRoute, _arrival
from test_jaw_campaign import proposal
from test_jaw_family import options
from test_jaw_fit import drive  # noqa: F401
from test_jaw_grip_trial import study
from test_jaw_pickup import box
from test_jaw_route import route


def target(pose, datum=(0, 0, 0)):
    return dict(basis="registered end", drive_from_product_mm=pose, datum_mm=datum)


def args(*, loads=False):
    spec = study() if loads else dict(**options(), campaign=proposal())
    spec["alternatives"][1].pop("land")
    spec["campaign"]["routes"] = {"a": route(destination=target(translate(0, 0, 40)))}
    return spec


def scene(_):
    return {"stop": box(0, 0, 0, 2, 2, 2)}, None


def test_routes_run_without_load_assumptions(drive):
    report = compare_jaws(JawFamily(**args()), drive, dict(a=box(), b=box()), load_scene=scene)
    c = report["campaign"]
    assert not c["jobs"] and not c["selection"]["preferred"] and "grip" not in c
    t = c["transfer"]
    assert not t["native_verified"] and not t["motion_authorized"]
    assert t["stations"]["first"]["missing"] == ["b"]
    assert t["stations"]["first"]["status"] == "incomplete"
    assert t["stations"]["second"]["status"] == "clear"
    r = t["products"]["a"]
    assert r["clear_indices"] == [3, 4] and r["arrival"]["status"] == "matched"
    assert r["paths"][0]["witness"]["moving"] == "Product"
    assert r["paths"][0]["waypoints_clear"]
    assert "assembly_sha256" not in r
    assert r["contact_step_sha256"] == sha256(base64.b64decode(r["contact"]["step_base64"])).hexdigest()


def test_transfer_and_load_use_the_same_step_and_compare_actual_points(drive):
    spec = args(loads=True)
    routes = spec["campaign"]["routes"]
    routes["b"] = route(lift=dict(axis="+X", increment_mm=2, steps=2))
    routes["b"]["destination"] = target(matmul(translate(0, 0, 40), rotate_xyz(180, 0, 0)))
    c = compare_jaws(JawFamily(**spec), drive, dict(a=box(), b=box()), load_scene=scene)["campaign"]
    r = c["transfer"]["products"]["b"]
    assert "contact" not in r
    assert r["contact_step_sha256"] == c["grip"]["products"]["b"]["contact"]["sha256"]
    station = c["transfer"]["stations"]["first"]
    assert [p["indices"] for p in station["common_paths"] if p["status"] == "clear"] == [{"a": 4, "b": 2}]
    assert r["arrival"]["issues"] == ["orientation_change"]
    assert station["status"] == "blocked" and station["destination_mismatch"] == ["b"]
    assert not c["jobs"] and not c["selection"]["preferred"]


def test_start_contact_holds_route_even_when_raised_traverse_clears(drive):
    data = args()
    data["campaign"]["export_step"] = False
    data["campaign"]["routes"]["a"]["obstacles"]["stop"]["drive_from_obstacle_mm"] = translate(-41, -1, 0)
    c = compare_jaws(JawFamily(**data), drive, dict(a=box(), b=box()), load_scene=scene)["campaign"]
    r = c["transfer"]["products"]["a"]
    assert not r["clear_indices"] and "step_base64" not in r["contact"]
    assert r["paths"][-1]["witness"]["waypoint"] == 0
    assert r["paths"][-1]["traverse_only"]["status"] == "clear"
    assert r["paths"][-1]["total_distance_checks"] <= 256
    assert c["transfer"]["stations"]["second"]["status"] == "blocked"


def test_exact_terminal_datum_and_orientation_are_independent():
    initial = translate(0, 0, 3)
    assert _arrival(TrialRoute(**route()), initial)["status"] == "unresolved"
    req = TrialRoute(**route(destination=target(matmul(translate(0, 0, 43), rotate_xyz(0, 90, 0)), (1, 0, 0))))
    proof = _arrival(req, initial)
    assert proof["rotation_deg"] == pytest.approx(90)
    assert proof["target_minus_actual_mm"] == pytest.approx([-1, 0, -1])
    assert proof["issues"] == ["orientation_change", "datum_mismatch"]


@pytest.mark.parametrize("change", ["unknown", "offset", "reflection"])
def test_invalid_route_binding(change):
    data = args()
    routes = data["campaign"]["routes"]
    if change == "unknown":
        routes["x"] = routes.pop("a")
    elif change == "offset":
        routes["a"]["error_mm"] = .05
    else:
        pose = identity()
        pose[1][1] = -1
        routes["a"]["destination"] = target(pose)
    with pytest.raises(ValidationError):
        JawFamily(**data)
